#!/usr/bin/env python3
"""Read-only native adapters with private derived metadata cache; stdlib only.

No prompts are executed, no native DB is migrated, and no model is contacted.
File excerpts are bounded and cached by mtime across processes, including SSH.
"""

import argparse
import contextlib
import copy
import datetime
import functools
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import config, redaction
from . import outcome as session_outcome
from . import usage as session_usage

LIMIT = 2000
_remaining_bytes = 64 * 1024 * 1024


def plain(value, limit=160):
    return " ".join(str(value or "").split())[:limit]


@functools.lru_cache(maxsize=4096)
def _redacted_line(text, limit):
    return plain(redaction.redact(text), limit)


def safe_summary(text, limit=240):
    """One redacted line; summaries are cached and cross SSH, so secrets never get in."""
    # Cut before redacting: the regexes are slow on megabyte inputs (Codex first messages), and
    # only the first `limit` characters can reach the result. Cached because `serve` re-reads
    # the Codex database every 15 s.
    return _redacted_line(str(text or "")[: max(limit * 4, 1024)], limit)


def record(host, tool, sid, project="", title="", updated_at=0):
    return dict(
        key=json.dumps([host, tool, sid], separators=(",", ":")),
        host=host,
        tool=tool,
        id=sid,
        project=project,
        title=plain(title) or f"{tool} · {sid[:8]}",
        title_source="native",
        updated_at=updated_at,
        state="unknown",
        live=False,
        identity_known=True,
        observed_at=0,
    )


@contextmanager
def connect(path):
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    try:
        yield db
    finally:
        db.close()


def stamp(value):
    if isinstance(value, (float, int)):
        return value
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0


def excerpt_records(path, activity=False):
    """Read first/last 256 KiB within a per-pass 64 MiB budget.

    With activity, a final {"type": "activity", "at": ts} item carries the newest entry
    timestamp: the file mtime also moves when a session exits and appends metadata.
    """
    global _remaining_bytes
    stat = path.stat()
    size = min(stat.st_size, 524288)
    if size > _remaining_bytes:
        raise OSError("Transcript metadata byte budget reached")
    _remaining_bytes -= size
    chunks = []
    with path.open("rb") as f:
        chunks.append(f.read(262144))
        if stat.st_size > 262144:
            f.seek(max(262144, stat.st_size - 262144))
            chunks.append(f.read(262144))
    rows = []
    for chunk in chunks:
        for line in chunk.splitlines():
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    rows.append(item)
            except (ValueError, UnicodeError):
                pass  # An incomplete boundary or an in-flight append is expected.
    # Keep only the fields needed to derive metadata, not tool results.
    selected = []
    latest = max((stamp(item.get("timestamp")) for item in rows), default=0)
    for item in rows:
        kind = item.get("type")
        if kind in ("custom-title", "ai-title", "session", "session_meta"):
            selected.append(item)
        elif kind in ("user", "message"):
            msg = item.get("message", {})
            if msg.get("role", "user" if kind == "user" else "") == "user":
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        x.get("text", "")
                        for x in content
                        if isinstance(x, dict) and x.get("type") == "text"
                    )
                selected.append(
                    dict(
                        type="user",
                        cwd=item.get("cwd", ""),
                        entrypoint=item.get("entrypoint", ""),
                        message={"content": str(content)[:4000]},
                    )
                )
        elif kind == "assistant":
            msg = item.get("message", {})
            blocks = msg.get("content", [])
            blocks = [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
            todos = next(
                (b.get("input", {}).get("todos") for b in blocks if b.get("name") == "TodoWrite"),
                None,
            )
            text = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            ask = any(b.get("name") in ("AskUserQuestion", "ExitPlanMode") for b in blocks)
            selected.append(
                dict(
                    type="assistant",
                    stop=msg.get("stop_reason"),
                    text=text[:600],
                    todos=todos,
                    ask=ask,
                    error=bool(item.get("isApiErrorMessage")),
                )
            )
    if activity and latest:
        selected.append(dict(type="activity", at=latest))
    return selected


def native_history(paths, host, reader, cache, limit=500):
    candidates, seen = [], set()
    # Real directories first: a moved project leaves a symlink to its old transcript directory.
    for path in sorted(paths, key=lambda p: (p.parent.is_symlink(), p)):
        try:
            stat = path.stat()
        except OSError:
            continue
        if (stat.st_dev, stat.st_ino) not in seen:
            seen.add((stat.st_dev, stat.st_ino))
            candidates.append((stat.st_mtime_ns, path))
    candidates.sort(reverse=True)
    rows, unavailable = [], 0
    for _, path in candidates[:limit]:
        try:
            stat = path.stat()
            signature = [stat.st_mtime_ns, stat.st_size, host, session_outcome.SCHEMA]
            old = cache.get(str(path), {})
            if old.get("signature") == signature:
                row = old["row"]
            else:
                row = reader(path, host)
                cache[str(path)] = dict(signature=signature, row=row)
            rows.append(row)
        except (OSError, ValueError):
            unavailable += 1
            old = cache.get(str(path), {})
            if old.get("row"):
                rows.append(dict(old["row"], stale=True))
    return rows, dict(
        omitted=max(0, len(candidates) - limit), unavailable=unavailable, file_limit=limit
    )


WRAPPER_BLOCK = re.compile(r"<([A-Za-z][\w-]*)(?:\s[^>]*)?>.*?</\1>", re.S)
WRAPPER_LINE = re.compile(r"^\s*</?[A-Za-z][\w-]*(?:\s[^>]*)?>\s*$", re.M)
WRAPPER_OPEN = re.compile(r"\A<[A-Za-z][\w-]*(?:\s[^>]*)?>.*\Z", re.S)  # cut at the 4000-char cap
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
NOT_PROMPT = (
    "# AGENTS",
    "AGENTS.md",
    "Caveat:",
    "Base directory for this skill",
    "[Request interrupted",
)


def prompt_text(raw):
    """User text without harness wrappers (slash-command, caveat, hook and notification tags)."""
    text = WRAPPER_LINE.sub("", WRAPPER_BLOCK.sub(" ", raw)).strip()
    return WRAPPER_OPEN.sub("", text).strip()


def claude_file(path, host):
    rows = excerpt_records(path, activity=True)
    cwd, custom, auto, prompt, first_prompt, args, entrypoint = "", "", "", "", "", "", ""
    for item in rows:
        cwd = item.get("cwd") or cwd
        # One turn typed by a person makes a session theirs, even if `claude -p` started it.
        if not entrypoint or entrypoint.startswith("sdk"):
            entrypoint = item.get("entrypoint") or entrypoint
        if item.get("type") == "custom-title":
            custom = item.get("customTitle", "")
        elif item.get("type") == "ai-title":
            auto = item.get("aiTitle", "")
        elif item.get("type") == "user" and not prompt:
            raw = item.get("message", {}).get("content", "")
            text = prompt_text(raw)
            if text and not text.startswith(NOT_PROMPT):
                prompt = safe_summary(text, 160)
                first_prompt = safe_summary(text, 500)
            elif not args and (found := COMMAND_ARGS.search(raw)):
                args = found.group(1).strip()
    if not prompt and args:  # a bare slash command: its arguments are the prompt
        prompt = safe_summary(args, 160)
        first_prompt = safe_summary(args, 500)
    mtime = path.stat().st_mtime
    at = max((i["at"] for i in rows if i.get("type") == "activity"), default=0)
    row = record(host, "claude", path.stem, cwd, custom or auto or prompt, min(at, mtime) or mtime)
    row["source_path"] = str(path)
    row["entrypoint"] = entrypoint
    row["first_prompt"] = first_prompt
    row["title_source"] = "custom" if custom else "automatic" if auto else "prompt"
    generic = not custom or custom.lower() in (Path(cwd).name.lower(), "claude", "session")
    row["suggested_title"] = plain(auto or prompt) if generic and custom else ""
    tail = session_outcome.claude_tail(rows)
    row.update(
        outcome_raw=tail["outcome_raw"], summary=safe_summary(tail["summary"]), todos=tail["todos"]
    )
    return row


# The Codex state DB grows to hundreds of MB; re-reading and re-redacting it every pass was
# ~3.5 s of CPU a minute. Reuse the rows until the DB or its WAL changes.
_codex_memo: dict[str, tuple[tuple, list]] = {}


def _db_stamp(path):
    stamps = []
    for suffix in ("", "-wal"):
        try:
            st = Path(f"{path}{suffix}").stat()
            stamps.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def codex_sessions(path, host):
    key = (_db_stamp(path), host)
    hit = _codex_memo.get(str(path))
    if hit and hit[0] == key:
        result = copy.deepcopy(hit[1])  # callers annotate rows in place
    else:
        result = _codex_sessions(path, host)
        _codex_memo[str(path)] = (key, copy.deepcopy(result))
    if not (Path(path).parent / "sessions").is_dir():
        return result
    # Codex keeps a thread in its database after the transcript was deleted.
    return [
        r
        for r in result
        if not r["source_path"]
        or os.path.exists(r["source_path"])
        or os.path.exists(r["source_path"] + ".zst")
    ]


def _codex_sessions(path, host):
    with connect(path) as db:
        columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        name = "name" if "name" in columns else "NULL AS name"
        # Codex keeps the whole first message in three columns (120 MB of text for 2000 threads);
        # safe_summary reads at most 2000 characters of it, so SQLite cuts before Python sees it.
        extra = ",".join(
            f"NULL AS {c}"
            if c not in columns
            else f"substr({c},1,2000) AS {c}"
            if c in ("first_user_message", "preview")
            else c
            for c in (
                "model",
                "tokens_used",
                "reasoning_effort",
                "first_user_message",
                "preview",
                "model_provider",
                "git_branch",
            )
        )
        rows = db.execute(
            f"SELECT id,cwd,substr(title,1,2000) AS title,{name},updated_at,rollout_path,source,{extra} "
            # The limit is for `codex exec` runs only: thousands of them pushed out every thread
            # a person had opened.
            "FROM threads WHERE archived=0 AND (source!='exec' OR id IN "
            "(SELECT id FROM threads WHERE archived=0 AND source='exec' "
            "ORDER BY updated_at DESC LIMIT ?)) ORDER BY updated_at DESC",
            (LIMIT,),
        ).fetchall()
    result = []
    for r in rows:
        if "subagent" in r["source"]:
            continue
        item = record(host, "codex", r["id"], r["cwd"], r["name"] or r["title"], r["updated_at"])
        item.update(source_path=r["rollout_path"], mode=r["source"])
        item.update(
            model=r["model"], native_tokens=r["tokens_used"], reasoning_effort=r["reasoning_effort"]
        )
        item.update(
            first_prompt=safe_summary(r["first_user_message"], 500),
            summary=safe_summary(r["preview"]),
            model_provider=r["model_provider"] or "",
            git_branch=r["git_branch"] or "",
        )
        result.append(item)
    return result


def pi_file(path, host):
    items = excerpt_records(path)
    header = next((r for r in items if r.get("type") == "session"), {})
    prompt = next(
        (r.get("message", {}).get("content", "") for r in items if r.get("type") == "user"), ""
    )
    row = record(
        host, "pi", header.get("id", path.stem), header.get("cwd", ""), prompt, path.stat().st_mtime
    )
    row.update(source_path=str(path), title_source="prompt")
    row["first_prompt"] = safe_summary(prompt, 500)
    return row


def lore_sessions(path, host):
    with connect(path) as db:
        rows = db.execute(
            "SELECT id,tool,project,thread_id,title,updated,source_path "
            "FROM sessions ORDER BY updated DESC LIMIT ?",
            (LIMIT,),
        ).fetchall()
    result = []
    for r in rows:
        tool = {"claude-code": "claude"}.get(r["tool"], r["tool"])
        # Lore's thread_id is a project grouping hash, NOT a native conversation ID.
        item = record(host, tool, r["id"], r["project"], r["title"], stamp(r["updated"]))
        item.update(
            lore_id=r["id"],
            lore_thread_id=r["thread_id"],
            source_path=r["source_path"],
            title_source="lore",
        )
        result.append(item)
    return result


ARCHIVE_AUTOMATED = ("exec", "subagent", "cron")


def _archive_row(r, host):
    tool = {"claude-code": "claude"}.get(r["tool"], r["tool"])
    row = record(host, tool, r["id"], r["project"], r["title"], stamp(r["updated"]))
    row.update(lore_id=r["id"], archived=True, automated=r["origin"] in ARCHIVE_AUTOMATED)
    return row


def archive_rows(path, host, keys):
    """{key: row} for sessions that only the archive still has (the tool deleted its transcript)."""
    ids = [sid for row_host, _, sid in map(json.loads, keys) if row_host == host]
    if not ids or not Path(path).exists():
        return {}
    marks = ",".join("?" * len(ids))
    with connect(path) as db:
        found = db.execute(f"SELECT * FROM sessions WHERE id IN ({marks})", ids).fetchall()
    rows = {row["key"]: row for row in (_archive_row(r, host) for r in found)}
    return {key: rows[key] for key in keys if key in rows}


def archive_search(path, match, host, limit=200, candidates=400, seconds=3.0, excerpt_seconds=1.0):
    """Full-text search over whole conversations: [(row, excerpt)], best first.

    A hit in a subagent counts for its session. Automated runs come last, so they cannot use up
    the limit. Excerpts are slow on long conversations: past their time budget the rest stay empty.
    """
    deadline = time.monotonic() + seconds
    with connect(path) as db:
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        ranked = db.execute(
            "SELECT i.rowid AS hit, coalesce(p.id, s.id) AS main "
            "FROM (SELECT f.rowid, f.entity_id, f.rank AS score, o.origin IN ('exec', 'cron') AS auto "
            "FROM search_index f JOIN sessions o ON o.id=f.entity_id WHERE search_index MATCH ? "
            "AND f.entity_type='session' ORDER BY auto, score LIMIT ?) i "
            "JOIN sessions s ON s.id=i.entity_id LEFT JOIN sessions p ON p.id=CASE "
            "WHEN instr(s.id, ':agent-') THEN substr(s.id, 1, instr(s.id, ':agent-')-1) "
            "ELSE s.parent_session_id END ORDER BY i.auto, i.score",
            (match, candidates),
        ).fetchall()
        best = {}
        for r in ranked:
            best.setdefault(r["main"], r["hit"])
        marks = ",".join("?" * len(best))
        found = {
            r["id"]: _archive_row(r, host)
            for r in db.execute(f"SELECT * FROM sessions WHERE id IN ({marks})", list(best))
        }
        mains = sorted(best, key=lambda sid: found[sid]["automated"])[:limit]  # stable: keeps rank
        deadline = time.monotonic() + excerpt_seconds
        excerpts = {}
        try:
            for sid in mains:
                excerpts[sid] = db.execute(
                    "SELECT snippet(search_index, 5, '', '', '…', 20) FROM search_index "
                    "WHERE search_index MATCH ? AND rowid=?",
                    (match, best[sid]),
                ).fetchone()[0]
        except sqlite3.OperationalError:
            pass  # interrupted by the deadline
    return [(found[sid], safe_summary(excerpts.get(sid), 200)) for sid in mains]


def file_path(uri):
    parsed = urlparse(str(uri or ""))
    return unquote(parsed.path) if parsed.scheme == "file" else ""


def agy_time(value):
    """Agy writes nanosecond fractions and a year-1 sentinel for "never"."""
    ts = stamp(re.sub(r"(\.\d{6})\d+", r"\1", str(value or "")))
    return ts if ts > 0 else 0


def agy_interactive_ids(path):
    """Conversation IDs the interactive CLI logged; every other top-level one is `agy -p`."""
    ids = set()
    try:
        for line in path.read_text(errors="replace").splitlines():
            try:
                cid = json.loads(line).get("conversationId")
            except (ValueError, AttributeError):
                continue
            if cid:
                ids.add(cid)
    except OSError:
        return None
    return ids


def agy_conversations(path, host):
    """Top-level Antigravity conversations; children become the parent's subagent count.

    Uses Lore's tool name and native conversation ID so merge_rows folds both sources.
    The summary DB only knows idle/killed/not_fully_idle, never "finished", and the
    `raw_summary` protobuf is deliberately not parsed.
    """
    with connect(path) as db:
        found = db.execute(
            "SELECT conversation_id,title,preview,step_count,last_modified_time,workspace_uris,"
            "killed,not_fully_idle,parent_conversation_id FROM conversation_summaries "
            "ORDER BY last_modified_time DESC LIMIT ?",
            (LIMIT * 4,),
        ).fetchall()
    parents = {r["conversation_id"]: r["parent_conversation_id"] for r in found}

    def root(cid):
        for _ in range(8):  # nesting is shallow; the bound only guards a corrupt cycle
            if not parents.get(cid):
                return cid
            cid = parents[cid]
        return cid

    kids = {}
    for r in found:
        if r["parent_conversation_id"]:
            kids.setdefault(root(r["conversation_id"]), []).append(r)
    interactive = agy_interactive_ids(Path(path).with_name("history.jsonl"))
    result = []
    for r in found:
        if r["parent_conversation_id"]:
            continue
        try:
            workspaces = json.loads(r["workspace_uris"] or "[]")
        except ValueError:
            workspaces = []
        title = plain(r["title"] or r["preview"], 120)
        item = record(
            host,
            "antigravity",
            r["conversation_id"],
            file_path(workspaces[0]) if workspaces else "",
            title,
            agy_time(r["last_modified_time"]),
        )
        item["title"] = title  # empty stays empty so Lore's prompt-derived title survives
        children = kids.get(r["conversation_id"], [])
        item.update(
            headless=interactive is not None and r["conversation_id"] not in interactive,
            outcome_raw="aborted" if r["killed"] else "running" if r["not_fully_idle"] else "idle",
            steps=r["step_count"],
            summary=safe_summary(r["preview"]) if r["preview"] != r["title"] else "",
            subagents=dict(
                total=len(children),
                running=sum(bool(c["not_fully_idle"]) for c in children),
                aborted=sum(bool(c["killed"]) for c in children),
            )
            if children
            else None,
        )
        result.append(item)
    return result


# Only these fields are ever selected: composerData also holds encryption keys and the
# opaque conversationState, which must never reach the cache, the snapshot DB or SSH.
CURSOR_SQL = """
SELECT h.composerId AS id, h.lastUpdatedAt AS updated, h.isSubagent AS sub,
 h.isArchived AS archived,
 json_extract(d.value,'$.status') AS status, json_extract(d.value,'$.name') AS name,
 json_extract(d.value,'$.subtitle') AS subtitle, json_extract(d.value,'$.todos') AS todos,
 json_array_length(d.value,'$.subagentComposerIds') AS nsub,
 json_array_length(d.value,'$.generatingBubbleIds') AS generating,
 json_extract(d.value,'$.totalLinesAdded') AS added,
 json_extract(d.value,'$.totalLinesRemoved') AS removed,
 json_extract(d.value,'$.workspaceIdentifier.uri.fsPath') AS project,
 json_extract(d.value,'$.modelConfig.modelName') AS model,
 json_extract(d.value,'$.subagentInfo.parentComposerId') AS parent,
 json_extract(h.value,'$.hasBlockingPendingActions') AS blocking
FROM composerHeaders h LEFT JOIN cursorDiskKV d ON d.key = 'composerData:' || h.composerId
ORDER BY h.lastUpdatedAt DESC LIMIT ?
"""


def cursor_composers(path, host):
    """Cursor IDE agent chats from composerHeaders; subagent composers fold into the parent."""
    with connect(path) as db:
        found = db.execute(CURSOR_SQL, (LIMIT * 2,)).fetchall()
    kids = {}
    for r in found:
        if r["sub"] and r["parent"]:
            kids.setdefault(r["parent"], []).append(r)
    result = []
    for r in found:
        if r["sub"] or r["archived"]:
            continue
        if not r["name"] and r["status"] in (None, "none"):
            continue  # an empty chat that never ran
        title = plain(r["name"], 120)
        item = record(
            host, "cursor", r["id"], r["project"] or "", title, (r["updated"] or 0) / 1000
        )
        item["title"] = title
        try:
            todos = json.loads(r["todos"]) if r["todos"] else None
        except ValueError:
            todos = None
        children = kids.get(r["id"], [])
        outcome = (
            "running"
            if r["generating"]
            else "waiting"
            if r["blocking"]
            else {"completed": "done", "aborted": "aborted"}.get(r["status"], "")
        )
        item.update(
            outcome_raw=outcome,
            summary=safe_summary(r["subtitle"]),
            todos=session_outcome.todo_counts(todos),
            model=r["model"] or "",
            subagents=dict(
                total=max(r["nsub"] or 0, len(children)),
                running=0,
                aborted=sum(c["status"] == "aborted" for c in children),
            )
            if children or r["nsub"]
            else None,
            changes=dict(added=r["added"] or 0, removed=r["removed"] or 0)
            if r["added"] or r["removed"]
            else None,
        )
        result.append(item)
    return result


def cursor_cache(path, host, cache):
    """Gate the 400+ MB state.vscdb on its mtime and its WAL's: the WAL is the newer file."""
    mtimes = []
    for suffix in ("", "-wal"):
        try:
            mtimes.append(Path(str(path) + suffix).stat().st_mtime_ns)
        except OSError:
            mtimes.append(0)
    signature = [max(mtimes), *mtimes, host, session_outcome.SCHEMA]  # [0] orders cache pruning
    old = cache.get(f"cursor:{path}", {})
    if old.get("signature") == signature:
        return old["rows"]
    rows = cursor_composers(path, host)
    cache[f"cursor:{path}"] = dict(signature=signature, rows=rows)
    return rows


def cursor_cli_chats(root, host):
    """cursor-agent CLI chats: only cwd, mtime and "has a conversation" are on disk in clear."""
    result = []
    for meta in root.glob("*/*/meta.json"):
        try:
            data = json.loads(meta.read_text())
            if not data.get("hasConversation"):
                continue
            cwd = str(data.get("cwd") or "")
            item = record(
                host,
                "cursor",
                meta.parent.name,
                cwd,
                f"cursor-agent · {Path(cwd).name}",
                (data.get("updatedAtMs") or meta.stat().st_mtime * 1000) / 1000,
            )
            item.update(title_source="automatic", via="cursor-agent")
            result.append(item)
        except (OSError, ValueError, AttributeError):
            continue
    return result


def codex_outcomes(rows, cache, limit=150):
    """Last-turn outcome, summary and plan for the newest Codex threads, cached per rollout."""
    global _remaining_bytes
    codex = [r for r in rows if r["tool"] == "codex" and r.get("source_path")]
    for row in sorted(codex, key=lambda r: r.get("updated_at") or 0, reverse=True)[:limit]:
        path = Path(row["source_path"])
        try:
            stat = path.stat()
            signature = [stat.st_mtime_ns, stat.st_size, session_outcome.SCHEMA]
            old = cache.get(f"codex-tail:{path}", {})
            if old.get("signature") != signature:
                size = min(stat.st_size, 131072)
                if size > _remaining_bytes:
                    continue
                _remaining_bytes -= size
                with path.open("rb") as f:
                    f.seek(max(0, stat.st_size - size))
                    chunk = f.read(size)
                records = []
                for line in chunk.splitlines():
                    try:
                        records.append(json.loads(line))
                    except ValueError:
                        pass  # the cut first line or an append in flight
                info = session_outcome.codex_tail([r for r in records if isinstance(r, dict)])
                info["summary"] = safe_summary(info["summary"])
                old = cache[f"codex-tail:{path}"] = dict(signature=signature, info=info)
            # An empty rollout summary must not erase the thread preview.
            row.update({k: v for k, v in old["info"].items() if k != "summary" or v})
        except (OSError, ValueError):
            continue


def cursor_transcript_outcomes(rows, cache, limit=100):
    """Cursor agent transcripts end with {"type":"turn_ended","status":"success"|"error"}."""
    global _remaining_bytes
    found = [
        r
        for r in rows
        if r["tool"] == "cursor" and str(r.get("source_path", "")).endswith(".jsonl")
    ]
    for row in sorted(found, key=lambda r: r.get("updated_at") or 0, reverse=True)[:limit]:
        path = Path(row["source_path"])
        try:
            stat = path.stat()
            signature = [stat.st_mtime_ns, stat.st_size, session_outcome.SCHEMA]
            old = cache.get(f"cursor-turn:{path}", {})
            if old.get("signature") != signature:
                size = min(stat.st_size, 8192)
                if size > _remaining_bytes:
                    continue
                _remaining_bytes -= size
                with path.open("rb") as f:
                    f.seek(max(0, stat.st_size - size))
                    lines = f.read(size).splitlines()
                last = {}
                for line in reversed(lines):
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get("type") == "turn_ended":
                        last = item
                    break  # only the final record decides: anything after a turn_ended is new work
                old = cache[f"cursor-turn:{path}"] = dict(
                    signature=signature,
                    raw={"success": "done", "error": "failed"}.get(last.get("status"), ""),
                )
            if old["raw"]:
                row["outcome_raw"] = old["raw"]
        except (OSError, ValueError):
            continue


# meta.json path -> (mtime, (fields, finished)); a collector cycle re-reads only changes
_SUBAGENT_META = {}
# A subagent without Claude's `finished` mark counts as running until its transcript has been
# silent for this long: a long tool call writes nothing, and a killed one is never marked.
SUBAGENT_SILENT_TTL = 900


def _subagent_meta(path):
    """(type/description/model, finished) from Claude's `agent-<id>.meta.json` (may be absent)."""
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return {}, False
    cached = _SUBAGENT_META.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    fields = {}
    for name, keys, limit in (
        ("agent_type", ("agentType",), 60),
        ("agent_description", ("description",), 160),
        ("agent_model", ("model", "pickedEffortModel"), 80),
    ):
        value = next((data[k] for k in keys if isinstance(data.get(k), str) and data[k]), "")
        if value:
            fields[name] = safe_summary(value, limit)
    _SUBAGENT_META[path] = (mtime, (fields, data.get("finished") is True))
    return _SUBAGENT_META[path][1]


def _subagent_files(path):
    """{agent id: path} for the subagents of one transcript, including those of workflow runs."""
    folder = path.with_suffix("") / "subagents"
    if not folder.is_dir():
        return {}
    files = [*folder.glob("agent-*.jsonl"), *folder.glob("workflows/*/agent-*.jsonl")]
    return {p.name[len("agent-") : -len(".jsonl")]: p for p in files}


def with_subagent_counts(rows, now=None):
    """Claude keeps one agent-*.jsonl per subagent next to the transcript; count and list them.

    The parent also gets `subagent_meta` ({agent id: type/description/model}); the merge step moves
    it onto the child rows and drops it from the parent. Each file is also a row of its own (same
    id as Lore's row for it), so a subagent shows up at once and not only after Lore indexed it.
    """
    now = time.time() if now is None else now
    result, children = [], {}
    for row in rows:
        row = dict(row)
        path = Path(row.get("source_path") or "")
        if row["tool"] == "claude" and path.suffix == ".jsonl":
            row.pop("subagents", None)  # never trust a value that came out of the cache
            row.pop("subagent_meta", None)
            meta, running, last_at = {}, 0, 0
            try:
                files = _subagent_files(path)
                for agent, file in files.items():
                    mtime = file.stat().st_mtime
                    last_at = max(last_at, mtime)
                    found, finished = _subagent_meta(f"{file.with_suffix('')}.meta.json")
                    running += not finished and now - mtime < SUBAGENT_SILENT_TTL
                    if found:
                        meta[agent] = found
                    if row.get("id"):
                        child = record(
                            row["host"],
                            "claude",
                            f"{row['id']}:agent-{agent}",
                            row.get("project", ""),
                            found.get("agent_description") or f"[subagent agent-{agent}]",
                            mtime,
                        )
                        child.update(source_path=str(file), collection_source="Claude subagents")
                        children[child["key"]] = child
            except OSError:
                files = {}  # deleted while reading; the next pass sees the new state
            if files:
                row["subagents"] = dict(
                    total=len(files), running=running, aborted=0, last_at=last_at
                )
            if meta:
                row["subagent_meta"] = meta
        result.append(row)
    return result + list(children.values())


# Which open file proves which tool is running that exact session; the IDEs are excluded
# because their language servers keep many conversation files open at once.
LIVE_FILES = (
    (
        "antigravity",
        re.compile(
            r"/\.gemini/antigravity-cli/(?:presence|conversations)/"
            r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.(?:lock|db)$"
        ),
    ),
    (
        "cursor",
        re.compile(
            r"/cursor/chats/[0-9a-f]+/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/store\.db$"
        ),
    ),
)


def file_live_rows(host, proc=Path("/proc"), skip=frozenset()):
    """Sessions whose native store a process of this user holds open (agy, cursor-agent)."""
    found = {}
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            fds = list((p / "fd").iterdir())
            if len(fds) > 2000:
                continue
            for fd in fds:
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                for tool, pattern in LIVE_FILES:
                    match = pattern.search(target)
                    if match and match[1] not in skip:
                        found.setdefault((tool, match[1]), p)
        except OSError:
            continue
    result = []
    for (tool, sid), p in found.items():
        try:
            stat = (p / "stat").read_text().rsplit(")", 1)[1].split()
            row = record(host, tool, sid, os.readlink(p / "cwd"), "")
            row["title"] = ""
            row.update(
                live=True,
                pid=int(p.name),
                process_start=stat[19],
                parent_pid=int(stat[1]),
                observed_at=time.time(),
                signal="open file",
            )
            result.append(row)
        except (OSError, ValueError, IndexError):
            continue
    return result


# Hermes keeps every session in a state.db: the personal gateway on this laptop and
# a remote one reached by ssh alias. Same fixed field list for both; no prompts.
HERMES_SQL = """
SELECT s.id, s.source, s.model, s.started_at, s.ended_at, s.end_reason, s.message_count,
 s.tool_call_count, s.title, s.display_name, s.cwd,
 (SELECT max(m.timestamp) FROM messages m WHERE m.session_id = s.id) AS last_at
FROM sessions s ORDER BY s.started_at DESC LIMIT {limit}
"""
HERMES_COLUMNS = (
    "id source model started_at ended_at end_reason message_count tool_call_count "
    "title display_name cwd last_at"
).split()
# Runs on the VM through `ssh <alias> python3 -`; stdlib only, read-only, prints JSON.
HERMES_REMOTE_SCRIPT = (
    "import json,sqlite3,os\n"
    "d=sqlite3.connect('file:'+os.path.expanduser('~/.hermes/state.db')+'?mode=ro',uri=True)\n"
    f"cur=d.execute({HERMES_SQL.format(limit=300)!r})\n"
    "print(json.dumps([list(r) for r in cur.fetchall()]))\n"
)
HERMES_OPEN_TTL = 600


def hermes_outcome(rec, now):
    reason = str(rec["end_reason"] or "")
    if not rec["ended_at"]:
        last = rec["last_at"] or rec["started_at"] or 0
        return "running" if now - last < HERMES_OPEN_TTL else "idle"
    if reason == "startup_orphan_reap":
        return "aborted"  # Hermes reaped a session whose process was gone
    if any(word in reason for word in ("error", "fail", "timeout")):
        return "failed"
    return "done"


def hermes_rows(records, host, now=None):
    """Rows for raw state.db records (dicts keyed by HERMES_COLUMNS); pure."""
    now = time.time() if now is None else now
    result = []
    for rec in records:
        title = plain(rec["title"] or rec["display_name"], 120)
        updated = rec["ended_at"] or rec["last_at"] or rec["started_at"] or 0
        item = record(host, "hermes", str(rec["id"]), rec["cwd"] or "", title, updated)
        item.update(
            title=title,  # empty stays empty so Lore's title survives
            outcome_raw=hermes_outcome(rec, now),
            steps=rec["message_count"] or 0,
            tool_calls=rec["tool_call_count"] or 0,
            model=rec["model"] or "",
            mode=rec["source"] or "",
        )
        result.append(item)
    return result


def hermes_local(path, host):
    with connect(path) as db:
        found = db.execute(HERMES_SQL.format(limit=LIMIT)).fetchall()
    return hermes_rows([dict(zip(HERMES_COLUMNS, tuple(r), strict=True)) for r in found], host)


def hermes_remote(alias, cache, now=None):
    """The remote Hermes sessions over ssh, at most once a minute even when the VM is down.

    A failure is cached like a success, so an unreachable VM costs one ssh timeout per
    minute instead of one per collection pass; the last good rows stay, marked stale.
    """
    now = time.time() if now is None else now
    key = f"hermes-remote:{alias}"
    old = cache.get(key, {})
    if old and now - old["signature"][0] < 60:
        if old.get("failed"):
            if not old["rows"]:
                raise OSError("Hermes VM unreachable")
            return [dict(r, stale=True, live=False) for r in old["rows"]]
        return old["rows"]
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", alias, "python3", "-"],
            input=HERMES_REMOTE_SCRIPT,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        records = [dict(zip(HERMES_COLUMNS, r, strict=True)) for r in json.loads(out.stdout)]
    except (subprocess.SubprocessError, OSError, ValueError, TypeError):
        rows = old.get("rows", [])
        cache[key] = dict(signature=[int(now), session_outcome.SCHEMA], rows=rows, failed=True)
        if not rows:
            raise
        return [dict(r, stale=True, live=False) for r in rows]
    rows = hermes_rows(records, alias, now)
    cache[key] = dict(signature=[int(now), session_outcome.SCHEMA], rows=rows)
    return rows


def claude_agent_alive(agent, home, proc=Path("/proc")):
    """`claude agents` keeps listing a background worker after its daemon died.

    Only a process that exists with the recorded start time counts as live; the
    background roster is the pid source when the listing carries none.
    """
    sid = agent.get("sessionId", "")
    pid, start = agent.get("pid"), None
    if not pid:
        try:
            roster = json.loads((home / ".claude/daemon/roster.json").read_text())
        except (OSError, ValueError):
            return False
        worker = roster.get("workers", {}).get(sid[:8]) or {}
        if worker.get("sessionId") != sid:
            return False
        pid, start = worker.get("pid"), worker.get("procStart")
    try:
        stat = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError, ValueError):
        return False
    return start is None or str(start) == stat[19]


def claude_registry(home, proc=Path("/proc")):
    """Entries of `~/.claude/sessions/<pid>.json` whose exact process is alive.

    `status` is busy, shell (turn over, background shell running), waiting (a prompt is open) or
    idle. A file caught mid-write has only its pid and no status.
    """
    result = []
    for path in sorted((home / ".claude/sessions").glob("[0-9]*.json")):
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        try:
            pid = int(path.stem)
            stat = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError, ValueError):
            continue
        if data.get("procStart") is None or str(data["procStart"]) == stat[19]:
            result.append(dict(data, pid=pid))
    return result


def native_binary(home, tool):
    for p in (
        # Claude is installed by the `http:claude` mise backend. The older `claude`
        # (aqua) dir is frozen at 2.1.283, which lacks the sonnet-5-5 catalog entry:
        # a panel resume then ran with a 200k window and read 100% past 200k tokens.
        home / f".local/share/mise/installs/http-{tool}/latest/{tool}",
        home / f".local/share/mise/installs/{tool}/latest/{tool}",
        home / f".local/share/mise/installs/{tool}/latest/bin/{tool}",
        home / f".local/share/mise/installs/{tool}/latest/{tool}/{tool}",  # pi unpacks into a dir
        home / f".npm-global/bin/{tool}",
        home / ".local/share/claude/versions/current",
    ):
        if p.is_file() and (tool == "claude" or "claude/versions" not in str(p)):
            return str(p)
    # Native installer uses ~/.local/bin/claude -> ~/.local/share/claude/versions/V.
    p = home / ".local/bin" / tool
    if p.is_symlink() and "/versions/" in str(p.resolve()):
        return str(p.resolve())
    # Distribution package, Homebrew, system npm, cargo. PATH says nothing about another home.
    found = shutil.which(tool) if home == Path.home() else None
    if found and os.path.isabs(found):  # a relative PATH entry would change with the folder
        return found
    raise FileNotFoundError(f"No {tool} program found")


def argument_session(tool, args):
    """Native flags are tool-specific; names and Codex sandbox flags are not IDs."""
    flags = {
        "claude": ("--resume", "-r"),
        "codex": ("resume",),
        "pi": ("--resume", "-r", "--session"),
    }.get(tool, ())
    pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    for i, arg in enumerate(args[1:], 1):
        value = ""
        if arg in flags and i + 1 < len(args):
            value = args[i + 1]
        for flag in flags:
            if flag.startswith("--") and arg.startswith(flag + "="):
                value = arg[len(flag) + 1 :]
        if re.fullmatch(pattern, value):
            return value
    return ""


def process_rows(host, proc=Path("/proc"), known_paths=None):
    """Observe actual processes, not titles or harness presence TTLs."""
    result = []
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            args = (p / "cmdline").read_bytes().split(b"\0")
            args = [x.decode(errors="replace") for x in args if x]
            if not args:
                continue
            base = Path(args[0]).name
            tool = {"claude": "claude", "codex": "codex", "omp": "pi", "pi": "pi"}.get(base, "")
            if base in ("node", "bun") and len(args) > 1:
                if "/pi-coding-agent/" in args[1]:
                    tool = "pi"
            if not tool or any(
                x in args[1:3] for x in ("agents", "--help", "--version", "--chrome-native-host")
            ):
                continue
            cwd = os.readlink(p / "cwd")
            stat = (p / "stat").read_text().rsplit(")", 1)[1].split()
            sid = argument_session(tool, args)
            # Codex keeps its exact rollout open; no cwd/time-based joining.
            paths = set()
            for fd in (p / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                    if "/sessions/" in target and target.endswith(".jsonl"):
                        paths.add(target)
                except OSError:
                    pass
            # A Codex process may also retain child-agent rollouts. Prefer exact
            # open paths whose native DB metadata identifies top-level threads.
            if known_paths and paths.intersection(known_paths):
                paths = paths.intersection(known_paths)
            if tool == "codex" and len(paths) == 1:
                match = re.search(
                    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$", next(iter(paths))
                )
                if match:
                    sid = match[1]
            row = record(
                host, tool, sid or f"process:{p.name}:{stat[19]}", cwd, f"{tool} · {Path(cwd).name}"
            )
            row.update(
                live=True,
                pid=int(p.name),
                process_start=stat[19],
                parent_pid=int(stat[1]),
                identity_known=bool(sid),
                observed_at=time.time(),
                state="unknown",
                signal="process",
            )
            result.append(row)
        except (OSError, ValueError, IndexError):
            continue
    return result


def jobs(home, host):
    rows = []
    if not config.JOBS_DIR:
        return rows
    directory = Path(config.JOBS_DIR)
    for path in sorted(directory.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
        state = "unknown"
        status = path.with_suffix(".status")
        if status.exists():
            code = status.read_text().strip()
            state = "done" if code == "0" else "timeout" if code == "124" else "failed"
        item = record(host, "issue-worker", path.stem, "", path.stem, path.stat().st_mtime)
        item.update(state=state, source_path=str(path), observed_at=time.time(), signal="runfile")
        rows.append(item)
    return rows


# Herdr (terminal workspace manager for agents) runs one server per named session and can
# report every agent in it. Its states map onto the states the overview already renders.
HERDR_STATES = {"working": "busy", "blocked": "waiting", "idle": "idle", "done": "done"}
HERDR_SYSTEM_PATHS = (Path("/usr/bin/herdr"), Path("/usr/local/bin/herdr"))


def herdr_binary(home):
    """The herdr client by absolute path: non-login SSH has no ~/.local/bin on PATH."""
    for p in (home / ".local/bin/herdr", *HERDR_SYSTEM_PATHS):
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def herdr_rows(host, session, snapshot, now=None):
    """Rows for the agents in one `herdr api snapshot`. Pure: no I/O."""
    now = time.time() if now is None else now
    labels = {w.get("workspace_id"): w.get("label", "") for w in snapshot.get("workspaces", [])}
    rows = []
    for agent in snapshot.get("agents", []):
        pane, tool = str(agent.get("pane_id") or ""), str(agent.get("agent") or "")
        if not pane or not tool:
            continue
        title = agent.get("name") or agent.get("terminal_title_stripped") or ""
        row = record(host, tool, f"herdr:{session}:{pane}", agent.get("cwd") or "", title)
        row.update(
            state=HERDR_STATES.get(agent.get("agent_status"), "unknown"),
            live=True,
            updated_at=now,
            observed_at=now,
            via="herdr",
            herdr_session=session,
            pane=pane,
            workspace=labels.get(agent.get("workspace_id"), ""),
            signal="herdr api snapshot",
        )
        rows.append(row)
    return rows


def herdr_sessions(binary, run=subprocess.run):
    """(name, snapshot) for every running herdr session on this host; none running gives []."""

    def call(argv):
        return json.loads(run(argv, capture_output=True, text=True, check=True, timeout=5).stdout)

    out = []
    try:
        for s in call([binary, "session", "list", "--json"]).get("sessions", []):
            if not s.get("running"):
                continue
            argv = [binary] + ([] if s.get("default") else ["--session", s["name"]])
            snapshot = call(argv + ["api", "snapshot"])["result"]["snapshot"]
            out.append((s.get("name") or "default", snapshot))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Unexpected herdr output") from exc
    return out


def _cache_entry_in_use(key):
    """Keys are `<path>` or `<kind>:<path>`; `hermes-remote:<alias>` has no local file."""
    path = key if key.startswith("/") else key.partition(":")[2]
    return not path.startswith("/") or os.path.exists(path)


def collect(home=None, host=None, include_lore=True):
    global _remaining_bytes
    _remaining_bytes = 64 * 1024 * 1024
    home, host = Path(home or Path.home()), host or socket.gethostname()
    rows, sources = [], []
    cache_path = config.CACHE / "session-file-metadata.json"
    try:
        cached_text = cache_path.read_text()
        cache = json.loads(cached_text)
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache, cached_text = {}, ""

    def source(name, fn):
        try:
            items = fn()
            info = {}
            if isinstance(items, tuple):
                items, info = items
            for item in items:
                item["collection_source"] = name
            rows.extend(items)
            sources.append(dict(name=name, ok=True, count=len(items), **info))
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as exc:
            # KeyError/TypeError: a corrupt cache entry or an adapter shape change must
            # show up as one failed source, not take the whole collection down.
            sources.append(dict(name=name, ok=False, error=type(exc).__name__))

    if include_lore and (home / ".lore/index_v2.sqlite").exists():
        source("Lore", lambda: lore_sessions(home / ".lore/index_v2.sqlite", host))
    source(
        "Claude history",
        lambda: native_history(
            (home / ".claude/projects").glob("*/*.jsonl"), host, claude_file, cache
        ),
    )
    dbs = sorted((home / ".codex").glob("state_*.sqlite"), key=lambda p: int(p.stem.split("_")[-1]))
    if dbs:
        source("Codex history", lambda: codex_sessions(dbs[-1], host))
    source(
        "Pi history",
        # pi's runtime is omp since 2026-11-13; old pi transcripts stay readable
        lambda: native_history(
            [
                *(home / ".pi/agent/sessions").glob("*/*.jsonl"),
                *(home / ".omp/agent/sessions").glob("*/*.jsonl"),
            ],
            host,
            pi_file,
            cache,
        ),
    )
    codex_outcomes(rows, cache)
    cursor_transcript_outcomes(rows, cache)
    agy_dbs = {
        "Antigravity CLI": home / ".gemini/antigravity-cli/conversation_summaries.db",
        "Antigravity IDE": home / ".gemini/antigravity/conversation_summaries.db",
    }
    for name, db in agy_dbs.items():
        if db.exists():
            source(name, lambda db=db: agy_conversations(db, host))
    for db in sorted((home / ".hermes").glob("profiles/*/state.db")) + [home / ".hermes/state.db"]:
        if db.is_file():
            name = f"Hermes ({db.parent.name if db.parent.name != '.hermes' else 'default'})"
            source(name, lambda db=db: hermes_local(db, host))
    hermes_host = config.HERMES_HOST
    if hermes_host and hermes_host != host:
        source(f"Hermes VM ({hermes_host})", lambda: hermes_remote(hermes_host, cache))
    cursor_db = home / ".config/Cursor/User/globalStorage/state.vscdb"
    if cursor_db.exists():
        source("Cursor IDE", lambda: cursor_cache(cursor_db, host, cache))
    if (home / ".config/cursor/chats").is_dir():
        source("Cursor CLI", lambda: cursor_cli_chats(home / ".config/cursor/chats", host))
    rows[:] = with_subagent_counts(rows)
    procs = process_rows(
        host,
        known_paths={r.get("source_path") for r in rows if r["tool"] == "codex" and r.get("mode")},
    )
    # Subagent conversations hold their own files open; only top-level sessions are rows.
    agy_children = set()
    for db in agy_dbs.values():
        if db.exists():
            try:
                with connect(db) as conn:
                    agy_children |= {
                        r[0]
                        for r in conn.execute(
                            "SELECT conversation_id FROM conversation_summaries "
                            "WHERE parent_conversation_id != ''"
                        )
                    }
            except sqlite3.Error:
                pass
    procs += file_live_rows(host, skip=agy_children)
    source("Processes", lambda: procs)

    def live_claude():
        output = subprocess.run(
            [native_binary(home, "claude"), "agents", "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=6,
        )
        data = json.loads(output.stdout)
        by_pid = {r["pid"]: r for r in procs}
        registry = {s["pid"]: s.get("status") for s in claude_registry(home)}
        live = []
        for agent in data:
            sid = agent.get("sessionId")
            if not sid or not claude_agent_alive(agent, home):
                continue
            row = record(host, "claude", sid, agent.get("cwd", ""), agent.get("name", ""))
            row.update(by_pid.get(agent.get("pid"), {}))
            row.update(
                key=record(host, "claude", sid)["key"],
                id=sid,
                title=plain(agent.get("name", "")),
                identity_known=True,
                # The CLI's list may fold "shell" into idle; the registry has the exact state.
                state=registry.get(agent.get("pid")) or agent.get("status", "unknown"),
                live=True,
                pid=agent.get("pid"),
                kind=agent.get("kind"),
                observed_at=time.time(),
                signal="claude agents",
            )
            live.append(row)
        # Only eliminate a synthetic process row by exact observed PID.
        known = {r["pid"] for r in live}
        rows[:] = [r for r in rows if not (r.get("pid") in known and not r["identity_known"])]
        return live

    if (home / ".claude/projects").is_dir():  # nothing to ask for without Claude Code
        source("Claude live", live_claude)
    herdr = herdr_binary(home)
    if herdr:
        source(
            "Herdr",
            lambda: [
                row
                for name, snapshot in herdr_sessions(herdr)
                for row in herdr_rows(host, name, snapshot)
            ],
        )
    source("Worker jobs", lambda: jobs(home, host))
    for row in rows:  # titles often are the first prompt, and somebody may have pasted a key
        for field in ("title", "suggested_title"):
            if row.get(field):
                row[field] = redaction.mask_credentials(row[field])
    try:
        sources.append(session_usage.enrich(rows, home))
    except (OSError, ValueError, sqlite3.Error) as exc:
        sources.append(dict(name="Usage index", ok=False, error=type(exc).__name__))
    # Only derived metadata is cached, including on SSH hosts; no transcript copy.
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Drop entries of deleted files only: a size cap threw out files that every pass reads.
        text = json.dumps({k: v for k, v in cache.items() if _cache_entry_in_use(k)})
        if text != cached_text:
            with tempfile.NamedTemporaryFile("w", dir=cache_path.parent, delete=False) as out:
                out.write(text)
            os.replace(out.name, cache_path)
    except (OSError, ValueError, KeyError, TypeError):
        sources.append(dict(name="Metadata cache", ok=False, error="Cache write unavailable"))
    return dict(host=host, rows=rows, sources=sources, updated_at=time.time(), stale=False)


def start_dir(project, home=None):
    """Where to resume: the session's folder, or the nearest one left of it inside the home directory."""
    home, path = Path(home or Path.home()), Path(project or "")
    if not path.is_absolute():
        return home
    if path.is_dir():
        return path
    left = next(p for p in path.parents if p.is_dir())
    return left if left.is_relative_to(home) else home


def resume_plan(row, current, local_host):
    if row["host"] != local_host:
        raise ValueError("Remote sessions must be opened on their original host")
    if row["tool"] not in ("claude", "codex", "pi"):
        raise ValueError("Native resume is not supported for this tool")
    sid = row["id"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{2,100}", sid):
        raise ValueError("Invalid native session ID")
    cwd = start_dir(row["project"])
    for active in current:
        if not active.get("live") or active["host"] != row["host"]:
            continue
        if active["key"] == row["key"] or (
            active["tool"] == row["tool"] and not active.get("identity_known", True)
        ):
            raise ValueError("Session already running, or active process cannot be mapped safely")
    # Pi and its fork omp keep their sessions apart, and each opens only its own.
    pi = "pi" if "/.pi/" in str(row.get("source_path") or "") else "omp"
    argv = {
        "claude": ["claude", "--resume", sid],
        "codex": ["codex", "resume", sid],
        "pi": [pi, "--session" if pi == "pi" else "--resume", sid],
    }[row["tool"]]
    if str(cwd) != row["project"]:  # these two would go back to the recorded folder, which is gone
        argv += {"codex": ["-C", str(cwd)], "omp": ["--cwd", str(cwd)]}.get(argv[0], [])
    return dict(argv=argv, cwd=str(cwd))


def conversation(row, home=None):
    """On-demand last-message view; never used by periodic refresh."""
    home = Path(home or Path.home())
    lore = home / ".lore/index_v2.sqlite"
    if row.get("lore_id") and lore.exists():
        with connect(lore) as db:
            messages = db.execute(
                "SELECT role,content FROM messages WHERE session_id=? ORDER BY seq DESC LIMIT 40",
                (row["lore_id"],),
            ).fetchall()
        if messages:
            return [(m["role"], m["content"][:20000]) for m in reversed(messages)]
    path = Path(row.get("source_path") or "/nonexistent")
    if not path.is_file() or path.suffix != ".jsonl":
        return []
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 1048576))
        lines = f.read(1048576).splitlines()
    result = []
    for line in lines:
        try:
            data = json.loads(line)
            msg = data.get("message", data.get("payload", {}))
            role = msg.get("role", data.get("type", ""))
            if role not in ("user", "assistant"):
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    c.get("text", "")
                    for c in content
                    if isinstance(c, dict)
                    and c.get("type") in ("text", "input_text", "output_text")
                )
            if content:
                result.append((role, str(content)[:20000]))
        except (ValueError, TypeError, AttributeError):
            continue
    return result[-40:]


PREVIEW_TEXT = 3000


def preview(row, home=None, last=6):
    """First request and last messages of a session, without tool calls and their results."""
    archive = Path(home or Path.home()) / ".lore/index_v2.sqlite"
    first, tail = [], []
    if row.get("lore_id") and archive.exists():
        spoken = (
            "SELECT role, substr(content, 1, 20000) FROM messages WHERE session_id=? "
            "AND role IN ('user', 'assistant') AND content!='' AND content NOT LIKE '[Tool%' "
        )
        # A locked or broken archive is no reason to hide the tool's own transcript.
        with contextlib.suppress(sqlite3.Error), connect(archive) as db:
            first = db.execute(spoken + "ORDER BY seq LIMIT 5", (row["lore_id"],)).fetchall()
            tail = db.execute(spoken + "ORDER BY seq DESC LIMIT 20", (row["lore_id"],)).fetchall()
    tail.reverse()

    def clean(messages):
        for role, content in messages:
            text = str(content).partition("\n[Tool: ")[0]
            text = prompt_text(text) if role == "user" else text.strip()
            if (
                role in ("user", "assistant")
                and text
                and not text.startswith(("[Tool", *NOT_PROMPT))
            ):
                yield dict(
                    role=role, text=redaction.redact(text[: PREVIEW_TEXT + 200])[:PREVIEW_TEXT]
                )

    first = [*first, ("user", row.get("first_prompt") or "")]
    request = next((m["text"] for m in clean(first) if m["role"] == "user"), "")
    # The tool's own transcript is never behind the archive, which syncs now and then. One or the
    # other: merging two differently cut lists can put old messages after new ones.
    messages = list(clean(conversation(dict(row, lore_id=""), home))) or list(clean(tail))
    return dict(request=request, messages=messages[-last:])


def safe(text):
    """Text for a terminal: no control characters, so a transcript cannot send escape sequences."""
    return "".join(
        c for c in str(text) if c in "\n\t" or (ord(c) >= 32 and not 127 <= ord(c) <= 159)
    )


def print_conversation(row, home=None):
    print(safe(f"{row['title']}\n{row['tool']} · {row['host']} · {row['project']}\n{row['id']}"))
    print(safe(f"\nNext step: {row.get('next_step', '')}\n"))
    messages = conversation(row, home)
    for role, content in messages:
        print(safe(f"\n--- {role} ---\n{content}"))
    if not messages:
        print(safe("No conversation excerpt available. Source: " + str(row.get("source_path", ""))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=socket.gethostname())
    parser.add_argument("--show-key")
    args = parser.parse_args()
    if args.show_key:
        data = collect(host=args.host)
        candidates = [r for r in data["rows"] if r["key"] == args.show_key]
        if not candidates:
            raise SystemExit("Session no longer available")
        row = dict(candidates[0])
        for candidate in candidates[1:]:
            row.update({k: v for k, v in candidate.items() if v})
        print_conversation(row)
    else:
        print(json.dumps(collect(host=args.host), ensure_ascii=False))

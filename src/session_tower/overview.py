#!/usr/bin/env python3
"""session-tower: automatic session overview, durable annotations and safe actions."""

import argparse
import datetime as dt
import fcntl
import functools
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

from . import config, llm, librarian
from . import delegations
from . import library as session_library
from . import outcome as session_outcome
from . import research as research_watch
from . import process, sources
from . import status as session_status
from . import usage as session_usage
from .handoff import decode_message, default_mailbox_path

STATE = config.STATE
# Each cycle starts the full `claude agents --json` CLI and rewrites ~50 MB of sqlite. At 15 s that
# was a 3-4 s full-core burst every 15 s, which kept the fan busy.
POLL_SECONDS = 60
# A host snapshot older than this is shown as stale. It must stay above POLL_SECONDS, or live state
# would drop between two collector cycles (it was a flat 45 s against a 60 s cycle).
STALE_SECONDS = POLL_SECONDS * 2.5
BRIEF_SECONDS = 6 * 3600  # the panel's "now" tab shows finished work for this long
DB = STATE / "session-overview.sqlite"
LOCAL = socket.gethostname()
RESEARCH_CACHE = research_watch.CACHE
ARCHIVE = Path.home() / ".lore/index_v2.sqlite"
HANDOFF_LIMIT = 200
# A host that has not reported for this long is retired (a destroyed VM, an old hostname):
# its snapshot is dropped instead of showing "stale" rows forever.
RETIRED_HOST_SECONDS = 7 * 86400
# The panel's few switches, stored next to the annotations; the first value is the default.
SETTINGS = {
    "notify": ("on", "off"),
    "librarian": ("on", "off"),
    "language": ("auto", "de", "en"),  # auto follows the shell
}


def merge_rows(rows):
    merged = {}
    for row in rows:
        key = row["key"]
        if key not in merged:
            merged[key] = dict(row)
            continue
        old = merged[key]
        for field, value in row.items():
            if field == "title" and row.get("signal") == "process":
                continue
            if field in ("updated_at", "observed_at"):
                old[field] = max(old.get(field, 0), value or 0)
            elif value not in ("", None, 0, False):
                old[field] = value
    for row in merged.values():
        # Native adapters leave an unknown title empty so a Lore title is not overwritten.
        row["title"] = row.get("title") or f"{row['tool']} · {row['id'][:8]}"
    nest_subagents(merged)
    return sorted(merged.values(), key=lambda r: r.get("updated_at", 0), reverse=True)


SUBAGENT_ID = re.compile(r"(.+):agent-([\w-]+)")


def nest_subagents(merged):
    """Point Claude subagent rows (Lore ids `<session>:agent-<hex>`) at their parent session.

    Clients show only the parent and fold the children under it. A child whose parent is not a
    row stays top-level, so nothing disappears. The parent's `subagent_meta` (agent type,
    description, model per child, read from Claude's `.meta.json`) moves onto the children, and
    the parent keeps only the per-type counts in `subagent_types`.
    """
    types = {}
    for row in list(merged.values()):
        found = SUBAGENT_ID.fullmatch(str(row.get("id") or ""))
        if row.get("tool") != "claude" or not found:
            continue
        parent_key = json.dumps([row["host"], "claude", found[1]], separators=(",", ":"))
        parent = merged.get(parent_key)
        if parent is None:
            continue
        row["parent_key"] = parent_key
        parent["subagent_rows"] = parent.get("subagent_rows", 0) + 1
        total = (row.get("usage") or {}).get("total")
        if total is not None:
            parent["subagent_tokens"] = parent.get("subagent_tokens", 0) + total
        meta = (parent.get("subagent_meta") or {}).get(found[2]) or {}
        row.update(meta)
        if meta.get("agent_description") and str(row.get("title", "")).startswith("[subagent "):
            row["title"] = meta["agent_description"]
        kind = meta.get("agent_type") or "?"
        counts = types.setdefault(parent_key, {})
        counts[kind] = counts.get(kind, 0) + 1
    for key, counts in types.items():
        merged[key]["subagent_types"] = dict(
            sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        )
    for row in merged.values():
        row.pop("subagent_meta", None)


@functools.cache
def _canonical_project(value):
    if not isinstance(value, str) or not value.startswith("/"):
        return ""
    try:
        return str(Path(value).resolve())
    except OSError:
        return ""


def read_handoff_messages(projects, path=None, limit=HANDOFF_LIMIT):
    """Read a bounded, read-only slice of mailbox messages for the overview.

    The session panel is a reader, not another mailbox writer.  It therefore
    opens the SQLite file in read-only mode and treats a missing or unavailable
    mailbox as an empty handoff stream.  Bodies are decoded only by
    :func:`index_handoff_rows`, which keeps prompt/output data out of snapshots.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise ValueError("handoff message limit must be between 1 and 1000")
    wanted = sorted({_canonical_project(project) for project in projects} - {""})
    if not wanted:
        return []
    mailbox_value = path if path is not None else default_mailbox_path()
    mailbox = Path(mailbox_value) if mailbox_value else None
    if mailbox is None or not mailbox.is_file():
        return []
    try:
        uri = mailbox.absolute().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            db.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in wanted)
            query = (
                "SELECT id, project, thread_id, sender, recipient, subject, body, "
                "created_at, kind FROM messages WHERE project IN ("
                + placeholders
                + ") ORDER BY created_at DESC, seq DESC LIMIT ?"
            )
            return [dict(row) for row in db.execute(query, [*wanted, limit])]
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return []


def _safe_provenance(value):
    if not isinstance(value, dict):
        return {}
    allowed = {"client", "session_id", "receipt", "host", "actor", "thread_id"}
    result = {}
    for key in allowed:
        item = value.get(key)
        if isinstance(item, str) and 0 < len(item) <= 4096:
            result[key] = item
    return result


def _safe_artifacts(value, project):
    if not isinstance(value, list):
        return []
    root = Path(project).resolve() if project else None
    artifacts = []
    for item in value:
        if not isinstance(item, str) or not item.startswith("/"):
            continue
        try:
            path = Path(item).resolve()
        except OSError:
            continue
        if root is not None and path != root and root not in path.parents:
            continue
        artifacts.append(str(path))
    return sorted(set(artifacts))


def _message_result(message):
    """Return a validated result plus safe mailbox identity, or ``None``."""
    if not isinstance(message, dict) or not isinstance(message.get("body"), str):
        return None
    try:
        envelope = decode_message(message["body"])
    except (TypeError, ValueError):
        return None
    if envelope.get("kind") != "result":
        return None
    message_project = _canonical_project(message.get("project"))
    envelope_project = envelope.get("project")
    if envelope_project and _canonical_project(envelope_project) != message_project:
        return None
    return envelope, message_project


def _message_refs(message, envelope):
    provenance = envelope.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    return {
        "message_id": message.get("id"),
        "thread_id": message.get("thread_id"),
        "task_id": envelope.get("task_id"),
        "session_id": envelope.get("session_id") or provenance.get("session_id"),
    }


def _row_refs(row):
    return {
        "message_id": row.get("handoff_message_id") or row.get("message_id"),
        "thread_id": row.get("handoff_thread_id") or row.get("thread_id"),
        "task_id": row.get("handoff_task_id") or row.get("task_id"),
        "session_id": row.get("handoff_session_id")
        or row.get("stack_session_id")
        or row.get("session_id"),
    }


def _matches(row, message, envelope):
    left, right = _row_refs(row), _message_refs(message, envelope)
    return {key for key in left if left[key] and right[key] and left[key] == right[key]}


def _attach_handoff(row, message, envelope):
    for field in (
        "task_id",
        "lane",
        "status",
        "receipt",
        "backend",
        "model",
        "metered",
        "subscription_class",
        "started_at",
        "finished_at",
        "error_code",
    ):
        if field in envelope and envelope[field] is not None:
            row[field] = envelope[field]
    artifacts = _safe_artifacts(envelope.get("artifacts"), row.get("project"))
    if artifacts:
        row["artifacts"] = artifacts
    provenance = _safe_provenance(envelope.get("provenance"))
    if not provenance:
        # Legacy result envelopes carry actor/receipt at the top level.  Keep
        # those two bounded identity fields under the same overview key so
        # consumers do not need a second, less-safe parsing path.
        if isinstance(envelope.get("actor"), str) and envelope["actor"]:
            provenance["actor"] = envelope["actor"][:4096]
        if isinstance(envelope.get("receipt"), str) and envelope["receipt"]:
            provenance["receipt"] = envelope["receipt"][:4096]
    if provenance:
        row["provenance"] = provenance
    if message.get("id"):
        row["handoff_message_id"] = str(message["id"])
    if message.get("thread_id"):
        row["handoff_thread_id"] = str(message["thread_id"])
    if isinstance(message.get("created_at"), (int, float)):
        row["handoff_at"] = message["created_at"]
    row["uncertain"] = False
    row["handoff_uncertain"] = False


def index_handoff_rows(rows, messages):
    """Attach validated, identity-correlated handoff metadata.

    A project path alone is not an identity: if several native sessions or
    tasks share a project, metadata is attached only after a task/session/
    thread/message match.  A single row and a single result retain the legacy
    compatibility fallback; every ambiguous case is marked instead of being
    attributed to the newest row.
    """
    originals = list(rows)
    by_project = {}
    malformed = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        project = _canonical_project(message.get("project"))
        if not project:
            continue
        parsed = _message_result(message)
        if parsed is None:
            # A valid task/note is not a malformed result and should not make
            # every native session in the project appear uncertain.  Only an
            # envelope that cannot be decoded poisons the handoff signal.
            try:
                decode_message(message["body"])
            except (KeyError, TypeError, ValueError):
                malformed.add(project)
            continue
        envelope, _ = parsed
        by_project.setdefault(project, []).append((message, envelope))

    rows_by_project = {}
    for original in originals:
        project = _canonical_project(original.get("project"))
        rows_by_project.setdefault(project, []).append(original)

    result = []
    for original in originals:
        row = {key: value for key, value in original.items() if key != "body"}
        project = _canonical_project(row.get("project"))
        candidates = by_project.get(project, [])
        project_rows = rows_by_project.get(project, [])
        explicit = [item for item in candidates if _matches(row, *item)]
        selected = []
        if explicit:
            task_ids = {item[1].get("task_id") for item in explicit}
            if len(task_ids) == 1:
                selected = [max(explicit, key=lambda item: item[0].get("created_at", 0))]
        elif len(project_rows) == 1 and len(candidates) == 1:
            selected = candidates
        if len(selected) == 1:
            _attach_handoff(row, *selected[0])
        elif candidates:
            row["uncertain"] = True
            row["handoff_uncertain"] = True
            row["handoff_candidates"] = sorted(
                {
                    str(envelope.get("task_id") or message.get("id"))
                    for message, envelope in candidates
                    if envelope.get("task_id") or message.get("id")
                }
            )
        elif project in malformed:
            row["uncertain"] = True
            row["handoff_uncertain"] = True
        result.append(row)
    return result


def _sum_known(values):
    values = list(values)
    return sum(values) if values and all(v is not None for v in values) else None


def _bucket(name, entries):
    entries = list(entries)
    fields = ("input", "output", "cache_read", "cache_write", "reasoning", "total")
    result = {field: _sum_known(e.get(field) for e in entries) for field in fields}
    result.update(
        name=name,
        requests=sum(e.get("requests", 0) or 0 for e in entries),
        sessions=len({e.get("key") for e in entries if e.get("key")}),
        estimated_cost=None,
    )
    return result


def usage_stats(rows, today):
    """Return conservative lifetime/daily aggregates from already indexed rows.

    Daily values only use dated native events. Lifetime totals can use a native
    session aggregate, but are never converted into subscription currency.
    """
    day = dt.date.fromisoformat(today)
    days = {(day - dt.timedelta(days=i)).isoformat() for i in range(7)}
    lifetime = []
    daily = {d: [] for d in days}
    model_entries, tool_entries, project_entries = {}, {}, {}
    complete = partial = unknown = 0
    for row in rows:
        usage = row.get("usage")
        if not usage:
            unknown += 1
            continue
        key = row.get("key")
        total = dict(usage, key=key)
        if usage.get("total") is not None:
            lifetime.append(total)
        if usage.get("complete"):
            complete += 1
        else:
            partial += 1
        for series in usage.get("series", []):
            item = dict(series, key=key)
            if item.get("day") in daily:
                daily[item["day"]].append(item)
            model_entries.setdefault(item.get("model") or "Unknown", []).append(item)
        if not usage.get("series") and usage.get("total") is not None:
            model_entries.setdefault(usage.get("model") or "Unknown", []).append(total)
        tool_entries.setdefault(row.get("tool") or "Unknown", []).append(total)
        project_entries.setdefault(row.get("project") or "Unknown", []).append(total)

    def named(mapping):
        values = [_bucket(name, entries) for name, entries in mapping.items()]
        return sorted(
            values, key=lambda e: (e.get("total") is not None, e.get("total") or 0), reverse=True
        )

    today_entries = daily.get(today, [])
    week_entries = [entry for entries in daily.values() for entry in entries]
    return dict(
        today=_bucket(today, today_entries),
        seven_days=_bucket("7 days", week_entries),
        lifetime=dict(_bucket("Total", lifetime), sessions=len(lifetime)),
        models=named(model_entries),
        tools=named(tool_entries),
        projects=named(project_entries),
        coverage=dict(
            complete=complete, partial=partial, unknown=unknown, indexed_sessions=complete + partial
        ),
        estimated_cost=None,
    )


def scoped_usage_stats(rows, today):
    """Pre-compute the small host/tool slices used by the bar filters."""
    scopes = {"all": usage_stats(rows, today)}
    hosts = sorted({r.get("host") for r in rows if r.get("host")})
    tools = sorted({r.get("tool") for r in rows if r.get("tool")})
    for host in hosts:
        scopes["host:" + host] = usage_stats([r for r in rows if r.get("host") == host], today)
    for tool in tools:
        scopes["tool:" + tool] = usage_stats([r for r in rows if r.get("tool") == tool], today)
    for host in hosts:
        for tool in tools:
            scopes["host:" + host + "\0tool:" + tool] = usage_stats(
                [r for r in rows if r.get("host") == host and r.get("tool") == tool], today
            )
    return scopes


def generic_title(row):
    """True for a first-prompt or fallback title; a user-set or tool-chosen name is not."""
    if row.get("title_source") in ("prompt", "suggestion"):
        return True
    return row.get("title_source") == "native" and row["title"] == (
        f"{row['tool']} · {str(row['id'])[:8]}"
    )


class Notes:
    def __init__(self, path=DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS annotations "
                "(key TEXT PRIMARY KEY,title TEXT,task TEXT,next_step TEXT,record TEXT)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS deleted (key TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (host TEXT PRIMARY KEY,data TEXT)")
            converted = "SELECT 1 FROM pragma_table_info('snapshots') WHERE name='updated_at'"
            if not db.execute(converted).fetchone():
                db.execute("BEGIN IMMEDIATE")  # all or nothing: half-converted rows are unreadable
            if not db.execute(converted).fetchone():  # another process may have been faster
                db.execute("ALTER TABLE snapshots ADD COLUMN updated_at REAL")
                db.execute("ALTER TABLE snapshots ADD COLUMN stale INTEGER")
                for host, text in db.execute("SELECT host, data FROM snapshots").fetchall():
                    self._write_snapshot(db, dict(json.loads(text), host=host))
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY,value TEXT)")
        self.path.chmod(0o600)
        self.library = session_library.Library(self.path)

    def stamp(self):
        """Cheap fingerprint of everything `snapshot()` shows, so a client can skip an unchanged one.

        Host rows are not unpacked. Staleness is part of it, so a
        host going stale changes the stamp even though nobody wrote anything.
        """
        now = time.time()
        with self.connect() as db:
            hosts = [
                (host, updated, bool(stale) or now - (updated or 0) > STALE_SECONDS)
                for host, updated, stale in db.execute(
                    "SELECT host, updated_at, stale FROM snapshots ORDER BY host"
                )
            ]
            parts = [
                hosts,
                db.execute(
                    "SELECT key,title,task,next_step FROM annotations ORDER BY key"
                ).fetchall(),
                db.execute("SELECT key,value FROM settings ORDER BY key").fetchall(),
                db.execute(
                    "SELECT count(*), max(labeled_at) FROM library WHERE label_status='ok'"
                ).fetchone(),
            ]
        # Inputs that live outside the database: the research cache and the usage calendar's "today".
        try:
            research = RESEARCH_CACHE.stat()
            parts.append((research.st_mtime_ns, research.st_size))
        except OSError:
            parts.append(None)
        parts.append(session_usage.calendar(now)["today"])
        return hashlib.sha1(repr(parts).encode()).hexdigest()[:16]

    def setting(self, key, default):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        if SETTINGS.get(key) is None or value not in SETTINGS[key]:
            raise ValueError(f"Unknown setting {key}={value}")
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            with db:
                yield db
        finally:
            db.close()

    def annotate(self, row, title=None, task=None, next_step=None):
        if task is not None and task not in ("open", "later", "done", ""):
            raise ValueError("Invalid task state")
        with self.connect() as db:
            existing = db.execute(
                "SELECT title,task,next_step FROM annotations WHERE key=?", (row["key"],)
            ).fetchone() or ("", "", "")
            values = [
                existing[i] if v is None else sources.plain(v, limit)
                for i, (v, limit) in enumerate(((title, 160), (task, 10), (next_step, 600)))
            ]
            saved = dict(
                row, title=row.get("native_title", row["title"]), live=False, state="unknown"
            )
            db.execute(
                "INSERT OR REPLACE INTO annotations VALUES(?,?,?,?,?)",
                (row["key"], *values, json.dumps(saved)),
            )

    def forget(self, key):
        """Drop what we keep about a deleted session and remember that it is gone.

        Its note would bring the row back, and so would a tool's database or the archive.
        """
        with self.connect() as db:
            db.execute("DELETE FROM annotations WHERE key=?", (key,))
            db.execute("INSERT OR IGNORE INTO deleted VALUES(?)", (key,))
        self.library.delete(key)

    def deleted(self):
        with self.connect() as db:
            return {key for (key,) in db.execute("SELECT key FROM deleted")}

    def collected_at(self):
        with self.connect() as db:
            row = db.execute("SELECT updated_at FROM snapshots WHERE host=?", (LOCAL,)).fetchone()
        return row[0] if row else 0

    def decorate(self, rows):
        result = {r["key"]: dict(r) for r in rows}
        for row in result.values():
            session_outcome.finalize(row)
            row["native_title"] = row["title"]
            if row.get("suggested_title"):
                row.update(title=row["suggested_title"], title_source="suggestion")
        with self.connect() as db:
            for key, title, task, next_step, saved in db.execute("SELECT * FROM annotations"):
                row = result.setdefault(key, dict(json.loads(saved), missing_source=True))
                row["native_title"] = row.get("native_title", row["title"])
                row.update(task=task, next_step=next_step, display_name=title)
                if title:
                    row.update(title=title, title_source="annotation")
        labels, projects = self.library.labels(), self.library.projects()
        missing = {}
        for key, row in result.items():
            row["repo"] = projects.get(key) or row.get("project") or ""
            if row["host"] == LOCAL and row["tool"] in ("claude", "codex", "pi"):
                project = row.get("project") or ""
                if project not in missing:
                    missing[project] = not os.path.isdir(project)
                if missing[project]:
                    row["start_dir"] = str(sources.start_dir(project))
            row["provider"] = session_library.provider(row)
            row["automated"] = session_library.automated(row)
            label = labels.get(key)
            if label:
                row.update(
                    topic=label["topic"], tags=label["tags"], library_title=label["library_title"]
                )
                if generic_title(row):
                    row.update(title=label["library_title"], title_source="library")
        return sorted(result.values(), key=lambda r: r.get("updated_at", 0), reverse=True)

    @staticmethod
    def _write_snapshot(db, data):
        db.execute(
            "INSERT OR REPLACE INTO snapshots(host,data,updated_at,stale) VALUES(?,?,?,?)",
            (
                data["host"],
                zlib.compress(json.dumps(data).encode(), 1),  # 10 MB to 1 MB, every cycle
                data["updated_at"],
                bool(data.get("stale")),
            ),
        )

    def save(self, data):
        with self.connect() as db:
            self._write_snapshot(db, data)
            db.execute(
                "DELETE FROM snapshots WHERE host != ? AND updated_at < ?",
                (data["host"], data["updated_at"] - RETIRED_HOST_SECONDS),
            )

    def cached(self):
        with self.connect() as db:
            return {
                host: json.loads(zlib.decompress(data))
                for host, data in db.execute("SELECT host, data FROM snapshots")
            }


def retain_source(previous, error, now):
    result = dict(previous, stale=True, error=error, attempted_at=now)
    result["rows"] = [
        dict(r, live=False, state="unknown", stale=True) for r in previous.get("rows", [])
    ]
    return result


# Fields no frontend reads: prompts, duplicates of the title, process internals, raw paths and the
# usage index bookkeeping. `usage.series` stays in the stats, which are built before this runs.
LEAN_DROP = (
    "first_prompt",
    "source_path",
    "outcome_raw",
    "lore_id",
    "lore_thread_id",
    "pid",
    "process_start",
    "parent_pid",
    "signal",
    "native_title",
    "collection_source",
)
LEAN_USAGE_DROP = (
    "series",
    "source",
    "scanned_at",
    "total_source",
    "indexed_bytes",
    "source_bytes",
    "indexed_total",
)


def lean_row(row):
    slim = {k: v for k, v in row.items() if k not in LEAN_DROP}
    if isinstance(slim.get("usage"), dict):
        slim["usage"] = {k: v for k, v in slim["usage"].items() if k not in LEAN_USAGE_DROP}
    return slim


def current(row, now):
    """A row the counters, notifications and the "now" tab can need; all others are history."""
    return bool(
        row.get("live")
        or row.get("outcome") in ("running", "waiting")
        or (row.get("updated_at") or 0) > now - BRIEF_SECONDS
    )


def snapshot(notes, lean=False, brief=False):
    # Taken before the data: if a write lands in between, the next stamp differs and the client
    # reads again, so a stale answer is never served as unchanged.
    stamp = notes.stamp()
    hosts = notes.cached()
    now = time.time()
    for host, data in hosts.items():
        if now - data["updated_at"] > STALE_SECONDS:
            hosts[host] = retain_source(data, data.get("error", "Collector data is stale"), now)
    rows = notes.decorate(merge_rows([r for d in hosts.values() for r in d.get("rows", [])]))
    open_count = sum(r.get("task") == "open" for r in rows)
    if brief:
        rows = [r for r in rows if current(r, now)]
    # Mailbox results are optional derived metadata.  A missing/unavailable
    # mailbox must never hide native sessions or make the overview fail.
    rows = index_handoff_rows(rows, read_handoff_messages([r.get("project") for r in rows]))
    head = dict(
        stamp=stamp,
        hosts=[{k: v for k, v in d.items() if k != "rows"} for d in hosts.values()],
        now=now,
        local_host=LOCAL,
        live_count=sum(bool(r.get("live")) for r in rows),
        open_count=open_count,
        settings={k: notes.setting(k, v[0]) for k, v in SETTINGS.items()},
    )
    if brief:
        return dict(head, brief=True, rows=[lean_row(r) for r in rows])
    day = session_usage.calendar(now)["today"]
    stats, scopes = usage_stats(rows, day), scoped_usage_stats(rows, day)
    return dict(
        head,
        rows=[lean_row(r) for r in rows] if lean else rows,
        usage_calendar=session_usage.calendar(now),
        usage_stats=stats,
        usage_scopes=scopes,
        research=research_watch.load(RESEARCH_CACHE),
        notes_url=bool(config.NOTES_URL),
    )


def refresh(notes):
    data = sources.collect()
    # One failed adapter must not erase the last known history of that source.
    failed = {s["name"] for s in data.get("sources", []) if not s["ok"]}
    if failed and not data.get("stale"):
        previous = notes.cached().get(data["host"], {})  # 50 MB decoded, so only when needed
        data["rows"].extend(
            dict(r, live=False, state="unknown", stale=True)
            for r in previous.get("rows", [])
            if r.get("collection_source") in failed
        )
    gone = notes.deleted()
    data["rows"] = [
        r
        for r in data["rows"]
        # A transcript that is back, say from a backup, is a session again.
        if r["key"] not in gone or r.get("live") or os.path.isfile(r.get("source_path") or "")
    ]
    # The collector runs under the service's environment, which is where the opt-in log is set.
    delegations.attach(data["rows"], delegations.load(config.DELEGATE_LOG))
    notes.save(data)
    notes.library.upsert(merge_rows(data["rows"]), time.time())
    return data


def resume_plan(row, current, local_host=LOCAL):
    return sources.resume_plan(row, current, local_host)


def find_row(data, key):
    for row in data["rows"]:
        if row["key"] == key:
            return row
    raise ValueError("Session no longer present; refresh the overview")


def focus(row):
    """Only focus an exact process ancestor, never a matching title or repo."""
    pid = row.get("pid")
    if not pid:
        raise ValueError("No confirmed window mapping; use the existing terminal")
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        if str(row.get("process_start", "")) != stat[19]:
            raise ValueError("Process identity changed; refresh")
        clients = json.loads(
            process.run(["hyprctl", "clients", "-j"], check=True, timeout=3).stdout
        )
        ancestors = set()
        while pid > 1 and pid not in ancestors:
            ancestors.add(pid)
            stat = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
            pid = int(stat[1])
        matches = [c for c in clients if c.get("pid") in ancestors]
        if len(matches) != 1:
            raise ValueError("No unique terminal window (possibly tmux/Zellij); use its picker")
        address = matches[0]["address"]
        if not re.fullmatch(r"0x[0-9a-fA-F]+", address):
            raise ValueError("Invalid compositor window address")
        result = subprocess.run(
            ["hyprctl", "dispatch", f'hl.dsp.focus({{window="address:{address}"}})'],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.stdout.strip() != "ok":
            raise ValueError("Compositor rejected the focus request")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Window cannot be focused safely") from exc


def own_command(*args):
    """This program for a new terminal, without modules from the folder it happens to start in."""
    launcher = Path(__file__).resolve().parents[2] / "bin/session-tower"
    if launcher.is_file():
        return [str(launcher), *args]
    return [sys.executable, "-P", "-m", "session_tower", *args]


def terminal(args):
    subprocess.Popen(
        [config.TERMINAL, *config.TERMINAL_ARGS.split(), "-e", *args],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def open_session(notes, key):
    row = find_row(snapshot(notes), key)
    if row["host"] != LOCAL:
        raise ValueError("No native resume adapter for this host")
    data = refresh(notes)
    current = merge_rows(data["rows"])
    row = find_row(dict(rows=current), key)
    if row.get("live"):
        focus(row)
        return "Focused the existing window"
    # Failed liveness probe is not evidence of a stopped Claude session.
    if row["tool"] == "claude" and not any(
        s["name"] == "Claude live" and s["ok"] for s in data["sources"]
    ):
        raise ValueError("Claude live status unavailable; refusing a duplicate session")
    resume_plan(row, current)
    terminal(own_command("resume-run", key))
    return "Resume requested in a terminal"


def resume_run(notes, key):
    # Serialize our own launches for this native identity, including terminal startup.

    lock = STATE / ("resume-" + hashlib.sha256(key.encode()).hexdigest()[:24] + ".lock")
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("A session opened by this panel is already running") from exc
        data = sources.collect()
        current = merge_rows(data["rows"])
        row = find_row(dict(rows=current), key)
        plan = resume_plan(row, current)
        if row["tool"] == "claude" and not any(
            s["name"] == "Claude live" and s["ok"] for s in data["sources"]
        ):
            raise ValueError("Claude live status unavailable")
        command = plan["argv"]
        command[0] = sources.native_binary(Path.home(), command[0])
        command = with_user_environment(command)
        os.set_inheritable(handle.fileno(), True)
        os.chdir(plan["cwd"])
        os.execv(command[0], command)


def with_user_environment(command):
    """Start a resumed session through the user's own wrapper, when there is one.

    The panel runs in the desktop's environment, which usually lacks the keys a login shell or a
    launcher script sets. `~/.config/session-tower/resume-wrapper` gets the command as arguments.
    """
    wrapper = Path.home() / ".config/session-tower/resume-wrapper"
    return [str(wrapper), *command] if os.access(wrapper, os.X_OK) else list(command)


def readable_row(notes, key):
    try:
        row = find_row(snapshot(notes), key)
    except ValueError:
        row = sources.archive_rows(ARCHIVE, LOCAL, [key]).get(key)
        if row is None or key in notes.deleted():
            raise
    if row["host"] != LOCAL:
        raise ValueError("Unsupported host")
    return row


def show(notes, key):
    sources.print_conversation(readable_row(notes, key))


DELETABLE_ROOTS = {
    "claude": (".claude/projects",),
    "codex": (".codex/sessions",),
    "pi": (".pi/agent/sessions", ".omp/agent/sessions"),  # omp is pi's runtime since 2026-11-13
}


def local_row(data, key):
    row = find_row(data, key)
    if row["host"] != LOCAL:
        raise ValueError("Only sessions on this machine can be changed here")
    return row


def open_folder(notes, key):
    """Open the project folder of a local session in the file manager."""
    row = local_row(snapshot(notes), key)
    project = Path(str(row.get("project") or ""))
    if not project.is_absolute() or not project.is_dir():
        raise ValueError("Project folder not found")
    subprocess.Popen(
        ["xdg-open", str(project)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return "Folder opened"


def delete_plan(row, home):
    """What deleting this session would remove, or ValueError. Touches nothing.

    Transcript files must be regular files (no symlinks) below the tool's own
    session root and carry the native id in their name.
    """
    tool = row.get("tool")
    sid = str(row.get("id") or "")
    if tool not in DELETABLE_ROOTS:
        raise ValueError("Delete is only available for Claude, Codex and Pi")
    raw = row.get("source_path")
    if not raw:
        raise ValueError("No transcript found")
    path = Path(raw)
    if path.is_symlink() or not path.is_file() or path.suffix != ".jsonl":
        raise ValueError("The transcript is not a regular .jsonl file")
    roots = [(home / r).resolve() for r in DELETABLE_ROOTS[tool]]
    if not any(root in path.resolve().parents for root in roots):
        raise ValueError("The transcript is outside the expected folder")
    if not sid or sid not in path.name:
        raise ValueError("The transcript does not match the session ID")
    paths = [path]
    if tool == "claude":
        # Subagent transcripts and tool results live in a directory named like the id.
        sidecar = path.with_suffix("")
        if sidecar.name == sid and sidecar.is_dir() and not sidecar.is_symlink():
            paths.append(sidecar)
    return dict(kind="files", paths=paths)


def delete_session(notes, key):
    """Permanently delete one local, not running session. The caller confirms."""
    data = refresh(notes)
    current = merge_rows(data["rows"])
    row = local_row(dict(rows=current), key)
    if row.get("live"):
        raise ValueError("The session is still running; end it first")
    if any(
        r.get("live")
        and (r["host"], r["tool"]) == (row["host"], row["tool"])
        and not r.get("identity_known", True)
        for r in current
    ):
        raise ValueError("A running process of this tool might be this session; end it first")
    # Failed liveness probe is not evidence of a stopped Claude session.
    if row["tool"] == "claude" and not any(
        s["name"] == "Claude live" and s["ok"] for s in data["sources"]
    ):
        raise ValueError("Claude live status unavailable; refusing to delete")
    plan = delete_plan(row, Path.home())
    for path in plan["paths"]:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    notes.forget(key)
    refresh(notes)
    return "Session deleted"


def find_result(item):
    when = dt.datetime.fromtimestamp(item["updated_at"] or 0).astimezone()
    return dict(
        key=item["key"],
        date=when.isoformat(timespec="seconds"),
        tool=item["tool"],
        project=item["project"],
        provider=item["provider"],
        model=item["model"],
        topic=item["topic"] or "",
        tags=item["tags"],
        title=item["library_title"] or item["title"],
        summary=item["library_summary"] or item["summary"],
    )


def search(notes, query, limit=1000, archive=None):
    """Ranked hits for the panel: title, labels and first request first, then conversation text.

    `row` is a stand-in for a session that only the archive holds, so the snapshot has no row for it.
    """
    words = session_library.search_words(query)
    archive = Path(archive or ARCHIVE)
    hits, archive_ok, gone = {}, True, notes.deleted()

    def add_library(any_word, limit):
        found = notes.library.find(" ".join(words), limit=limit, prefix=True, any_word=any_word)
        archived = sources.archive_rows(archive, LOCAL, [i["key"] for i in found if i["missing"]])
        for item in found:
            hit = dict(key=item["key"], prompt=item["first_prompt"] or "", excerpt="")
            if item["missing"]:
                if item["key"] not in archived or item["key"] in gone:
                    continue  # nothing left to show or resume
                title = item["library_title"] or item["title"]
                hit["row"] = dict(archived[item["key"]], summary=item["summary"] or "")
                hit["row"]["title"] = title or hit["row"]["title"]
            hits.setdefault(item["key"], hit)

    def add_archive(any_word):
        if not archive.exists():
            return 0
        match = session_library.fts_query(words, prefix=True, any_word=any_word)
        found = sources.archive_search(archive, match, LOCAL)
        found = [(row, excerpt) for row, excerpt in found if row["key"] not in gone]
        for row, excerpt in found:
            hit = hits.setdefault(row["key"], dict(key=row["key"], prompt="", row=row))
            hit["excerpt"] = excerpt
        return len(found)

    try:
        if words:
            add_library(False, limit)
            full = len(hits)
            if not full and len(words) > 1:  # a whole sentence: the closest titles and requests
                add_library(True, 20)
            if not add_archive(False) and not full and len(words) > 1:
                add_archive(True)
    except sqlite3.Error:  # archive locked, too slow or without full text: keep the other hits
        archive_ok = False
    return dict(ok=True, query=query, archive_ok=archive_ok, hits=list(hits.values()))


def _lock_acquire(handle, timeout=20.0):
    """Take the overview lock, waiting up to `timeout` s for another holder's cycle."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def session_status_command(args):
    def check():
        return session_status.summary(
            session_status.probe(exclude=set(args.exclude), jobs=args.jobs)
        )

    try:
        if args.action == "status":
            data, code = check()
        else:
            data, code = session_status.wait_idle(
                check,
                quiet=args.quiet,
                stuck=args.stuck,
                timeout=args.timeout,
                interval=max(1, args.interval),
            )
    except (OSError, re.error) as exc:
        print(json.dumps(dict(ok=False, message=str(exc))))
        return 1
    print(
        json.dumps(data, ensure_ascii=False)
        if args.json
        else sources.safe(session_status.render(data))
    )
    return code


def main():
    parser = argparse.ArgumentParser(prog="session-tower", description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "list",
            "collect",
            "serve",
            "annotate",
            "open",
            "resume-run",
            "view",
            "show",
            "preview",
            "chronik",
            "research",
            "folder",
            "delete",
            "setting",
            "find",
            "search",
            "librarian",
            "status",
            "wait-idle",
        ),
    )
    parser.add_argument("key", nargs="?", help="session key; the search words for find, search")
    parser.add_argument("--agent")
    parser.add_argument("--project")
    parser.add_argument("--topic")
    parser.add_argument("--model")
    parser.add_argument("--since", help="7d, 12h or an ISO date")
    parser.add_argument("--limit", type=int, help="default: 50 for find, 25 for librarian")
    parser.add_argument("--dry-run", action="store_true", help="librarian: print prompts only")
    parser.add_argument("--value")
    parser.add_argument("--title")
    parser.add_argument("--task", choices=("open", "later", "done", ""))
    parser.add_argument("--next-step")
    parser.add_argument("--yes", action="store_true", help="confirm a destructive action")
    parser.add_argument("--lean", action="store_true", help="list: leave out fields no UI reads")
    parser.add_argument(
        "--brief",
        action="store_true",
        help="list: only running and recent sessions, without statistics",
    )
    parser.add_argument(
        "--unless-stamp",
        help="list: print {unchanged: true} instead of the snapshot when its stamp matches",
    )
    parser.add_argument("--json", action="store_true", help="status, wait-idle: JSON output")
    parser.add_argument(
        "--exclude", action="append", default=[], help="status, wait-idle: skip this pid or id"
    )
    parser.add_argument(
        "--jobs", help="status, wait-idle: a process whose command line matches counts as working"
    )
    parser.add_argument(
        "--quiet", type=float, default=60, help="wait-idle: seconds all must stay finished"
    )
    parser.add_argument(
        "--stuck", type=float, default=1800, help="wait-idle: give up when only stuck ones remain"
    )
    parser.add_argument(
        "--if-older", type=float, help="collect: only when the data is older than these seconds"
    )
    parser.add_argument("--timeout", type=float, default=0, help="wait-idle: seconds; 0 is none")
    parser.add_argument("--interval", type=float, default=15, help="wait-idle: poll seconds")
    args = parser.parse_args()
    os.umask(0o077)
    if args.action in ("status", "wait-idle"):
        return session_status_command(args)  # a live probe: no database, no collector
    notes = Notes()
    try:
        if args.action == "list":
            if args.unless_stamp and notes.stamp() == args.unless_stamp:
                print(json.dumps(dict(unchanged=True, stamp=args.unless_stamp, now=time.time())))
            else:
                data = snapshot(notes, lean=args.lean, brief=args.brief)
                print(json.dumps(data, ensure_ascii=False))
        elif args.action in ("collect", "serve"):
            # The lock serialises refresh() writes only, never whole-loop ownership:
            # a permanently-held lock starved `collect` (Errno 11) while `serve` ran
            # (found 2026-10-26, session-tower-librarian.service ExecStartPre).
            with (STATE / "session-overview.lock").open("a") as handle:
                if args.action == "collect":
                    _lock_acquire(handle)
                    try:
                        if args.if_older is not None:
                            # Several panels may ask at once; the first one did the work.
                            age = time.time() - notes.collected_at()
                            if age > args.if_older:
                                refresh(notes)
                            print(json.dumps(dict(ok=True, collected=age > args.if_older)))
                        else:
                            refresh(notes)
                            print(json.dumps(snapshot(notes), ensure_ascii=False))
                    finally:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                else:
                    while True:
                        start = time.monotonic()
                        _lock_acquire(handle)
                        try:
                            refresh(notes)
                        finally:
                            fcntl.flock(handle, fcntl.LOCK_UN)
                        time.sleep(max(1, POLL_SECONDS - (time.monotonic() - start)))
        elif args.action == "setting":
            notes.set_setting(args.key, args.value)
            print(json.dumps(dict(ok=True, message=f"{args.key} = {args.value}")))
        elif args.action == "find":
            found = notes.library.find(
                args.key or "",
                agent=args.agent,
                project=args.project,
                topic=args.topic,
                model=args.model,
                since=session_library.parse_since(args.since, time.time()) if args.since else None,
                limit=50 if args.limit is None else args.limit,
            )
            print(
                json.dumps(
                    dict(ok=True, results=[find_result(r) for r in found]), ensure_ascii=False
                )
            )
        elif args.action == "search":
            print(json.dumps(search(notes, args.key or ""), ensure_ascii=False))
        elif args.action == "librarian":
            result = librarian.run(
                notes,
                limit=25 if args.limit is None else args.limit,
                dry_run=args.dry_run,
                local_host=LOCAL,
            )
            message = f"{result['labelled']} labelled, {result['failed']} failed"
            # Nothing labelled although there was work: the timer unit must show it as failed.
            # run() counts LLM errors (quota, timeout) in `failed` too, so `failed` covers every attempt.
            ok = bool(result["labelled"] or not result["failed"])
            if result["error"]:
                message += f" (last error: {result['error']})"
            print(json.dumps(dict(ok=ok, message=message, **result), ensure_ascii=False))
            if not ok and result["stopped"] == "rate limit":
                return os.EX_TEMPFAIL  # no fault to look at: the next run tries again
            return 0 if ok else 1
        elif args.action == "annotate":
            notes.annotate(
                find_row(snapshot(notes), args.key),
                title=args.title,
                task=args.task,
                next_step=args.next_step,
            )
            print(json.dumps(dict(ok=True, message="Saved (overview only, no native /rename)")))
        elif args.action == "open":
            print(json.dumps(dict(ok=True, message=open_session(notes, args.key))))
        elif args.action == "folder":
            print(json.dumps(dict(ok=True, message=open_folder(notes, args.key))))
        elif args.action == "delete":
            if not args.yes:
                raise ValueError("Delete needs --yes")
            print(json.dumps(dict(ok=True, message=delete_session(notes, args.key))))
        elif args.action == "resume-run":
            resume_run(notes, args.key)
        elif args.action == "show":
            show(notes, args.key)
        elif args.action == "preview":
            shown = sources.preview(readable_row(notes, args.key))
            print(json.dumps(dict(ok=True, key=args.key, **shown), ensure_ascii=False))
        elif args.action == "view":
            # Fixed shell pipeline only; the key is positional, never interpolated.
            terminal(
                [
                    "bash",
                    "-c",
                    '"$@" | less',
                    "session-tower-view",
                    *own_command("show", args.key),
                ]
            )
            print(json.dumps(dict(ok=True, message="Conversation view opened")))
        elif args.action == "chronik":
            if not config.NOTES_URL:
                raise ValueError("SESSION_TOWER_NOTES_URL is not set")
            subprocess.Popen(
                ["xdg-open", config.NOTES_URL],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(json.dumps(dict(ok=True, message="Notes opened")))
        elif args.action == "research":
            result = research_watch.check_all(RESEARCH_CACHE)
            print(
                json.dumps(
                    dict(
                        ok=not any(r.get("status") == "error" for r in result["repos"]),
                        changed=result["changed"],
                        message="Research watch updated",
                        research=result,
                    ),
                    ensure_ascii=False,
                )
            )
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, llm.LLMError) as exc:
        print(json.dumps(dict(ok=False, message=str(exc)), ensure_ascii=False))
        if args.action == "resume-run" and sys.stdin.isatty():
            input("Press Enter to close. ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

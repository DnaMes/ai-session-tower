"""Searchable session archive: metadata, FTS5 index and librarian labels in SQLite."""

from __future__ import annotations

import hashlib
import datetime as dt
import json
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path

TOOL_PROVIDER = {
    "claude": "anthropic",
    "codex": "openai",
    "cursor": "cursor",
    "antigravity": "google",
}
MODEL_PROVIDER = (
    ("gpt", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("claude", "anthropic"),
    ("gemini", "google"),
    ("glm", "zhipu"),
    ("deepseek", "deepseek"),
    ("minimax", "minimax"),
)
# Claude subagent transcripts (Lore ids "<session>:agent-<hex>") are part of their session.
SUBAGENT_FREE = "l.key NOT LIKE '%:agent-%'"
TEXT_COLUMNS = ("title", "library_title", "topic", "tags", "summary", "first_prompt", "project")
FTS_COLUMNS = ", ".join(TEXT_COLUMNS)
COLUMNS = (
    "key, host, tool, project, provider, model, updated_at, title, first_prompt, summary, "
    "library_title, topic, tags, library_summary, label_hash, label_status, labeled_at, "
    "backend, missing"
)
# What the collector writes; the label columns belong to the librarian.
SOURCE_COLUMNS = (
    "key",
    "host",
    "tool",
    "project",
    "provider",
    "model",
    "updated_at",
    "title",
    "first_prompt",
    "summary",
)
GIT_TIMEOUT = 3


def _detect_fts() -> bool:
    try:
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        return True
    except sqlite3.Error:
        return False


HAS_FTS = _detect_fts()


def provider(row: dict) -> str:
    if row.get("model_provider"):
        return str(row["model_provider"])
    usage = row.get("usage") or {}
    model = str(row.get("model") or usage.get("model") or "").lower()
    by_model = next((name for prefix, name in MODEL_PROVIDER if model.startswith(prefix)), "")
    if row.get("tool") == "claude":
        # Claude Code also runs behind gateways: `group/bulk`, `opencode-go/glm-5.3`, `MiniMax-M4`.
        gateway = model.partition("/")[0] if "/" in model else ""
        return by_model or gateway or "anthropic"
    if row.get("tool") in TOOL_PROVIDER:
        return TOOL_PROVIDER[row["tool"]]
    return str(usage.get("provider") or "") or by_model


def resolve_project(cwd: str) -> str:
    """Main repo root of an existing local path; the path itself otherwise. Never raises."""
    if not cwd or not Path(cwd).is_dir():
        return cwd
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--show-toplevel"]
            + ["--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
        top, common = out.stdout.splitlines()[:2]
    except (OSError, ValueError, subprocess.SubprocessError):
        return cwd
    # A worktree's common dir is <main>/.git; a submodule's is <super>/.git/modules/<name>.
    return str(Path(common).parent) if Path(common).name == ".git" else top


def parse_since(text: str, now: float) -> float:
    """Epoch seconds for `7d`, `12h` or an ISO date (local midnight); ValueError otherwise."""
    match = re.fullmatch(r"(\d+)([dh])", text)
    if match:
        return now - int(match[1]) * (86400 if match[2] == "d" else 3600)
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise ValueError(f"Invalid --since {text!r}: use 7d, 12h or 2026-10-01") from None


def automated(row) -> bool:
    """True when a script, timer or another agent started the session, not a person."""
    return bool(
        row.get("headless")
        or row.get("mode") in ("exec", "cron", "oneshot", "api_server")
        or row.get("via") == "cursor-agent"
        or str(row.get("entrypoint") or "").startswith("sdk")
    )


def input_hash(row: dict) -> str:
    # Claude rows had no model before 0.4.0; hashing it now would relabel every one of them.
    names = ("title", "summary", "first_prompt", "project", "model")
    fields = (
        "" if k == "model" and row.get("tool") == "claude" else row.get(k) or "" for k in names
    )
    return hashlib.sha256("\x00".join(fields).encode()).hexdigest()


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# Words people type around the subject of a search ("die neue Session, in der ich ...").
FILLER = frozenset(
    "a an and the in of for with where which that my i we new session sessions "
    "der die das den dem ein eine einen einer und oder in im mit von vom zu zum zur für auf am "
    "ich wir mein meine wo was wie als habe hab hatte haben neu neue neuen neuer neues".split()
)


def search_words(query: str) -> list[str]:
    """Words that carry meaning; a query of filler words only is kept as typed."""
    words = [w for w in query.split() if any(c.isalnum() for c in w)]
    return [w for w in words if w.lower() not in FILLER] or words


def fts_query(words: list[str], *, prefix=False, any_word=False) -> str:
    quoted = (
        '"' + w.replace('"', '""') + '"' + ("*" if prefix and len(w) > 2 else "") for w in words
    )
    return (" OR " if any_word else " ").join(quoted)


def _decode(record: sqlite3.Row) -> dict:
    item = dict(record)
    item["tags"] = json.loads(item["tags"] or "[]")
    return item


class Library:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS library (key TEXT PRIMARY KEY, host TEXT, tool TEXT, "
                "project TEXT, provider TEXT, model TEXT, updated_at REAL, title TEXT, "
                "first_prompt TEXT, summary TEXT, library_title TEXT, topic TEXT, tags TEXT, "
                "library_summary TEXT, label_hash TEXT, label_status TEXT, labeled_at REAL, "
                "backend TEXT, missing INTEGER)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS llm_calls (day TEXT PRIMARY KEY, n INTEGER)")
            if HAS_FTS:
                db.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS library_fts USING fts5({FTS_COLUMNS})"
                )
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            with db:
                yield db
        finally:
            db.close()

    def _reindex(self, db: sqlite3.Connection, key: str) -> None:
        if not HAS_FTS:
            return
        row = db.execute(f"SELECT rowid, {FTS_COLUMNS} FROM library WHERE key=?", (key,)).fetchone()
        if row is None:  # deleted while the librarian waited for the LLM
            return
        db.execute("DELETE FROM library_fts WHERE rowid=?", (row["rowid"],))
        values = [row[c] or "" for c in TEXT_COLUMNS]
        values[TEXT_COLUMNS.index("tags")] = " ".join(json.loads(row["tags"] or "[]"))
        marks = ",".join("?" * (len(values) + 1))
        db.execute(
            f"INSERT INTO library_fts(rowid, {FTS_COLUMNS}) VALUES({marks})",
            (row["rowid"], *values),
        )

    def upsert(self, rows: list[dict], now: float) -> None:
        """Write only what changed: a full rewrite each minute was most of 10 GB/h of disk writes."""
        with self.connect() as db:
            stored = {
                r["key"]: tuple(r)
                for r in db.execute(f"SELECT {', '.join(SOURCE_COLUMNS)}, missing FROM library")
            }
        changed, present = [], set()
        for row in rows:
            old = stored.get(row["key"])
            # Resolve projects (git subprocesses) before the write transaction: a short lock.
            project = (
                old[3]
                if old and old[3] and Path(old[3]).exists()
                else resolve_project(row.get("cwd") or row.get("project") or "")
            )
            values = (
                row["key"],
                row.get("host") or "",
                row.get("tool") or "",
                project,
                provider(row),
                row.get("model") or (row.get("usage") or {}).get("model") or "",
                row.get("updated_at") or 0,
                row.get("title") or "",
                row.get("first_prompt") or "",
                row.get("summary") or "",
            )
            present.add(row["key"])
            if old != (*values, 0):
                changed.append(values)
        gone = [(key,) for key, old in stored.items() if not old[-1] and key not in present]
        marks = ",".join("?" * len(SOURCE_COLUMNS))
        updates = ",".join(f"{c}=excluded.{c}" for c in SOURCE_COLUMNS[1:])
        with self.connect() as db:
            db.executemany("UPDATE library SET missing=1 WHERE key=?", gone)
            for values in changed:
                db.execute(
                    f"INSERT INTO library ({', '.join(SOURCE_COLUMNS)}, missing) "
                    f"VALUES ({marks},0) ON CONFLICT(key) DO UPDATE SET {updates}, missing=0",
                    values,
                )
                self._reindex(db, values[0])

    def delete(self, key: str) -> None:
        with self.connect() as db:
            row = db.execute("SELECT rowid FROM library WHERE key=?", (key,)).fetchone()
            if row and HAS_FTS:
                db.execute("DELETE FROM library_fts WHERE rowid=?", (row["rowid"],))
            db.execute("DELETE FROM library WHERE key=?", (key,))

    def projects(self) -> dict[str, str]:
        """Main repository per session, resolved while its folder (a worktree, say) still existed."""
        with self.connect() as db:
            return dict(db.execute("SELECT key, project FROM library").fetchall())

    def labels(self) -> dict[str, dict]:
        with self.connect() as db:
            records = db.execute(
                "SELECT key, library_title, topic, tags, provider, library_summary "
                "FROM library WHERE label_status='ok'"
            ).fetchall()
        return {
            r["key"]: {
                "library_title": r["library_title"],
                "topic": r["topic"],
                "tags": json.loads(r["tags"] or "[]"),
                "provider": r["provider"],
                "summary_label": r["library_summary"],
            }
            for r in records
        }

    def find(
        self,
        query="",
        *,
        agent=None,
        project=None,
        topic=None,
        model=None,
        since=None,
        limit=50,
        prefix=False,
        any_word=False,
    ) -> list[dict]:
        where, args = [], []
        if agent:
            where.append("l.tool=?")
            args.append(agent)
        if project:
            prefix = project.rstrip("/") + "/"
            where.append("(l.project=? OR substr(l.project, 1, ?)=?)")
            args += [project.rstrip("/"), len(prefix), prefix]
        if topic:
            where.append("l.topic=?")
            args.append(topic)
        if model:
            where.append("instr(lower(l.model), lower(?))>0")
            args.append(model)
        if since is not None:
            where.append("l.updated_at>=?")
            args.append(since)
        tokens = query.split()
        with self.connect() as db:
            if tokens and HAS_FTS:
                try:
                    match = fts_query(tokens, prefix=prefix, any_word=any_word)
                    return self._select(db, match, tokens, where, args, limit)
                except sqlite3.OperationalError:
                    pass
            return self._select(db, "", tokens, where, args, limit, any_word)

    def _select(self, db, match, tokens, where, args, limit, any_word=False) -> list[dict]:
        where, args = [SUBAGENT_FREE, *where], list(args)
        sql = f"SELECT {', '.join('l.' + c for c in COLUMNS.split(', '))} FROM library l"
        order = "l.updated_at DESC"
        if match:
            sql += " JOIN library_fts f ON f.rowid=l.rowid"
            where.append("library_fts MATCH ?")
            args.append(match)
            order = "rank, " + order
        else:
            joined = " || ' ' || ".join(f"coalesce(l.{c}, '')" for c in TEXT_COLUMNS)
            likes = [f"({joined}) LIKE ? ESCAPE '\\'"] * len(tokens)
            if likes:
                where.append("(" + (" OR " if any_word else " AND ").join(likes) + ")")
                args += [_like(token) for token in tokens]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {order} LIMIT ?"
        return [_decode(r) for r in db.execute(sql, (*args, limit)).fetchall()]

    def topics(self, limit=50, project=None) -> list[str]:
        """Most used topics; with a project, only that project's (subjects are project-specific)."""
        query = "SELECT topic FROM library WHERE label_status='ok' AND topic!=''"
        args: list = []
        if project is not None:
            query += " AND project=?"
            args.append(project)
        with self.connect() as db:
            records = db.execute(
                query + " GROUP BY topic ORDER BY count(*) DESC, topic LIMIT ?", (*args, limit)
            ).fetchall()
        return [r["topic"] for r in records]

    def pending(self, now: float, limit: int, idle_seconds=1800) -> list[dict]:
        with self.connect() as db:
            records = db.execute(
                f"SELECT {COLUMNS} FROM library WHERE updated_at<=? "
                "AND (summary!='' OR first_prompt!='' OR (title!='' AND instr(title, ' · ')=0)) "
                "AND key NOT LIKE '%:agent-%' "
                "ORDER BY updated_at DESC",
                (now - idle_seconds,),
            ).fetchall()
        # A failed label keeps its hash, so unchanged input is skipped like a finished one.
        due = (_decode(r) for r in records)
        return [r for r in due if r["label_hash"] != input_hash(r)][:limit]

    def set_label(self, key, hash, label: dict | None, backend: str, now: float) -> None:
        with self.connect() as db:
            if label is None:
                # A failed re-label keeps the existing label and its status visible.
                kept = db.execute(
                    "UPDATE library SET label_hash=?, labeled_at=? WHERE key=? AND label_status='ok'",
                    (hash, now, key),
                )
                if not kept.rowcount:
                    db.execute(
                        "UPDATE library SET label_hash=?, label_status='failed', labeled_at=?, "
                        "backend=? WHERE key=?",
                        (hash, now, backend, key),
                    )
            else:
                db.execute(
                    "UPDATE library SET label_hash=?, label_status='ok', labeled_at=?, backend=?, "
                    "library_title=?, topic=?, tags=?, library_summary=? WHERE key=?",
                    (
                        hash,
                        now,
                        backend,
                        label["title"],
                        label["topic"],
                        json.dumps(label["tags"]),
                        label["summary"],
                        key,
                    ),
                )
            self._reindex(db, key)

    def calls_today(self, day: str) -> int:
        with self.connect() as db:
            row = db.execute("SELECT n FROM llm_calls WHERE day=?", (day,)).fetchone()
        return row["n"] if row else 0

    def count_call(self, day: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO llm_calls VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", (day,)
            )

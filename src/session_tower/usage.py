"""Private, incremental numeric usage index. Native stores are never modified.

Canonical input excludes cache; output includes reasoning. Totals count each
token once. These are observations, not subscription quotas or billed costs.
"""

import datetime as dt
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from . import config

FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning", "total")
MAX_LINE = 4 * 1024 * 1024


def number(value):
    return (
        value
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
        else None
    )


def add(*values):
    return sum(values) if all(v is not None for v in values) else None


def normalize(tool, raw):
    raw = raw or {}
    result = dict.fromkeys(FIELDS)
    if tool == "claude":
        result.update(
            input=number(raw.get("input_tokens")),
            output=number(raw.get("output_tokens")),
            cache_read=number(raw.get("cache_read_input_tokens")),
            cache_write=number(raw.get("cache_creation_input_tokens")),
            reasoning=number((raw.get("output_tokens_details") or {}).get("thinking_tokens")),
        )
    elif tool == "codex":
        inp, cache = number(raw.get("input_tokens")), number(raw.get("cached_input_tokens"))
        # Cache writes are included in native input, too. Older schemas omit them.
        write = number(raw.get("cache_write_input_tokens", 0))
        result.update(
            input=max(0, inp - cache - write) if None not in (inp, cache, write) else None,
            output=number(raw.get("output_tokens")),
            cache_read=cache,
            cache_write=write,
            reasoning=number(raw.get("reasoning_output_tokens")),
            total=number(raw.get("total_tokens")),
        )
    elif tool == "pi":
        result.update(
            input=number(raw.get("input")),
            output=number(raw.get("output")),
            cache_read=number(raw.get("cacheRead")),
            cache_write=number(raw.get("cacheWrite")),
            reasoning=number(raw.get("reasoning")),
            total=number(raw.get("totalTokens")),
        )
    if result["total"] is None:
        result["total"] = add(*(result[f] for f in FIELDS[:4]))
    return result


def reconcile_native(indexed, native):
    """Choose a native aggregate without erasing positive event evidence."""
    if not native:
        return indexed, "native events"
    indexed_total, native_total = indexed.get("total"), native.get("total")
    components = FIELDS[:5]
    contradicted = any(
        indexed.get(field) is not None
        and indexed[field] > 0
        and (native.get(field) is None or native.get(field) < indexed[field])
        for field in components
    )
    if contradicted:
        merged = dict(native)
        for field in components:
            # A contradicted aggregate is not trusted to turn an unknown
            # event component into a false zero. Known values retain the
            # strongest non-contradictory lower bound.
            if indexed.get(field) is None:
                merged[field] = None
            elif merged.get(field) is None:
                merged[field] = indexed[field]
            else:
                merged[field] = max(indexed[field], merged[field])
        # A partial event series cannot establish a complete total; retain
        # native totals only when the event series itself is complete.
        merged["total"] = (
            max(indexed_total, native_total)
            if indexed_total is not None and native_total is not None
            else indexed_total
        )
        return merged, "native + indexed observations"
    if indexed_total is None:
        return native, "native session DB"
    if native_total is None or indexed_total >= native_total:
        return indexed, "native events"
    return native, "native session DB"


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 100000000000 else value
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


def calendar(now=None):
    today = dt.datetime.fromtimestamp(now or time.time()).date()
    return dict(
        today=today.isoformat(),
        week_start=(today - dt.timedelta(days=6)).isoformat(),
    )


def fingerprint(handle, offset):
    handle.seek(0)
    start = handle.read(min(512, offset))
    handle.seek(max(0, offset - 4096))
    return hashlib.sha256(start + handle.read(min(offset, 4096))).hexdigest()


INDEX_VERSION = 3
_summaries = {}  # (database, key) -> (file state, summary); most files never change again


class UsageIndex:
    def __init__(self, path):
        path = self.path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        path.chmod(0o600)
        self.db = sqlite3.connect(path, timeout=1)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE IF NOT EXISTS files (key TEXT PRIMARY KEY, state TEXT)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events (key TEXT, event TEXT, at REAL, day TEXT, "
            "model TEXT, input INTEGER, output INTEGER, cache_read INTEGER, "
            "cache_write INTEGER, reasoning INTEGER, total INTEGER, PRIMARY KEY(key,event))"
        )

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version < INDEX_VERSION:
            # Version 2: request blobs no longer count as events; rescan everything once.
            if version < 2:
                self.db.execute("DELETE FROM files")
                self.db.execute("DELETE FROM events")
            # Version 3: days are local days of this machine, they were always Berlin days.
            self.db.execute("UPDATE events SET day=date(at, 'unixepoch', 'localtime') WHERE at")
            self.db.execute(f"PRAGMA user_version={INDEX_VERSION}")
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self.db.rollback() if kind else self.db.commit()
        finally:
            self.db.close()

    def state(self, key):
        row = self.db.execute("SELECT state FROM files WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, key, state):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?)", (key, json.dumps(state)))

    def put(self, key, event, at, model, usage):
        at = timestamp(at)
        day = dt.datetime.fromtimestamp(at).date().isoformat() if at else ""
        previous = self.db.execute(
            "SELECT * FROM events WHERE key=? AND event=?", (key, event)
        ).fetchone()
        if previous:
            # Claude streams the same message more than once; retain final/max counters.
            usage = {
                f: max(v for v in (previous[f], usage[f]) if v is not None)
                if previous[f] is not None or usage[f] is not None
                else None
                for f in FIELDS
            }
            at, day = previous["at"] or at, previous["day"] or day
        self.db.execute(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, event, at, day, model or "unknown", *(usage[f] for f in FIELDS)),
        )

    def consume(self, key, tool, item, offset, state):
        if tool == "codex":
            payload = item.get("payload") or {}
            if item.get("type") == "turn_context":
                state["model"] = payload.get("model") or state.get("model", "")
                state["effort"] = payload.get("effort") or state.get("effort", "")
            if payload.get("type") != "token_count":
                return
            info = payload.get("info") or {}
            raw = info.get("total_token_usage")
            if not raw:
                return
            current = normalize(tool, raw)
            previous = state.get("previous", dict.fromkeys(FIELDS, 0))
            if current["total"] == previous.get("total"):
                return
            if (current["total"] or 0) < (previous.get("total") or 0):
                # Native counters can reset after a resumed/compacted context.
                # A reset is not evidence that the new cumulative prefix was spent now.
                current_delta = normalize(tool, info.get("last_token_usage"))
                state["gaps"] = True
            else:
                current_delta = {
                    f: max(0, current[f] - previous[f])
                    if current[f] is not None and previous.get(f) is not None
                    else None
                    for f in FIELDS
                }
            state["previous"] = current
            last = info.get("last_token_usage") or {}
            state["context_input"] = number(last.get("input_tokens"))
            state["context_window"] = number(info.get("model_context_window"))
            self.put(key, str(offset), item.get("timestamp"), state.get("model"), current_delta)
            return
        if item.get("type") == "api-request-blob":  # a request payload, not a response
            return
        msg = item.get("message") or {}
        if msg.get("role", item.get("type")) != "assistant":
            return
        model = msg.get("model") or "unknown"
        if model == "<synthetic>":
            return
        state["model"] = model
        state["provider"] = msg.get("provider", "")
        event = msg.get("id") or item.get("requestId") or item.get("id") or item.get("uuid")
        if not event:
            state["gaps"] = True  # No stable native identifier to prove deduplication.
            event = str(offset)
        self.put(
            key,
            event,
            item.get("timestamp") or msg.get("timestamp"),
            model,
            normalize(tool, msg.get("usage")),
        )

    def scan_file(self, key, tool, path, budget=8 * 1024 * 1024, deadline=None):
        path = Path(path)
        stat = path.stat()
        state = self.state(key)
        cursor = state.get("offset", 0)
        if (
            state.get("path") == str(path)
            and (state.get("inode"), state.get("mtime")) == (stat.st_ino, stat.st_mtime_ns)
            and state.get("size") == stat.st_size == cursor
        ):
            return 0  # fully read and unchanged: no hashing and no write
        with path.open("rb") as handle:
            if state and (
                state.get("path") != str(path)
                or state.get("inode") != stat.st_ino
                or stat.st_size < cursor
                or fingerprint(handle, cursor) != state.get("fingerprint")
                or (stat.st_size == cursor and stat.st_mtime_ns != state.get("mtime"))
            ):
                self.db.execute("DELETE FROM events WHERE key=?", (key,))
                state, cursor = {}, 0
            handle.seek(cursor)
            consumed = 0
            while consumed < budget and (deadline is None or time.monotonic() < deadline):
                before = handle.tell()
                line = handle.readline(min(MAX_LINE, budget - consumed))
                consumed += len(line)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) == MAX_LINE or state.get("skip_line"):
                        state.update(skip_line=True, gaps=True)
                        cursor = handle.tell()
                        continue
                    handle.seek(before)
                    break  # Retry this partial/budget boundary next pass.
                cursor = handle.tell()
                if state.pop("skip_line", False):
                    continue
                try:
                    # Avoid parsing potentially enormous tool results/prompts.
                    if (
                        b'"usage"' not in line
                        and b'"token_count"' not in line
                        and b'"turn_context"' not in line
                        and b"assistant" not in line
                    ):
                        continue
                    item = json.loads(line)
                    if isinstance(item, dict):
                        self.consume(key, tool, item, before, state)
                except (ValueError, TypeError, AttributeError):
                    state["gaps"] = True
            state.update(
                path=str(path),
                inode=stat.st_ino,
                offset=cursor,
                size=stat.st_size,
                mtime=stat.st_mtime_ns,
                fingerprint=fingerprint(handle, cursor),
                complete=cursor == stat.st_size and not state.get("gaps"),
                scanned_at=time.time(),
            )
        self.save(key, state)
        return consumed

    def summary(self, key):
        """A fresh dict per call; the queries run only when the file was scanned again."""
        state = self.state(key)
        memo = _summaries.get((self.path, key))
        if not state or not memo or memo[0] != state:
            memo = _summaries[self.path, key] = (state, self._summary(key, state))
        return dict(memo[1], models=list(memo[1]["models"]))

    def _summary(self, key, state):
        complete_sums = ",".join(
            f"CASE WHEN COUNT({f})=COUNT(*) THEN SUM({f}) END AS {f}" for f in FIELDS
        )
        series_sums = ",".join(
            f"CASE WHEN COUNT({f})=COUNT(*) THEN SUM({f}) END AS {f}" for f in FIELDS
        )
        series = [
            dict(r)
            for r in self.db.execute(
                f"SELECT day,model,COUNT(*) AS requests,"
                f"COUNT(*)-COUNT(total) AS missing_totals,{series_sums} "
                "FROM events WHERE key=? GROUP BY day,model",
                (key,),
            )
        ]
        total = dict(
            self.db.execute(
                f"SELECT COUNT(*) AS requests,COUNT(*)-COUNT(total) AS missing_totals,"
                f"{complete_sums} FROM events WHERE key=?",
                (key,),
            ).fetchone()
        )
        total.update(
            series=series,
            models=sorted({r["model"] for r in series}),
            model=state.get("model", ""),
            complete=bool(state.get("complete")) and not total["missing_totals"],
            indexed_bytes=state.get("offset", 0),
            source_bytes=state.get("size", 0),
            source="native events",
            scanned_at=state.get("scanned_at", 0),
            context_input=state.get("context_input"),
            context_window=state.get("context_window"),
            effort=state.get("effort", ""),
            provider=state.get("provider", ""),
        )
        return total


def is_subagent_transcript(row):
    """A Claude subagent file; it is its own token ledger, not the parent's."""
    return (
        row.get("tool") == "claude"
        and row.get("collection_source") in ("Lore", "Claude subagents")
        and "/subagents/" in str(row.get("source_path") or "")
    )


def enrich(rows, home, byte_budget=24 * 1024 * 1024, seconds=3):
    """Bounded per-pass backfill, newest sessions first; no Lore token guesses."""
    native = {}
    for row in rows:
        if row.get("collection_source") in (
            "Claude history",
            "Codex history",
            "Pi history",
        ) or is_subagent_transcript(row):
            native[row["key"]] = row
    deadline, consumed, pending, unavailable = time.monotonic() + seconds, 0, 0, 0
    bytes_read, group = 0, False
    with UsageIndex(config.CACHE / "session-usage.sqlite") as index:
        # Sessions first, subagent files after them, each group with its own budget.
        for key, row in sorted(
            native.items(),
            key=lambda kv: (not is_subagent_transcript(kv[1]), kv[1].get("updated_at", 0)),
            reverse=True,
        ):
            error = ""
            if is_subagent_transcript(row) != group:
                # Sessions and subagent files each get their own time and byte budget.
                bytes_read += consumed
                group, consumed, deadline = not group, 0, time.monotonic() + seconds
            if consumed < byte_budget and time.monotonic() < deadline:
                try:
                    consumed += index.scan_file(
                        key,
                        row["tool"],
                        row["source_path"],
                        min(8 * 1024 * 1024, byte_budget - consumed),
                        deadline,
                    )
                except (OSError, ValueError, sqlite3.Error) as exc:
                    error = type(exc).__name__
                    unavailable += 1
            usage = index.summary(key)
            usage["indexed_total"] = usage["total"]
            usage["total_source"] = "native events"
            if row.get("native_tokens") is not None:
                usage.update(total=row["native_tokens"], total_source="native session DB")
            if row.get("native_usage"):
                selected, source = reconcile_native(usage, row["native_usage"])
                usage.update(selected, total_source=source)
            usage["model"] = row.get("model") or usage["model"]
            usage["effort"] = row.get("reasoning_effort") or usage["effort"]
            if usage["model"] and usage["model"] not in usage["models"]:
                usage["models"].append(usage["model"])
                usage["models"].sort()
            if error:
                usage.update(complete=False, error=error)
            # File/database may have grown since its last bounded scan.
            state = index.state(key)
            try:
                stat = Path(row["source_path"]).stat()
                current = (
                    state.get("mtime") == stat.st_mtime_ns and state.get("offset") == stat.st_size
                )
            except OSError:
                current = False
            usage["complete"] = usage["complete"] and current
            pending += not usage["complete"]
            row["usage"] = usage
    return dict(
        name="Usage index",
        ok=True,
        count=len(native),
        pending=pending,
        unavailable=unavailable,
        bytes_read=bytes_read + consumed,
    )

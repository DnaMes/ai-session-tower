"""Is every AI session on this machine finished? A live probe, independent of the collector.

Every live session gets one status:

- working: ``busy`` (a turn or background subagents run), ``shell`` (turn over, a background shell
  runs), ``wakeup`` (idle, but a ScheduleWakeup or a recurring cron job is pending), ``unknown``
  (a live process whose state cannot be read; never reported as finished)
- stuck: ``waiting`` (a question or permission prompt is open), ``error`` (the last turn ended in
  an API error)
- finished: ``idle``

Claude Code's own registry gives the status; the transcript is read only for an idle session,
because the registry says "idle" after an API error and before a scheduled wakeup too.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
from pathlib import Path

from . import outcome, sources

GROUPS = {
    "busy": "working",
    "shell": "working",
    "wakeup": "working",
    "unknown": "working",
    "job": "working",
    "waiting": "stuck",
    "error": "stuck",
    "idle": "finished",
}
FINISHED, STUCK, WORKING = 0, 3, 4  # exit codes; 1 is an error and 2 a usage error
WAKEUP_GRACE = 120  # a wakeup fires late, never early
MAX_WAKEUP = 3600  # Claude Code clamps the delay
_transcripts: dict[Path, tuple] = {}


def _proc_stat(proc, pid):
    return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def ancestors(proc=Path("/proc"), pid=None):
    """This process and everything above it: the session that asks must not wait for itself."""
    pid, found = pid or os.getpid(), set()
    while pid > 1 and pid not in found:
        found.add(pid)
        try:
            pid = int(_proc_stat(proc, pid)[1])
        except (OSError, IndexError, ValueError):
            break
    return found


def read_transcript(path):
    """(API error kind or "", unix time of a pending wakeup, open recurring cron jobs)."""
    stat = path.stat()
    signature = (stat.st_mtime_ns, stat.st_size)
    if path in _transcripts and _transcripts[path][0] == signature:
        return _transcripts[path][1]
    error, wakeup, crons, calls = "", (0, 0), {}, {}
    with path.open("rb") as handle:
        for line in handle:
            if b'"type":"assistant"' not in line and b'"type":"user"' not in line:
                continue
            try:
                item = json.loads(line)
                if item.get("type") not in ("assistant", "user") or item.get("isSidechain"):
                    continue
                content = (item.get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue  # half-written last line
            error = str(item.get("error") or "unknown") if item.get("isApiErrorMessage") else ""
            at = sources.stamp(item.get("timestamp"))
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result" and not block.get("is_error"):
                    name, args = calls.pop(block.get("tool_use_id"), ("", {}))
                    answer = item.get("toolUseResult")
                    if name == "CronDelete":
                        crons.pop(args.get("id"), None)
                    elif name == "CronCreate" and isinstance(answer, dict):
                        crons[answer.get("id")] = at
                if block.get("type") != "tool_use":
                    continue
                name, args = block.get("name"), block.get("input")
                args = args if isinstance(args, dict) else {}
                if name == "ScheduleWakeup":
                    delay = args.get("delaySeconds")
                    delay = delay if isinstance(delay, int | float) else MAX_WAKEUP
                    due = 0 if args.get("stop") else at + min(MAX_WAKEUP, delay)
                    wakeup = (at, due)
                elif name == "CronDelete" or (
                    name == "CronCreate" and args.get("recurring") is not False
                ):
                    calls[block.get("id")] = (name, args)  # counts once it succeeded
    result = (error, wakeup, list(crons.values()))
    _transcripts[path] = (signature, result)
    return result


def claude_status(session, home, now):
    """(status, detail) for one entry of Claude Code's session registry."""
    status = session.get("status")
    if status == "waiting":
        return "waiting", str(session.get("waitingFor") or "")
    if status != "idle":
        return (status if status in ("busy", "shell") else "unknown"), ""
    files = list((home / ".claude/projects").glob(f"*/{session.get('sessionId')}.jsonl"))
    if not files:
        return "idle", ""  # no turn yet
    try:
        error, (asked, due), crons = read_transcript(max(files, key=lambda p: p.stat().st_mtime))
    except OSError:
        return "unknown", "transcript unreadable"
    started = (session.get("startedAt") or 0) / 1000  # timers die with the process that set them
    if asked >= started and due + WAKEUP_GRACE > now:
        return "wakeup", time.strftime("%H:%M:%S", time.localtime(due))
    if any(at >= started for at in crons):
        return "wakeup", "recurring cron job"
    return ("error", error) if error else ("idle", "")


def _headless(tool, args):
    if tool == "codex":
        return "exec" in args[1:]
    return "-p" in args[1:] or "--print" in args[1:]


def _codex_status(row, home):
    """Last turn of the rollout this process holds open; the row id is the native thread id."""
    if not row.get("identity_known"):
        return "unknown"
    found = list((home / ".codex/sessions").glob(f"*/*/*/*{row['id']}.jsonl"))
    if not found:
        return "unknown"
    try:
        with found[0].open("rb") as handle:
            handle.seek(max(0, found[0].stat().st_size - 131072))
            lines = handle.read().splitlines()
    except OSError:
        return "unknown"
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    raw = outcome.codex_tail([r for r in records if isinstance(r, dict)])["outcome_raw"]
    return {"midturn": "busy", "done": "idle", "aborted": "idle"}.get(raw, "unknown")


def probe(home=None, proc=Path("/proc"), exclude=(), jobs=None, now=None):
    """One row per live session (and per process whose command line matches `jobs`)."""
    home, now = Path(home or Path.home()), time.time() if now is None else now
    host, own, rows = socket.gethostname(), ancestors(proc), []
    registry = sources.claude_registry(home, proc)
    known = {s["pid"] for s in registry}
    for session in registry:
        status, detail = claude_status(session, home, now)
        try:
            args = (proc / str(session["pid"]) / "cmdline").read_bytes().decode(errors="replace")
        except OSError:
            continue  # gone since the listing
        if status == "idle" and _headless("claude", args.split("\0")):
            status = "busy"  # between turns: it exits by itself when the work is done
        since = (session.get("statusUpdatedAt") or 0) / 1000
        rows.append(
            dict(
                tool="claude",
                id=session.get("sessionId") or "",
                pid=session["pid"],
                name=sources.safe_summary(session.get("name"), 80),
                project=session.get("cwd") or "",
                status=status,
                detail=detail,
                seconds=round(now - since) if since else None,
            )
        )
    live = sources.process_rows(host, proc) + sources.file_live_rows(host, proc)
    for row in live:
        if row["pid"] in known:
            continue
        known.add(row["pid"])
        try:
            args = (proc / str(row["pid"]) / "cmdline").read_bytes().decode(errors="replace")
            if _headless(row["tool"], args.split("\0")):
                status = "busy"  # a headless run ends with its work
            else:
                status = _codex_status(row, home) if row["tool"] == "codex" else "unknown"
        except OSError:
            continue  # gone since the listing
        rows.append(
            dict(
                tool=row["tool"],
                id=row["id"],
                pid=row["pid"],
                name="",
                project=row["project"],
                status=status,
                detail="",
                seconds=None,
            )
        )
    if jobs:
        rows += [r for r in _job_rows(re.compile(jobs), proc) if r["pid"] not in known]
    result = []
    for row in rows:
        if row["pid"] in own or str(row["pid"]) in exclude or row["id"] in exclude:
            row["excluded"] = True
        result.append(dict(row, group=GROUPS[row["status"]]))
    return result


def _job_rows(pattern, proc):
    for path in proc.iterdir():
        if not path.name.isdigit():
            continue
        try:
            if path.stat().st_uid != os.getuid():
                continue
            args = (path / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if pattern.match(args):
            name = Path(args.split(" ")[0]).name  # arguments may hold secrets
            yield dict(
                tool="job",
                id="",
                pid=int(path.name),
                name=name,
                project="",
                status="job",
                detail="",
                seconds=None,
            )


def summary(rows):
    counted = [r for r in rows if not r.get("excluded")]
    counts = {g: sum(r["group"] == g for r in counted) for g in ("working", "stuck", "finished")}
    code = WORKING if counts["working"] else STUCK if counts["stuck"] else FINISHED
    state = {FINISHED: "finished", STUCK: "stuck", WORKING: "working"}[code]
    return dict(ok=True, state=state, finished=code == FINISHED, counts=counts, sessions=rows), code


def render(data):
    lines = [f"{data['state']}: " + ", ".join(f"{n} {g}" for g, n in data["counts"].items())]
    for r in data["sessions"]:
        note = " (not counted)" if r.get("excluded") else ""
        detail = f" [{r['detail']}]" if r["detail"] else ""
        label = r["name"] or r["id"] or r["project"]
        lines.append(f"  {r['status']:<8}{detail} {r['tool']} {r['pid']} {label}{note}")
    return "\n".join(lines)


def wait_idle(check, *, quiet, stuck, timeout, interval, clock=time.monotonic, sleep=time.sleep):
    """Poll `check` until everything stayed finished for `quiet` s, or only stuck ones for `stuck` s.

    Returns (last answer, exit code); at the timeout the code is WORKING whatever the last state.
    """
    begin, state, since = clock(), None, 0
    while True:
        data, code = check()
        now = clock()
        if code != state:
            state, since = code, now
        hold = {FINISHED: quiet, STUCK: stuck}.get(code)
        if hold is not None and now - since >= hold:
            return data, code
        if timeout and now - begin >= timeout:
            return dict(data, timed_out=True), WORKING
        sleep(interval)

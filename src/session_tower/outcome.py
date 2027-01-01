"""Derive outcome, summary and subtask counts for a session row; pure, stdlib only.

``outcome_raw`` is what the transcript or native store says about the last turn.
``finalize`` combines it with the live signals of the merged row into ``outcome``:
running, waiting, done, aborted, failed, idle or "" (unknown). It never writes
``state`` (the panel and ``retain_source`` own that) or ``task`` (the user's own mark).
"""

import json
import time

# Part of the metadata-cache signature: bump when a derived row field is added or changes.
SCHEMA = 8

# A "running" signal older than this belongs to a process that died mid-turn.
RUNNING_TTL = 600
# A live, busy session whose transcript has not grown for this long may be stuck (a long
# build also looks like this, so the panel says "Hängt?" with a question mark).
STUCK_AFTER = 900
# "shell": Claude's turn is over, but a background shell of it still runs.
LIVE_STATES = {
    "busy": "running",
    "running": "running",
    "shell": "running",
    "waiting": "waiting",
    "idle": "waiting",
}


def todo_counts(todos):
    """{total, done, cancelled} for a list of {status} items, or None when empty."""
    items = [t for t in todos or [] if isinstance(t, dict)]
    if not items:
        return None
    status = [str(t.get("status", "")).lower() for t in items]
    return dict(
        total=len(items),
        done=status.count("completed"),
        cancelled=status.count("cancelled"),
    )


def claude_tail(items):
    """Outcome, last assistant text and todo list from excerpt_records() items."""
    raw, summary, todos = "", "", None
    for item in items:
        kind = item.get("type")
        if kind == "assistant":
            stop = item.get("stop")
            raw = "done" if stop == "end_turn" else "midturn" if stop == "tool_use" else "aborted"
            if item.get("error"):
                raw = "failed"  # the turn ended in an API error
            if item.get("ask") and raw == "midturn":
                raw = "blocked"  # an unanswered question or plan approval waits for the user
            summary = item.get("text") or summary
            todos = item.get("todos") or todos
        elif kind == "user":
            text = item.get("message", {}).get("content", "").strip()
            if text.startswith("[Request interrupted"):
                raw = "aborted"
            elif raw == "blocked":
                raw = "midturn"  # the answer to the question or plan has arrived
            elif raw == "done" and text and not text.startswith("<"):
                raw = "midturn"  # a new prompt that no answer closed yet
    return dict(outcome_raw=raw, summary=summary, todos=todo_counts(todos))


def codex_tail(records):
    """Same for parsed Codex rollout records (event_msg and update_plan calls)."""
    raw, summary, plan = "", "", None
    for rec in records:
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if rec.get("type") == "event_msg":
            if kind == "task_started":
                raw = "midturn"
            elif kind == "task_complete":
                raw, summary = "done", payload.get("last_agent_message") or summary
            elif kind == "turn_aborted":
                raw = "aborted"
        elif kind == "function_call" and payload.get("name") == "update_plan":
            try:
                plan = json.loads(payload.get("arguments") or "{}").get("plan") or plan
            except (ValueError, AttributeError):
                pass
    return dict(outcome_raw=raw, summary=summary, todos=todo_counts(plan))


def finalize(row, now=None):
    """Set row["outcome"] from the merged live signals and the transcript's last turn."""
    now = time.time() if now is None else now
    state, raw = row.get("state"), row.get("outcome_raw", "")
    if row.get("live"):
        outcome = (
            "waiting"
            if raw == "blocked"
            else "failed"
            if raw == "failed" and state == "idle"
            else LIVE_STATES.get(
                state,
                "running" if raw in ("midturn", "running") else raw if raw == "waiting" else "",
            )
        )
    elif state in ("done", "completed"):
        outcome = "done"
    elif state in ("failed", "timeout"):
        outcome = "failed"
    elif raw in ("running", "waiting"):
        fresh = now - (row.get("updated_at") or 0) < RUNNING_TTL
        outcome = raw if fresh else "aborted"
    elif raw in ("midturn", "blocked"):
        # Old data: the session may well go on, nobody has looked.
        outcome = "" if row.get("stale") else "aborted"
    else:
        outcome = raw
    # A background shell writes nothing to the transcript, so silence says nothing there.
    if outcome == "running" and row.get("live") and row.get("updated_at") and state != "shell":
        # A session waiting for its background subagents is silent while their files grow.
        latest = max(row["updated_at"], (row.get("subagents") or {}).get("last_at") or 0)
        if now - latest > STUCK_AFTER:
            outcome = "stuck"
    row["outcome"] = outcome
    return row

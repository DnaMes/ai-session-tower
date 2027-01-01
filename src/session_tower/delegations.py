"""Join the delegate broker's call log onto the Claude sessions that spawned the calls.

Opt-in (`SESSION_TOWER_DELEGATE_LOG`): one JSON object per line with `claude_session`, `backend`,
`model`, `lane`, `role`, `duration_seconds`, `success`, `total_tokens`. Lines without a session id
cannot be attached and are skipped; the log is only read, never written.
"""

from __future__ import annotations

import json
from pathlib import Path

MAX_BACKENDS = 6


def load(path) -> dict[str, dict]:
    """Return {claude session id: summary}; a missing or unreadable log is an empty answer."""
    if not path:
        return {}
    groups: dict[str, dict] = {}
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                # Cheap prefilter: about two thirds of the lines carry no session id.
                if '"claude_session":""' in line or '"claude_session":null' in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                session = entry.get("claude_session") if isinstance(entry, dict) else None
                if not session or not isinstance(session, str) or entry.get("probe"):
                    continue
                _add(
                    groups.setdefault(session, {"runs": 0, "failed": 0, "seconds": 0, "by": {}}),
                    entry,
                )
    except OSError:
        return {}
    return {session: _summary(group) for session, group in groups.items()}


def _add(group, entry):
    group["runs"] += 1
    group["failed"] += entry.get("success") is False
    group["seconds"] += _number(entry.get("duration_seconds"))
    runner = str(entry.get("backend") or entry.get("provider") or "?").removeprefix("pinned ")
    key = (
        runner,
        str(entry.get("model") or ""),
        str(entry.get("lane") or ""),
        str(entry.get("role") or ""),
    )
    slot = group["by"].setdefault(key, {"runs": 0, "tokens": 0})
    slot["runs"] += 1
    slot["tokens"] += _number(entry.get("total_tokens"))


def _number(value):
    return value if isinstance(value, int | float) and not isinstance(value, bool) else 0


def _summary(group):
    ranked = sorted(group["by"].items(), key=lambda item: item[1]["runs"], reverse=True)
    return dict(
        runs=group["runs"],
        failed=group["failed"],
        seconds=round(group["seconds"]),
        backends=[
            dict(backend=runner, model=model, lane=lane, role=role, **slot)
            for (runner, model, lane, role), slot in ranked[:MAX_BACKENDS]
        ],
    )


def attach(rows, summaries):
    """Copy the matching summary onto each Claude session row (subagent rows have none)."""
    if not summaries:
        return rows
    for row in rows:
        if row.get("tool") == "claude" and row.get("id") in summaries:
            row["delegations"] = summaries[row["id"]]
    return rows

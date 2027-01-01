"""Paths and opt-in switches; everything is overridable through SESSION_TOWER_* variables."""

from __future__ import annotations

import json
import os
from pathlib import Path

APP = "session-tower"


def _xdg(name: str, fallback: str) -> Path:
    return Path(os.environ.get(name) or Path.home() / fallback)


STATE = Path(os.environ.get("SESSION_TOWER_STATE") or _xdg("XDG_STATE_HOME", ".local/state") / APP)
CACHE = Path(os.environ.get("SESSION_TOWER_CACHE") or _xdg("XDG_CACHE_HOME", ".cache") / APP)
# Opt-in sources: unset means off.
JOBS_DIR = os.environ.get("SESSION_TOWER_JOBS_DIR")  # directory of *.log (+ *.status) worker runs
HERMES_HOST = os.environ.get("SESSION_TOWER_HERMES_HOST")  # ssh alias of a remote Hermes host
WATCHLIST_FILE = os.environ.get(
    "SESSION_TOWER_WATCHLIST"
)  # JSON list of {"id", "name"} GitHub repos
MAILBOX_DB = os.environ.get("SESSION_TOWER_MAILBOX")  # SQLite handoff mailbox, read-only
# JSONL call log of a delegate broker; joined onto Claude sessions by `claude_session`.
DELEGATE_LOG = os.environ.get("SESSION_TOWER_DELEGATE_LOG")
# Desktop hooks; the defaults work on any freedesktop system.
TERMINAL = os.environ.get("SESSION_TOWER_TERMINAL", "xdg-terminal-exec")
TERMINAL_ARGS = os.environ.get("SESSION_TOWER_TERMINAL_ARGS", "")
NOTES_URL = os.environ.get("SESSION_TOWER_NOTES_URL")  # opened by the "chronik" action
# Librarian LLM backend; opt-in, unset means off. The key itself is never stored here:
# LLM_KEY_ENV names the environment variable that holds it.
LLM = os.environ.get("SESSION_TOWER_LLM")  # "openai:<base_url>" or "command:<argv>"
LLM_MODEL = os.environ.get("SESSION_TOWER_LLM_MODEL", "")
LLM_KEY_ENV = os.environ.get("SESSION_TOWER_LLM_KEY_ENV")
LLM_ALLOW_REMOTE = os.environ.get("SESSION_TOWER_LLM_ALLOW_REMOTE") == "1"
LLM_EXCLUDE = tuple(p for p in os.environ.get("SESSION_TOWER_LLM_EXCLUDE", "").split(",") if p)


def _json_object_env(name: str) -> tuple[dict | None, bool]:
    """Return (object, invalid): a set but unusable value is flagged, never echoed."""
    raw = os.environ.get(name)
    if not raw:
        return None, False
    try:
        value = json.loads(raw)
    except ValueError:
        return None, True
    return (value, False) if isinstance(value, dict) else (None, True)


# JSON object merged into the openai: request body (e.g. OpenRouter routing options).
LLM_EXTRA, LLM_EXTRA_INVALID = _json_object_env("SESSION_TOWER_LLM_EXTRA")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


LLM_DAILY_MAX = _int_env("SESSION_TOWER_LLM_DAILY_MAX", 200)

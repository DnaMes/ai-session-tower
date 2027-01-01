"""Optional handoff-mailbox adapter.

The overview can show results that agents left in a SQLite mailbox.  Without
``SESSION_TOWER_MAILBOX`` (or an installation providing ``task_protocol``) the
stream is simply empty and the rest of the tower works unchanged.
"""

from __future__ import annotations

from .config import MAILBOX_DB

try:  # envelope format of the mailbox tool; absent elsewhere
    from task_protocol import decode_message  # type: ignore[import-not-found]
except ImportError:

    def decode_message(body: str) -> dict:
        raise ValueError("no task_protocol available")


def default_mailbox_path() -> str | None:
    return MAILBOX_DB

# Changelog

## [1.4.2] - 2027-01-02

### Fixed

- Keys act only on a session that is on screen. Before, a session hidden by a tab, filter or search stayed selected and
  could be deleted unseen; a first `d` now also expires after five seconds.
- `install.sh` refuses to replace programs and units of others and keeps edited units as `<unit>.~1~`.
- A remote LLM endpoint needs `https://`.
- `status` prints no control characters from session names.
- Calls of the panel have a time limit, so a program that hangs no longer blocks the panel until the shell restarts.

### Changed

- The closed panel reads only running and recent sessions (`list --brief`) instead of every session once a minute, which made the
  shell stutter with thousands of sessions.
- The librarian labels sessions you started before script runs, and ends a run at the first "too many requests" answer.

## [1.4.1] - 2027-01-01

- Panel: the accent colours are back on Qt 6.12, which has a `Color` type of its own and hid the one of Omarchy.

## [1.4.0] - 2027-01-01

First public release.

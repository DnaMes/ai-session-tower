<p align="center">
  <a href="https://erdlabs.com/en/session-tower/"><img src="docs/icon.png" width="120" alt=""></a>
</p>

<h1 align="center">session-tower</h1>

Find, preview and resume every AI coding session on your machine, whichever tool started it: Claude Code,
Codex, Cursor, Antigravity, Pi/omp, Hermes and Herdr.

[Product page](https://erdlabs.com/en/session-tower/) · [Produktseite auf Deutsch](https://erdlabs.com/session-tower/) · [Releases](https://github.com/DnaMes/ai-session-tower/releases)

![The panel: sessions by day](preview.png)
![Search: why a session matched](docs/search.png)
![Preview: request and last messages](docs/preview.png)

- **Search by what it was about.** Type a whole sentence; words match in any order, filler words are ignored.
- **Yours first.** Runs started by scripts and other agents (`codex exec`, `claude -p`, `cursor-agent`, cron) are
  hidden until you ask for them.
- **Preview** the first request and the last messages, then **resume** in a terminal or jump to the open window. If the
  folder is gone (a deleted worktree), the session resumes in the nearest folder that is left.
- **Status** of each session (working, waiting for you, done, failed), subagents folded under their session, tokens.
- **Local.** Python standard library only, no account, no telemetry. Three optional features use the network, all off by
  default: an LLM that labels sessions, a GitHub release watch, and reading a remote Hermes over ssh. To see which
  Claude sessions are live it runs `claude agents --json`, which is Anthropic's program with its own network use.

## Install

### Omarchy (bar widget and panel)

```bash
omarchy plugin add https://github.com/DnaMes/ai-session-tower.git --enable
```

Click the widget, or bind a key to `omarchy-shell dnames.sessions toggle`. Nothing else is needed: the panel brings the
engine along and collects by itself. The interface is English or German and follows the Omarchy language; `omarchy-shell dnames.sessions language de` pins one.

| Key | What it does |
|---|---|
| `/` | search; `Enter` or `↓` goes to the hits, `Esc` clears |
| `↑` `↓`, `g` `G` | move, first/last |
| `Enter` | resume, or focus the window of a live session |
| `p` / `P` | preview / whole conversation in a terminal |
| `a` | mine, automated, all |
| `w` / `c` | choose a project / only the project of this session |
| `f` / `t` | cycle status / sort order |
| `←` `→` | tool (in the preview: other session) |
| `x` / `z` | unfold subagents / fold all |
| `m` `s` `e` `n` | mark open, later, done; rename |
| `y` / `d` `d` | copy the session ID / delete the transcript |

Needs Omarchy 4.6 or newer and Python 3.11 or newer. It also calls `xdg-terminal-exec` (resume), `xdg-open` (project folder, notes), `less`, `wl-copy`,
`notify-send`, `hyprctl` and `git` (main repository of a worktree), all part of Omarchy, and `claude agents --json` and `herdr`
if you have them installed.
While the plugin is enabled it also scans in the background, with the panel closed; disable the plugin to stop that. A desktop notification tells you when a session waits for you; `session-tower setting notify
--value off` stops that.

### Any Linux terminal

```bash
uv tool install git+https://github.com/DnaMes/ai-session-tower      # or: pipx install git+...
session-tower collect                                            # scan once
session-tower search -- "the session where we fixed the login"
session-tower show '<key>'
session-tower status                                             # is every session finished?
```

Everything prints JSON, so it fits any launcher or status bar. `./install.sh --service` from a checkout keeps the
data fresh with a systemd user unit. Focusing the window of a live session needs Hyprland; macOS is untested.

### Claude Code

`plugin/` holds a skill and a `/sessions` command, so Claude can find and read your earlier sessions. Put the CLI on
your `PATH` (above), then try it from a checkout with `claude --plugin-dir ./plugin`. What Claude reads that way goes to
Anthropic like any other text in a conversation.

## Where it reads

Read-only: `~/.claude`, `~/.codex`, `~/.pi` and `~/.omp`, `~/.config/Cursor`, `~/.config/cursor`, the Antigravity
summary databases and `~/.hermes`. To find running sessions it looks at your own processes in `/proc`. Its own data lives in `~/.local/state/session-tower` and
`~/.cache/session-tower`. Deleting a session is the one action that touches a tool's data; it asks twice and
only works inside that tool's session folder. A Lore/annuli archive keeps its
own copy, which is hidden here from then on.

Full-text search over whole conversations needs an index at `~/.lore/index_v2.sqlite` (Lore/annuli). Without it the
search covers titles, first requests, last answers, projects, branches and labels.

## Not tested yet

Made and used on one Omarchy laptop, mostly with Claude Code, Codex and omp. Not tested: resuming in the original Pi,
several monitors (each bar may send its own notification), other desktops than Hyprland, and macOS. Reports are welcome.

## Options

Set these where the panel and the collector see them, for example in `~/.config/environment.d/session-tower.conf`.

| Variable | Effect (unset: off, or the value in brackets) |
|---|---|
| `SESSION_TOWER_TERMINAL`, `SESSION_TOWER_TERMINAL_ARGS` | terminal for resume (`xdg-terminal-exec`) |
| `SESSION_TOWER_HERMES_HOST` | ssh alias of a remote Hermes host |
| `SESSION_TOWER_WATCHLIST` | JSON list of `{"id", "name"}` GitHub repositories for the release watch |
| `SESSION_TOWER_NOTES_URL` | URL behind the notes button |
| `SESSION_TOWER_LLM`, `_MODEL`, `_KEY_ENV`, `_ALLOW_REMOTE`, `_DAILY_MAX`, `_EXCLUDE` | LLM that gives idle sessions a title, topic and tags: `openai:<base url>` or `command:<argv>`; another machine needs `https://` and `_ALLOW_REMOTE=1`. Excerpts are redacted on a best-effort basis and sent to that backend only. Choose a `command:` without tools: old sessions can contain text that tries to give it orders |
| `SESSION_TOWER_LLM_EXTRA` | JSON object merged into the `openai:` request |
| `SESSION_TOWER_STATE`, `SESSION_TOWER_CACHE` | where its own data lives (XDG folders) |
| `SESSION_TOWER_JOBS_DIR`, `SESSION_TOWER_MAILBOX`, `SESSION_TOWER_DELEGATE_LOG` | extra sources for people who run their own agent workers; see `src/session_tower/config.py` |

An executable `~/.config/session-tower/resume-wrapper` gets the resume command as arguments, for example to load API keys.

## Remove

```bash
omarchy plugin remove dnames.sessions                  # the panel
uv tool uninstall session-tower                        # the CLI, if installed that way
# only after ./install.sh, which refuses to replace files of other programs; --service adds the units:
systemctl --user disable --now session-tower.service session-tower-{librarian,research}.timer
rm ~/.config/systemd/user/session-tower{,-librarian,-research}.service ~/.config/systemd/user/session-tower-{librarian,research}.timer
rm ~/.local/bin/session-tower
# its own data; ~/.config/session-tower holds only what you put there:
rm -r ~/.local/state/session-tower ~/.cache/session-tower
```

Your sessions stay untouched.

## Development

```bash
PYTHONPATH=src python3 -m pytest -q tests
```

This repository is published from a private one, release by release. Issues and pull requests are welcome; accepted
changes arrive with the next release.

## License

MIT. The panel's look derives from [sid.sessions](https://github.com/Sudhanshugtm/omarchy-session-browser) (MIT, see
`frontends/omarchy/LICENSE.sid-sessions`). Product names and logos belong to their owners.

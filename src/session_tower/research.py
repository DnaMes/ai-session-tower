"""Unauthenticated, read-only release/commit watch for session-dashboard projects."""

import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config

CACHE = config.CACHE / "session-research.json"
API = "https://api.github.com/repos/"


def _watchlist():
    """Repos to watch; empty unless SESSION_TOWER_WATCHLIST points at a JSON list."""
    if not config.WATCHLIST_FILE:
        return ()
    try:
        return tuple(json.loads(Path(config.WATCHLIST_FILE).read_text()))
    except (OSError, ValueError):
        return ()


WATCHLIST = _watchlist()


MAX_REPLY = 4 * 1024 * 1024


def _json(url, opener=urllib.request.urlopen):
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "session-tower/1"},
    )
    with opener(request, timeout=8) as response:
        raw = response.read(MAX_REPLY + 1)
    if len(raw) > MAX_REPLY:
        raise ValueError("reply too large")
    return json.loads(raw.decode("utf-8"))


def check_repo(repo, opener=urllib.request.urlopen):
    """Fetch only public release/commit metadata; never fetch issue or prompt text."""
    base = API + repo["id"]
    try:
        release = _json(base + "/releases/latest", opener)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        release = {}
    commit = _json(base + "/commits?per_page=1", opener)[0]
    return dict(
        id=repo["id"],
        name=repo["name"],
        status="ok",
        release=dict(
            tag=release.get("tag_name", ""),
            published_at=release.get("published_at", ""),
            url=release.get("html_url", ""),
        ),
        commit=dict(
            sha=commit.get("sha", "")[:12],
            date=((commit.get("commit") or {}).get("author") or {}).get("date", ""),
            url=commit.get("html_url", ""),
        ),
    )


def load(path=CACHE):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) and isinstance(data.get("repos"), list) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".research-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def check_all(path=CACHE, repos=WATCHLIST, opener=urllib.request.urlopen, now=None):
    previous = load(path)
    results = []
    changed = False
    for repo in repos:
        try:
            result = check_repo(repo, opener=opener)
            old = next(
                (item for item in previous.get("repos", []) if item.get("id") == repo["id"]), {}
            )
            result["changed"] = bool(old) and (
                old.get("release") != result.get("release")
                or old.get("commit") != result.get("commit")
            )
            changed = changed or result["changed"] or not old
        except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
            result = dict(
                id=repo["id"], name=repo["name"], status="error", error=type(exc).__name__
            )
            changed = changed or not any(
                item.get("id") == repo["id"] for item in previous.get("repos", [])
            )
        results.append(result)
    data = dict(checked_at=now if now is not None else time.time(), changed=changed, repos=results)
    _write(path, data)
    return data

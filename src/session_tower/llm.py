"""One completion call over an OpenAI-compatible endpoint or an external command."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from . import config

SYSTEM = "You label coding-session metadata. Answer with the requested JSON only."
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_RESPONSE = 256 * 1024


class LLMError(Exception):
    """One request failed: bad status, timeout, unusable or oversized reply."""


class LLMBusy(LLMError):
    """The backend refuses more requests for now (HTTP 429)."""


class LLMUnavailable(LLMError):
    """The backend is missing, misconfigured or unreachable: no request can succeed."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LLMError(f"openai backend redirected ({code}); redirects are refused")


# No proxies and no redirects: the key and the prompt go to the configured URL only.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def is_local(spec: str) -> bool:
    if spec.startswith("command:"):
        return True
    if spec.startswith("openai:"):
        url = spec[len("openai:") :]
        # Parsers disagree on userinfo, backslashes and control characters; refuse them all.
        if "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
            return False
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return False
        return "@" not in parts.netloc and parts.hostname in LOOPBACK
    return False


def _reason(reply) -> str:
    """Error code of a reply with status 200; its text could quote the prompt and stays out."""
    for name, field in (("error", "code"), ("base_resp", "status_code")):
        detail = reply.get(name)
        code = detail.get(field) if isinstance(detail, dict) else None
        if isinstance(code, int) or (isinstance(code, str) and re.fullmatch(r"[\w.-]{1,40}", code)):
            return f" (code {code})"
    return ""


def _openai(base_url, prompt, model, opener, timeout):
    # A broken extra may carry a privacy option (provider routing): fail closed, never send without it.
    if config.LLM_EXTRA_INVALID:
        raise LLMUnavailable("SESSION_TOWER_LLM_EXTRA is not a JSON object")
    headers = {"Content-Type": "application/json", "User-Agent": "session-tower/1"}
    if config.LLM_KEY_ENV:
        key = os.environ.get(config.LLM_KEY_ENV)
        if not key:
            raise LLMUnavailable(f"environment variable {config.LLM_KEY_ENV} is not set")
        headers["Authorization"] = f"Bearer {key}"
    body = dict(
        model=model if model is not None else config.LLM_MODEL,
        temperature=0,
    )
    body.update(config.LLM_EXTRA or {})
    body.pop("stream", None)  # the reply is read in one piece
    body.update(
        messages=[dict(role="system", content=SYSTEM), dict(role="user", content=prompt)],
        max_tokens=1500,  # reasoning models spend part of it before the JSON answer
    )
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with (opener or _OPENER.open)(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise LLMError("openai backend reply too large")
            reply = json.loads(raw.decode("utf-8"))
            if isinstance(reply, dict) and not reply.get("choices"):
                raise LLMError(f"openai backend gave no answer{_reason(reply)}")
            content = reply["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise LLMBusy("openai backend failed: HTTP 429") from None
        raise LLMError(f"openai backend failed: HTTP {exc.code}") from None
    except (urllib.error.URLError, ConnectionError) as exc:
        raise LLMUnavailable(f"openai backend unreachable: {type(exc).__name__}") from None
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:  # e.g. timeout
        raise LLMError(f"openai backend failed: {type(exc).__name__}") from None
    if not isinstance(content, str):
        raise LLMError("openai backend returned no text")
    return content


def _command(argv_text, prompt, runner, timeout):
    try:
        argv = shlex.split(argv_text)
    except ValueError as exc:
        raise LLMUnavailable(f"bad command: {exc}") from None
    if not argv:
        raise LLMUnavailable("empty command")
    try:
        done = runner(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.SubprocessError as exc:  # includes TimeoutExpired
        raise LLMError(f"command failed: {type(exc).__name__}") from None
    except OSError as exc:  # not found, not executable
        raise LLMUnavailable(f"command failed: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise LLMError(f"command exited {done.returncode}")
    # ponytail: size is checked after the read; a bounded Popen stream is not worth it for a local CLI.
    if len(done.stdout) > MAX_RESPONSE:
        raise LLMError("command output too large")
    return done.stdout


def complete(
    prompt,
    *,
    spec=None,
    model=None,
    runner=subprocess.run,
    opener=None,
    timeout=120,
):
    spec = spec or config.LLM
    if not spec:
        raise LLMUnavailable("no LLM backend configured")
    if spec.startswith("command:"):
        return _command(spec[len("command:") :], prompt, runner, timeout)
    if spec.startswith("openai:"):
        if not is_local(spec) and not config.LLM_ALLOW_REMOTE:
            raise LLMUnavailable(
                "remote LLM endpoint refused: set SESSION_TOWER_LLM_ALLOW_REMOTE=1"
            )
        if not is_local(spec) and not spec.lower().startswith("openai:https://"):
            raise LLMUnavailable("remote LLM endpoint refused: use https://")
        return _openai(spec[len("openai:") :], prompt, model, opener, timeout)
    raise LLMUnavailable("unknown LLM backend; use openai:<base_url> or command:<argv>")

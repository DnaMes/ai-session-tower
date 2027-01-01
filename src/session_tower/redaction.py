"""Output redaction shared by harness controllers.

Masks an optional prompt, PEM blocks, bearer/basic credentials, URL
credentials, secret-looking assignments and JSON fields, and well-known
provider token shapes, then caps the text at ``MAX_OUTPUT`` characters.
"""

from __future__ import annotations

import re

MAX_OUTPUT = 32 * 1024
_SENSITIVE = re.compile(
    r"(?i)\b(token|secret|api[_-]?key|cookie|password)\b(\s*[:=]\s*|\s+)[^\r\n]+"
)
_BEARER = re.compile(r"(?im)(\b(?:authorization\s*:\s*)?bearer\s+)[^\r\n]+")
_BASIC = re.compile(r"(?im)(\bauthorization\s*:\s*basic\s+)[^\r\n]+")
_ASSIGNMENT = re.compile(
    r"(?im)(\b[A-Za-z_][A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|API[_-]?KEY|PASSWORD|"
    r"PRIVATE[_-]?KEY|PAT)\b\s*=\s*)[^\r\n]+"
)
_JSON_SECRET = re.compile(
    r"""(?i)(["']?(?:token|secret|api[_-]?key|password|private[_-]?key|access|refresh|auth|authorization|credentials)["']?\s*:\s*)(["']?)([^"'\s,}\]]+)"""
)
_URL_CREDENTIAL = re.compile(r"(?i)(://[^/\s:@]+:)[^@\s]+(@)")
_PEM = re.compile(r"(?is)-----BEGIN [^-]+-----.*?(?:-----END [^-]+-----|$)")
_TOKEN_SHAPES = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]+|sk_live_[a-z0-9_-]+|gh[pousr]_?[a-z0-9_]+|"
    r"github_pat_[a-z0-9_]+|glpat-[a-z0-9_-]+|hf_[a-z0-9_-]+|npm_[a-z0-9_-]+|"
    r"pypi-[a-z0-9_-]+|xox[baprs]-[a-z0-9-]+|xapp-[a-z0-9-]+|AIza[a-z0-9_-]+|"
    r"ya29\.[a-z0-9._-]+|AKIA[0-9A-Z]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+)\b"
)


def mask_credentials(text: str) -> str:
    """Mask only unmistakable credentials: a title like "password reset" must stay readable."""
    text = _URL_CREDENTIAL.sub(r"\1[redacted]\2", text)
    text = _ASSIGNMENT.sub(r"\1[redacted]", text)
    return _TOKEN_SHAPES.sub(lambda m: "[redacted]" if len(m[0]) >= 16 else m[0], text)


def _decode_output(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if value is None:
        return ""
    return str(value)


def redact(value: object, prompt: str = "") -> str:
    """Mask the prompt and common credential shapes; cap the result length."""

    text = _decode_output(value)
    if prompt:
        text = text.replace(prompt, "[prompt redacted]")
    text = _PEM.sub("[redacted]", text)
    text = _BEARER.sub(r"\1[redacted]", text)
    text = _BASIC.sub(r"\1[redacted]", text)
    text = _URL_CREDENTIAL.sub(r"\1[redacted]\2", text)
    text = _ASSIGNMENT.sub(r"\1[redacted]", text)
    text = _JSON_SECRET.sub(r"\1\2[redacted]", text)
    text = _TOKEN_SHAPES.sub("[redacted]", text)
    return _SENSITIVE.sub(lambda match: match.group(1) + match.group(2) + "[redacted]", text)[
        :MAX_OUTPUT
    ]

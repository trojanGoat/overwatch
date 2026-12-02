"""Scrub secrets and personal identifiers from any text before it is stored.

Every event goes through `scrub()` in store.event, so no code path, current or
future, can write an API key, password or email address to the database or the
backup, even by accident. Input is text overwatch chose to keep (prompts, commit
subjects, control labels, field values); this is the safety net under that.

    [secret]  keys, tokens, passwords, private keys, credentials in URLs
    [email]   email addresses

Patterns are deliberately broad: a false positive costs a word in a log, a miss
leaks a credential.
"""
from __future__ import annotations

import re

_SECRET = [re.compile(p, re.I) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\b(sk|pk|rk)-[a-z0-9_-]{16,}",                       # Anthropic / OpenAI / Stripe style
    r"\b(ghp|gho|ghu|ghs|ghr)_[a-z0-9]{20,}",                # GitHub tokens
    r"\bgithub_pat_[a-z0-9_]{20,}",
    r"\bglpat-[a-z0-9_-]{20,}",                             # GitLab
    r"\bxox[abposr]-[a-z0-9-]{10,}",                        # Slack
    r"\b(AKIA|ASIA)[A-Z0-9]{16}\b",                         # AWS access key id
    r"\bAIza[0-9a-z_-]{35}\b",                              # Google API key
    r"\bya29\.[0-9a-z_-]{20,}",                             # Google OAuth token
    r"\beyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}",  # JWT
    r"\b(bearer|basic|token)\s+[a-z0-9._~+/=-]{12,}",       # Authorization header values
    r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)",                       # user:password@ in URLs
    # name=value / name: value where the name says it's secret
    r"(?<![a-z])(pass(word|wd|phrase)?|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
    r"private[_-]?key|client[_-]?secret|auth|session[_-]?id|cookie)[\"']?\s*[:=]\s*[\"']?[^\s\"',;&]{4,}",
    r"\b[a-f0-9]{40,}\b",                                    # long hex (keys, hashes of secrets)
    r"\b[a-z0-9+/_-]{48,}={0,2}(?![a-z0-9])",                # long base64-ish blobs
)]
_EMAIL = re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
_KEEP_NAME = re.compile(r"^(pass(word|wd|phrase)?|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
                        r"private[_-]?key|client[_-]?secret|auth|session[_-]?id|cookie)", re.I)


def text(s: str) -> str:
    if not s or not isinstance(s, str):
        return s
    for rx in _SECRET:
        def sub(m: re.Match) -> str:
            name = _KEEP_NAME.match(m.group(0))
            return (m.group(0)[:name.end()] + "=[secret]") if name else "[secret]"
        s = rx.sub(sub, s)
    return _EMAIL.sub("[email]", s)


def scrub(obj, _depth: int = 0):
    """A copy of obj (dict / list / str / number) with every string passed through text()."""
    if _depth > 6:
        return None
    if isinstance(obj, str):
        return text(obj)
    if isinstance(obj, dict):
        return {k: scrub(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(v, _depth + 1) for v in obj]
    return obj

"""Transient infrastructure errors raised at the ``gh`` / ``git`` boundary.

A network blip, a GitHub 5xx, a rate limit or a hung subprocess says nothing
about the PR or issue being processed, so it must not burn the item's retry
budget. ``gh.py`` and ``git.py`` convert such failures to
:class:`TransientInfraError`; ``swarm.DEFERRED_ERRORS`` includes it, so the
item is recorded as ``deferred`` (and gets the deferred backoff) instead of
``failed``.

Deliberately NOT transient: a commit that cannot be found, a 404/410/422, an
authentication/permission refusal, a validation error, an outbound-gate
block. Those are about the item (or the operator's config) and retrying them
unchanged would never help.
"""
from __future__ import annotations

import re


class TransientInfraError(RuntimeError):
    """A network/GitHub/git transport failure or timeout. Recorded as
    ``deferred``, never ``failed``."""


_TRANSIENT_RE = re.compile(
    r"rate limit|HTTP 429|HTTP 5\d\d|\b50[0-9]\b|bad gateway|service unavailable|"
    r"gateway time-?out|timed? ?out|timeout|connection (reset|refused|closed)|"
    r"reset by peer|could not resolve host|temporary failure|"
    r"network is unreachable|unable to access|early eof|the remote end hung up|"
    r"rpc failed|tls|ssl|i/o error|broken pipe|try again|"
    r"could not read from remote|unexpected disconnect|econnreset|"
    r"dial tcp|no route to host", re.IGNORECASE)

_PERMANENT_RE = re.compile(
    r"HTTP 40[0134]\b|HTTP 410\b|HTTP 422\b|\bnot found\b|could not resolve to|"
    r"couldn'?t find remote ref|unadvertised object|invalid refspec|"
    r"permission denied|authentication failed|bad credentials|"
    r"requires authentication|must have push access|not accessible|"
    r"repository not found|gh auth login|is not a git repository|"
    r"already exists|invalid (argument|value|json)|unknown (flag|command)",
    re.IGNORECASE)


def is_transient_stderr(stderr: str | bytes | None) -> bool:
    """True if a failed ``gh``/``git`` network command's stderr looks like a
    transport problem. Known-permanent signatures lose to nothing but an
    explicit transient one (a 403 that says "rate limit" is transient);
    unrecognised failures of a network operation default to transient, since
    the observed failures carried no stable wording."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="ignore")
    text = (stderr or "")[-4000:]
    if _TRANSIENT_RE.search(text):
        return True
    return not _PERMANENT_RE.search(text)

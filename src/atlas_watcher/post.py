"""Single funnel for posting comments — outbound gate, then signature.

Every comment passes through :func:`_post`, which (1) refuses bodies that
contain a credential, (2) signs, and (3) enforces GitHub's length limit.
Nothing else in the codebase may call ``gh ... comment``.

A refused body raises :class:`OutboundBlockedError`. That is deliberately an
ordinary exception: ``pr.process`` / ``issue.process`` record it as a
``failed`` ledger row, so it is visible in the audit log and bounded by
``MAX_RETRIES`` rather than silently dropped or retried forever.
"""
from __future__ import annotations

import os
import re
import json
from pathlib import Path

from . import gh
from .log import log
from .scrub import sign_comment

# GitHub rejects comment bodies over 65,536 characters. Stay well below it
# so the signature, banner and any multi-byte accounting differences fit.
MAX_COMMENT_CHARS = 60_000
TRUNCATION_NOTE = "_(This comment was shortened to fit the length limit.)_"


class OutboundBlockedError(RuntimeError):
    """The outbound gate refused to post. The message never echoes the secret."""


# --- Secret scan -----------------------------------------------------------
# (label, compiled pattern). Labels are reported; matched text never is.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    # sk-..., sk-or-v1-..., sk-ant-api03-..., sk-proj-... : the tail must
    # contain a digit, which real keys do and English hyphenations do not.
    ("API key (sk-)", re.compile(r"\bsk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}")),
    ("API key (xai-)", re.compile(r"\bxai-(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{20,}")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    # A PEM header only counts when key-like base64 follows it; a review that
    # merely names the header line still posts.
    ("private key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[ \t]*\r?\n?"
        r"[A-Za-z0-9+/=: \t\r\n-]{40,}")),
    ("bearer token", re.compile(
        r"\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)),
]
# Obvious placeholders are not secrets ("sk-xxxxxxxx...", AWS's documented
# AKIA...EXAMPLE, "Bearer YOUR_TOKEN_HERE").
_PLACEHOLDER_RE = re.compile(
    r"example|your|placeholder|redacted|dummy|fake|sample|changeme|"
    r"token_here|xxxx|\*{3,}|\.{3,}|<[^>]*>", re.IGNORECASE)

_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
MIN_ENV_SECRET_LEN = 12


def _looks_placeholder(s: str) -> bool:
    return bool(_PLACEHOLDER_RE.search(s)) or len(set(s)) <= 3


def find_secrets(body: str, environ: dict[str, str] | None = None) -> list[str]:
    """Return human-readable labels for every secret found (never the value)."""
    hits: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(body):
            if not _looks_placeholder(m.group(0)):
                hits.append(label)
                break
    env = os.environ if environ is None else environ
    for name, value in env.items():
        if (len(value) >= MIN_ENV_SECRET_LEN
                and _SECRET_NAME_RE.search(name)
                and not value.startswith("/")       # a path, not a secret
                and value in body):
            hits.append(f"value of environment variable {name}")
    return hits


def check_outbound(body: str) -> None:
    hits = find_secrets(body)
    if hits:
        raise OutboundBlockedError(
            "refusing to post: body appears to contain a credential ("
            + "; ".join(sorted(set(hits))) + ")"
        )


# --- Length cap ------------------------------------------------------------
def fit_to_limit(body: str, limit: int = MAX_COMMENT_CHARS) -> str:
    """Return ``sign_comment(body)``, truncating the body at a line boundary
    when the signed result would exceed ``limit`` characters."""
    signed = sign_comment(body)
    if len(signed) <= limit:
        return signed
    overhead = len(sign_comment("")) + len(TRUNCATION_NOTE) + 8  # fence close, gaps
    budget = max(limit - overhead, 0)
    cut = body[:budget]
    nl = cut.rfind("\n")
    if nl > 0:
        cut = cut[:nl]
    cut = cut.rstrip()
    # Do not leave a code fence open.
    if sum(1 for ln in cut.splitlines() if ln.lstrip().startswith(("```", "~~~"))) % 2:
        cut += "\n```"
    return sign_comment(f"{cut}\n\n{TRUNCATION_NOTE}")


# --- Idempotency marker ---------------------------------------------------
def marker(kind: str, number: int, key: str) -> str:
    """Hidden HTML comment appended to every posted body. It carries only the
    item's kind, number and idempotency key (head SHA / comment-count
    snapshot): enough to recognise our own earlier post, nothing about who or
    what produced it."""
    key = re.sub(r"[^A-Za-z0-9:._-]", "", key)
    return f"<!-- review-id:{kind}:{number}:{key} -->"


def recorded_url(posted: Path) -> str | None:
    """Comment URL an earlier attempt recorded in ``posted.json``, if any."""
    try:
        data = json.loads(posted.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("dry_run") is True:
        return None
    url = data.get("comment_url")
    return url if isinstance(url, str) and url else None


def find_existing(repo: str, kind: str, number: int, key: str) -> str | None:
    """URL of a comment THIS bot already posted for (kind, number, key), read
    fresh from GitHub, or None. Authorship, signature and marker must all
    match, so a quoted marker in someone else's comment does not count.
    A failed lookup raises: posting blind could duplicate."""
    want = marker(kind, number, key)
    for c in gh.list_comments(repo, kind, number):  # type: ignore[arg-type]
        if want in (c.get("body") or "") and gh.is_bot_comment(c):
            return c.get("url") or c.get("id") or "(existing comment)"
    return None


def _post(repo: str, kind: str, number: int, body_path: Path, key: str) -> str:
    body = body_path.read_text(encoding="utf-8")
    check_outbound(body)
    existing = find_existing(repo, kind, number, key)
    if existing:
        log(f"{repo} {kind} #{number}: a comment for key {key[:12]} is "
            f"already posted ({existing}); not posting again")
        return str(existing)
    tag = marker(kind, number, key)
    # The marker is added AFTER fitting to the length limit (with room
    # reserved for it), and the finished body goes through the secret scan
    # again so what is checked is exactly what is sent.
    final = f"{fit_to_limit(body, MAX_COMMENT_CHARS - len(tag) - 2)}\n\n{tag}\n"
    check_outbound(final)
    signed_path = body_path.with_suffix(body_path.suffix + ".signed")
    signed_path.write_text(final, encoding="utf-8")
    return gh.post_comment(repo, kind, number, signed_path)  # type: ignore[arg-type]


def post_pr_comment(repo: str, number: int, body_path: Path, key: str) -> str:
    return _post(repo, "pr", number, body_path, key)


def post_issue_comment(repo: str, number: int, body_path: Path, key: str) -> str:
    return _post(repo, "issue", number, body_path, key)

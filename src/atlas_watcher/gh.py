"""Thin wrappers around the gh CLI. Every call takes an explicit repo."""
from __future__ import annotations

import json
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from .config import settings
from .errors import TransientInfraError, is_transient_stderr


def _run(args: list[str]) -> str:
    """Run a ``gh`` command with a timeout.

    A timeout, or a failure whose stderr looks like a transport problem
    (see :mod:`errors`), raises :class:`TransientInfraError`; any other
    failure stays a ``CalledProcessError``.
    """
    what = " ".join(args[:3])
    try:
        return subprocess.run(
            args, check=True, capture_output=True, text=True,
            timeout=settings.gh_timeout_secs,
        ).stdout
    except subprocess.TimeoutExpired as e:
        raise TransientInfraError(
            f"`{what}` timed out after {settings.gh_timeout_secs}s") from e
    except subprocess.CalledProcessError as e:
        if is_transient_stderr(e.stderr):
            raise TransientInfraError(
                f"`{what}` failed (rc={e.returncode}): "
                f"{(e.stderr or '').strip()[-200:]}") from e
        raise


def list_open_prs(repo: str) -> list[int]:
    out = _run([
        "gh", "pr", "list",
        "--repo", repo,
        "--state", "open",
        "--limit", str(settings.list_limit),
        "--json", "number",
        "--jq", ".[].number",
    ])
    return [int(line) for line in out.splitlines() if line.strip()]


def list_open_issues(repo: str) -> list[int]:
    out = _run([
        "gh", "issue", "list",
        "--repo", repo,
        "--state", "open",
        "--search", "is:issue",
        "--limit", str(settings.list_limit),
        "--json", "number",
        "--jq", ".[].number",
    ])
    return [int(line) for line in out.splitlines() if line.strip()]


def view_pr(repo: str, number: int) -> dict[str, Any]:
    fields = (
        "number,title,body,author,headRefOid,headRefName,baseRefName,"
        "state,isDraft,url,additions,deletions,changedFiles,comments"
    )
    return json.loads(_run([
        "gh", "pr", "view", str(number),
        "--repo", repo,
        "--json", fields,
    ]))


def view_issue(repo: str, number: int) -> dict[str, Any]:
    fields = "number,title,body,author,labels,state,url,comments,createdAt,updatedAt"
    return json.loads(_run([
        "gh", "issue", "view", str(number),
        "--repo", repo,
        "--json", fields,
    ]))


def list_comments(repo: str, kind: Literal["pr", "issue"],
                  number: int) -> list[dict[str, Any]]:
    """Fresh comment list (author, body, url) for a PR or issue."""
    cmd = "pr" if kind == "pr" else "issue"
    data = json.loads(_run([
        "gh", cmd, "view", str(number), "--repo", repo,
        "--json", "comments",
    ]))
    return data.get("comments") or []


def post_comment(repo: str, kind: Literal["pr", "issue"],
                 number: int, body_file: Path) -> str:
    cmd = "pr" if kind == "pr" else "issue"
    return _run([
        "gh", cmd, "comment", str(number),
        "--repo", repo,
        "--body-file", str(body_file),
    ]).strip()


@lru_cache(maxsize=1)
def current_login() -> str:
    """Login of the account `gh` posts as (cached for the process)."""
    login = _run(["gh", "api", "user", "--jq", ".login"]).strip()
    if not login:
        raise RuntimeError("could not determine the authenticated GitHub login")
    return login


def is_bot_comment(comment: dict) -> bool:
    """True if ``comment`` was posted by this bot.

    The bot posts under the operator's personal account, so authorship alone
    is not enough (that account's unsigned comments are a human's) and the
    signature alone is not enough (anyone can quote it). Both must hold.
    """
    from .scrub import signature_text
    author = ((comment.get("author") or {}).get("login") or "").lower()
    return (author == current_login().lower()
            and signature_text() in (comment.get("body") or ""))

"""End-to-end issue triage."""
from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

from . import audit, direct, gh, health, ledger, notify, security, swarm, usage
from .config import settings
from .log import log
from .paths import PROMPTS, issue_dir
from .post import OutboundBlockedError, post_issue_comment, recorded_url
from .scrub import scrub_identity


def _block_re(name: str, nonce: str) -> re.Pattern[str]:
    """Output block ``name`` delimited by markers bearing this run's nonce."""
    n = re.escape(nonce)
    return re.compile(
        rf"=====[ \t]*{name}[ \t]+{n}[ \t]*=====\s*(.*?)\s*"
        rf"=====[ \t]*END {name}[ \t]+{n}[ \t]*=====",
        re.DOTALL | re.IGNORECASE)


def _last_block(name: str, nonce: str, raw: str) -> str | None:
    """Text of the LAST well-formed block. The nonce already stops upstream
    text from forging one; taking the last also skips a copy the model may
    have echoed while thinking."""
    matches = _block_re(name, nonce).findall(raw)
    return matches[-1].strip() if matches else None


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def _build_context(repo: str, meta: dict) -> str:
    labels = ", ".join(label["name"] for label in meta.get("labels", []))
    parts = [
        f"## {repo} Issue #{meta['number']} — {meta['title']}\n",
        f"**URL:** {meta['url']}",
        f"**Author:** {meta['author']['login']}",
        f"**Labels:** {labels}\n",
        f"### Body\n\n{meta.get('body') or ''}\n",
        "### Comments\n",
    ]
    for c in meta.get("comments", []):
        parts.append(f"**{c['author']['login']}:** {c.get('body') or ''}\n")
    return "\n".join(parts)


def _generate_triage(repo: str, meta: dict, snap_dir: Path) -> None:
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "metadata.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8",
    )
    ctx = _build_context(repo, meta)
    (snap_dir / "context.md").write_text(ctx, encoding="utf-8")

    nonce = secrets.token_hex(8)
    identity = (PROMPTS / "identity.md").read_text(encoding="utf-8")
    triage = (PROMPTS / "issue-triage.md").read_text(
        encoding="utf-8").replace("{NONCE}", nonce)
    full = (
        f"{identity}\n\n---\n\n{triage}\n\n---\n\n"
        f"===== ISSUE {nonce} =====\n\n{ctx}\n===== END ISSUE {nonce} =====\n"
    )

    raw_path = snap_dir / "triage.raw.md"
    run = direct.run_classifier(
        "issue-triage", full, raw_path, snap_dir / "triage.log",
        json_mode=False, timeout=settings.agent_timeout_secs,
        usage_dir=snap_dir,
        # The delimited blocks are model-authored output (they may quote the
        # issue): never read them as an agent limit message.
        output_ok=lambda p: _last_block("ANALYSIS", nonce, _read(p)) is not None,
    )
    audit.merge_ran(snap_dir, "issue_triage",
                    {"agent": run.agent, "vendor": run.vendor,
                     **({"model": run.model} if run.model else {})})
    raw = _read(raw_path)

    # A crashed or garbled run is a failure, not "the issue is clear": it
    # must be recorded as failed and retried, and must leave no
    # analysis.md/comment.md behind (their existence short-circuits
    # regeneration).
    analysis_text = _last_block("ANALYSIS", nonce, raw)
    if run.rc != 0 or analysis_text is None:
        raise RuntimeError(
            f"issue triage by {run.agent} produced no usable result "
            f"(rc={run.rc}, analysis block "
            f"{'present' if analysis_text is not None else 'missing'}); "
            f"see {raw_path}")
    comment_text = _last_block("COMMENT", nonce, raw) or "NO_COMMENT"

    (snap_dir / "analysis.md").write_text(scrub_identity(analysis_text),
                                          encoding="utf-8")
    (snap_dir / "comment.md").write_text(scrub_identity(comment_text),
                                         encoding="utf-8")


def _record_block(snap_dir: Path, verdict: dict) -> None:
    (snap_dir / "blocked.json").write_text(
        json.dumps({
            "blocked": True,
            "reason": "security_triage",
            "final_risk": verdict.get("final_risk"),
            "final_score": verdict.get("final_score"),
        }, indent=2),
        encoding="utf-8",
    )


def _trigger_reason(repo: str, meta: dict, key: str) -> str | None:
    """Why this issue at this key deserves a triage, or None to skip it.

    A new comment only changes the outcome in three cases:

    * retry: an earlier attempt at this very key ``failed``/``deferred``;
    * new: the issue never reached a terminal state at any key;
    * the author is answering the bot: the newest comment is by the issue's
      author, not the bot, and the bot posted a clarifier earlier. A
      ``security_blocked`` issue never got a clarifier, so for it any author
      comment (not the bot's) re-assesses.

    Everything else (the bot's own comment, a third party, the author
    chatting on an issue the bot judged clear) cannot change what we would
    post. The last case is a deliberate trade-off.
    """
    if ledger.has_attempt(repo, "issue", meta["number"], key):
        return "retry"
    last = ledger.last_terminal_status(repo, "issue", meta["number"])
    if last is None:
        return "new issue"
    comments = meta.get("comments") or []
    if not comments:
        return None
    newest = comments[-1]
    author = ((meta.get("author") or {}).get("login") or "").lower()
    newest_by = ((newest.get("author") or {}).get("login") or "").lower()
    if not author or newest_by != author or gh.is_bot_comment(newest):
        return None
    if last == "security_blocked":
        return "author commented on a security-blocked issue"
    if any(gh.is_bot_comment(c) for c in comments[:-1]):
        return "author replied after the bot's clarifier"
    return None


def process(repo: str, issue_number: int, dry_run: bool = False,
            check_trigger: bool = True) -> str:
    """Triage one issue. ``check_trigger=False`` (explicit operator request)
    skips the trigger rule in :func:`_trigger_reason`."""
    meta = gh.view_issue(repo, issue_number)
    if meta["state"] != "OPEN":
        log(f"{repo} issue #{issue_number} is {meta['state']} — skipping")
        return "skipped:state"

    n_comments = len(meta.get("comments", []))
    key = f"comments:{n_comments}"
    if ledger.has_done(repo, "issue", issue_number, key):
        log(f"{repo} issue #{issue_number} already triaged at {key} — skipping")
        return "skipped:ledger"
    if ledger.retries_exhausted(repo, "issue", issue_number, key):
        log(f"{repo} issue #{issue_number} at {key} hit the retry limit "
            f"({settings.max_retries} failed attempts) — skipping; remove "
            f"'failed' rows from the ledger or wait for a new comment to retry")
        return "skipped:retries"
    if not ledger.retry_ready(repo, "issue", issue_number, key):
        log(f"{repo} issue #{issue_number} at {key} in retry backoff until "
            f"{ledger.next_retry_at(repo, 'issue', issue_number, key)} — skipping")
        return "skipped:backoff"
    if check_trigger:
        reason = _trigger_reason(repo, meta, key)
        if reason is None:
            log(f"{repo} issue #{issue_number} at {key}: nothing a triage "
                f"could change (newest comment is not the author answering "
                f"the bot) — skipping")
            return "skipped:no-trigger"
        log(f"{repo} issue #{issue_number} at {key}: triaging ({reason})")

    spend_before = usage.openrouter_usage()
    try:
        return _process(repo, meta, dry_run)
    except Exception as e:
        if not dry_run:
            # A rate/session limit (or a vendor-diversity shortfall) is
            # infrastructure: defer, don't burn the retry budget. The
            # per-vendor cooldown gates the next attempt.
            status = ("deferred" if isinstance(e, swarm.DEFERRED_ERRORS)
                      else "failed")
            try:
                ledger.append(repo, "issue", issue_number, key,
                              status=status, error=repr(e)[:500])
                if (status == "failed"
                        and ledger.retries_exhausted(repo, "issue", issue_number, key)):
                    health.item_exhausted(repo, "issue", issue_number,
                                          settings.max_retries)
            except Exception as le:
                log(f"could not record failure in ledger: {le!r}")
        raise
    finally:
        usage.finish(issue_dir(repo, issue_number, key), spend_before)


def _process(repo: str, meta: dict, dry_run: bool) -> str:
    issue_number = meta["number"]
    n_comments = len(meta.get("comments", []))
    key = f"comments:{n_comments}"
    snap_dir = issue_dir(repo, issue_number, key)
    snap_dir.mkdir(parents=True, exist_ok=True)

    verdict = security.assess(
        repo, "issue", issue_number,
        security.build_issue_text(meta),
        snap_dir,
    )

    if verdict["decision"] == "block":
        log(f"{repo} issue #{issue_number} BLOCKED by security triage "
            f"(risk={verdict['final_risk']}, score={verdict['final_score']})")
        _record_block(snap_dir, verdict)
        if not dry_run:
            ledger.append(repo, "issue", issue_number, key,
                          status="security_blocked")
            notify.security_blocked(repo, "issue", issue_number,
                                    verdict.get("final_risk", "?"))
            audit.sync(message=f"block {repo} issue #{issue_number} ({key})")
        return "blocked"

    log(f"Triaging {repo} issue #{issue_number} (comments={n_comments})")
    analysis_path = snap_dir / "analysis.md"
    comment_path = snap_dir / "comment.md"

    if analysis_path.is_file() and comment_path.is_file():
        log(f"reusing existing triage at {snap_dir}")
    else:
        _generate_triage(repo, meta, snap_dir)

    # Which agent/vendor produced the security verdict (travels in the
    # cached security.json, so this also works on a reused verdict).
    audit.merge_ran(snap_dir, "security_triage", {
        "agent": verdict["model_verdict"].get("agent"),
        "vendor": verdict["model_verdict"].get("vendor"),
        "fallback": verdict["model_verdict"].get("agent_fallback", False),
    })

    comment_text = comment_path.read_text(encoding="utf-8").strip()
    should_post = bool(comment_text) and comment_text.upper() != "NO_COMMENT"

    if dry_run:
        action = "post clarifier" if should_post else "skip (issue clear)"
        log(f"DRY_RUN — would {action} on {repo} issue #{issue_number}")
        return "dry-run"

    if should_post:
        post_path = comment_path
        if verdict["decision"] == "warn":
            banner_path = snap_dir / "comment.warned.md"
            banner_path.write_text(
                security.warning_banner(verdict)
                + comment_path.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            post_path = banner_path
        url = recorded_url(snap_dir / "posted.json")
        if url:
            # An earlier attempt posted and crashed before the ledger row.
            log(f"already posted ({url}); finishing bookkeeping only")
        else:
            try:
                url = post_issue_comment(repo, issue_number, post_path, key)
            except OutboundBlockedError:
                # Drop the cached triage so the retry regenerates it.
                comment_path.unlink(missing_ok=True)
                post_path.unlink(missing_ok=True)
                raise
            (snap_dir / "posted.json").write_text(
                json.dumps({"posted": True, "comment_url": url,
                            "security_decision": verdict["decision"]},
                           indent=2),
                encoding="utf-8",
            )
            log(f"posted: {url}")
    else:
        log(f"{repo} issue #{issue_number} looks clear; not posting")
        (snap_dir / "posted.json").write_text(
            json.dumps({"posted": False,
                        "security_decision": verdict["decision"]}, indent=2),
            encoding="utf-8",
        )

    # Record the triage agent's vendor on the ledger row (no swarm here, so
    # the "vendor list" is the single triage vendor when one is recorded).
    try:
        ran = json.loads((snap_dir / "metadata.json").read_text(
            encoding="utf-8")).get("ran", {})
        triage = ran.get("issue_triage") or {}
    except (OSError, json.JSONDecodeError):
        triage = {}
    triage_vendor = [triage["vendor"]] if triage.get("vendor") else []
    ledger.append(repo, "issue", issue_number, key, vendors=triage_vendor)
    return "done"

"""Issue triage trigger rule: only triage when it can change something."""
from __future__ import annotations

import pytest

from atlas_watcher import gh, issue, ledger, usage
from atlas_watcher.scrub import signature_text

REPO = "o/r"
BOT = "operator"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO])
    monkeypatch.setattr(ledger, "ledger_file", lambda: tmp_path / "l.jsonl")
    monkeypatch.setattr(gh, "current_login", lambda: BOT)
    monkeypatch.setattr(usage, "openrouter_usage", lambda: None)
    monkeypatch.setattr(usage, "finish", lambda *a: None)
    ran = []
    monkeypatch.setattr(issue, "_process", lambda r, m, d: ran.append(m) or "done")
    return ran


def c(login, body="hi"):
    return {"author": {"login": login}, "body": body}


def clarifier():
    return c(BOT, f"Which browser?\n\n---\n{signature_text()}\n")


def meta(comments, author="alice"):
    return {"number": 5, "state": "OPEN", "author": {"login": author},
            "comments": comments}


@pytest.fixture(autouse=True)
def view(monkeypatch):
    holder = {}
    monkeypatch.setattr(gh, "view_issue", lambda r, n: holder["m"])
    return holder


def go(view, m, **kw):
    view["m"] = m
    return issue.process(REPO, 5, **kw)


def terminal(key, status="done"):
    ledger.append(REPO, "issue", 5, key, status=status)


def test_brand_new_issue_no_comments(view, env):
    assert go(view, meta([])) == "done" and env


def test_new_issue_with_others_comments(view, env):
    assert go(view, meta([c("bob"), c("carol")])) == "done"


def test_bot_clarifier_just_posted_does_not_retriage(view, env):
    terminal("comments:0")
    assert go(view, meta([clarifier()])) == "skipped:no-trigger"
    assert not env
    assert not ledger.has_done(REPO, "issue", 5, "comments:1")


def test_author_reply_after_clarifier_triages(view, env):
    terminal("comments:0")
    terminal("comments:1")
    assert go(view, meta([clarifier(), c("alice", "Firefox")])) == "done"


def test_author_login_case_insensitive(view, env):
    terminal("comments:0")
    assert go(view, meta([clarifier(), c("Alice")], author="alice")) == "done"


def test_third_party_after_clarifier_skipped(view, env):
    terminal("comments:0")
    assert go(view, meta([clarifier(), c("bob")])) == "skipped:no-trigger"


def test_author_comment_on_issue_judged_clear_skipped(view, env):
    terminal("comments:0")  # NO_COMMENT outcome: bot never commented
    assert go(view, meta([c("alice", "bump")])) == "skipped:no-trigger"


def test_unsigned_comment_from_bot_account_is_human(view, env):
    # Operator is also the issue author and replies without the signature.
    terminal("comments:0")
    m = meta([clarifier(), c(BOT, "it's chrome")], author=BOT)
    assert go(view, m) == "done"


def test_quoted_signature_by_other_account_is_not_bot(view, env):
    terminal("comments:0")
    fake = c("mallory", f"x\n{signature_text()}")
    # mallory's quote must not count as the bot's clarifier
    assert go(view, meta([fake, c("alice")])) == "skipped:no-trigger"


def test_failed_attempt_at_current_key_still_retries(view, env, monkeypatch):
    monkeypatch.setattr(ledger, "retry_ready", lambda *a: True)
    terminal("comments:0")
    ledger.append(REPO, "issue", 5, "comments:3", status="failed", error="x")
    # newest comment is a third party: rule alone would skip
    assert go(view, meta([clarifier(), c("alice"), c("bob")])) == "done"


def test_deferred_attempt_at_current_key_still_retries(view, env, monkeypatch):
    terminal("comments:0")
    ledger.append(REPO, "issue", 5, "comments:3", status="deferred")
    monkeypatch.setattr(ledger, "retry_ready", lambda *a: True)
    assert go(view, meta([clarifier(), c("alice"), c("bob")])) == "done"


def test_security_blocked_author_comment_reassessed(view, env):
    terminal("comments:0", "security_blocked")
    assert go(view, meta([c("alice", "edited, sorry")])) == "done"


def test_security_blocked_third_party_skipped(view, env):
    terminal("comments:0", "security_blocked")
    assert go(view, meta([c("bob")])) == "skipped:no-trigger"


def test_check_trigger_false_bypasses(view, env):
    terminal("comments:0")
    assert go(view, meta([clarifier()]), check_trigger=False) == "done"


def test_legacy_rows_without_repo_count_for_default_repo(view, env, tmp_path):
    (tmp_path / "l.jsonl").write_text(
        '{"ts":"2024-01-01T00:00:00Z","kind":"issue","number":5,'
        '"key":"comments:0","status":"done"}\n')
    assert ledger.ever_terminal(REPO, "issue", 5)
    assert not ledger.ever_terminal("other/x", "issue", 5)
    assert go(view, meta([c("bob")])) == "skipped:no-trigger"


def test_ever_terminal_other_issue_does_not_count(env):
    ledger.append(REPO, "issue", 6, "comments:0")
    assert not ledger.ever_terminal(REPO, "issue", 5)
    ledger.append(REPO, "pr", 5, "sha")
    assert not ledger.ever_terminal(REPO, "issue", 5)

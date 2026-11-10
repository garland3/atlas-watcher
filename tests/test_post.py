"""Outbound gate: secret scan, length cap, signature."""
import os

import pytest

from atlas_watcher import post
from atlas_watcher.scrub import signature_text
from atlas_watcher.post import (MAX_COMMENT_CHARS, OutboundBlockedError,
                                check_outbound, fit_to_limit)

# Built at runtime so this file itself never contains a literal credential.
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" + "kLmNoP"
GH_PAT = "github_pat_" + "11ABCDEFG0abcdefgh_" + "ijklmnop1234567"
SK = "sk-" + "proj-9aF3kLq82mZx0TbV7cYd"
SK_OR = "sk-or-" + "v1-3f9a7c1e5b2d4a6c8e0f1a2b"
SK_ANT = "sk-ant-" + "api03-Zk3mQ9xLp2Vb7Nc4Rt8Yw"
XAI = "xai-" + "Q7w3Er9Ty2Ui5Op8As1Df4Gh"
AWS = "AKIA" + "Q7W3ER9TY2UI5OP8"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if any(w in name.upper()
               for w in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            monkeypatch.delenv(name)


@pytest.mark.parametrize("secret", [
    GH, GH_PAT, SK, SK_OR, SK_ANT, XAI, AWS,
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2g",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7vbqajDw4o6gJy8UtmIbkcpnkO3Kwc4qsEnSZp",
])
def test_secrets_blocked_without_echo(secret):
    with pytest.raises(OutboundBlockedError) as ei:
        check_outbound(f"Found this in the diff: {secret} -- rotate it.")
    msg = str(ei.value)
    assert secret[:16] not in msg and "eyJhb" not in msg


@pytest.mark.parametrize("text", [
    "Set `OPENAI_API_KEY` in the environment.",
    "Use sk-xxxxxxxxxxxxxxxxxxxxxxxx as a placeholder.",
    "Use sk-your-key-here-1234567890abcdef.",
    "key: AKIAIOSFODNN7EXAMPLE (AWS docs example)",
    "Authorization: Bearer <token>",
    "Authorization: Bearer YOUR_TOKEN_HERE_PLEASE",
    "ghp_xxxxxxxxxxxxxxxxxxxxxxxx",
    "The risk-assessment-framework-for-everything-we-do is unrelated.",
    "A PEM header such as -----BEGIN PRIVATE KEY----- should not be committed.",
    "task-queue-handler-implementation-notes",
])
def test_mentions_and_placeholders_post(text):
    check_outbound(text)


def test_env_secret_value_blocked(monkeypatch):
    monkeypatch.setenv("MY_SERVICE_TOKEN", "s3cr3t-Value-1234567")
    with pytest.raises(OutboundBlockedError) as ei:
        check_outbound("The log shows s3cr3t-Value-1234567 in plain text.")
    assert "s3cr3t" not in str(ei.value)
    assert "MY_SERVICE_TOKEN" in str(ei.value)


def test_env_short_value_or_unrelated_name_ignored(monkeypatch):
    monkeypatch.setenv("MY_SERVICE_TOKEN", "short")
    monkeypatch.setenv("PLAIN_SETTING", "plain-value-1234567")
    monkeypatch.setenv("SOME_SECRET_DIR", "/very/long/path/to/somewhere")
    check_outbound("short plain-value-1234567 /very/long/path/to/somewhere")


def test_length_cap_truncates_at_line_boundary():
    body = "\n".join(f"line {i} " + "x" * 80 for i in range(2000))
    out = fit_to_limit(body)
    assert len(out) <= MAX_COMMENT_CHARS < 65_536
    assert "shortened to fit" in out and "AGENT-REVIEW-BOT" in out
    kept = out.split("\n\n_(This comment")[0]
    assert all(ln.startswith("line ") for ln in kept.splitlines())


def test_length_cap_closes_open_fence_and_handles_one_huge_line():
    out = fit_to_limit("```\n" + "y" * 200_000)
    assert len(out) <= MAX_COMMENT_CHARS
    out = fit_to_limit("```diff\n" + "\n".join("+a" * 30 for _ in range(5000)))
    assert out.split("_(This")[0].count("```") % 2 == 0


def test_short_body_unchanged_apart_from_signature():
    assert fit_to_limit("hello") == post.sign_comment("hello")


@pytest.fixture(autouse=True)
def no_existing(monkeypatch):
    """Default: no earlier comment on the item (tests override)."""
    monkeypatch.setattr(post.gh, "list_comments", lambda *a: [])


def test_post_writes_signed_file_and_calls_gh(tmp_path, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        post.gh, "post_comment",
        lambda repo, kind, n, p: sent.update(
            repo=repo, kind=kind, n=n, text=p.read_text()) or "url")
    f = tmp_path / "summary.md"
    f.write_text("fine review", encoding="utf-8")
    assert post.post_pr_comment("o/r", 3, f, "sha1") == "url"
    assert sent["text"].startswith("fine review") and sent["kind"] == "pr"


def test_post_refuses_secret_and_never_calls_gh(tmp_path, monkeypatch):
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda *a: pytest.fail("gh must not be called"))
    f = tmp_path / "comment.md"
    f.write_text(f"leaked {GH}", encoding="utf-8")
    with pytest.raises(OutboundBlockedError):
        post.post_issue_comment("o/r", 4, f, "comments:2")
    assert not (tmp_path / "comment.md.signed").exists()


def _bot(monkeypatch, login="me"):
    monkeypatch.setattr(post.gh, "current_login", lambda: login)


def test_marker_appended_after_signature_and_leaks_nothing(tmp_path, monkeypatch):
    sent = {}
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda r, k, n, p: sent.update(t=p.read_text()) or "u")
    f = tmp_path / "s.md"
    f.write_text("fine review", encoding="utf-8")
    post.post_pr_comment("o/r", 3, f, "abc123")
    t = sent["t"]
    assert t.rstrip().endswith("<!-- review-id:pr:3:abc123 -->")
    assert t.index("AGENT-REVIEW-BOT") < t.index("review-id")
    low = post.marker("pr", 3, "abc123").lower()
    for word in ("claude", "codex", "swarm", "model", "agent"):
        assert word not in low
    assert "review-id" not in f.read_text()          # summary.md stays clean


def test_marker_keeps_length_cap(tmp_path, monkeypatch):
    sent = {}
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda r, k, n, p: sent.update(t=p.read_text()) or "u")
    f = tmp_path / "s.md"
    f.write_text("\n".join(f"line {i} " + "x" * 80 for i in range(2000)),
                 encoding="utf-8")
    post.post_pr_comment("o/r", 3, f, "a" * 40)
    assert len(sent["t"]) <= MAX_COMMENT_CHARS < 65_536
    assert "review-id:pr:3:" in sent["t"]


def test_final_body_is_secret_scanned_again(tmp_path, monkeypatch):
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda *a: pytest.fail("must not post"))
    f = tmp_path / "s.md"
    f.write_text("ok", encoding="utf-8")
    # a key that would put a credential into the marker
    with pytest.raises(OutboundBlockedError):
        post.post_pr_comment("o/r", 3, f, GH)


def test_existing_marked_bot_comment_is_reused_not_reposted(tmp_path, monkeypatch):
    _bot(monkeypatch)
    sig = signature_text()
    monkeypatch.setattr(post.gh, "list_comments", lambda *a: [
        {"author": {"login": "me"}, "url": "https://x/c1",
         "body": f"review\n{sig}\n\n{post.marker('pr', 3, 'sha1')}"}])
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda *a: pytest.fail("must not post twice"))
    f = tmp_path / "s.md"
    f.write_text("review", encoding="utf-8")
    assert post.post_pr_comment("o/r", 3, f, "sha1") == "https://x/c1"


def test_quoted_marker_by_someone_else_does_not_suppress(tmp_path, monkeypatch):
    _bot(monkeypatch)
    sig = signature_text()
    monkeypatch.setattr(post.gh, "list_comments", lambda *a: [
        {"author": {"login": "mallory"}, "url": "u",
         "body": f"{sig} {post.marker('pr', 3, 'sha1')}"},
        {"author": {"login": "me"}, "url": "u2",       # marker for another key
         "body": f"{sig} {post.marker('pr', 3, 'other')}"}])
    monkeypatch.setattr(post.gh, "post_comment", lambda *a: "posted")
    f = tmp_path / "s.md"
    f.write_text("review", encoding="utf-8")
    assert post.post_pr_comment("o/r", 3, f, "sha1") == "posted"


def test_lookup_failure_fails_closed(tmp_path, monkeypatch):
    def boom(*a):
        raise RuntimeError("gh down")
    monkeypatch.setattr(post.gh, "list_comments", boom)
    monkeypatch.setattr(post.gh, "post_comment",
                        lambda *a: pytest.fail("must not post blind"))
    f = tmp_path / "s.md"
    f.write_text("review", encoding="utf-8")
    with pytest.raises(RuntimeError):
        post.post_pr_comment("o/r", 3, f, "sha1")

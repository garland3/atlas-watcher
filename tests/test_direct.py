"""Direct triage path (HTTP mocked -- no network) and the notify module."""
from __future__ import annotations

import email.message
import io
import json
import urllib.error
from pathlib import Path

import pytest

from atlas_watcher import cooldown, direct, notify, swarm
from atlas_watcher.swarm import AgentLimitError, RunResult


class FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return FakeResp(self.outcome)


def http_error(code, headers=None):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError("https://x", code, "err", hdrs,
                                  io.BytesIO(b""))


def completion(text):
    return json.dumps(
        {"choices": [{"message": {"content": text}}]}).encode()


@pytest.fixture()
def keyed(monkeypatch, patch_settings):
    patch_settings(direct_triage=True)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-secret")


def install(monkeypatch, outcome):
    opener = FakeOpener(outcome)
    monkeypatch.setattr(direct.urllib.request, "build_opener",
                        lambda *a, **k: opener)
    return opener


def test_off_by_default_and_without_key(monkeypatch, patch_settings):
    patch_settings()
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert direct.available() is False
    patch_settings(direct_triage=True)
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert direct.available() is False
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert direct.available() is True


def test_success_sends_json_mode_and_returns_text(keyed, monkeypatch):
    opener = install(monkeypatch, completion('{"risk":"low"}'))
    res = direct.complete("hello", timeout=42, json_mode=True)
    assert res.text == '{"risk":"low"}'
    req, timeout = opener.requests[0]
    assert timeout == 42
    body = json.loads(req.data)
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["content"] == "hello"
    assert req.get_header("Authorization") == "Bearer sk-test-secret"


def test_429_records_cooldown_with_retry_after(keyed, monkeypatch):
    install(monkeypatch, http_error(429, {"Retry-After": "120"}))
    with pytest.raises(AgentLimitError):
        direct.complete("x", timeout=5)
    state = cooldown.active_for("openrouter")
    assert state is not None
    assert state["until_ts"] - state["set_at"] < 200
    assert direct.available() is False  # cooling -> CLI path


def test_402_records_cooldown(keyed, monkeypatch):
    install(monkeypatch, http_error(402))
    with pytest.raises(AgentLimitError):
        direct.complete("x", timeout=5)
    assert cooldown.active_for("openrouter") is not None


@pytest.mark.parametrize("code", [401, 403])
def test_auth_errors_are_distinct(keyed, monkeypatch, code):
    install(monkeypatch, http_error(code))
    with pytest.raises(direct.DirectAuthError):
        direct.complete("x", timeout=5)


@pytest.mark.parametrize("outcome", [
    http_error(500), urllib.error.URLError("boom"), TimeoutError(),
    b"not json", json.dumps({"choices": []}).encode(),
    completion("   ")])
def test_other_failures_are_ordinary(keyed, monkeypatch, outcome):
    install(monkeypatch, outcome)
    with pytest.raises(direct.DirectError) as ei:
        direct.complete("x", timeout=5)
    assert not isinstance(ei.value, direct.DirectAuthError)
    assert "sk-test-secret" not in str(ei.value)
    assert cooldown.active_for("openrouter") is None


def test_plain_http_to_a_remote_host_is_refused(keyed, patch_settings):
    patch_settings(direct_triage=True,
                   direct_triage_url="http://example.com/v1/chat")
    with pytest.raises(direct.DirectError):
        direct.complete("x", timeout=5)


# --- run_classifier ------------------------------------------------------

def test_classifier_uses_direct_and_skips_the_cli(keyed, monkeypatch,
                                                  tmp_path):
    install(monkeypatch, completion("VERDICT"))
    monkeypatch.setattr(swarm, "run_role", lambda *a, **k: 1 / 0)
    run = direct.run_classifier("security-triage", "p", tmp_path / "o.txt",
                                None, json_mode=True, timeout=5)
    assert (run.rc, run.source, run.agent) == (0, "direct", "direct")
    assert run.model
    assert (tmp_path / "o.txt").read_text() == "VERDICT"


def test_classifier_auth_failure_falls_back_to_cli(keyed, monkeypatch,
                                                   tmp_path):
    install(monkeypatch, http_error(401))
    seen = {}

    def fake(role, prompt, out_file, log_file=None, cwd=None, **kw):
        seen["cwd"] = cwd
        out_file.write_text("cli")
        return RunResult("dclaude", "anthropic", 0)
    monkeypatch.setattr(swarm, "run_role", fake)
    run = direct.run_classifier("security-triage", "p", tmp_path / "o.txt",
                                None, json_mode=True, timeout=5)
    assert run.source == "cli"


def test_classifier_ordinary_failure_is_rc_1(keyed, monkeypatch, tmp_path):
    install(monkeypatch, http_error(500))
    run = direct.run_classifier("security-triage", "p", tmp_path / "o.txt",
                                None, json_mode=True, timeout=5)
    assert run.rc == 1 and run.source == "direct"


def test_cli_path_gets_no_writable_dir(patch_settings, monkeypatch, tmp_path):
    # run_role itself launches every role in a fresh empty scratch directory
    # (see tests/test_sandbox.py); a classifier must additionally be given no
    # writable output directory.
    patch_settings()
    seen = {}

    def fake(role, prompt, out_file, log_file=None, **kw):
        seen["kw"] = kw
        out_file.write_text("x")
        return RunResult("dclaude", "anthropic", 0)
    monkeypatch.setattr(swarm, "run_role", fake)
    direct.run_classifier("issue-triage", "p", tmp_path / "o.txt", None,
                          json_mode=False, timeout=5)
    assert seen["kw"].get("out_dir") is None
    assert "cwd" not in seen["kw"]


# --- notify --------------------------------------------------------------

def test_notify_off_by_default(patch_settings, monkeypatch):
    patch_settings()
    monkeypatch.setattr(notify.urllib.request, "build_opener",
                        lambda *a, **k: 1 / 0)
    assert notify.send("x") is False


def test_notify_posts_plain_text_and_never_raises(patch_settings,
                                                  monkeypatch):
    patch_settings(notify_url="https://ntfy.example/topic")
    opener = FakeOpener(b"ok")
    monkeypatch.setattr(notify.urllib.request, "build_opener",
                        lambda *a, **k: opener)
    assert notify.security_blocked("o/r", "pr", 7, "high") is True
    req, _ = opener.requests[0]
    msg = req.data.decode()
    assert "pr o/r#7" in msg and "high" in msg
    opener.outcome = urllib.error.URLError("down")
    assert notify.send("x") is False

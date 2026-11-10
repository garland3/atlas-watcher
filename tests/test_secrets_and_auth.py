"""Secrets file loading and structured auth-error detection."""
import os

from atlas_watcher import swarm
from atlas_watcher.config import load_secrets_file


def test_secrets_file_loads_without_overriding(tmp_path, monkeypatch):
    f = tmp_path / "secrets.env"
    f.write_text("# comment\nexport NEW_SECRET_X='abc123'\nKEPT_Y=fromfile\n"
                 "bad line\nEMPTY_Z=\n")
    monkeypatch.delenv("NEW_SECRET_X", raising=False)
    monkeypatch.setenv("KEPT_Y", "fromenv")
    monkeypatch.delenv("EMPTY_Z", raising=False)
    assert load_secrets_file(str(f)) == ["NEW_SECRET_X"]
    assert os.environ["NEW_SECRET_X"] == "abc123"
    assert os.environ["KEPT_Y"] == "fromenv"
    assert "EMPTY_Z" not in os.environ
    monkeypatch.delenv("NEW_SECRET_X")


def test_missing_secrets_file_is_fine(tmp_path):
    assert load_secrets_file(str(tmp_path / "nope.env")) == []


def test_opencode_no_credentials_event_is_an_auth_failure(tmp_path):
    out = tmp_path / "o.log"
    out.write_text('{"type":"error","timestamp":1,"sessionID":"s","error":'
                   '{"type":"provider.no-route","message":"Model unavailable: '
                   'openrouter/deepseek/x"}}\n')
    assert swarm._auth_from_logs(stdout=(out,)) is True


def test_review_json_mentioning_unauthorized_is_not_auth(tmp_path):
    out = tmp_path / "o.log"
    out.write_text('{"type":"text","text":"callers that are unauthorized can '
                   'spam the endpoint; model unavailable: is quoted here"}\n'
                   "A finding: unauthorized callers can spam the endpoint.\n")
    assert swarm._auth_from_logs(stdout=(out,)) is False

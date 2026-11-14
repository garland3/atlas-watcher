"""MCP server tools and UI frame-ancestors handling."""
from __future__ import annotations

import http.client
import threading

import pytest

from atlas_watcher import cli, debounce, mcp_server, ui
from atlas_watcher.config import settings
from typer.testing import CliRunner

R = "owner/repo"


@pytest.fixture(autouse=True)
def audit(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "audit_dir", str(tmp_path / "audit"))
    monkeypatch.setattr(settings, "repos", [R])
    monkeypatch.setattr(debounce, "debounce_file",
                        lambda: tmp_path / "logs" / "debounce.json")


def call(tool, **kw):
    return tool(**kw)


def test_open_dashboard_shape_when_ui_up(monkeypatch):
    monkeypatch.setattr(settings, "ui_public_url", "http://127.0.0.1:8787/")
    monkeypatch.setattr(mcp_server, "_ui_answers", lambda url: True)
    r = call(mcp_server.open_dashboard, view="items")
    assert set(r) == {"results", "artifacts", "display"}
    assert r["artifacts"] == []
    assert isinstance(r["results"]["content"], str)
    assert r["display"] == {
        "open_canvas": True, "type": "iframe",
        "url": "http://127.0.0.1:8787/#items", "title": "Atlas Watcher",
        "sandbox": "allow-scripts allow-same-origin allow-forms"}


def test_open_dashboard_defaults_to_overview(monkeypatch):
    monkeypatch.setattr(mcp_server, "_ui_answers", lambda url: True)
    r = call(mcp_server.open_dashboard)
    assert r["display"]["url"].endswith("/#overview")


def test_open_dashboard_ui_down_has_no_display(monkeypatch):
    monkeypatch.setattr(settings, "ui_public_url", "http://127.0.0.1:1")
    r = call(mcp_server.open_dashboard)
    assert "display" not in r
    assert "not running" in r["results"]["content"]
    assert "atlas-watcher ui" in r["results"]["content"]


@pytest.mark.parametrize("view", ["", "nope", "overview#x", "../x", "Items"])
def test_open_dashboard_rejects_unknown_view(view):
    with pytest.raises(ValueError):
        call(mcp_server.open_dashboard, view=view)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x", "garbage"])
def test_probe_only_speaks_http(url):
    assert mcp_server._ui_answers(url) is False


def test_probe_sees_a_live_ui():
    srv = ui.UIServer(("127.0.0.1", 0))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        assert mcp_server._ui_answers(f"http://127.0.0.1:{srv.server_address[1]}/")
    finally:
        srv.shutdown()
        srv.server_close()


def test_watcher_status_shape_empty():
    r = call(mcp_server.watcher_status)
    assert set(r) == {"results"}
    res = r["results"]
    assert res["counts_24h"] == {"done": 0, "failed": 0, "deferred": 0,
                                 "security_blocked": 0}
    assert res["exhausted"] == [] and res["exhausted_count"] == 0
    assert res["cooldowns"] == [] and res["last_pass"] is None
    assert "display" not in r


def test_watcher_status_reports_exhausted(monkeypatch):
    fake = {"now": "t", "last_pass": None,
            "counts": {"24h": {"done": 1, "failed": 2, "deferred": 3,
                               "security_blocked": 4, "incremental": 0}},
            "cooldowns": [{"vendor": "v", "until": "u",
                           "reason": "token=sk-abcdefghijklmnop1234", "consecutive": 1}],
            "open_items": [
                {"repo": R, "kind": "pr", "number": 7, "state": "exhausted",
                 "error": "boom " * 100},
                {"repo": R, "kind": "pr", "number": 8, "state": "backoff", "error": ""}]}
    monkeypatch.setattr(ui, "api_overview", lambda: fake)
    res = call(mcp_server.watcher_status)["results"]
    assert res["counts_24h"]["security_blocked"] == 4
    assert [i["number"] for i in res["exhausted"]] == [7]
    assert len(res["exhausted"][0]["error"]) <= 200
    assert "sk-abcdefghijklmnop1234" not in str(res)


def test_tools_are_registered_and_read_only():
    import asyncio
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert sorted(t.name for t in tools) == ["open_dashboard", "watcher_status"]


def test_mcp_subcommand_exists():
    res = CliRunner().invoke(cli.app, ["--help"])
    assert " mcp " in res.output


# --- frame ancestors --------------------------------------------------------

def _get_headers(monkeypatch, ancestors):
    monkeypatch.setattr(settings, "ui_frame_ancestors", ancestors)
    srv = ui.UIServer(("127.0.0.1", 0))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        r = c.getresponse()
        r.read()
        hd = {k: v for k, v in r.getheaders()}
        c.close()
        return hd
    finally:
        srv.shutdown()
        srv.server_close()


def test_default_frame_headers_unchanged(monkeypatch):
    hd = _get_headers(monkeypatch, [])
    assert hd["X-Frame-Options"] == "DENY"
    assert hd["Content-Security-Policy"].endswith("frame-ancestors 'none'")


def test_frame_ancestors_set(monkeypatch):
    hd = _get_headers(monkeypatch, ["https://atlas.example.com",
                                    "http://localhost:3000"])
    assert "X-Frame-Options" not in hd
    csp = hd["Content-Security-Policy"]
    assert csp.endswith("frame-ancestors https://atlas.example.com http://localhost:3000")
    assert "default-src 'none'" in csp


@pytest.mark.parametrize("bad", [
    "*", "https://*.example.com", "atlas.example.com", "ftp://x.example.com",
    "https://a.example.com/path", "https://a.example.com;", "https://a b",
    "https://a.example.com'", "'self'", "https://", "https://a.example.com:",
    "https://a.example.com\nscript-src *", ""])
def test_bad_origin_refuses_to_start(monkeypatch, bad):
    monkeypatch.setattr(settings, "ui_frame_ancestors", [bad])
    with pytest.raises(ValueError):
        ui.UIServer(("127.0.0.1", 0))


def test_csv_setting_parses():
    s = type(settings)(ui_frame_ancestors="https://a.example.com, https://b.example.com:8443")
    assert s.ui_frame_ancestors == ["https://a.example.com", "https://b.example.com:8443"]


def test_post_guards_unchanged_when_framed(monkeypatch):
    """Framed page's fetches are same-origin to the UI; foreign Origin still refused."""
    monkeypatch.setattr(settings, "ui_frame_ancestors", ["https://atlas.example.com"])
    srv = ui.UIServer(("127.0.0.1", 0))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"

        def post(origin):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/clear-failures", body="{}", headers={
                "Host": host, "Content-Type": "application/json",
                ui.TOKEN_HEADER: srv.token, "Origin": origin})
            r = c.getresponse()
            r.read()
            c.close()
            return r.status
        assert post("https://atlas.example.com") == 403
        assert post(f"http://{host}") != 403
    finally:
        srv.shutdown()
        srv.server_close()

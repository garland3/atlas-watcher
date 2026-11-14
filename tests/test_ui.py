"""The local web UI: endpoints, redaction, the one POST, path safety."""
from __future__ import annotations

import http.client
import json
import re
import threading

import pytest
from typer.testing import CliRunner

from atlas_watcher import cli, cooldown, debounce, ledger, ui
from atlas_watcher.config import settings

R = "sandialabs/atlas-ui-3"
SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "fedcba9876543210fedcba9876543210fedcba98"
PR_BASE = "reviews/sandialabs/atlas-ui-3/prs"


@pytest.fixture(autouse=True)
def audit(tmp_path, monkeypatch):
    """A throwaway audit dir; the real one is never touched."""
    monkeypatch.setattr(settings, "audit_dir", str(tmp_path / "audit"))
    monkeypatch.setattr(settings, "repos", [R])
    monkeypatch.setattr(debounce, "debounce_file",
                        lambda: tmp_path / "logs" / "debounce.json")
    return tmp_path / "audit"


@pytest.fixture()
def server():
    srv = ui.UIServer(("127.0.0.1", 0))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


class Client:
    def __init__(self, srv):
        self.srv = srv
        self.port = srv.server_address[1]
        self.host = f"127.0.0.1:{self.port}"

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": self.host}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def get(self, path, headers=None):
        st, hd, data = self.req("GET", path, headers=headers)
        return st, json.loads(data)

    def post(self, body, *, token=True, origin=True,
             ctype="application/json", extra=None):
        h = {"Content-Type": ctype}
        if token:
            h[ui.TOKEN_HEADER] = self.srv.token
        if origin:
            h["Origin"] = f"http://{self.host}"
        h.update(extra or {})
        st, _, data = self.req("POST", "/api/clear-failures",
                               body=json.dumps(body), headers=h)
        return st, json.loads(data)


@pytest.fixture()
def client(server):
    return Client(server)


def populate(audit):
    ledger.append(R, "pr", 1, SHA, "done", vendors=["a", "b"], mode="full")
    for _ in range(3):
        ledger.append(R, "pr", 2, SHA, "failed", error="manager did not produce")
    ledger.append(R, "pr", 3, SHA2, "security_blocked")
    ledger.append(R, "issue", 4, "comments:2", "deferred", error="limit")
    ledger.append(R, "pr", 5, SHA, "done", mode="incremental")
    d1 = audit / PR_BASE / "PR-1" / SHA
    d1.mkdir(parents=True)
    (d1 / "summary.md").write_text("## Summary\nx\n\n## Verdict\nApproved.\n")
    (d1 / "agents.json").write_text(json.dumps({
        "security": {"agent": "deepseek", "vendor": "openrouter"},
        "ux": {"skipped": True, "reason": "no ui files"},
        "testing": {"agent": "local", "vendor": "local", "stub": True}}))
    entry = {"ts": ledger._now(), "role": "manager", "agent": "deepseek",
             "vendor": "openrouter", "input_tokens": 10, "output_tokens": 5,
             "cost_usd": 0.25}
    (d1 / "metadata.json").write_text(json.dumps(
        {"ran": {"plan": {"mode": "full"}, "usage": {"entries": [entry]}}}))
    (d1 / "usage.json").write_text(json.dumps({"entries": [entry]}))
    (d1 / "security.json").write_text(json.dumps(
        {"decision": "warn", "final_risk": "medium", "final_score": 40,
         "heuristic_verdict": {"signals": ["base64_blobs=1"]},
         "model_verdict": {"agent": "deepseek", "categories": []}}))
    (d1 / "security.md").write_text("# Security triage <b>x</b>")
    (d1 / "posted.json").write_text(json.dumps(
        {"comment_url": "https://github.com/sandialabs/atlas-ui-3/pull/1#c1"}))
    d3 = audit / PR_BASE / "PR-3" / SHA2
    d3.mkdir(parents=True)
    (d3 / "security.json").write_text(json.dumps(
        {"decision": "block", "final_risk": "high", "final_score": 75,
         "heuristic_verdict": {"signals": ["bidi_override_chars=3"]},
         "model_verdict": {}}))
    (d3 / "security.md").write_text("blocked text")


GET_PATHS = ["/api/overview", "/api/items", "/api/vendors", "/api/costs",
             "/api/security", "/api/settings"]


# --- endpoints -------------------------------------------------------------

@pytest.mark.parametrize("path", GET_PATHS)
def test_endpoints_on_an_empty_ledger(client, path):
    st, data = client.get(path)
    assert st == 200 and isinstance(data, dict)


def test_overview_empty_shape(client):
    _, d = client.get("/api/overview")
    assert d["last_pass"] is None and d["open_items"] == []
    assert d["counts"]["24h"]["done"] == 0 and len(d["hourly"]) == 24
    assert d["watched_repos"] == [R]


def test_overview_populated(client, audit):
    populate(audit)
    cooldown.record("openrouter", cooldown.LimitInfo("limit", 9_999_999_999))
    _, d = client.get("/api/overview")
    c = d["counts"]["24h"]
    assert (c["done"], c["incremental"], c["failed"], c["security_blocked"]) \
        == (2, 1, 3, 1)
    states = {(i["number"], i["state"]) for i in d["open_items"]}
    assert (2, "exhausted") in states and (4, "backoff") in states
    exhausted = next(i for i in d["open_items"] if i["number"] == 2)
    assert exhausted["can_clear"] is True
    assert [x["vendor"] for x in d["cooldowns"]] == ["openrouter"]
    assert sum(x["done"] for x in d["hourly"]) == 2


def test_items_filter_and_paginate(client, audit):
    populate(audit)
    _, d = client.get("/api/items")
    assert d["total"] == 5 and R in d["repos"]
    _, d = client.get("/api/items?status=security_blocked")
    assert [i["number"] for i in d["items"]] == [3]
    _, d = client.get("/api/items?kind=issue")
    assert [i["number"] for i in d["items"]] == [4]
    _, d = client.get("/api/items?status=exhausted")
    assert [i["number"] for i in d["items"]] == [2]
    _, d = client.get("/api/items?limit=2&offset=2")
    assert len(d["items"]) == 2 and d["total"] == 5
    _, d = client.get("/api/items?q=5")
    assert [i["number"] for i in d["items"]] == [5]
    assert client.get("/api/items?limit=abc")[0] == 400


def test_review_detail_populated_and_missing(client, audit):
    populate(audit)
    st, d = client.get(f"/api/review?repo={R}&kind=pr&number=1&key={SHA}")
    assert st == 200 and d["exists"]
    assert d["verdict"] == "Approved."
    assert {a["slot"]: (a["skipped"], a["stub"]) for a in d["agents"]} == {
        "security": (False, False), "testing": (False, True),
        "ux": (True, False)}
    assert d["plan"] == {"mode": "full"}
    assert d["usage"]["totals"]["cost_usd"] == 0.25
    assert d["security"]["decision"] == "warn"
    assert d["posted"]["url"].startswith("https://github.com/")
    assert d["history"][0]["status"] == "done"
    st, d = client.get(f"/api/review?repo={R}&kind=pr&number=9&key={SHA}")
    assert st == 200 and d["exists"] is False
    assert d["agents"] == [] and d["summary"] is None and d["security"] is None


def test_review_ignores_a_non_github_comment_url(client, audit):
    populate(audit)
    (audit / PR_BASE / "PR-1" / SHA / "posted.json").write_text(
        json.dumps({"comment_url": "javascript:alert(1)"}))
    _, d = client.get(f"/api/review?repo={R}&kind=pr&number=1&key={SHA}")
    assert d["posted"]["url"] is None


def test_review_tolerates_garbage_files(client, audit):
    populate(audit)
    d1 = audit / PR_BASE / "PR-1" / SHA
    for name in ("agents.json", "metadata.json", "security.json",
                 "posted.json", "usage.json"):
        (d1 / name).write_text("{ not json")
    (d1 / "summary.md").write_bytes(b"\xff\xfe broken")
    st, d = client.get(f"/api/review?repo={R}&kind=pr&number=1&key={SHA}")
    assert st == 200 and d["agents"] == [] and d["security"] is None


def test_vendors_reflect_cooldowns_and_roles(client, patch_settings):
    patch_settings(perspective_agents=["dclaude", "codex"],
                   manager_agents=["dclaude"], repos=[R], audit_dir=settings.audit_dir)
    cooldown.record("anthropic", cooldown.LimitInfo("limit", 9_999_999_999))
    _, d = client.get("/api/vendors")
    by = {v["vendor"]: v for v in d["vendors"]}
    assert by["anthropic"]["cooling"] and not by["openai"]["cooling"]
    role = next(r for r in d["roles"] if r["role"] == "perspective")
    assert role["will_run_on"] == "codex"
    mgr = next(r for r in d["roles"] if r["role"] == "manager")
    assert mgr["will_run_on"] is None


def test_costs_days_and_data(client, audit):
    populate(audit)
    for days in (1, 7, 30):
        st, d = client.get(f"/api/costs?days={days}")
        assert st == 200 and d["days"] == days
    _, d = client.get("/api/costs?days=7")
    assert d["total"]["cost_usd"] == 0.25
    assert d["groups"]["role"]["manager"]["calls"] == 1
    assert client.get("/api/costs?days=3")[0] == 400


def test_security_queue(client, audit):
    populate(audit)
    _, d = client.get("/api/security")
    assert [b["number"] for b in d["blocked"]] == [3]
    assert d["blocked"][0]["text"] == "blocked text"
    assert d["blocked"][0]["security"]["signals"] == ["bidi_override_chars=3"]
    assert [w["number"] for w in d["warned"]] == [1]


def test_unknown_path_and_methods(client):
    assert client.get("/api/nope")[0] == 404
    assert client.req("PUT", "/api/overview")[0] == 405
    assert client.req("OPTIONS", "/api/overview")[0] == 405


# --- page and headers ------------------------------------------------------

def test_page_carries_token_nonce_and_strict_headers(client, server):
    st, hd, body = client.req("GET", "/")
    html = body.decode()
    assert st == 200 and server.token in html
    assert "__TOKEN__" not in html and "__NONCE__" not in html
    nonce = re.search(r'<script nonce="([^"]+)"', html).group(1)
    csp = hd["Content-Security-Policy"]
    assert f"'nonce-{nonce}'" in csp and "default-src 'none'" in csp
    assert "unsafe-inline" not in csp
    assert hd["X-Content-Type-Options"] == "nosniff"
    # data is only ever inserted as text
    assert ".innerHTML" not in html and "insertAdjacentHTML" not in html


def test_json_content_type_and_nosniff(client):
    _, hd, _ = client.req("GET", "/api/overview")
    assert hd["Content-Type"].startswith("application/json")
    assert hd["X-Content-Type-Options"] == "nosniff"


def test_foreign_host_header_is_rejected(client):
    assert client.req("GET", "/api/overview",
                      headers={"Host": "evil.example:80"})[0] == 403
    assert client.req("GET", "/", headers={"Host": "evil.example"})[0] == 403


# --- settings redaction ----------------------------------------------------

def test_settings_never_expose_credentials(client, monkeypatch, patch_settings):
    secret_env = "zz-super-secret-env-value-123456"
    monkeypatch.setenv("MY_SERVICE_TOKEN", secret_env)
    patch_settings(
        repos=[R], audit_dir=settings.audit_dir,
        notify_url="https://ntfy.example/private-topic-abcdef",
        direct_triage_key_env="OPENROUTER_API_KEY",
        opencode_config_content=(
            '{"provider":{"x":{"options":{"apiKey":"hunter2hunter2"}}},'
            f'"note":"{secret_env}"}}'),
        agent_commands={"g": {"command": "g --x", "vendor": "v",
                              "env": ["G_API_KEY"]}})
    st, _, raw = client.req("GET", "/api/settings")
    text = raw.decode()
    assert st == 200
    for leaked in ("private-topic-abcdef", "hunter2hunter2", secret_env,
                   "OPENROUTER_API_KEY"):
        assert leaked not in text
    data = json.loads(text)["settings"]
    assert data["direct_triage_key_env"] == ui.REDACTED
    assert data["notify_url"] == ui.REDACTED
    assert data["repos"] == [R]


def test_redact_helper():
    assert ui.redact("some_api_key", "abc") == ui.REDACTED
    assert ui.redact("some_token", "") == ""
    assert ui.redact("agent_commands", {"x": {"my_secret": "v", "ok": "fine"}}) \
        == {"x": {"my_secret": ui.REDACTED, "ok": "fine"}}
    assert ui.redact("bot_name", "AGENT-REVIEW-BOT-3") == "AGENT-REVIEW-BOT-3"
    assert ui.redact("x", "sk-or-v1-abcdef0123456789abcdef0123") == ui.REDACTED


# --- clear failures --------------------------------------------------------

def _body(**kw):
    b = {"repo": R, "kind": "pr", "number": 2, "key": SHA}
    b.update(kw)
    return b


def test_clear_failures_removes_only_the_target(client, audit):
    populate(audit)
    ledger.append(R, "pr", 2, SHA2, "failed", error="other key")
    ledger.append(R, "pr", 6, SHA, "failed", error="other item")
    st, d = client.post(_body())
    assert st == 200 and d == {"removed": 3}
    assert ledger.failure_count(R, "pr", 2, SHA) == 0
    assert ledger.failure_count(R, "pr", 2, SHA2) == 1
    assert ledger.failure_count(R, "pr", 6, SHA) == 1
    assert ledger.has_done(R, "pr", 1, SHA)
    assert ledger.has_done(R, "pr", 3, SHA2)          # security_blocked row
    assert client.post(_body())[0] == 404             # nothing left to clear


def test_clear_failures_requires_the_token(client, audit):
    populate(audit)
    assert client.post(_body(), token=False)[0] == 403
    assert client.post(_body(), extra={ui.TOKEN_HEADER: "wrong"})[0] == 403
    assert ledger.failure_count(R, "pr", 2, SHA) == 3


def test_clear_failures_rejects_cross_site_requests(client, audit):
    populate(audit)
    assert client.post(_body(), origin=False)[0] == 403
    assert client.post(_body(), extra={"Origin": "http://evil.example"})[0] == 403
    assert client.post(_body(), extra={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert client.post(_body(), ctype="text/plain")[0] == 415
    assert ledger.failure_count(R, "pr", 2, SHA) == 3


@pytest.mark.parametrize("bad", [
    {"repo": "evil/other"}, {"repo": "../x"}, {"repo": None},
    {"kind": "commit"}, {"number": "2; rm"}, {"number": True},
    {"number": -1}, {"number": 1.5}, {"key": "../../etc"},
    {"key": "comments:2"}, {"key": "XYZ"}, {"key": None},
])
def test_clear_failures_validates_input(client, audit, bad):
    populate(audit)
    assert client.post(_body(**bad))[0] == 400
    assert ledger.failure_count(R, "pr", 2, SHA) == 3


def test_clear_failures_rejects_bad_bodies(client, server):
    assert client.post([1, 2])[0] == 400
    h = {"Content-Type": "application/json", ui.TOKEN_HEADER: server.token,
         "Origin": f"http://{client.host}"}
    assert client.req("POST", "/api/clear-failures", body="{nope",
                      headers=h)[0] == 400
    assert client.req("POST", "/api/clear-failures", body="x" * 9000,
                      headers=h)[0] == 413
    assert client.req("POST", "/api/other", body="{}", headers=h)[0] == 404


# --- path safety -----------------------------------------------------------

@pytest.mark.parametrize("q", [
    "repo=../../etc&kind=pr&number=1&key=" + SHA,
    "repo=evil/other&kind=pr&number=1&key=" + SHA,
    f"repo={R}&kind=pr&number=1&key=../../../../etc",
    f"repo={R}&kind=pr&number=1&key={SHA}/..",
    f"repo={R}&kind=pr&number=1&key=%2e%2e%2f%2e%2e",
    f"repo={R}&kind=issue&number=1&key={SHA}",
    f"repo={R}&kind=pr&number=1&key=comments:1",
    f"repo={R}&kind=pr&number=../1&key={SHA}",
    f"repo={R}&kind=nope&number=1&key={SHA}",
])
def test_review_rejects_path_tricks(client, q):
    st, d = client.get("/api/review?" + q)
    assert st == 400 and "error" in d


def test_review_rejects_a_symlink_out_of_the_reviews_dir(client, audit, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "summary.md").write_text("secret outside text")
    pr_dir = audit / PR_BASE / "PR-7"
    pr_dir.mkdir(parents=True)
    (pr_dir / SHA).symlink_to(outside, target_is_directory=True)
    st, d = client.get(f"/api/review?repo={R}&kind=pr&number=7&key={SHA}")
    assert st == 400 and "secret" not in json.dumps(d)


# --- binding ---------------------------------------------------------------

@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_hosts_are_allowed(host):
    ui.check_bind(host, False)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "example.com", "::"])
def test_non_loopback_host_is_refused_without_the_flag(host):
    with pytest.raises(ValueError, match="allow-remote"):
        ui.check_bind(host, False)
    with pytest.raises(ValueError):
        ui.UIServer((host, 0))
    ui.check_bind(host, True)


def test_cli_refuses_a_remote_host():
    res = CliRunner().invoke(cli.app, ["ui", "--host", "0.0.0.0", "--port", "0"])
    assert res.exit_code == 2
    assert "allow-remote" in res.output

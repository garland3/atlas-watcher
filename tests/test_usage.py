"""Usage telemetry: parsing, unwrap, recording, OpenRouter delta, costs."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from atlas_watcher import cli, direct, usage
from atlas_watcher.config import settings

# Real output captured from `claude --print --output-format json` (trimmed).
CLAUDE_OK = json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "result": "ok",
    "total_cost_usd": 0.713248,
    "usage": {"input_tokens": 2, "cache_creation_input_tokens": 44567,
              "cache_read_input_tokens": 0, "output_tokens": 4},
    "modelUsage": {"claude-x": {"inputTokens": 2, "costUSD": 0.713248}},
})
CLAUDE_ERR = json.dumps({
    "type": "result", "is_error": True, "result": "Invalid API key · Fix",
    "total_cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0},
    "modelUsage": {}})
# Real `opencode run --format json` events (trimmed).
OC = "\n".join([
    json.dumps({"type": "step_start", "sessionID": "ses_1", "part": {}}),
    json.dumps({"type": "text", "sessionID": "ses_1",
                "part": {"type": "text", "text": "hello "}}),
    json.dumps({"type": "text", "sessionID": "ses_1",
                "part": {"type": "text", "text": "world"}}),
])
# Real codex error events observed when the account was capped.
CODEX_ERR = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "t"}),
    json.dumps({"type": "turn.started"}),
    json.dumps({"type": "error", "message": "You've hit your usage limit."}),
    json.dumps({"type": "turn.failed",
                "error": {"message": "You've hit your usage limit."}}),
])


def test_detect():
    assert usage.detect(["claude", "--print"]) == "claude-json"
    assert usage.detect(["/x/claude", "-p"]) == "claude-json"
    assert usage.detect(["claude"]) is None
    assert usage.detect(["claude", "--print", "--output-format", "text"]) is None
    assert usage.detect(["opencode", "run", "--auto"]) == "opencode-json"
    assert usage.detect(["opencode", "run", "--format", "json"]) is None
    assert usage.detect(["opencode", "mcp"]) is None
    assert usage.detect(["codex", "exec", "--x"]) == "codex-jsonl"
    assert usage.detect(["grok", "--prompt-file", "x"]) is None
    assert usage.detect([]) is None


def test_add_flags():
    assert usage.add_flags(["claude", "--print"], "claude-json")[-2:] == [
        "--output-format", "json"]
    assert usage.add_flags(["opencode", "run"], "opencode-json")[-2:] == [
        "--format", "json"]
    assert usage.add_flags(["codex", "exec"], "codex-jsonl")[-1] == "--json"
    assert usage.add_flags(["x"], None) == ["x"]


def test_format_for_respects_switch_and_triage(monkeypatch):
    assert usage.format_for("dclaude") == "claude-json"
    assert usage.format_for("dclaude", tools=False, parsed_stdout=True) \
        == "claude-json"
    assert usage.format_for("codex") == "codex-jsonl"
    assert usage.format_for("codex", tools=False, parsed_stdout=True) is None
    monkeypatch.setattr(settings, "usage_capture", False)
    assert usage.format_for("dclaude") is None


def test_unwrap_claude(tmp_path):
    f = tmp_path / "o"
    f.write_text(CLAUDE_OK)
    u = usage.unwrap_file(f, "claude-json")
    assert f.read_text() == "ok\n"
    assert u == {"model": "claude-x", "input_tokens": 2, "output_tokens": 4,
                 "cache_read_tokens": 0, "cache_write_tokens": 44567,
                 "cost_usd": 0.713248}


def test_unwrap_claude_error_text_reaches_classifiers(tmp_path):
    f = tmp_path / "o"
    f.write_text(CLAUDE_ERR)
    usage.unwrap_file(f, "claude-json")
    assert f.read_text().startswith("Invalid API key")


@pytest.mark.parametrize("raw", ["", "not json", "{broken", "[1,2]",
                                 '{"type": "other"}'])
def test_unparseable_leaves_file_and_never_raises(tmp_path, raw):
    f = tmp_path / "o"
    f.write_text(raw)
    assert usage.unwrap_file(f, "claude-json") is None
    assert f.read_text() == raw
    assert usage.unwrap_file(tmp_path / "missing", "claude-json") is None
    assert usage.unwrap_file(f, "no-such-format") is None


def test_unwrap_opencode_text_and_session_usage(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        out = json.dumps({"info": {
            "model": {"id": "m"}, "cost": 0.5,
            "tokens": {"input": 10, "output": 3, "reasoning": 1,
                       "cache": {"read": 4, "write": 2}}}})
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(usage.subprocess, "run", fake_run)
    f = tmp_path / "o"
    f.write_text(OC)
    u = usage.unwrap_file(f, "opencode-json", binary="/bin/opencode")
    assert f.read_text() == "hello \nworld\n"
    assert calls[0][:4] == ["/bin/opencode", "session", "export", "ses_1"]
    assert u["input_tokens"] == 10 and u["cost_usd"] == 0.5
    assert u["cache_write_tokens"] == 2 and u["reasoning_tokens"] == 1


def test_opencode_export_failure_gives_text_but_no_usage(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 30)
    monkeypatch.setattr(usage.subprocess, "run", boom)
    f = tmp_path / "o"
    f.write_text(OC)
    assert usage.unwrap_file(f, "opencode-json") is None
    assert f.read_text() == "hello \nworld\n"


def test_opencode_plain_cli_error_on_stdout_is_kept(tmp_path):
    f = tmp_path / "o"
    f.write_text("Error: rate limit exceeded\n")
    # No JSON events at all: text is a CLI error and survives as-is.
    usage.unwrap_file(f, "opencode-json")
    assert "rate limit exceeded" in f.read_text()


def test_unwrap_codex_errors_become_plain_lines(tmp_path):
    f = tmp_path / "o"
    f.write_text(CODEX_ERR)
    usage.unwrap_file(f, "codex-jsonl")
    assert f.read_text().splitlines()[0] == "You've hit your usage limit."


def test_unwrap_codex_usage_documented_shape(tmp_path):
    f = tmp_path / "o"
    f.write_text("\n".join([
        json.dumps({"type": "item.completed",
                    "item": {"type": "agent_message", "text": "done"}}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 5, "cached_input_tokens": 2,
                              "output_tokens": 1}})]))
    u = usage.unwrap_file(f, "codex-jsonl")
    assert f.read_text() == "done\n"
    assert u == {"input_tokens": 5, "output_tokens": 1, "cache_read_tokens": 2}


def test_record_summarize_sync(tmp_path):
    d = tmp_path / "item"
    d.mkdir()
    usage.record(d, role="manager", agent="a", vendor="v",
                 usage={"input_tokens": 3, "cost_usd": 0.1}, source="s")
    usage.record(d, role="perspective", slot="ux", agent="b", vendor="w",
                 usage={"input_tokens": 4, "cost_usd": 0.2}, source="s")
    usage.record(d, role="x", agent="c", vendor="w", usage=None, source="s")
    usage.record(None, role="x", agent="c", vendor="w",
                 usage={"input_tokens": 1}, source="s")
    usage.record_vendor_cost(d, "openrouter", 0.05)
    usage.record_vendor_cost(d, "openrouter", None)
    usage.sync_ran(d)
    ran = json.loads((d / "metadata.json").read_text())["ran"]["usage"]
    assert len(ran["entries"]) == 2
    assert ran["entries"][1]["slot"] == "ux"
    assert ran["totals"]["input_tokens"] == 7
    assert round(ran["totals"]["cost_usd"], 6) == 0.3
    assert ran["vendor_costs"][0]["cost_usd"] == 0.05
    # metadata.json rewritten by a later review keeps usage via usage.json.
    (d / "metadata.json").write_text("{}")
    usage.sync_ran(d)
    assert len(json.loads((d / "metadata.json").read_text())
               ["ran"]["usage"]["entries"]) == 2


class FakeResp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


def fake_opener(monkeypatch, handler):
    class Op:
        def open(self, req, timeout=None):
            return handler(req, timeout)
    monkeypatch.setattr(usage.urllib.request, "build_opener",
                        lambda *a: Op())


def test_openrouter_usage_reads_data_usage(monkeypatch):
    seen = {}

    def handler(req, timeout):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["timeout"] = timeout
        return FakeResp(json.dumps({"data": {"usage": 25.5}}).encode())

    fake_opener(monkeypatch, handler)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    assert usage.openrouter_usage() == 25.5
    assert seen["url"] == "https://openrouter.ai/api/v1/key"
    assert seen["auth"] == "Bearer sk-or-v1-abc" and seen["timeout"] <= 10


def test_openrouter_absent_or_foreign_key_makes_no_request(monkeypatch):
    def handler(req, timeout):
        raise AssertionError("must not be called")
    fake_opener(monkeypatch, handler)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert usage.openrouter_usage() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-ant-other-vendor")
    assert usage.openrouter_usage() is None   # never sent to a third party
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    monkeypatch.setattr(settings, "openrouter_key_url", "http://x/key")
    assert usage.openrouter_usage() is None   # https only
    monkeypatch.setattr(settings, "openrouter_key_url",
                        "https://openrouter.ai/api/v1/key")
    monkeypatch.setattr(settings, "usage_openrouter", False)
    assert usage.openrouter_usage() is None


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"data": {}}'])
def test_openrouter_errors_record_nothing(monkeypatch, body):
    fake_opener(monkeypatch, lambda r, t: FakeResp(body))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    assert usage.openrouter_usage() is None


def test_openrouter_network_error_is_none(monkeypatch):
    def handler(req, timeout):
        raise OSError("down")
    fake_opener(monkeypatch, handler)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    assert usage.openrouter_usage() is None


def test_openrouter_delta_and_finish(tmp_path, monkeypatch):
    vals = iter([12.0, 12.75])
    monkeypatch.setattr(usage, "openrouter_usage", lambda: next(vals))
    before = usage.openrouter_usage()
    d = tmp_path / "item"
    d.mkdir()
    usage.finish(d, before)
    ran = json.loads((d / "metadata.json").read_text())["ran"]["usage"]
    assert ran["vendor_costs"][0]["cost_usd"] == 0.75
    assert usage.openrouter_delta(None) is None
    monkeypatch.setattr(usage, "openrouter_usage", lambda: 1.0)
    assert usage.openrouter_delta(5.0) is None   # went backwards: ignore
    usage.finish(tmp_path / "missing", 1.0)      # no dir: no-op, no raise


def test_direct_usage_object():
    assert direct._usage_of(
        {"usage": {"prompt_tokens": 7, "completion_tokens": 2, "cost": 0.01}},
        "m") == {"model": "m", "input_tokens": 7, "output_tokens": 2,
                 "cost_usd": 0.01}
    assert direct._usage_of({}, "m") is None
    assert direct._usage_of({"usage": {"x": "y"}}, "m") is None
    assert direct._usage_of(None, "m") is None


def test_direct_records_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(direct, "available", lambda: True)
    monkeypatch.setattr(direct, "complete", lambda *a, **k: direct.DirectResult(
        "text", "m", "openrouter", {"model": "m", "input_tokens": 9}))
    run = direct.run_classifier("security-triage", "p", tmp_path / "o.txt",
                                None, json_mode=True, timeout=5,
                                usage_dir=tmp_path)
    assert run.rc == 0
    e = json.loads((tmp_path / "usage.json").read_text())["entries"][0]
    assert e["source"] == "direct" and e["role"] == "security-triage"
    assert e["input_tokens"] == 9


def _write_item(root, repo, kind, num, key, entries, vcosts=()):
    owner, name = repo.split("/")
    d = root / "reviews" / owner / name / kind / num / key
    d.mkdir(parents=True)
    ran = {"usage": usage.summarize({"entries": list(entries),
                                     "vendor_costs": list(vcosts)})}
    (d / "metadata.json").write_text(json.dumps({"ran": ran}))


def test_collect_costs_groups_and_filters_days(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "reviews_dir", lambda: tmp_path / "reviews")
    now = datetime.now(UTC)

    def ts(days_ago):
        return (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    _write_item(tmp_path, "o/r", "prs", "PR-1", "abc", [
        {"ts": ts(0), "role": "manager", "agent": "dclaude",
         "vendor": "anthropic", "input_tokens": 10, "output_tokens": 2,
         "cost_usd": 0.5},
        {"ts": ts(1), "role": "perspective", "agent": "deepseek",
         "vendor": "openrouter", "input_tokens": 100, "cost_usd": 0.1},
        {"ts": ts(30), "role": "manager", "agent": "dclaude",
         "vendor": "anthropic", "input_tokens": 999, "cost_usd": 9.0},
    ], [{"ts": ts(0), "vendor": "openrouter", "cost_usd": 0.2}])
    _write_item(tmp_path, "o/s", "issues", "ISSUE-2", "comments-1", [
        {"ts": ts(0), "role": "issue-triage", "agent": "dclaude",
         "vendor": "anthropic", "input_tokens": 1, "cost_usd": 0.05}])
    res = usage.collect_costs(7)
    assert res["total"]["calls"] == 3
    assert res["total"]["input_tokens"] == 111
    assert round(res["total"]["cost_usd"], 6) == 0.65
    g = res["groups"]
    assert set(g["repo"]) == {"o/r", "o/s"}
    assert g["role"]["manager"]["calls"] == 1
    assert g["agent"]["dclaude"]["calls"] == 2
    assert g["vendor"]["openrouter"]["input_tokens"] == 100
    assert len(g["day"]) == 2
    assert res["vendor_cost_total_usd"] == 0.2
    assert usage.collect_costs(60)["total"]["calls"] == 4


def test_collect_costs_empty_and_cli(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    monkeypatch.setattr(usage, "reviews_dir", lambda: tmp_path / "nope")
    r = CliRunner().invoke(cli.app, ["costs", "--days", "3"])
    assert r.exit_code == 0 and "last 3 day" in r.output
    r = CliRunner().invoke(cli.app, ["costs", "--json"])
    assert json.loads(r.output)["total"] == {"calls": 0}


# --- end to end through the real launch path ------------------------------

def _fake_claude(tmp_path, body_json, rc=0):
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    p = d / "claude"
    p.write_text(
        "#!/usr/bin/env bash\ncat >/dev/null\n"
        'if [[ " $* " == *" --output-format json "* ]]; then\n'
        f"  printf '%s' '{body_json}'\nelse echo PLAIN-MODE; fi\nexit {rc}\n")
    p.chmod(0o755)
    return str(p)


def test_run_role_unwraps_before_callers_and_records(tmp_path, patch_settings):
    from atlas_watcher import swarm
    ok = json.dumps({"type": "result", "is_error": False, "result": "VERDICT OK",
                     "total_cost_usd": 0.01,
                     "usage": {"input_tokens": 5, "output_tokens": 1},
                     "modelUsage": {"m": {}}})
    exe = _fake_claude(tmp_path, ok)
    patch_settings(
        agent_commands={"fc": {"command": f"{exe} --print", "vendor": "anthropic"}},
        security_triage_agents=["fc"])
    seen = {}
    res = swarm.run_role(
        "security-triage", "prompt", tmp_path / "out.txt",
        log_file=tmp_path / "t.log", usage_dir=tmp_path,
        output_ok=lambda p: seen.setdefault("text", p.read_text()) is not None)
    assert res.agent == "fc"
    assert seen["text"].strip() == "VERDICT OK"        # plain, not JSON
    assert (tmp_path / "out.txt").read_text().strip() == "VERDICT OK"
    e = json.loads((tmp_path / "usage.json").read_text())["entries"][0]
    assert (e["role"], e["agent"], e["vendor"], e["input_tokens"]) == (
        "security-triage", "fc", "anthropic", 5)


def test_run_role_limit_inside_json_still_fails_over(tmp_path, patch_settings,
                                                     cooldown_file):
    from atlas_watcher import cooldown, swarm
    err = json.dumps({"type": "result", "is_error": True,
                      "result": "usage limit reached", "usage": {},
                      "modelUsage": {}})
    exe = _fake_claude(tmp_path, err, rc=1)
    good = tmp_path / "good.sh"
    good.write_text("#!/usr/bin/env bash\ncat >/dev/null\necho GOOD\n")
    good.chmod(0o755)
    patch_settings(
        agent_commands={"fc": {"command": f"{exe} --print", "vendor": "anthropic"},
                        "good": {"command": str(good), "vendor": "openai"}},
        manager_agents=["fc", "good"])
    res = swarm.run_role("manager", "prompt", tmp_path / "out.txt",
                         log_file=tmp_path / "m.log", usage_dir=tmp_path)
    assert res.agent == "good"
    assert cooldown.active_for("anthropic") is not None


def test_unstructured_agent_records_nothing(tmp_path, patch_settings):
    from atlas_watcher import swarm
    good = tmp_path / "good.sh"
    good.write_text("#!/usr/bin/env bash\ncat >/dev/null\necho GOOD\n")
    good.chmod(0o755)
    patch_settings(agent_commands={"good": {"command": str(good), "vendor": "o"}},
                   manager_agents=["good"])
    swarm.run_role("manager", "p", tmp_path / "out.txt",
                   log_file=tmp_path / "m.log", usage_dir=tmp_path)
    assert (tmp_path / "out.txt").read_text().strip() == "GOOD"
    assert not (tmp_path / "usage.json").exists()


def test_sandbox_wrap_appends_flags(patch_settings, tmp_path):
    from atlas_watcher import sandbox
    exe = _fake_claude(tmp_path, "{}")
    patch_settings(agent_commands={"fc": {"command": f"{exe} --print",
                                          "vendor": "a"}})
    assert "--output-format json" in sandbox.wrap("fc", usage_format="claude-json")
    assert "--output-format" not in sandbox.wrap("fc")


def test_swarm_collect_usage(tmp_path, patch_settings):
    from pathlib import Path
    from atlas_watcher import swarm
    exe = _fake_claude(tmp_path, "{}")
    patch_settings(agent_commands={"fc": {"command": f"{exe} --print",
                                          "vendor": "anthropic"}})
    plans = swarm._plans(tmp_path / "sha")
    pl = plans[0]
    pl.logs_dir.mkdir(parents=True, exist_ok=True)
    out, _ = pl.attempt_logs("fc")
    out.write_text(CLAUDE_OK)
    swarm._collect_usage([(pl, "fc")], tmp_path / "sha")
    assert out.read_text() == "ok\n"
    e = json.loads((tmp_path / "sha" / "usage.json").read_text())["entries"][0]
    assert e["slot"] == pl.perspective.name and e["role"] == "perspective"
    assert isinstance(Path(out), Path)


def test_opencode_configs_are_valid_json_with_step_cap():
    for raw in (settings.opencode_config_content,
                settings.opencode_config_content_notools):
        d = json.loads(raw)
        assert d["agents"]["build"]["steps"] == d["agent"]["build"]["steps"] > 0
        assert d["permission"]["task"] == "deny"


# --- credit preflight ------------------------------------------------------

from atlas_watcher import cooldown as _cd  # noqa: E402


@pytest.mark.parametrize("data,expected", [
    ({"limit": 10, "limit_remaining": 0, "usage": 10}, True),
    ({"limit": 10, "limit_remaining": -0.5, "usage": 10.5}, True),
    ({"limit": 10, "usage": 10}, True),               # remaining absent
    ({"limit": 10, "limit_remaining": 3.2, "usage": 6.8}, False),
    ({"limit": None, "limit_remaining": None, "usage": 99}, False),  # unlimited
    ({"usage": 5}, False), ({}, False), (None, False),
    ({"limit": "x", "limit_remaining": "y"}, False),
])
def test_openrouter_exhausted(data, expected):
    assert bool(usage.openrouter_exhausted(data)) is expected


def test_preflight_records_cooldown_when_spent(monkeypatch):
    fake_opener(monkeypatch, lambda r, t: FakeResp(json.dumps({"data": {
        "limit": 5, "limit_remaining": 0, "usage": 5}}).encode()))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    assert usage.preflight_openrouter() is True
    assert _cd.active_for("openrouter") is not None
    # already cooling: not re-recorded (no backoff escalation per pass)
    before = _cd.active_for("openrouter")["consecutive"]
    assert usage.preflight_openrouter() is False
    assert _cd.active_for("openrouter")["consecutive"] == before


@pytest.mark.parametrize("setup", ["nokey", "error", "unlimited", "foreign"])
def test_preflight_does_nothing_otherwise(monkeypatch, setup):
    def boom(r, t):
        raise OSError("down")
    handler = {
        "error": boom,
        "unlimited": lambda r, t: FakeResp(json.dumps({"data": {
            "limit": None, "limit_remaining": None, "usage": 9}}).encode()),
    }.get(setup, lambda r, t: pytest.fail("no request expected"))
    fake_opener(monkeypatch, handler)
    if setup == "nokey":
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    elif setup == "foreign":
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-ant-x")
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abc")
    assert usage.preflight_openrouter() is False
    assert _cd.active_for("openrouter") is None

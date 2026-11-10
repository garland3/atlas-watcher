"""Robustness: double-post protection, transient errors, timeouts."""
from __future__ import annotations

import json
import subprocess

import pytest

from atlas_watcher import errors, gh, git, issue, ledger, pr, post, swarm
from atlas_watcher.errors import TransientInfraError

REPO = "o/r"
SHA = "c" * 40
GOOD_SUMMARY = "## Summary\nx\n\n## Verdict\nApproved.\n"


# --- item 1: idempotent posting ------------------------------------------

@pytest.fixture()
def pr_env(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO])
    sha_dir = tmp_path / "sha"
    sha_dir.mkdir()
    (sha_dir / "summary.md").write_text(GOOD_SUMMARY)
    rows = []
    monkeypatch.setattr(pr, "pr_dir", lambda *a: sha_dir)
    monkeypatch.setattr(pr.security, "assess", lambda *a: {
        "decision": "proceed", "model_verdict": {}, "final_risk": "low"})
    monkeypatch.setattr(pr, "_merge_ran", lambda *a, **k: None)
    monkeypatch.setattr(pr.audit, "sync", lambda **k: None)
    monkeypatch.setattr(pr.ledger, "append", lambda *a, **k: rows.append((a, k)))
    posted = []
    monkeypatch.setattr(
        pr, "post_pr_comment",
        lambda repo, n, path, key: posted.append(key) or "https://c/1")
    meta = {"number": 7, "headRefOid": SHA, "title": "t", "state": "OPEN",
            "isDraft": False}
    return type("E", (), {"dir": sha_dir, "rows": rows, "posted": posted,
                          "meta": meta})


def test_posts_once_and_passes_sha_as_key(pr_env):
    assert pr._process(REPO, pr_env.meta, False) == "done"
    assert pr_env.posted == [SHA]
    assert json.loads((pr_env.dir / "posted.json").read_text())["comment_url"]


def test_recorded_posted_json_skips_post_but_finishes_bookkeeping(pr_env):
    (pr_env.dir / "posted.json").write_text(
        json.dumps({"comment_url": "https://c/0"}))
    assert pr._process(REPO, pr_env.meta, False) == "done"
    assert pr_env.posted == []
    assert pr_env.rows and pr_env.rows[0][1].get("status", "done") == "done"


def test_crash_after_post_then_retry_does_not_repost(pr_env, monkeypatch):
    """Post succeeds, the ledger append dies; the retry must not post."""
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
    monkeypatch.setattr(pr.ledger, "append", flaky)
    with pytest.raises(OSError):
        pr._process(REPO, pr_env.meta, False)
    assert len(pr_env.posted) == 1
    assert pr._process(REPO, pr_env.meta, False) == "done"
    assert len(pr_env.posted) == 1


def test_dry_run_posted_json_is_not_trusted(pr_env):
    (pr_env.dir / "posted.json").write_text(
        json.dumps({"comment_url": "x", "dry_run": True}))
    pr._process(REPO, pr_env.meta, False)
    assert pr_env.posted == [SHA]


def test_issue_recorded_post_not_repeated(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO])
    monkeypatch.setattr(issue, "issue_dir", lambda *a: tmp_path)
    monkeypatch.setattr(issue.security, "assess", lambda *a: {
        "decision": "proceed", "model_verdict": {}, "final_risk": "low"})
    monkeypatch.setattr(issue.audit, "merge_ran", lambda *a, **k: None)
    monkeypatch.setattr(issue.ledger, "append", lambda *a, **k: None)
    (tmp_path / "analysis.md").write_text("a")
    (tmp_path / "comment.md").write_text("Which browser?")
    (tmp_path / "posted.json").write_text(
        json.dumps({"posted": True, "comment_url": "https://c/9"}))
    monkeypatch.setattr(issue, "post_issue_comment",
                        lambda *a: pytest.fail("double post"))
    meta = {"number": 5, "title": "t", "comments": [], "state": "OPEN"}
    assert issue._process(REPO, meta, False) == "done"


# --- item 2: transient infrastructure errors -----------------------------

def _cpe(stderr, rc=1):
    return subprocess.CalledProcessError(rc, ["gh"], stderr=stderr)


@pytest.mark.parametrize("stderr", [
    "fatal: unable to access 'https://github.com/o/r/': Could not resolve host",
    "HTTP 502: Bad Gateway", "HTTP 503", "API rate limit exceeded",
    "error: RPC failed; curl 56 GnuTLS recv error", "connection reset by peer",
    "", "something we have never seen",
])
def test_gh_transport_failure_is_transient(monkeypatch, stderr):
    def fail(*a, **k):
        raise _cpe(stderr)
    monkeypatch.setattr(gh.subprocess, "run", fail)
    with pytest.raises(TransientInfraError):
        gh.view_pr(REPO, 1)


@pytest.mark.parametrize("stderr", [
    "GraphQL: Could not resolve to a PullRequest with the number of 9. (repository.pullRequest)",
    "HTTP 404: Not Found", "HTTP 422: Validation Failed", "HTTP 401: Bad credentials",
    "HTTP 403: Resource not accessible by integration",
])
def test_gh_permanent_failure_is_not_transient(monkeypatch, stderr):
    def fail(*a, **k):
        raise _cpe(stderr)
    monkeypatch.setattr(gh.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        gh.view_pr(REPO, 1)


def test_403_rate_limit_is_transient():
    assert errors.is_transient_stderr("HTTP 403: API rate limit exceeded")


def test_timeout_is_transient_and_every_call_has_one(monkeypatch, patch_settings):
    patch_settings(gh_timeout_secs=7)
    seen = {}

    def hang(args, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(args, kw["timeout"])
    monkeypatch.setattr(gh.subprocess, "run", hang)
    with pytest.raises(TransientInfraError):
        gh.list_open_prs(REPO)
    assert seen["timeout"] == 7


def test_git_calls_carry_a_timeout(monkeypatch, patch_settings, tmp_path):
    patch_settings(git_timeout_secs=11)
    seen = []

    def spy(argv, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(git.subprocess, "run", spy)
    git._git(tmp_path, "status")
    git.has_commit(tmp_path, "abc")
    git.ensure_clone(REPO, tmp_path / "new")
    assert seen == [11, 11, 11]


def test_git_fetch_failure_transient_but_missing_sha_is_not(monkeypatch, tmp_path):
    def fail(argv, **kw):
        raise _cpe("fatal: unable to access: Could not resolve host", 128)
    monkeypatch.setattr(git.subprocess, "run", fail)
    with pytest.raises(TransientInfraError):
        git._git(tmp_path, "fetch", "origin", "main")
    # a failing local command (checkout of an unknown SHA) stays a plain error
    with pytest.raises(subprocess.CalledProcessError):
        git._git(tmp_path, "checkout", "--detach", "deadbeef")


def test_deferred_set_includes_transient():
    assert TransientInfraError in swarm.DEFERRED_ERRORS


def test_transient_error_recorded_deferred_not_failed(monkeypatch, patch_settings):
    patch_settings(repos=[REPO], pr_debounce_secs=0)
    rows = []
    monkeypatch.setattr(ledger, "append", lambda *a, **k: rows.append(k))
    for name, val in (("has_done", False), ("retries_exhausted", False),
                      ("retry_ready", True), ("has_attempt", False)):
        monkeypatch.setattr(ledger, name, lambda *a, _v=val: _v)
    monkeypatch.setattr(pr.gh, "view_pr", lambda r, n: {
        "number": n, "state": "OPEN", "isDraft": False, "headRefOid": SHA})
    monkeypatch.setattr(pr.usage, "openrouter_usage", lambda: None)
    monkeypatch.setattr(pr.usage, "finish", lambda *a: None)

    def boom(*a, **k):
        raise TransientInfraError("net down")
    monkeypatch.setattr(pr, "_process", boom)
    with pytest.raises(TransientInfraError):
        pr.process(REPO, 3, debounce_push=False)
    assert rows[-1]["status"] == "deferred"
    # an ordinary error is still a failure
    monkeypatch.setattr(pr, "_process",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    with pytest.raises(ValueError):
        pr.process(REPO, 3, debounce_push=False)
    assert rows[-1]["status"] == "failed"


# --- item 3: manager salvage and one retry --------------------------------

class _R:
    def __init__(self, agent, rc=0):
        self.agent, self.vendor, self.rc = agent, "v-" + agent, rc


def _manager_env(monkeypatch, tmp_path, behaviours):
    """behaviours: list of (summary_text|None, stdout_text, rc), one per call."""
    monkeypatch.setattr(pr, "_merge_ran", lambda *a, **k: None)
    monkeypatch.setattr(pr.agents, "role_candidates", lambda r: ["a", "b"])
    calls = []

    def fake(role, prompt, out_file, **kw):
        n = len(calls)
        calls.append(kw.get("exclude_agents"))
        summary, stdout, rc = behaviours[min(n, len(behaviours) - 1)]
        out_file.write_text(stdout, encoding="utf-8")
        if summary is not None:
            (tmp_path / "summary.md").write_text(summary, encoding="utf-8")
        return _R("ab"[n] if n < 2 else "b", rc)
    monkeypatch.setattr(pr.swarm, "run_role", fake)
    return calls


def test_manager_salvages_valid_stdout(monkeypatch, tmp_path):
    calls = _manager_env(monkeypatch, tmp_path,
                         [(None, "Here you go:\n" + GOOD_SUMMARY, 0)])
    path = pr._run_manager(REPO, tmp_path, 1)
    assert len(calls) == 1
    text = path.read_text()
    assert text.startswith("## Summary") and "Here you go" not in text


def test_manager_stdout_without_verdict_is_not_salvaged(monkeypatch, tmp_path):
    _manager_env(monkeypatch, tmp_path, [(None, "## Summary\nno verdict\n", 0)])
    with pytest.raises(RuntimeError, match="did not produce"):
        pr._run_manager(REPO, tmp_path, 1)


def test_manager_retries_once_on_next_candidate(monkeypatch, tmp_path):
    calls = _manager_env(monkeypatch, tmp_path, [
        (None, "", 0), (GOOD_SUMMARY, "", 0)])
    path = pr._run_manager(REPO, tmp_path, 1)
    assert path.read_text().count("## Verdict") == 1
    assert calls == [set(), {"a"}]


def test_manager_invalid_verdict_retries_once_then_fails(monkeypatch, tmp_path):
    from atlas_watcher.verdict import InvalidVerdictError
    calls = _manager_env(monkeypatch, tmp_path, [
        ("## Verdict\nLooks good.\n", "", 0)])
    with pytest.raises(InvalidVerdictError):
        pr._run_manager(REPO, tmp_path, 1)
    assert len(calls) == 2                      # bounded: one extra attempt
    assert not (tmp_path / "summary.md").exists()


def test_manager_retry_with_no_second_candidate_reports_first_failure(
        monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "_merge_ran", lambda *a, **k: None)
    monkeypatch.setattr(pr.agents, "role_candidates", lambda r: ["a"])
    n = {"c": 0}

    def fake(role, prompt, out_file, **kw):
        n["c"] += 1
        if n["c"] == 2:
            raise RuntimeError("manager: no usable agent")
        out_file.write_text("")
        return _R("a")
    monkeypatch.setattr(pr.swarm, "run_role", fake)
    with pytest.raises(RuntimeError, match="did not produce"):
        pr._run_manager(REPO, tmp_path, 1)


def test_manager_limit_on_retry_propagates_as_deferral(monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "_merge_ran", lambda *a, **k: None)
    monkeypatch.setattr(pr.agents, "role_candidates", lambda r: ["a", "b"])
    n = {"c": 0}

    def fake(role, prompt, out_file, **kw):
        n["c"] += 1
        if n["c"] == 2:
            raise swarm.AgentLimitError("cooling")
        out_file.write_text("")
        return _R("a")
    monkeypatch.setattr(pr.swarm, "run_role", fake)
    with pytest.raises(swarm.AgentLimitError):
        pr._run_manager(REPO, tmp_path, 1)


# --- items 4 and 5: launch failures and hung agents -----------------------

import os
import signal
import time
from pathlib import Path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:   # a zombie is dead for our purposes
        return "Z" not in Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1][:3]
    except OSError:
        return False


def _hung_agent(tmp_path) -> tuple[Path, Path]:
    """A fake agent that ignores TERM and leaves a TERM-ignoring child."""
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "agent.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "trap '' TERM\n"
        f"( trap '' TERM; echo $BASHPID > {pidfile}; while :; do sleep 1; done ) &\n"
        "while :; do sleep 1; done\n")
    script.chmod(0o755)
    return script, pidfile


def test_runner_escalates_to_kill_and_session_reap_gets_children(
        tmp_path, patch_settings):
    """The runner's `timeout -k` kills the TERM-ignoring agent (137); the
    session reap (what _wait_round does for a tmux pane) kills its child."""
    patch_settings(agent_timeout_secs=1, agent_kill_grace_secs=1)
    script, pidfile = _hung_agent(tmp_path)
    runner, done = tmp_path / "r.sh", tmp_path / "done"
    (tmp_path / "p").write_text("x")
    swarm._write_runner(runner, agent_cmd=str(script), prompt=tmp_path / "p",
                        stdout_log=tmp_path / "o", stderr_log=tmp_path / "e",
                        done=done)
    runner.write_text(runner.read_text().replace("sleep 30", "true"))
    t0 = time.monotonic()
    # new session, like a tmux pane
    proc = subprocess.run(["bash", str(runner)], check=True, timeout=60,
                          start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert time.monotonic() - t0 < 30
    assert swarm._sentinel_rc(done) in swarm.TIMEOUT_RCS
    pid = int(pidfile.read_text())
    assert _alive(pid), "precondition: timeout alone leaves the child"
    sid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[3])
    assert swarm._kill_session(sid) >= 1
    time.sleep(0.3)
    assert not _alive(pid)


def test_wait_round_reaps_pane_sessions(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    script, pidfile = _hung_agent(tmp_path)
    pane = subprocess.Popen(["bash", str(script)], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.1)
    child = int(pidfile.read_text())
    done = tmp_path / "done"
    done.write_text("0\n")
    pl = NS(perspective=NS(name="s"), done_path=done)
    monkeypatch.setattr(swarm, "_pane_pids", lambda s: [pane.pid])
    monkeypatch.setattr(swarm.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0))
    swarm._wait_round("sess", [(pl, "x")])
    pane.wait(timeout=5)
    time.sleep(0.3)
    assert not _alive(child) and pane.returncode == -signal.SIGKILL


def test_launch_single_escalates_to_kill_and_reaps_children(
        tmp_path, monkeypatch, patch_settings):
    patch_settings(agent_timeout_secs=1, agent_kill_grace_secs=1)
    script, pidfile = _hung_agent(tmp_path)
    monkeypatch.setattr(swarm.sandbox, "wrap", lambda *a, **k: str(script))
    t0 = time.monotonic()
    rc = swarm._launch_single("x", "prompt", tmp_path / "out",
                              tmp_path / "log", None)
    assert time.monotonic() - t0 < 30
    assert rc in swarm.TIMEOUT_RCS
    time.sleep(0.2)
    assert not _alive(int(pidfile.read_text()))


def test_hard_backstop_kills_a_stuck_launcher(tmp_path, monkeypatch,
                                              patch_settings):
    patch_settings(agent_timeout_secs=1, agent_kill_grace_secs=0)
    monkeypatch.setattr(swarm.sandbox, "wrap", lambda *a, **k: "true")
    monkeypatch.setattr(swarm, "_timeout_cmd",
                        lambda: "sleep 300; #")      # `timeout` never returns
    monkeypatch.setattr(swarm.settings, "agent_timeout_secs", -59)
    assert swarm._launch_single("x", "p", tmp_path / "o", tmp_path / "l",
                                None) == 124


@pytest.mark.parametrize("rc,infra", [(124, False), (137, False), (1, False),
                                      (125, True), (126, True), (127, True)])
def test_run_role_fails_over_only_on_launch_failures(
        tmp_path, monkeypatch, patch_settings, fake_binaries, rc, infra):
    patch_settings(manager_agents=["a", "b"], min_swarm_vendors=1)
    fake_binaries.update({"dclaude", "codex"})
    monkeypatch.setattr(swarm.agents, "role_candidates",
                        lambda r: ["dclaude", "codex"])
    ran = []

    def launch(agent, *a, **k):
        ran.append(agent)
        return rc if len(ran) == 1 else 0
    monkeypatch.setattr(swarm, "_launch_single", launch)
    monkeypatch.setattr(swarm.usage, "format_for", lambda *a, **k: None)
    try:
        res = swarm.run_role("manager", "p", tmp_path / "o",
                             raise_on_failure=False)
    except RuntimeError:
        res = None
    if infra:
        assert ran == ["dclaude", "codex"] and res.agent == "codex"
    else:
        assert ran == ["dclaude"] and res.rc == rc


def test_run_role_launch_failure_on_last_candidate_fails_loudly(
        tmp_path, monkeypatch, fake_binaries):
    fake_binaries.add("dclaude")
    monkeypatch.setattr(swarm.agents, "role_candidates", lambda r: ["dclaude"])
    monkeypatch.setattr(swarm, "_launch_single", lambda *a, **k: 127)
    monkeypatch.setattr(swarm.usage, "format_for", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="no usable agent"):
        swarm.run_role("manager", "p", tmp_path / "o", raise_on_failure=False)


def test_classify_round_fails_over_on_launch_rc_but_not_on_timeout(tmp_path):
    from types import SimpleNamespace as NS
    results = {}
    for rc in (124, 127):
        pl = NS(perspective=NS(name="s", role="perspective"),
                done_path=tmp_path / f"d{rc}", findings_path=tmp_path / f"f{rc}",
                prompt_path=tmp_path / "prompt",
                attempt_logs=lambda a: (tmp_path / "so", tmp_path / "se"))
        pl.done_path.write_text(f"{rc}\n")
        excluded, resolved = set(), set()
        n = swarm._classify_round([(pl, "dclaude")], {}, set(), excluded,
                                  resolved)
        results[rc] = (n, excluded, resolved)
    assert results[127] == (1, {"dclaude"}, set())
    assert results[124][0] == 0 and results[124][2] == {"s"}


# --- items 7 and 8: pass summary, alerts, status --------------------------

from atlas_watcher import cli, cooldown, health, locks, notify  # noqa: E402


@pytest.fixture()
def sent(monkeypatch, patch_settings):
    patch_settings(repos=[REPO], notify_url="https://ntfy.example/t",
                   alert_interval_secs=3600, alert_failed_passes=2)
    msgs = []
    monkeypatch.setattr(notify, "send", lambda m, title="x": msgs.append(m) or True)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(health, "_now", lambda: clock["t"])
    return type("S", (), {"msgs": msgs, "clock": clock})


def _scan_env(monkeypatch, outcomes, prs=(1, 2), issues=()):
    monkeypatch.setattr(cli, "_blocked_pass", lambda: False)
    monkeypatch.setattr(cli, "_skip_item", lambda *a: False)
    monkeypatch.setattr(cli.gh, "list_open_prs", lambda r: list(prs))
    monkeypatch.setattr(cli.gh, "list_open_issues", lambda r: list(issues))

    def proc(repo, n, dry_run=False):
        o = outcomes[n]
        if isinstance(o, BaseException):
            raise o
        return o
    monkeypatch.setattr(cli.pr_mod, "process", proc)
    monkeypatch.setattr(cli.issue_mod, "process", proc)


def test_scan_counts_every_outcome(monkeypatch, sent):
    _scan_env(monkeypatch, {
        1: "done", 2: "skipped:ledger", 3: "blocked",
        4: ValueError("x"), 5: TransientInfraError("net"),
        6: "skipped:backoff", 7: locks.RepoBusyError("busy")},
        prs=(1, 2, 3, 4, 5, 6, 7))
    stats = health.PassStats()
    cli._scan_repo(REPO, False, stats)
    d = stats.as_dict()
    assert (d["seen"], d["reviewed"], d["failed"], d["deferred"],
            d["blocked"]) == (7, 1, 1, 1, 1)
    assert d["skipped"] == {"ledger": 1, "backoff": 1, "busy": 1}
    line = stats.line()
    assert "seen=7" in line and "failed=1" in line and "deferred=1" in line


def test_list_failure_and_truncation_are_visible(monkeypatch, sent, patch_settings):
    patch_settings(repos=[REPO], list_limit=2)
    _scan_env(monkeypatch, {1: "done", 2: "done"})
    monkeypatch.setattr(cli.gh, "list_open_issues",
                        lambda r: (_ for _ in ()).throw(TransientInfraError("x")))
    stats = health.PassStats()
    cli._scan_repo(REPO, False, stats)
    assert stats.list_failures == [f"{REPO} issues"]
    assert stats.truncated == [f"{REPO} PRs"]
    assert "LIST FAILURES" in stats.line() and "TRUNCATED" in stats.line()


def test_one_pass_logs_summary_and_records_health(monkeypatch, sent):
    _scan_env(monkeypatch, {1: "done", 2: "done"})
    for fn in ("refresh_binaries",):
        monkeypatch.setattr(cli.agents, fn, lambda: None)
    monkeypatch.setattr(cli.sandbox, "preflight", lambda: None)
    monkeypatch.setattr(cli.usage_mod, "preflight_openrouter", lambda: False)
    monkeypatch.setattr(cli.audit, "sync", lambda **k: None)
    stats = cli._one_pass(dry_run=False)
    assert stats.reviewed == 2
    assert health._load()["last_pass"]["summary"]["reviewed"] == 2
    assert any("seen=2" in l for l in cli.status_lines())


def test_alert_on_every_repo_list_failure_is_rate_limited(sent):
    stats = health.PassStats(repos={REPO}, list_failures=[f"{REPO} PRs"])
    health.record_pass(stats)
    health.record_pass(stats)                 # 15 minutes later: no repeat
    assert len(sent.msgs) == 1
    sent.clock["t"] += 3601
    health.record_pass(stats)
    assert len(sent.msgs) == 2
    assert "ntfy" not in sent.msgs[0] and REPO not in sent.msgs[0]


def test_no_alert_when_only_one_repo_of_two_fails_listing(sent):
    health.record_pass(health.PassStats(
        repos={REPO, "a/b"}, list_failures=[f"{REPO} PRs"]))
    assert sent.msgs == []


def test_consecutive_failed_passes_alert_and_reset(sent):
    bad = health.PassStats(failed=2, seen=2)
    good = health.PassStats(reviewed=1, seen=1)
    health.record_pass(bad)
    assert sent.msgs == []
    health.record_pass(good)                 # resets the counter
    health.record_pass(bad)
    assert sent.msgs == []
    health.record_pass(bad)                  # 2 in a row
    assert len(sent.msgs) == 1 and "2 consecutive" in sent.msgs[0]


def test_all_roles_cooling_alerts_once(monkeypatch, sent, fake_binaries,
                                       patch_settings):
    patch_settings(repos=[REPO], notify_url="https://ntfy.example/t",
                   perspective_agents=["dclaude"], generic_a_agents=["dclaude"],
                   generic_b_agents=["dclaude"], manager_agents=["dclaude"],
                   security_triage_agents=["dclaude"],
                   issue_triage_agents=["dclaude"])
    fake_binaries.add("dclaude")
    cooldown.record("anthropic", cooldown.LimitInfo("limit", time.time() + 3600))
    assert cli._blocked_pass() is True and cli._blocked_pass() is True
    assert len(sent.msgs) == 1 and "cooling" in sent.msgs[0]


def test_exhausting_retries_alerts_without_upstream_text(monkeypatch, sent,
                                                         patch_settings):
    patch_settings(repos=[REPO], notify_url="https://ntfy.example/t",
                   max_retries=1, pr_debounce_secs=0)
    monkeypatch.setattr(ledger, "append", lambda *a, **k: None)
    for name, val in (("has_done", False), ("retries_exhausted", False),
                      ("retry_ready", True), ("has_attempt", False)):
        monkeypatch.setattr(ledger, name, lambda *a, _v=val: _v)
    monkeypatch.setattr(pr.gh, "view_pr", lambda r, n: {
        "number": n, "state": "OPEN", "isDraft": False, "headRefOid": SHA,
        "title": "SECRET TITLE"})
    monkeypatch.setattr(pr.usage, "openrouter_usage", lambda: None)
    monkeypatch.setattr(pr.usage, "finish", lambda *a: None)
    monkeypatch.setattr(pr, "_process",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("SECRET")))
    # exhausted only after the failed row is written
    monkeypatch.setattr(ledger, "append",
                        lambda *a, **k: monkeypatch.setattr(
                            ledger, "retries_exhausted", lambda *a: True))
    with pytest.raises(ValueError):
        pr.process(REPO, 9, debounce_push=False)
    assert len(sent.msgs) == 1
    assert f"{REPO}#9" in sent.msgs[0] and "SECRET" not in sent.msgs[0]


def test_status_reports_items_cooldowns_and_stuck(tmp_path, monkeypatch, sent,
                                                  patch_settings):
    patch_settings(repos=[REPO], max_retries=2, stuck_deferred_count=2,
                   pr_debounce_secs=1200, retry_backoff_base_secs=10**9)
    monkeypatch.setattr(ledger, "ledger_file", lambda: tmp_path / "l.jsonl")
    ledger.append(REPO, "pr", 1, "a" * 40, status="failed", error="boom")
    ledger.append(REPO, "pr", 1, "a" * 40, status="failed", error="boom2")
    for _ in range(3):
        ledger.append(REPO, "pr", 2, "b" * 40, status="deferred", error="net")
    ledger.append(REPO, "pr", 3, "c" * 40)                       # done: hidden
    cooldown.record("openrouter", cooldown.LimitInfo("spent", time.time() + 99))
    from atlas_watcher import debounce
    monkeypatch.setattr(debounce, "debounce_file", lambda: tmp_path / "d.json")
    monkeypatch.setattr(debounce, "_now", lambda: 1000.0)
    (tmp_path / "d.json").write_text(json.dumps(
        {f"{REPO}#7": {"sha": "d" * 40, "first_seen": 900.0, "last_seen": 900.0}}))
    text = "\n".join(cli.status_lines())
    assert "openrouter: until" in text
    assert "exhausted (gave up" in text and "o/r pr #1" in text
    assert "o/r pr #2" in text and "deferred 3 times" in text
    assert "#3" not in text
    assert "o/r#7" in text and "1100s left" in text


# --- item 9: ledger robustness --------------------------------------------

import threading  # noqa: E402


def test_concurrent_appends_lose_nothing(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO])
    monkeypatch.setattr(ledger, "ledger_file", lambda: tmp_path / "l.jsonl")

    def work(k):
        for i in range(40):
            ledger.append(REPO, "pr", k, f"{i}")
    ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    lines = (tmp_path / "l.jsonl").read_text().splitlines()
    assert len(lines) == 240 and all(json.loads(l) for l in lines)


def test_reconcile_is_atomic_and_drops_unbacked_done(tmp_path, monkeypatch,
                                                     patch_settings):
    patch_settings(repos=[REPO])
    path = tmp_path / "l.jsonl"
    monkeypatch.setattr(ledger, "ledger_file", lambda: path)
    monkeypatch.setattr(ledger, "pr_dir", lambda r, n, k: tmp_path / f"pr{n}")
    ledger.append(REPO, "pr", 1, "k")                 # done, no posted.json
    path.write_text(path.read_text() + "garbage line\n")
    seen = {}
    real = os.replace
    monkeypatch.setattr(ledger.os, "replace",
                        lambda a, b: seen.update(tmp=str(a)) or real(a, b))
    kept, dropped = ledger.reconcile()
    assert (kept, dropped) == (1, 1)
    assert seen["tmp"].endswith(".tmp") and not Path(seen["tmp"]).exists()
    assert path.read_text() == "garbage line\n"


def test_stale_limit_log_only_reclassifies_the_latest_failure(
        tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO], max_retries=3)
    monkeypatch.setattr(ledger, "ledger_file", lambda: tmp_path / "l.jsonl")
    for _ in range(3):
        ledger.append(REPO, "pr", 1, "k", status="failed", error="x")
    judged = []

    def was_limit(rec):
        judged.append(rec)
        return True            # the CURRENT logs show a limit line
    monkeypatch.setattr(ledger, "_failure_was_limit", was_limit)
    assert ledger.failure_count(REPO, "pr", 1, "k") == 2       # not 0
    assert not ledger.retries_exhausted(REPO, "pr", 1, "k")
    assert len(judged) == 2 and judged[0] is judged[1]          # latest row only


def test_ledger_parsed_once_per_state(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO])
    path = tmp_path / "l.jsonl"
    monkeypatch.setattr(ledger, "ledger_file", lambda: path)
    ledger.append(REPO, "pr", 1, "k")
    ledger._iter_rows().__next__()
    loads = []
    real = json.loads
    monkeypatch.setattr(ledger.json, "loads",
                        lambda s, *a, **k: loads.append(1) or real(s, *a, **k))
    for _ in range(20):
        ledger.has_done(REPO, "pr", 1, "k")
        ledger.failure_count(REPO, "pr", 1, "k")
        ledger.retry_ready(REPO, "pr", 1, "k")
    assert loads == []                                  # cache hit every time
    ledger.append(REPO, "pr", 2, "k")                   # invalidates
    assert ledger.has_done(REPO, "pr", 2, "k")


def test_repo_lock_blocks_second_holder_with_clear_error():
    with locks.repo_lock("o/r"):
        with pytest.raises(locks.RepoBusyError, match="another atlas-watcher"):
            locks.repo_lock("o/r", wait_secs=0.1).__enter__()
        with locks.repo_lock("o/other", wait_secs=0.1):   # other repos free
            pass
    with locks.repo_lock("o/r", wait_secs=0.1):            # released
        pass


def test_busy_repo_records_no_ledger_row_and_cli_exits_cleanly(
        monkeypatch, patch_settings, tmp_path):
    patch_settings(repos=[REPO], pr_debounce_secs=0)
    rows = []
    monkeypatch.setattr(ledger, "append", lambda *a, **k: rows.append(k))
    for name, val in (("has_done", False), ("retries_exhausted", False),
                      ("retry_ready", True), ("has_attempt", False)):
        monkeypatch.setattr(ledger, name, lambda *a, _v=val: _v)
    monkeypatch.setattr(pr.gh, "view_pr", lambda r, n: {
        "number": n, "state": "OPEN", "isDraft": False, "headRefOid": SHA})
    monkeypatch.setattr(pr.locks.settings, "repo_lock_wait_secs", 0)
    with locks.repo_lock(REPO):
        with pytest.raises(locks.RepoBusyError):
            pr.process(REPO, 3, debounce_push=False)
        from typer.testing import CliRunner
        res = CliRunner().invoke(cli.app, ["pr", "3", "--repo", REPO])
        assert res.exit_code == 75
    assert rows == []

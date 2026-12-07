"""Swarm orchestration: failover rounds, vendor records, diversity gate.

tmux is never launched: ``_launch_round`` and ``_wait_round`` are replaced by
fakes that simulate each round's outcome by writing sentinel files and logs.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from atlas_watcher import cooldown, swarm
from atlas_watcher.paths import pr_dir

REPO = "sandialabs/atlas-ui-3"


@pytest.fixture()
def sha_dir(tmp_path, monkeypatch) -> Path:
    # Patch data_root BEFORE resolving pr_dir, so no test ever touches the
    # real audit repo.
    monkeypatch.setattr("atlas_watcher.paths.data_root",
                        lambda: tmp_path / "audit")
    d = pr_dir(REPO, 1, "deadbeef")
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture()
def no_tmux(monkeypatch):
    monkeypatch.setattr(swarm, "_launch_round", lambda *a, **k: None)
    monkeypatch.setattr(swarm, "_wait_round", lambda *a, **k: None)


def _plans(sha_dir: Path) -> dict[str, swarm._Plan]:
    return {p.perspective.name: p for p in swarm._plans(sha_dir)}


def _context(sha_dir: Path) -> Path:
    ctx = sha_dir / "context.md"
    if not ctx.is_file():
        ctx.write_text("# PR context\ndummy\n", encoding="utf-8")
    return ctx


def _complete(pl, agent: str) -> None:
    pl.done_path.write_text("0\n", encoding="utf-8")
    pl.findings_path.write_text("## findings\nok\n", encoding="utf-8")


def _limit(pl, agent: str) -> None:
    pl.done_path.write_text("1\n", encoding="utf-8")
    pl.findings_path.unlink(missing_ok=True)
    _, stderr_log = pl.attempt_logs(agent)
    stderr_log.parent.mkdir(parents=True, exist_ok=True)
    stderr_log.write_text("ERROR: usage limit reached\n", encoding="utf-8")


def test_record_vendors_ignores_stubs():
    record = {
        "security": {"agent": "dclaude", "vendor": "anthropic"},
        "generic-a": {"agent": "codex", "vendor": "openai"},
        "generic-b": {"agent": "codex", "vendor": "openai", "stub": True},
    }
    assert swarm.record_vendors(record) == {"anthropic", "openai"}


def test_attempt_log_names_the_agent(tmp_path):
    out = swarm._attempt_log(tmp_path / "manager.log", "dclaude")
    assert out.name == "manager.dclaude.log"
    out = swarm._attempt_log(tmp_path / "manager.log", "opencode-grok")
    assert out.name == "manager.opencode-grok.log"


def test_auth_detection_on_failed_log_tails(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("ERROR: 401 Unauthorized\n", encoding="utf-8")
    assert swarm._auth_from_logs(log) is True
    log.write_text("Please run /login to continue\n", encoding="utf-8")
    assert swarm._auth_from_logs(log) is True
    log.write_text("some other crash\n", encoding="utf-8")
    assert swarm._auth_from_logs(log) is False
    # Quoted content far from the tail (an echoed prompt citing HTTP 401
    # docs) must not read as an auth error: only the tail is examined.
    log.write_text("+docs say 401 Unauthorized here\n" * 500
                   + "plain crash output\n" * 300, encoding="utf-8")
    assert swarm._auth_from_logs(log) is False


def test_classify_round_stub_ordinary_failures(sha_dir):
    pl = _plans(sha_dir)["security"]
    pl.done_path.write_text("1\n", encoding="utf-8")  # rc=1, no findings
    record, seen, excluded, resolved = {}, set(), set(), set()
    failures = swarm._classify_round([(pl, "dclaude")], record, seen,
                                     excluded, resolved)
    assert failures == 0
    assert pl.findings_path.is_file() and swarm._is_stub(pl.findings_path)
    assert record["security"] == {"agent": "dclaude", "vendor": "anthropic",
                                  "stub": True}
    assert "security" in resolved and "dclaude" not in excluded


def test_classify_round_fails_over_limits(sha_dir, cooldown_file):
    pl = _plans(sha_dir)["security"]
    _limit(pl, "dclaude")
    record, seen, excluded, resolved = {}, set(), set(), set()
    failures = swarm._classify_round([(pl, "dclaude")], record, seen,
                                     excluded, resolved)
    assert failures == 1
    assert "dclaude" in excluded and "security" not in resolved
    assert cooldown.active_for("anthropic") is not None
    assert record == {}  # nothing resolved — the slot waits for its next round


def test_classify_round_records_completions(sha_dir):
    pl = _plans(sha_dir)["generic-a"]
    _complete(pl, "codex")
    record, seen, excluded, resolved = {}, set(), set(), set()
    failures = swarm._classify_round([(pl, "codex")], record, seen, excluded,
                                     resolved)
    assert failures == 0
    assert record["generic-a"] == {"agent": "codex", "vendor": "openai"}
    assert seen == {"openai"}


def test_swarm_completes_and_writes_the_record(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch):
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    by_agent = {"security": "dclaude", "correctness": "dclaude",
                "architecture": "dclaude", "testing": "dclaude",
                "performance": "dclaude", "ux": "dclaude",
                "evidence": "dclaude", "generic-a": "codex",
                "generic-b": "cline"}

    def launch(session, launches, checkout, context_file):
        for pl, agent in launches:
            assert agent == by_agent[pl.perspective.name]
            _complete(pl, agent)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    assert record["security"] == {"agent": "dclaude", "vendor": "anthropic"}
    assert record["generic-b"] == {"agent": "cline", "vendor": "cline"}
    saved = json.loads((sha_dir / "agents.json").read_text(encoding="utf-8"))
    assert saved == record


def test_swarm_fails_over_a_limited_agent(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # generic-b's primary (cline) hits a limit in round 1; the fallback
    # (dclaude) runs it in round 2. Everything else runs once.
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline", "dclaude"],
                   min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    plans = _plans(sha_dir)
    rounds: list[list[str]] = []

    def launch(session, launches, checkout, context_file):
        rounds.append([pl.perspective.name for pl, _ in launches])
        for pl, agent in launches:
            _complete(pl, agent)
        if len(rounds) == 1:
            _limit(plans["generic-b"], "cline")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    assert len(rounds) == 2
    assert "generic-b" in rounds[0] and rounds[1] == ["generic-b"]
    assert record["generic-b"] == {"agent": "dclaude", "vendor": "anthropic"}
    # the limit was recorded against cline's vendor — and only that vendor
    assert cooldown.active_for("cline") is not None
    assert cooldown.active_for("anthropic") is None
    assert cooldown.active_for("openai") is None


def test_swarm_defers_when_every_candidate_is_cooling(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    cooldown.record("cline", cooldown.LimitInfo("usage limit reached",
                                                time.time() + 600))
    with pytest.raises(swarm.AgentLimitError) as excinfo:
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    assert excinfo.value.reset_ts is not None
    # nothing ran: the record (if written) is empty
    saved = (sha_dir / "agents.json")
    assert not saved.exists() or json.loads(saved.read_text()) == {}


def test_swarm_defers_when_diversity_cannot_be_met(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # Every role runs on xai (opencode-grok) — a single-vendor review, which
    # must defer rather than post.
    patch_settings(perspective_agents=["opencode-grok"],
                   generic_a_agents=["opencode-grok"],
                   generic_b_agents=["opencode-grok"],
                   min_swarm_vendors=2)
    fake_binaries.add("opencode-grok")

    def launch(session, launches, checkout, context_file):
        for pl, _ in launches:
            _complete(pl, "opencode-grok")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(swarm.VendorDiversityError):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))


def test_swarm_all_agents_failed_ordinarily_is_a_failure(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})

    def launch(session, launches, checkout, context_file):
        for pl, _ in launches:
            pl.done_path.write_text("1\n", encoding="utf-8")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(RuntimeError, match="failed without findings"):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))


def test_swarm_resumes_completed_agents(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    plans = _plans(sha_dir)
    # security perspective already complete from an earlier run
    _complete(plans["security"], "dclaude")
    (sha_dir / "agents.json").write_text(json.dumps(
        {"security": {"agent": "dclaude", "vendor": "anthropic"}}),
        encoding="utf-8")
    launched: list[str] = []

    def launch(session, launches, checkout, context_file):
        launched.extend(pl.perspective.name for pl, _ in launches)
        for pl, _ in launches:
            _complete(pl, "dclaude")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    assert "security" not in launched
    assert len(launched) == 8
    # the resumed entry survived the merge
    assert record["security"] == {"agent": "dclaude", "vendor": "anthropic"}


def test_wait_round_deadline_synthesizes_timed_out_sentinels(
        sha_dir, patch_settings, monkeypatch):
    # A runner killed before writing its sentinel must not hang the wait
    # loop forever: the deadline synthesizes `timed_out` sentinels.
    patch_settings(agent_timeout_secs=1, agent_kill_grace_secs=0)
    monkeypatch.setattr(swarm, "_WAIT_GRACE_SECS", 0)
    monkeypatch.setattr(swarm, "_POLL_SECS", 0.01)
    monkeypatch.setattr(swarm, "_session_alive", lambda session: True)
    plans = _plans(sha_dir)
    pl = plans["security"]
    started = time.monotonic()
    swarm._wait_round("no-such-session", [(pl, "dclaude")])
    assert time.monotonic() - started < 10
    assert pl.done_path.read_text().strip() == "timed_out"


def test_diversity_shortfall_from_stubs_is_a_plain_failure(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # One vendor produced findings; the other slots crashed ordinarily.
    # A retry would stub out again, so this must fail (retry budget)
    # instead of deferring forever.
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["codex"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex"})

    def launch(session, launches, checkout, context_file):
        for pl, agent in launches:
            if pl.perspective.name == "generic-a":
                _complete(pl, agent)
            else:
                pl.done_path.write_text("1\n", encoding="utf-8")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(RuntimeError, match="failed ordinarily"):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))


def test_echoed_prompt_limit_is_not_a_limit(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # The prompt (diff included) contains a fake limit line; a CLI that
    # echoes its input then dies must NOT plant a cooldown for its vendor.
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    planted = "upstream text: quota exceeded — resets Dec 25, 9am\n"
    ctx = sha_dir / "context.md"
    ctx.write_text("# PR context\n" + planted * 40, encoding="utf-8")

    def launch(session, launches, checkout, context_file):
        for pl, agent in launches:
            # the real _launch_round writes each prompt file before launch
            pl.prompt_path.write_text(context_file.read_text(encoding="utf-8"),
                                      encoding="utf-8")
            if pl.perspective.name == "security":
                # simulate a CLI echoing the prompt into stderr, then dying
                pl.done_path.write_text("1\n", encoding="utf-8")
                _, stderr_log = pl.attempt_logs(agent)
                stderr_log.parent.mkdir(parents=True, exist_ok=True)
                stderr_log.write_text(context_file.read_text(encoding="utf-8"),
                                      encoding="utf-8")
            else:
                _complete(pl, agent)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, ctx)
    # no cooldown was planted for anthropic; the slot was stubbed instead
    assert cooldown.active_for("anthropic") is None
    assert record["security"]["stub"] is True


def test_diversity_rerun_succeeds_on_unseen_vendor(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # Every slot completes on one vendor; the diversity gate re-runs a
    # completed slot (generic-b, whose role has a second candidate on
    # another vendor) on an unseen vendor instead of deferring the whole PR.
    patch_settings(perspective_agents=["dclaude"],
                   generic_a_agents=["dclaude"],
                   generic_b_agents=["dclaude", "cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "cline"})
    launched: list[tuple[str, str]] = []

    def launch(session, launches, checkout, context_file):
        for pl, agent in launches:
            launched.append((pl.perspective.name, agent))
            _complete(pl, agent)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    # generic-b was re-run on the unseen vendor and the gate passed
    assert record["generic-b"] == {"agent": "cline", "vendor": "cline"}
    assert record["security"] == {"agent": "dclaude", "vendor": "anthropic"}
    assert ("generic-b", "dclaude") in launched
    assert ("generic-b", "cline") in launched
    # the re-run's backup file was dropped once the re-run succeeded
    assert not (sha_dir / "perspectives" / "generic-b.md.rerun-bak").exists()


def test_diversity_rerun_failure_restores_original_findings(
        sha_dir, patch_settings, fake_binaries, no_tmux, monkeypatch,
        cooldown_file):
    # A diversity re-run that fails ordinarily must not destroy the slot's
    # original findings: they are backed up before the re-run and restored
    # if the attempt does not finish cleanly, and the gate then defers
    # (no stub) instead of turning a finished perspective into a stub.
    patch_settings(perspective_agents=["dclaude"],
                   generic_a_agents=["dclaude"],
                   generic_b_agents=["dclaude", "cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "cline"})
    plans = _plans(sha_dir)

    def launch(session, launches, checkout, context_file):
        for pl, agent in launches:
            if agent == "cline":
                # the re-run agent fails ordinarily (rc=1, no findings)
                pl.done_path.write_text("1\n", encoding="utf-8")
            else:
                _complete(pl, agent)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(swarm.VendorDiversityError):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _context(sha_dir))
    pl = plans["generic-b"]
    # the original findings came back (not a stub), and the backup is gone
    assert not (sha_dir / "perspectives" / "generic-b.md.rerun-bak").exists()
    assert pl.findings_path.read_text().strip() == "## findings\nok"
    assert pl.done_path.read_text().strip() == "0"
    saved = json.loads((sha_dir / "agents.json").read_text(encoding="utf-8"))
    assert saved["generic-b"] == {"agent": "dclaude", "vendor": "anthropic"}
    assert "stub" not in saved["generic-b"]


def test_opencode_missing_provider_credentials_is_an_auth_failure(tmp_path):
    log = tmp_path / "manager.opencode.log"
    log.write_text("Error: Model unavailable: openrouter/openrouter/auto\n",
                   encoding="utf-8")
    assert swarm._auth_from_logs(log) is True



def test_grok_not_signed_in_is_an_auth_failure(tmp_path):
    """grok's CLI with no login prints this on stderr; it must fail over to
    the next candidate instead of stubbing the slot."""
    log = tmp_path / "security.grok.stderr.log"
    log.write_text(
        "Not signed in. To authenticate without a browser, run:\n"
        "  grok login --device-code\n\n"
        "Error: Not signed in. To authenticate without a browser, run:\n",
        encoding="utf-8")
    assert swarm._auth_from_logs(log) is True
    # Review prose that merely mentions it mid-sentence is not an auth error.
    log.write_text("The handler returns 200 when the user is not signed in.\n",
                   encoding="utf-8")
    assert swarm._auth_from_logs(log) is False


def test_swarm_tmux_uses_its_own_server(monkeypatch):
    """A tmux window inherits the SERVER's environment. The swarm must never
    reuse the operator's default server (started by whoever logged in first,
    without the harness's credentials): every tmux call names a socket that
    belongs to this harness process."""
    import inspect
    import os
    argv = swarm._tmux("has-session", "-t", "s")
    assert argv[:3] == ["tmux", "-L", f"atlas-watcher-{os.getpid()}"]
    assert argv[3:] == ["has-session", "-t", "s"]
    src = inspect.getsource(swarm)
    # The only bare ["tmux", ...] argv is the one inside _tmux itself.
    assert src.count('["tmux"') == 1
    assert '"tmux", "-L"' in src


def test_swarm_tmux_server_gets_harness_credentials(tmp_path, monkeypatch):
    """End to end on a real tmux: a runner launched in the swarm's server
    sees a credential that exists only in the harness process's env, even
    when the operator's default server lacks it."""
    import os
    import shutil
    import subprocess
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    monkeypatch.setenv("ATLAS_TEST_CRED", "from-harness")
    out = tmp_path / "seen"
    session = f"atlas-test-{os.getpid()}"
    try:
        subprocess.run(swarm._tmux("new-session", "-d", "-s", session,
                                   "bash", "-c",
                                   f'printf %s "${{ATLAS_TEST_CRED-}}" > {out}'),
                       check=True, timeout=30)
        for _ in range(50):
            if out.is_file():
                break
            time.sleep(0.1)
    finally:
        subprocess.run(swarm._tmux("kill-server"), check=False,
                       capture_output=True)
    assert out.read_text() == "from-harness"


# --- salvage of printed reviews; auth classifier vs review prose ----------

REVIEW = ("## Findings\n" + "\n".join(
    f"- finding {i}: the handler at src/app.py:{i} lacks a check and can be "
    f"spammed by unauthorized callers" for i in range(12)) + "\n")


def _classify_one(sha_dir, stdout="", stderr="", rc=1, name="security"):
    pl = _plans(sha_dir)[name]
    pl.done_path.write_text(f"{rc}\n", encoding="utf-8")
    pl.findings_path.unlink(missing_ok=True)
    so, se = pl.attempt_logs("dclaude")
    so.parent.mkdir(parents=True, exist_ok=True)
    so.write_text(stdout, encoding="utf-8")
    se.write_text(stderr, encoding="utf-8")
    record, seen, excluded, resolved = {}, set(), set(), set()
    failures = swarm._classify_round([(pl, "dclaude")], record, seen,
                                     excluded, resolved)
    return pl, failures, record, excluded, resolved


def test_printed_review_is_salvaged_not_stubbed_nor_auth_failover(sha_dir):
    # Real-world shape: review text mentioning "unauthorized" on stdout,
    # nonzero exit, no findings file.
    pl, failures, record, excluded, resolved = _classify_one(
        sha_dir, stdout=REVIEW)
    assert failures == 0 and not excluded
    assert record["security"] == {"agent": "dclaude", "vendor": "anthropic",
                                  "salvaged": True}
    assert "security" in resolved
    assert not swarm._is_stub(pl.findings_path)
    assert "finding 11" in pl.findings_path.read_text()
    # resumable: the slot now counts as completed
    assert swarm._agent_completed(pl.done_path, pl.findings_path)
    assert swarm.record_vendors(record) == {"anthropic"}


def test_error_only_output_is_stubbed_not_salvaged(sha_dir):
    pl, failures, record, _, _ = _classify_one(
        sha_dir, stdout="Error: model crashed while thinking\n" * 40)
    assert swarm._is_stub(pl.findings_path)
    assert record["security"].get("stub") and "salvaged" not in record["security"]


def test_short_output_is_not_salvaged(sha_dir):
    pl, _, record, _, _ = _classify_one(sha_dir, stdout="No issues found.\n")
    assert record["security"].get("stub")


def test_limit_message_still_wins_over_salvage(sha_dir, cooldown_file):
    pl, failures, record, excluded, _ = _classify_one(
        sha_dir, stdout=REVIEW, stderr="ERROR: usage limit reached\n")
    assert failures == 1 and "dclaude" in excluded and record == {}


def test_written_findings_are_never_overwritten_by_salvage(sha_dir):
    pl = _plans(sha_dir)["security"]
    pl.done_path.write_text("1\n", encoding="utf-8")
    pl.findings_path.write_text("## real\nwritten by the agent\n" * 3)
    so, se = pl.attempt_logs("dclaude")
    so.parent.mkdir(parents=True, exist_ok=True)
    so.write_text(REVIEW)
    se.write_text("")
    swarm._classify_round([(pl, "dclaude")], {}, set(), set(), set())
    assert "written by the agent" in pl.findings_path.read_text()


def test_review_prose_saying_unauthorized_is_not_an_auth_failure(sha_dir):
    _, failures, _, excluded, _ = _classify_one(sha_dir, stdout=REVIEW)
    assert failures == 0 and not excluded


@pytest.mark.parametrize("text", [
    "ERROR: 401 Unauthorized", "Unauthorized", "API Error: 401 Unauthorized",
    "status: 401 unauthorized", "HTTP 401 - unauthorized request",
    "Invalid API key · Please run /login", "Authentication failed",
])
def test_real_cli_auth_errors_are_still_auth(tmp_path, text):
    err, out = tmp_path / "e.log", tmp_path / "o.log"
    err.write_text(text + "\n")
    out.write_text("")
    assert swarm._auth_from_logs(err, stdout=(out,)) is True
    # a CLI that prints its error on stdout as its own line also counts
    err.write_text("")
    out.write_text("some progress\n" + text + "\n")
    if text != "Authentication failed":
        assert swarm._auth_from_logs(err, stdout=(out,)) is True


def test_prose_forms_do_not_trigger_auth(tmp_path):
    for prose in ("This endpoint can be spammed by unauthorized callers.",
                  "an error path lets unauthorized users read data",
                  "The review notes authentication failed tests are missing."):
        err, out = tmp_path / "e.log", tmp_path / "o.log"
        err.write_text("")
        out.write_text(prose + "\n")
        assert swarm._auth_from_logs(err, stdout=(out,)) is False


def test_output_instructions_carry_step_budget_paragraph(tmp_path):
    text = swarm._output_instructions(tmp_path / "x.md", "security")
    assert "limited budget of tool steps" in text
    assert text.index("exit cleanly.") < text.index("limited budget")
    assert text.count('"steps":150') == 0  # prompt text only

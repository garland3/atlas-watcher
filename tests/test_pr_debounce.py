"""PR push debounce: first-seen tracking on disk, gates, bypass."""
from __future__ import annotations

import json

import pytest

from atlas_watcher import debounce, gh, ledger, pr, usage

REPO = "o/r"
SHA1, SHA2 = "a" * 40, "b" * 40


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch, patch_settings):
    patch_settings(repos=[REPO], pr_debounce_secs=1200)
    monkeypatch.setattr(ledger, "ledger_file", lambda: tmp_path / "l.jsonl")
    state = tmp_path / "logs" / "debounce.json"
    monkeypatch.setattr(debounce, "debounce_file", lambda: state)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(debounce, "_now", lambda: clock["t"])
    monkeypatch.setattr(usage, "openrouter_usage", lambda: None)
    monkeypatch.setattr(usage, "finish", lambda *a: None)
    ran = []
    monkeypatch.setattr(pr, "_process", lambda r, m, d, f=False: ran.append(m) or "done")
    holder = {"sha": SHA1}
    monkeypatch.setattr(gh, "view_pr", lambda r, n: {
        "number": n, "state": "OPEN", "isDraft": False,
        "headRefOid": holder["sha"]})
    return type("E", (), {"clock": clock, "state": state, "ran": ran,
                          "head": holder})


def test_first_sighting_debounced_no_ledger_row(env, tmp_path):
    assert pr.process(REPO, 1) == "skipped:debounce"
    assert not env.ran
    assert not (tmp_path / "l.jsonl").exists()
    assert json.loads(env.state.read_text())[f"{REPO}#1"]["sha"] == SHA1


def test_eligible_after_window_across_fresh_state_reads(env):
    pr.process(REPO, 1)
    env.clock["t"] += 1199
    assert pr.process(REPO, 1) == "skipped:debounce"
    env.clock["t"] += 1
    assert pr.process(REPO, 1) == "done"


def test_new_push_resets_the_clock(env):
    pr.process(REPO, 1)
    env.clock["t"] += 1000
    env.head["sha"] = SHA2
    assert pr.process(REPO, 1) == "skipped:debounce"
    env.clock["t"] += 1000  # 2000s since SHA1 first seen, 1000s since SHA2
    assert pr.process(REPO, 1) == "skipped:debounce"
    env.clock["t"] += 200
    assert pr.process(REPO, 1) == "done"


def test_disabled_with_zero(env, patch_settings):
    patch_settings(repos=[REPO], pr_debounce_secs=0)
    assert pr.process(REPO, 1) == "done"
    assert not env.state.exists()


def test_bypass_for_explicit_request(env):
    assert pr.process(REPO, 1, debounce_push=False) == "done"


def test_terminal_state_checked_before_debounce(env):
    ledger.append(REPO, "pr", 1, SHA1)
    assert pr.process(REPO, 1) == "skipped:ledger"
    assert not env.state.exists()


@pytest.mark.parametrize("status", ["failed", "deferred"])
def test_retry_at_same_sha_not_delayed(env, status, monkeypatch):
    ledger.append(REPO, "pr", 1, SHA1, status=status, error="x")
    monkeypatch.setattr(ledger, "retry_ready", lambda *a: True)
    assert pr.process(REPO, 1) == "done"


def test_failed_row_at_older_sha_does_not_exempt(env, monkeypatch):
    ledger.append(REPO, "pr", 1, SHA2, status="failed", error="x")
    assert pr.process(REPO, 1) == "skipped:debounce"


def test_corrupt_state_treated_as_empty(env):
    env.state.parent.mkdir(parents=True, exist_ok=True)
    env.state.write_text("{not json")
    assert pr.process(REPO, 1) == "skipped:debounce"
    assert f"{REPO}#1" in json.loads(env.state.read_text())


def test_malformed_entries_dropped(env):
    env.state.parent.mkdir(parents=True, exist_ok=True)
    env.state.write_text(json.dumps({"x#1": "junk", "x#2": {"sha": 3}}))
    assert pr.process(REPO, 1) == "skipped:debounce"
    assert set(json.loads(env.state.read_text())) == {f"{REPO}#1"}


def test_stale_entries_pruned_and_no_tmp_left(env):
    pr.process(REPO, 7)
    env.clock["t"] += debounce.MAX_AGE_SECS + 1
    pr.process(REPO, 1)
    assert set(json.loads(env.state.read_text())) == {f"{REPO}#1"}
    assert [p.name for p in env.state.parent.iterdir()] == ["debounce.json"]


def test_prs_tracked_independently_per_repo_and_number(env):
    pr.process(REPO, 1)
    env.clock["t"] += 1200
    assert pr.process(REPO, 2) == "skipped:debounce"
    assert pr.process(REPO, 1) == "done"


def test_unwritable_state_fails_open(env, monkeypatch):
    def boom(_):
        raise OSError("ro")
    monkeypatch.setattr(debounce, "_save", boom)
    assert pr.process(REPO, 1) == "done"

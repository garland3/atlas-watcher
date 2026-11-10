"""Ledger idempotency and per-item backoff."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from atlas_watcher import ledger
from atlas_watcher.config import settings

R = "o/r"


@pytest.fixture(autouse=True)
def _ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger" / "ledger.jsonl"
    monkeypatch.setattr(ledger, "ledger_file", lambda: path)
    monkeypatch.setattr(settings, "repos", [R])
    monkeypatch.setattr(settings, "max_retries", 3)
    monkeypatch.setattr(settings, "retry_backoff_base_secs", 900)
    monkeypatch.setattr(settings, "retry_backoff_max_secs", 86_400)
    monkeypatch.setattr(settings, "deferred_backoff_base_secs", 900)
    monkeypatch.setattr(settings, "deferred_backoff_max_secs", 7_200)
    # Item dirs do not exist, so no failed row is reclassified as a limit.
    return path


def row(path, status, ago=0, repo=R, kind="pr", number=1, key="k"):
    ts = (datetime.now(UTC) - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {"ts": ts, "kind": kind, "number": number, "key": key, "status": status}
    if repo is not None:
        rec["repo"] = repo
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def test_has_done_terminal_statuses(_ledger):
    assert not ledger.has_done(R, "pr", 1, "k")
    row(_ledger, "failed")
    row(_ledger, "deferred")
    assert not ledger.has_done(R, "pr", 1, "k")
    row(_ledger, "done")
    assert ledger.has_done(R, "pr", 1, "k")
    assert not ledger.has_done(R, "pr", 1, "other")
    assert not ledger.has_done("o/other", "pr", 1, "k")
    assert not ledger.has_done(R, "issue", 1, "k")


def test_security_blocked_is_terminal(_ledger):
    row(_ledger, "security_blocked")
    assert ledger.has_done(R, "pr", 1, "k")


def test_legacy_rows_without_repo_belong_to_first_repo(_ledger):
    row(_ledger, "done", repo=None)
    assert ledger.has_done(R, "pr", 1, "k")
    assert not ledger.has_done("o/other", "pr", 1, "k")


def test_append_roundtrip_and_malformed_lines(_ledger):
    ledger.append(R, "pr", 1, "k", status="failed", error="boom")
    with _ledger.open("a") as f:
        f.write("not json\n\n")
    assert ledger.failure_count(R, "pr", 1, "k") == 1


def test_failure_count_and_exhaustion(_ledger):
    for _ in range(2):
        row(_ledger, "failed")
    row(_ledger, "deferred")
    assert ledger.failure_count(R, "pr", 1, "k") == 2
    assert not ledger.retries_exhausted(R, "pr", 1, "k")
    row(_ledger, "failed")
    assert ledger.retries_exhausted(R, "pr", 1, "k")
    # A new key starts fresh.
    assert not ledger.retries_exhausted(R, "pr", 1, "k2")


def test_deferred_never_exhausts(_ledger):
    for _ in range(10):
        row(_ledger, "deferred")
    assert ledger.failure_count(R, "pr", 1, "k") == 0
    assert not ledger.retries_exhausted(R, "pr", 1, "k")


def test_no_rows_means_ready(_ledger):
    assert ledger.next_retry_at(R, "pr", 1, "k") is None
    assert ledger.retry_ready(R, "pr", 1, "k")


def test_failed_backoff_window_and_growth(_ledger):
    row(_ledger, "failed", ago=100)
    assert not ledger.retry_ready(R, "pr", 1, "k")  # 900s window
    at = ledger.next_retry_at(R, "pr", 1, "k")
    assert 790 < (at - datetime.now(UTC)).total_seconds() <= 800
    row(_ledger, "failed", ago=100, number=2)
    row(_ledger, "failed", ago=1000, number=2)
    # 2 failures -> 1800s from the latest (100s ago).
    at2 = ledger.next_retry_at(R, "pr", 2, "k")
    assert 1690 < (at2 - datetime.now(UTC)).total_seconds() <= 1700


def test_failed_backoff_expires_and_caps(_ledger):
    row(_ledger, "failed", ago=1000)
    assert ledger.retry_ready(R, "pr", 1, "k")
    for _ in range(10):
        row(_ledger, "failed", number=3, ago=0)
    settings.max_retries = 99
    at = ledger.next_retry_at(R, "pr", 3, "k")
    assert (at - datetime.now(UTC)).total_seconds() <= 86_400


def test_deferred_backoff_doubles_and_caps(_ledger):
    row(_ledger, "deferred", ago=10)
    at = ledger.next_retry_at(R, "pr", 1, "k")
    assert 880 < (at - datetime.now(UTC)).total_seconds() <= 890
    assert not ledger.retry_ready(R, "pr", 1, "k")
    row(_ledger, "deferred", ago=10)
    at = ledger.next_retry_at(R, "pr", 1, "k")
    assert 1780 < (at - datetime.now(UTC)).total_seconds() <= 1790
    for _ in range(10):
        row(_ledger, "deferred", ago=0)
    at = ledger.next_retry_at(R, "pr", 1, "k")
    assert (at - datetime.now(UTC)).total_seconds() <= 7_200


def test_deferred_backoff_expires(_ledger):
    row(_ledger, "deferred", ago=1000)
    assert ledger.retry_ready(R, "pr", 1, "k")


def test_streak_resets_after_non_deferred_row(_ledger):
    row(_ledger, "deferred", ago=5000)
    row(_ledger, "deferred", ago=5000)
    row(_ledger, "failed", ago=5000)
    row(_ledger, "deferred", ago=1000)
    assert len(ledger.deferred_streak(R, "pr", 1, "k")) == 1
    # One deferral at base 900s, 1000s ago: ready (failed gate expired too).
    assert ledger.retry_ready(R, "pr", 1, "k")


def test_streak_is_per_item_key(_ledger):
    row(_ledger, "deferred")
    row(_ledger, "deferred", key="other")
    row(_ledger, "deferred", number=2)
    row(_ledger, "deferred", repo="o/other")
    assert len(ledger.deferred_streak(R, "pr", 1, "k")) == 1


def test_later_of_failed_and_deferred_gates_wins(_ledger):
    # failed 100s ago -> ready at +800s; then deferred x3 just now -> 3600s.
    row(_ledger, "failed", ago=100)
    for _ in range(3):
        row(_ledger, "deferred", ago=0)
    at = ledger.next_retry_at(R, "pr", 1, "k")
    assert (at - datetime.now(UTC)).total_seconds() > 3500
    # Opposite: old deferral, fresh failure -> failed gate governs.
    row(_ledger, "deferred", number=5, ago=0)
    row(_ledger, "failed", number=5, ago=0)
    assert len(ledger.deferred_streak(R, "pr", 5, "k")) == 0
    at = ledger.next_retry_at(R, "pr", 5, "k")
    assert 890 < (at - datetime.now(UTC)).total_seconds() <= 900


def test_ledger_row_sets_deferred_status(_ledger):
    ledger.append(R, "issue", 4, "comments:1", status="deferred", error="x")
    assert not ledger.retry_ready(R, "issue", 4, "comments:1")
    assert not ledger.retries_exhausted(R, "issue", 4, "comments:1")

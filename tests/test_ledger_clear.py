"""ledger.clear_failed: the one ledger mutation the web UI may trigger."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from atlas_watcher import ledger
from atlas_watcher.config import settings

R = "sandialabs/atlas-ui-3"


@pytest.fixture(autouse=True)
def _ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger" / "ledger.jsonl"
    monkeypatch.setattr(ledger, "ledger_file", lambda: path)
    monkeypatch.setattr(settings, "repos", [R])
    return path


def row(path, status, repo=R, kind="pr", number=1, key="k"):
    rec = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "kind": kind, "number": number, "key": key, "status": status}
    if repo is not None:
        rec["repo"] = repo
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def parsed(path):
    out = []
    for x in path.read_text().splitlines():
        try:
            out.append(json.loads(x))
        except json.JSONDecodeError:
            pass
    return out


def test_removes_only_the_targeted_failed_rows(_ledger):
    row(_ledger, "failed", key="a", number=1)
    row(_ledger, "failed", key="a", number=1)
    row(_ledger, "deferred", key="a", number=1)
    row(_ledger, "failed", key="b", number=1)                 # other key
    row(_ledger, "failed", key="a", number=2)                 # other number
    row(_ledger, "failed", key="a", number=1, kind="issue")   # other kind
    row(_ledger, "failed", key="a", number=1, repo="o/other")  # other repo
    row(_ledger, "done", key="a", number=3)
    with _ledger.open("a") as f:
        f.write("not json at all\n")
    assert ledger.failure_count(R, "pr", 1, "a") == 2
    assert ledger.clear_failed(R, "pr", 1, "a") == 2
    assert ledger.failure_count(R, "pr", 1, "a") == 0     # cache invalidated
    left = parsed(_ledger)
    assert sum(1 for r in left if r["status"] == "failed") == 4
    assert any(r["status"] == "deferred" for r in left)
    assert any(r["status"] == "done" for r in left)
    assert "not json at all" in _ledger.read_text()
    assert ledger.clear_failed(R, "pr", 1, "a") == 0       # idempotent


def test_legacy_rows_belong_to_the_first_repo(_ledger):
    row(_ledger, "failed", repo=None, key="a")
    assert ledger.clear_failed("o/other", "pr", 1, "a") == 0
    assert ledger.clear_failed(R, "pr", 1, "a") == 1
    assert _ledger.read_text() == ""


def test_no_ledger_file(_ledger):
    assert ledger.clear_failed(R, "pr", 1, "a") == 0

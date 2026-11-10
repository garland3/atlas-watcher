"""Skipped slots: a harness-written marker in place of an agent launch.

tmux is never launched (see test_swarm.py for the same fakes).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas_watcher import swarm
from atlas_watcher.paths import pr_dir

REPO = "sandialabs/atlas-ui-3"
ALL = [p.name for p in swarm.PERSPECTIVES]


@pytest.fixture()
def sha_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("atlas_watcher.paths.data_root",
                        lambda: tmp_path / "audit")
    d = pr_dir(REPO, 1, "deadbeef")
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture()
def swarm_env(patch_settings, fake_binaries, monkeypatch):
    patch_settings(perspective_agents=["dclaude"], generic_a_agents=["codex"],
                   generic_b_agents=["cline"], min_swarm_vendors=2)
    fake_binaries.update({"dclaude", "codex", "cline"})
    monkeypatch.setattr(swarm, "_wait_round", lambda *a, **k: None)


def _ctx(d: Path) -> Path:
    c = d / "context.md"
    c.write_text("ctx\n", encoding="utf-8")
    return c


def _plans(d: Path) -> dict[str, swarm._Plan]:
    return {p.perspective.name: p for p in swarm._plans(d)}


def _complete(pl) -> None:
    pl.done_path.write_text("0\n", encoding="utf-8")
    pl.findings_path.write_text("## findings\nok\n", encoding="utf-8")


def test_marker_is_completed_not_a_stub_and_recognised(sha_dir):
    swarm.write_skip_markers(sha_dir, {"ux": "no UI files changed"})
    pl = _plans(sha_dir)["ux"]
    assert swarm.is_skipped(pl.findings_path)
    assert swarm._agent_completed(pl.done_path, pl.findings_path)
    assert not swarm._is_stub(pl.findings_path)
    text = pl.findings_path.read_text(encoding="utf-8")
    assert "NOT_APPLICABLE" in text and "no UI files changed" in text
    assert swarm._skip_reason(pl.findings_path) == "no UI files changed"
    # real findings and NO_FINDINGS are not markers
    other = _plans(sha_dir)["security"]
    other.findings_path.write_text("NO_FINDINGS\n", encoding="utf-8")
    assert not swarm.is_skipped(other.findings_path)


def test_marker_reason_cannot_break_out_of_the_comment(sha_dir):
    swarm.write_skip_markers(sha_dir, {"ux": "a --> b\nNO_FINDINGS"})
    pl = _plans(sha_dir)["ux"]
    assert swarm.is_skipped(pl.findings_path)
    assert pl.findings_path.read_text().count("-->") == 1


def test_markers_are_idempotent_and_never_overwrite_real_findings(sha_dir):
    plans = _plans(sha_dir)
    _complete(plans["security"])
    swarm.write_skip_markers(sha_dir, {"security": "x", "ux": "y"})
    assert not swarm.is_skipped(plans["security"].findings_path)
    assert plans["security"].findings_path.read_text() == "## findings\nok\n"
    assert swarm.slot_completed(sha_dir, "security")
    before = plans["ux"].findings_path.read_text()
    swarm.write_skip_markers(sha_dir, {"ux": "y"})
    assert plans["ux"].findings_path.read_text() == before
    assert not swarm.slot_completed(sha_dir, "ux")   # a marker is not findings


def test_shrinking_the_skip_set_clears_the_marker(sha_dir):
    swarm.write_skip_markers(sha_dir, {"ux": "y", "testing": "y"})
    swarm.write_skip_markers(sha_dir, {"ux": "y"})
    pl = _plans(sha_dir)["testing"]
    assert not pl.findings_path.exists() and not pl.done_path.exists()
    assert not swarm._agent_completed(pl.done_path, pl.findings_path)


def test_record_vendors_ignores_skipped():
    record = {"security": {"agent": "dclaude", "vendor": "anthropic"},
              "ux": {"skipped": True, "reason": "r", "vendor": "openai"}}
    assert swarm.record_vendors(record) == {"anthropic"}


def test_skipped_slots_are_never_launched_and_are_recorded(
        sha_dir, swarm_env, monkeypatch):
    skipped = {"ux": "no UI files changed", "performance": "r"}
    swarm.write_skip_markers(sha_dir, skipped)
    launched: list[str] = []

    def launch(session, launches, checkout, context_file):
        launched.extend(pl.perspective.name for pl, _ in launches)
        for pl, _ in launches:
            _complete(pl)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    record = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))
    assert sorted(launched) == sorted(set(ALL) - set(skipped))
    assert record["ux"] == {"skipped": True, "reason": "no UI files changed"}
    assert record["performance"]["skipped"] is True
    assert swarm.record_vendors(record) == {"anthropic", "openai", "cline"}
    saved = json.loads((sha_dir / "agents.json").read_text(encoding="utf-8"))
    assert saved["ux"] == {"skipped": True, "reason": "no UI files changed"}


def test_skip_decision_is_stable_across_a_resume(
        sha_dir, swarm_env, monkeypatch):
    swarm.write_skip_markers(sha_dir, {"ux": "r"})
    rounds: list[list[str]] = []

    def launch(session, launches, checkout, context_file):
        rounds.append([pl.perspective.name for pl, _ in launches])
        for pl, _ in launches:
            _complete(pl)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    first = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))
    # resume: nothing launches, skipped stays skipped, record is identical
    second = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))
    assert len(rounds) == 1 and "ux" not in rounds[0]
    assert second == first
    # a record that wrongly says "skipped" for a slot without a marker is
    # corrected from disk (markers are the source of truth)
    rec = json.loads((sha_dir / "agents.json").read_text())
    rec["security"] = {"skipped": True, "reason": "stale"}
    (sha_dir / "agents.json").write_text(json.dumps(rec))
    third = swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))
    assert third["security"].get("skipped") is None
    assert len(rounds) == 1   # security has real findings: not relaunched


def test_skipped_slots_are_not_diversity_rerun_targets(
        sha_dir, swarm_env, monkeypatch):
    # only anthropic produces findings; generic-a/b (other vendors) are
    # skipped. The shortfall must defer, never re-run a skipped slot.
    swarm.write_skip_markers(sha_dir, {"generic-a": "r", "generic-b": "r"})
    launched: list[str] = []

    def launch(session, launches, checkout, context_file):
        launched.extend(pl.perspective.name for pl, _ in launches)
        for pl, _ in launches:
            _complete(pl)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(swarm.VendorDiversityError):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))
    assert "generic-a" not in launched and "generic-b" not in launched
    plans = _plans(sha_dir)
    assert swarm.is_skipped(plans["generic-a"].findings_path)
    assert swarm.is_skipped(plans["generic-b"].findings_path)


def test_all_agents_failed_check_ignores_skipped_slots(
        sha_dir, swarm_env, monkeypatch):
    swarm.write_skip_markers(sha_dir, {n: "r" for n in ALL if n != "security"})

    def launch(session, launches, checkout, context_file):
        for pl, _ in launches:
            pl.done_path.write_text("1\n", encoding="utf-8")

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(RuntimeError, match="failed without findings"):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))


def test_a_stub_next_to_skipped_slots_still_fails_the_vendor_check(
        sha_dir, swarm_env, monkeypatch):
    # security + generic-a run: security stubs, generic-a is real => one
    # vendor, with a stub present => plain failure (retry budget applies).
    keep = {"security", "generic-a"}
    swarm.write_skip_markers(sha_dir, {n: "r" for n in ALL if n not in keep})

    def launch(session, launches, checkout, context_file):
        for pl, _ in launches:
            if pl.perspective.name == "security":
                pl.done_path.write_text("1\n", encoding="utf-8")
            else:
                _complete(pl)

    monkeypatch.setattr(swarm, "_launch_round", launch)
    with pytest.raises(RuntimeError, match="MIN_SWARM_VENDORS"):
        swarm.run_swarm(REPO, 1, sha_dir, sha_dir, _ctx(sha_dir))

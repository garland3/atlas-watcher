"""prune, untrack-ignored and .gitignore template updates (fake audit tree)."""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest
from typer.testing import CliRunner

from atlas_watcher import audit, cli, ledger, prune
from atlas_watcher.paths import issue_dir, ledger_file, pr_dir

REPO = "o/r"
OLD = time.time() - 40 * 86400

DEBRIS = [
    "perspectives/.logs/security.dclaude.stdout.log",
    "perspectives/.runners/security.sh",
    "perspectives/.sentinels/security.done",
    "perspectives/.security.prompt.md",
    "manager.stdout.log",
    "x.raw.txt",
    "summary.md.signed",
    "perspectives/security.md.rerun-bak",
]
RECORD = [
    "metadata.json", "agents.json", "context.md", "diff.patch",
    "perspectives/security.md", "security.json", "security.md", "summary.md",
    "summary.warned.md", "posted.json", "blocked.json", "analysis.md",
    "comment.md", "comment.warned.md",
]


@pytest.fixture()
def audit_tree(tmp_path, patch_settings):
    patch_settings(audit_dir=str(tmp_path / "audit"), repos=[REPO])
    (tmp_path / "audit" / "ledger").mkdir(parents=True)
    return tmp_path / "audit"


def _fill(d, names, mtime=OLD):
    for n in names:
        p = d / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("data", encoding="utf-8")
        os.utime(p, (mtime, mtime))


def _row(kind, number, key, status):
    ledger.append(REPO, kind, number, key, status=status)


def _finished_pr(number, sha="abc"):
    d = pr_dir(REPO, number, sha)
    _fill(d, DEBRIS + RECORD)
    (d / "posted.json").write_text(json.dumps({"comment_url": "u"}))
    _row("pr", number, sha, "done")
    return d


def test_is_debris_never_matches_record():
    for r in RECORD:
        assert not prune.is_debris(r), r
    for r in DEBRIS:
        assert prune.is_debris(r), r


def test_prune_removes_only_debris_of_finished_items(audit_tree):
    d = _finished_pr(1)
    res = prune.prune(14)
    assert len(res.files) == len(DEBRIS)
    for n in DEBRIS:
        assert not (d / n).exists(), n
    for n in RECORD:
        assert (d / n).exists(), n
    assert not (d / "perspectives" / ".sentinels").exists()
    assert ledger_file().is_file()


def test_prune_dry_run_changes_nothing_and_counts_bytes(audit_tree):
    d = _finished_pr(1)
    res = prune.prune(14, dry_run=True)
    assert len(res.files) == len(DEBRIS)
    assert res.bytes == 4 * len(DEBRIS)
    assert all((d / n).exists() for n in DEBRIS)


def test_prune_skips_recent_files(audit_tree):
    d = _finished_pr(1)
    new = time.time()
    os.utime(d / "manager.stdout.log", (new, new))
    prune.prune(14)
    assert (d / "manager.stdout.log").exists()
    assert not (d / "x.raw.txt").exists()


def test_prune_protects_inflight_failed_deferred_and_unledgered(audit_tree):
    dirs = []
    for number, status in ((2, "failed"), (3, "deferred")):
        d = pr_dir(REPO, number, "s")
        _fill(d, DEBRIS)
        _row("pr", number, "s", status)
        dirs.append(d)
    d = pr_dir(REPO, 4, "s")  # no ledger row at all (swarm in flight)
    _fill(d, DEBRIS)
    dirs.append(d)
    # done row but no posted.json (dry run / partial): not finished
    d = pr_dir(REPO, 5, "s")
    _fill(d, DEBRIS)
    _row("pr", 5, "s", "done")
    dirs.append(d)
    # a different sha of a finished PR is a different item
    _finished_pr(6, "old")
    other = pr_dir(REPO, 6, "new")
    _fill(other, DEBRIS)
    dirs.append(other)

    res = prune.prune(14)
    assert res.skipped_items == 5
    for d in dirs:
        for n in DEBRIS:
            assert (d / n).exists(), (d, n)


def test_prune_handles_issue_and_blocked_items(audit_tree):
    d = issue_dir(REPO, 7, "comments:3")
    _fill(d, DEBRIS + ["comment.md"])
    (d / "posted.json").write_text(json.dumps({"comment_url": "u"}))
    _row("issue", 7, "comments:3", "done")
    b = pr_dir(REPO, 8, "b")
    _fill(b, DEBRIS + ["blocked.json"])
    _row("pr", 8, "b", "security_blocked")
    prune.prune(14)
    for base in (d, b):
        for n in DEBRIS:
            assert not (base / n).exists()
    assert (d / "comment.md").exists() and (b / "blocked.json").exists()


def test_prune_cli_dry_run(audit_tree):
    d = _finished_pr(1)
    out = CliRunner().invoke(cli.app, ["prune", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert f"would remove {len(DEBRIS)} file(s)" in out.output
    assert (d / "x.raw.txt").exists()
    out = CliRunner().invoke(cli.app, ["prune", "--days", "14"])
    assert "removed" in out.output and not (d / "x.raw.txt").exists()


def test_prune_with_no_audit_dir_is_noop(audit_tree):
    assert prune.prune(14).files == []


# --- gitignore -----------------------------------------------------------

def test_update_gitignore_adds_missing_keeps_operator_lines(audit_tree):
    audit_tree.mkdir(exist_ok=True)
    gi = audit_tree / ".gitignore"
    gi.write_text("my-secret-dir/\n*.log\n**/perspectives/.logs/", encoding="utf-8")
    assert audit.update_gitignore() is True
    text = gi.read_text()
    lines = text.splitlines()
    assert lines[0] == "my-secret-dir/"
    assert "*.signed" in lines and "*.rerun-bak" in lines
    assert lines.count("*.log") == 1
    assert "*.warned.md" not in text
    assert audit.update_gitignore() is False
    assert gi.read_text() == text


def test_update_gitignore_without_file_does_nothing(audit_tree):
    assert audit.update_gitignore() is False
    assert not (audit_tree / ".gitignore").exists()


def test_ensure_repo_updates_existing_gitignore(audit_tree):
    audit_tree.mkdir(exist_ok=True)
    (audit_tree / ".gitignore").write_text("*.log\n", encoding="utf-8")
    audit.ensure_repo()
    assert "*.signed" in (audit_tree / ".gitignore").read_text().splitlines()


# --- untrack-ignored -----------------------------------------------------

def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout


def test_untrack_prints_commands_and_does_not_touch_index(audit_tree):
    _git(audit_tree.parent, "init", "-q", str(audit_tree))
    d = pr_dir(REPO, 1, "abc")
    _fill(d, ["summary.md", "summary.md.signed", "summary.warned.md",
              "perspectives/.logs/a.log", "perspectives/security.md"])
    _git(audit_tree, "add", "-f", "-A")
    before = _git(audit_tree, "ls-files")

    cmds = prune.untrack_commands(audit_tree)
    assert len(cmds) == 1
    assert "git -C" in cmds[0] and "rm --cached" in cmds[0]
    assert "summary.md.signed" in cmds[0] and "a.log" in cmds[0]
    assert "summary.warned.md" not in cmds[0]
    assert "perspectives/security.md " not in cmds[0] + " "
    assert _git(audit_tree, "ls-files") == before

    out = CliRunner().invoke(cli.app, ["untrack-ignored"])
    assert out.exit_code == 0 and "rm --cached" in out.output
    assert _git(audit_tree, "ls-files") == before

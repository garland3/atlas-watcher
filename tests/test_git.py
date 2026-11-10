"""git.py hardening tests, built on local bare repos (no network)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atlas_watcher import git


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """Bare origin + a seed clone used to push commits to it."""
    bare = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    run(tmp_path, "init", "--bare", "-b", "main", str(bare))
    run(tmp_path, "clone", str(bare), str(seed))
    (seed / "a.txt").write_text("base\n")
    (seed / ".gitignore").write_text("ignored.txt\n")
    run(seed, "add", ".")
    run(seed, "commit", "-m", "base")
    run(seed, "push", "origin", "HEAD:main")
    return bare, seed


def push_pr(seed: Path, bare: Path, n: int, text: str) -> str:
    run(seed, "checkout", "-q", "-B", f"tmp{n}", "main")
    (seed / "a.txt").write_text(text)
    run(seed, "commit", "-qam", f"pr {n} {text}")
    sha = run(seed, "rev-parse", "HEAD")
    run(seed, "push", "-f", str(bare), f"HEAD:refs/pull/{n}/head")
    return sha


@pytest.fixture
def clone(tmp_path, origin):
    bare, _ = origin
    wd = tmp_path / "workdir"
    run(tmp_path, "clone", str(bare), str(wd))
    return wd


def test_checkout_exact_sha_detached(origin, clone):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    git.checkout_pr("o/r", clone, 5, "main", sha)
    assert run(clone, "rev-parse", "HEAD") == sha
    assert run(clone, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert (clone / "a.txt").read_text() == "one\n"
    assert "a.txt" in git.name_status_against_base(clone, "main")
    assert "+one" in git.diff_against_base(clone, "main")


def test_race_push_after_metadata_reviews_old_sha(origin, clone):
    bare, seed = origin
    old = push_pr(seed, bare, 5, "one\n")
    new = push_pr(seed, bare, 5, "two\n")  # author pushes after metadata read
    assert old != new
    git.checkout_pr("o/r", clone, 5, "main", old)
    assert run(clone, "rev-parse", "HEAD") == old
    assert (clone / "a.txt").read_text() == "one\n"


def test_fallback_to_pull_ref_when_sha_fetch_refused(origin, clone, monkeypatch):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    real = git._git

    def refuse(workdir, *args):
        if args[:1] == ("fetch",) and args[-1] == sha:
            raise subprocess.CalledProcessError(1, "git", stderr="refused")
        return real(workdir, *args)

    monkeypatch.setattr(git, "_git", refuse)
    git.checkout_pr("o/r", clone, 5, "main", sha)
    assert run(clone, "rev-parse", "HEAD") == sha


def test_unavailable_sha_raises_clear_error(origin, clone):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    # Force-push the PR ref elsewhere and prune the old commit from origin.
    run(seed, "checkout", "-q", "-B", "other", "main")
    (seed / "a.txt").write_text("other\n")
    run(seed, "commit", "-qam", "other")
    run(seed, "push", "-f", str(bare), "HEAD:refs/pull/5/head")
    run(bare, "reflog", "expire", "--expire=now", "--all")
    run(bare, "gc", "--prune=now", "-q")
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        git.checkout_pr("o/r", clone, 5, "main", sha)
    assert run(clone, "rev-parse", "HEAD") != sha


def test_pr_branches_deleted(origin, clone):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    run(clone, "branch", "pr-1", "HEAD")
    run(clone, "branch", "pr-2", "HEAD")
    git.checkout_pr("o/r", clone, 5, "main", sha)
    assert run(clone, "for-each-ref", "refs/heads/pr-*") == ""


def test_hook_removed_and_not_executed(origin, clone, tmp_path):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    marker = tmp_path / "hook-ran"
    hook = clone / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git.checkout_pr("o/r", clone, 5, "main", sha)
    assert not marker.exists()
    assert not hook.exists()


def test_malicious_config_removed_and_not_executed(origin, clone, tmp_path):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    marker = tmp_path / "cfg-ran"
    cmd = f"touch {marker}"
    evil = tmp_path / "evil"
    evil.mkdir()
    hook = evil / "post-checkout"
    hook.write_text(f"#!/bin/sh\n{cmd}\n")
    hook.chmod(0o755)
    run(clone, "config", "core.fsmonitor", cmd)
    run(clone, "config", "core.sshCommand", cmd)
    run(clone, "config", "core.hooksPath", str(evil))
    run(clone, "config", "credential.helper", f"!{cmd}")
    run(clone, "config", "core.pager", cmd)
    run(clone, "config", "diff.external", cmd)
    run(clone, "config", "filter.x.smudge", cmd)
    git.checkout_pr("o/r", clone, 5, "main", sha)
    git.diff_against_base(clone, "main")
    assert not marker.exists()
    cfg = (clone / ".git" / "config").read_text().lower()
    for bad in ("fsmonitor", "sshcommand", "hookspath", "credential", "pager",
                "external", "smudge"):
        assert bad not in cfg
    assert "url" in cfg  # remote survives


def test_overrides_neutralize_fsmonitor_without_sanitize(origin, clone, tmp_path):
    """The -c overrides alone must stop a tampered config (defense in depth)."""
    marker = tmp_path / "fsm-ran"
    run(clone, "config", "core.fsmonitor", f"touch {marker}")
    git._git(clone, "status")
    assert not marker.exists()


def test_ignored_leftovers_and_nested_repo_removed(origin, clone):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    (clone / "ignored.txt").write_text("leftover")
    (clone / "untracked.txt").write_text("x")
    nested = clone / "nested"
    nested.mkdir()
    run(nested, "init", "-q")
    git.checkout_pr("o/r", clone, 5, "main", sha)
    assert not (clone / "ignored.txt").exists()
    assert not (clone / "untracked.txt").exists()
    assert not nested.exists()


def test_export_tree_has_no_git(origin, clone, tmp_path):
    bare, seed = origin
    sha = push_pr(seed, bare, 5, "one\n")
    git.checkout_pr("o/r", clone, 5, "main", sha)
    dest = tmp_path / "export"
    git.export_tree("o/r", clone, dest)
    assert (dest / "a.txt").read_text() == "one\n"
    assert not (dest / ".git").exists()
    with pytest.raises(RuntimeError):
        git.export_tree("o/r", clone, dest)  # non-empty

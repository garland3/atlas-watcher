"""Prompt-diff trimming: pathspec excludes, boundary truncation, notes."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atlas_watcher import git, pr
from atlas_watcher.config import settings


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo_with_pr(tmp_path):
    bare = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    run(tmp_path, "init", "--bare", "-b", "main", str(bare))
    run(tmp_path, "clone", str(bare), str(seed))
    (seed / "a.txt").write_text("base\n")
    run(seed, "add", ".")
    run(seed, "commit", "-m", "base")
    run(seed, "push", "origin", "HEAD:main")
    run(seed, "checkout", "-q", "-b", "feat")
    (seed / "src").mkdir()
    (seed / "src" / "app.py").write_text("print('hi')\n")
    (seed / "package-lock.json").write_text('{"lock": 1}\n' * 50)
    (seed / "web").mkdir()
    (seed / "web" / "uv.lock").write_text("nested lock\n")
    (seed / "web" / "app.min.js").write_text("x" * 500)
    (seed / "node_modules").mkdir()
    (seed / "node_modules" / "dep.js").write_text("dep\n")
    run(seed, "add", ".")
    run(seed, "commit", "-m", "feat")
    run(seed, "push", "origin", "HEAD:refs/heads/feat")
    wd = tmp_path / "wd"
    run(tmp_path, "clone", str(bare), str(wd))
    run(wd, "fetch", "origin", "feat")
    run(wd, "checkout", "-q", "--detach", "FETCH_HEAD")
    return wd


def test_exclude_drops_lockfiles_at_any_depth(repo_with_pr):
    ex = settings.diff_exclude_paths
    d = git.diff_against_base(repo_with_pr, "main", ex)
    assert "src/app.py" in d
    for gone in ("package-lock.json", "web/uv.lock", "app.min.js", "node_modules"):
        assert gone not in d
    full = git.diff_against_base(repo_with_pr, "main")
    assert "package-lock.json" in full and "web/uv.lock" in full


def test_omitted_files_lists_them(repo_with_pr):
    om = git.omitted_files(repo_with_pr, "main", settings.diff_exclude_paths)
    assert sorted(om) == ["node_modules/dep.js", "package-lock.json",
                          "web/app.min.js", "web/uv.lock"]
    assert git.omitted_files(repo_with_pr, "main", []) == []


def meta():
    return {"number": 7, "title": "t", "url": "u", "author": {"login": "a"},
            "baseRefName": "main", "headRefName": "feat", "headRefOid": "abc",
            "changedFiles": 5, "additions": 1, "deletions": 0, "body": "b",
            "comments": []}


def test_build_context_complete_patch_files_list_and_note(repo_with_pr, tmp_path):
    sha_dir = tmp_path / "sha"
    sha_dir.mkdir()
    ctx = pr._build_context("o/r", meta(), repo_with_pr, "main", sha_dir)
    text = ctx.read_text()
    patch = (sha_dir / "diff.patch").read_text()
    # Record is complete.
    assert "package-lock.json" in patch and "web/uv.lock" in patch
    # Prompt diff excludes them, but the name-status list keeps them.
    diff_section = text.split("### Unified diff")[1]
    assert "+++ b/package-lock.json" not in diff_section
    assert "A\tpackage-lock.json" in text.split("### Unified diff")[0]
    # Omission note names the files.
    assert "Diff omitted for low-value files" in diff_section
    assert "`package-lock.json`" in diff_section
    assert "TRUNCATED" not in text


def test_no_note_when_nothing_trimmed(repo_with_pr, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "diff_exclude_paths", [])
    sha_dir = tmp_path / "sha"
    sha_dir.mkdir()
    text = pr._build_context("o/r", meta(), repo_with_pr, "main", sha_dir).read_text()
    assert "omitted" not in text and "TRUNCATED" not in text
    assert "+++ b/package-lock.json" in text


def _file(name, hunks, size=100):
    body = "".join(f"@@ -{i},1 +{i},1 @@\n+{'x' * size}\n" for i in range(hunks))
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n{body}"


def test_truncate_noop_when_small():
    d = _file("a", 1)
    assert git.truncate_diff(d, 10_000) == (d, {})


def test_truncate_at_file_boundary():
    a, b, c = _file("a.py", 2), _file("b.py", 2), _file("c.py", 2)
    limit = len((a + b).encode()) + 10
    text, info = git.truncate_diff(a + b + c, limit)
    assert text == a + b
    assert info["dropped_files"] == 1 and info["partial_file"] is None
    assert info["dropped_bytes"] == len(c.encode())
    assert info["total_bytes"] == len((a + b + c).encode())


def test_truncate_at_hunk_boundary_never_mid_hunk():
    a, b = _file("a.py", 1), _file("b.py", 5)
    hunk = len(_file("b.py", 1).encode()) - len(_file("b.py", 0).encode())
    limit = len(a.encode()) + len(_file("b.py", 0).encode()) + hunk * 2 + 5
    text, info = git.truncate_diff(a + b, limit)
    assert len(text.encode()) <= limit
    assert text.count("@@ ") == 3          # a's 1 hunk + 2 whole hunks of b
    assert text.endswith("x" * 100 + "\n")  # ends on a hunk end, not mid-line
    assert info["partial_file"] == "b.py" and info["dropped_files"] == 1


def test_truncate_first_file_too_big_for_any_hunk():
    text, info = git.truncate_diff(_file("a.py", 3, size=500), 50)
    assert text == "" and info["dropped_files"] == 1


def test_truncation_note_in_context(repo_with_pr, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "diff_exclude_paths", [])
    monkeypatch.setattr(settings, "diff_context_max_bytes", 400)
    sha_dir = tmp_path / "sha"
    sha_dir.mkdir()
    text = pr._build_context("o/r", meta(), repo_with_pr, "main", sha_dir).read_text()
    assert "Diff TRUNCATED" in text
    assert str(repo_with_pr) in text
    assert "bytes" in text
    assert len((sha_dir / "diff.patch").read_text()) > 400  # record complete


def test_default_excludes_cover_expected_names():
    ex = " ".join(settings.diff_exclude_paths)
    for n in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock",
              "poetry.lock", "Cargo.lock", "go.sum", "*.min.js", "*.min.css",
              "*.map", "__snapshots__"):
        assert n in ex

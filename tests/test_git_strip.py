"""strip_agent_config: nested files, directories, symlinks, .git, restore."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atlas_watcher import git

NAMES = ["AGENTS.md", "CLAUDE.md", ".claude", ".mcp.json", ".opencode"]


def _g(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path) -> Path:
    r = tmp_path / "wd"
    r.mkdir()
    _g(r, "init", "-q")
    (r / "src").mkdir()
    (r / "src" / "deep" / "nest").mkdir(parents=True)
    (r / "src" / "main.py").write_text("print(1)\n")
    (r / "AGENTS.md").write_text("root rules\n")
    (r / "src" / "deep" / "nest" / "claude.MD").write_text("case\n")
    (r / "src" / "deep" / "CLAUDE.md").write_text("nested rules\n")
    (r / ".claude").mkdir()
    (r / ".claude" / "settings.json").write_text("{}\n")
    (r / ".claude" / "hooks").mkdir()
    (r / ".claude" / "hooks" / "x.sh").write_text("touch pwned\n")
    (r / ".opencode" / "plugin").mkdir(parents=True)
    (r / ".opencode" / "plugin" / "p.js").write_text("//\n")
    (r / ".mcp.json").write_text("{}\n")
    _g(r, "add", "-A")
    _g(r, "commit", "-qm", "init")
    return r


def test_removes_nested_files_and_directories(repo):
    removed = git.strip_agent_config("o/r", repo, NAMES)
    assert removed == [".claude", ".mcp.json", ".opencode", "AGENTS.md",
                       "src/deep/CLAUDE.md", "src/deep/nest/claude.MD"]
    assert not (repo / ".claude").exists()
    assert not (repo / "AGENTS.md").exists()
    assert (repo / "src" / "main.py").is_file()       # real code untouched


def test_git_dir_is_never_touched(repo):
    (repo / ".git" / "AGENTS.md").write_text("inside git\n")
    git.strip_agent_config("o/r", repo, NAMES + [".git"])
    assert (repo / ".git" / "AGENTS.md").is_file()
    assert (repo / ".git" / "HEAD").is_file()
    assert _g(repo, "log", "--oneline").strip()       # repository intact


def test_symlink_is_unlinked_not_followed(repo, tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n")
    (target / "AGENTS.md").write_text("keep too\n")
    (repo / "src" / "link").symlink_to(target)        # dir symlink: not entered
    (repo / "src" / "CLAUDE.md").symlink_to(target / "keep.txt")
    (repo / "src" / ".opencode").symlink_to(target)   # dir symlink, matching name
    git.strip_agent_config("o/r", repo, NAMES)
    assert not (repo / "src" / "CLAUDE.md").is_symlink()
    assert not (repo / "src" / ".opencode").is_symlink()
    assert (target / "keep.txt").read_text() == "keep\n"
    assert (target / "AGENTS.md").read_text() == "keep too\n"


def test_reset_worktree_restores_deleted_tracked_paths(repo):
    git.strip_agent_config("o/r", repo, NAMES)
    assert _g(repo, "status", "--porcelain").strip()  # deletions are visible
    git.reset_worktree(repo)
    assert (repo / "AGENTS.md").read_text() == "root rules\n"
    assert (repo / "src" / "deep" / "CLAUDE.md").is_file()
    assert (repo / ".claude" / "hooks" / "x.sh").is_file()
    assert (repo / ".opencode" / "plugin" / "p.js").is_file()
    assert not _g(repo, "status", "--porcelain").strip()


def test_no_match_is_a_noop(repo):
    assert git.strip_agent_config("o/r", repo, ["nothing-here"]) == []


def test_pr_flow_strips_after_context_and_before_the_swarm(tmp_path,
                                                           monkeypatch,
                                                           patch_settings):
    from atlas_watcher import pr, swarm
    patch_settings(strip_agent_config=True, agent_config_paths=["AGENTS.md"])
    calls = []
    monkeypatch.setattr(pr, "repo_workdir", lambda repo: tmp_path)
    monkeypatch.setattr(pr.git, "checkout_pr", lambda *a: calls.append("co"))
    monkeypatch.setattr(pr.git, "changed_paths", lambda *a: ["a.py"])
    monkeypatch.setattr(pr.planning, "resolve",
                        lambda *a, **k: pr.planning.Plan())
    monkeypatch.setattr(pr.swarm, "write_skip_markers", lambda *a: None)
    monkeypatch.setattr(pr, "_build_context",
                        lambda *a: calls.append("ctx") or tmp_path / "c.md")
    monkeypatch.setattr(pr.git, "strip_agent_config",
                        lambda repo, wd, names: calls.append(("strip", names))
                        or ["AGENTS.md"])
    monkeypatch.setattr(swarm, "run_swarm",
                        lambda *a: calls.append("swarm") or {})
    monkeypatch.setattr(pr, "_merge_ran", lambda *a: None)
    monkeypatch.setattr(pr, "_run_manager", lambda *a: tmp_path / "s.md")
    pr._generate_review("o/r", {"number": 1, "baseRefName": "main", "headRefOid": "a" * 40},
                        tmp_path / "sha")
    assert calls == ["co", "ctx", ("strip", ["AGENTS.md"]), "swarm"]

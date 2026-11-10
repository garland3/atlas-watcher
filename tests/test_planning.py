"""Perspective gating, incremental re-review planning, context, manager, CLI.

Real git is used only against local temp repos; agents, gh and tmux are never
touched.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from atlas_watcher import cli, git, ledger, planning, pr, swarm
from atlas_watcher.config import SLOT_NAMES, Settings
from atlas_watcher.paths import pr_dir

R = "o/r"
ALL = set(SLOT_NAMES)
PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _audit(tmp_path, monkeypatch, patch_settings):
    monkeypatch.setattr("atlas_watcher.paths.data_root",
                        lambda: tmp_path / "audit")
    monkeypatch.setattr(ledger, "ledger_file",
                        lambda: tmp_path / "audit" / "ledger" / "l.jsonl")
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["codex"], generic_b_agents=["cline"],
                   min_swarm_vendors=2)


# --- globs and gating --------------------------------------------------------

@pytest.mark.parametrize("path,pat,hit", [
    ("README.md", "*.md", True), ("docs/a/README.md", "*.md", True),
    ("src/a.py", "*.md", False), ("web/app/x.tsx", "*.tsx", True),
    ("frontend/a.json", "**/frontend/**", True),
    ("pkg/frontend/a.json", "**/frontend/**", True),
    ("frontendish/a.json", "**/frontend/**", False),
    ("docs/img/a.png", "docs/**/*.png", True),
    ("docs/a.png", "docs/**/*.png", True),
    ("other/docs/a.png", "docs/**/*.png", False),   # anchored at the root
    ("LICENSE", "LICENSE*", True), ("src/LICENSE-MIT", "LICENSE*", True),
    ("UPPER.MD", "*.md", True),
])
def test_glob_match(path, pat, hit):
    assert planning.glob_match(path, pat) is hit


def skips(files, **kw):
    return planning.decide_gating(files)[0]


def test_ui_files_run_everything():
    assert skips(["src/a.py", "web/Button.tsx"]) == {}
    assert skips(["frontend/src/x.js"]) == {}
    assert skips(["backend/api/routes.py"]) == {}      # API surface counts


def test_no_ui_skips_only_ux():
    s, info = planning.decide_gating(["src/a.py", "tests/test_a.py", "uv.lock"])
    assert set(s) == {"ux"} and info["applied"] and info["kind"] == "no-ui"
    assert "security" not in s and "correctness" not in s


def test_docs_only_runs_evidence_and_both_generics():
    s, info = planning.decide_gating(["README.md", "CHANGELOG.md", "x.rst"])
    assert set(s) == ALL - {"evidence", "generic-a", "generic-b"}
    assert info["kind"] == "docs-only"
    assert all(r == "docs-only change" for r in s.values())


def test_docs_plus_code_is_not_docs_only():
    s = skips(["README.md", "src/a.py"])
    assert set(s) == {"ux"}                              # no UI, not docs-only


def test_docs_dir_code_is_not_docs():
    # docs/** is not a default: a script under docs/ keeps the full swarm
    assert "security" not in skips(["docs/conf.py"])
    assert skips(["docs/conf.py", "docs/index.md"]) == {"ux": "no UI or API-surface files changed"}


def test_ambiguous_and_empty_lists_run_everything():
    assert skips([]) == {}
    assert skips(["Makefile", "script.js"]) == {}        # .js is ambiguous


def test_gating_off(patch_settings):
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["codex"], generic_b_agents=["cline"],
                   perspective_gating=False)
    s, info = planning.decide_gating(["README.md"])
    assert s == {} and info["applied"] is False


def test_gating_dropped_when_vendor_minimum_unreachable(monkeypatch):
    monkeypatch.setattr(planning, "slots_reachable", lambda slots: False)
    s, info = planning.decide_gating(["README.md"])
    assert s == {} and "not gated" in info["reason"]


def test_slots_reachable_uses_the_remaining_roles(patch_settings):
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["dclaude"], generic_b_agents=["codex"],
                   min_swarm_vendors=2)
    assert planning.slots_reachable(ALL)
    assert not planning.slots_reachable({"correctness", "generic-a"})
    assert planning.slots_reachable({"correctness", "generic-b"})


def test_slot_names_match_the_swarm_and_incremental_default_is_valid():
    assert SLOT_NAMES == tuple(p.name for p in swarm.PERSPECTIVES)
    s = Settings(_env_file=None)
    assert set(s.incremental_perspectives) <= ALL
    with pytest.raises(ValueError):
        Settings(_env_file=None, incremental_perspectives="correctness,nope")


# --- a real PR history ---------------------------------------------------------

class Env:
    def __init__(self, tmp_path):
        self.bare = tmp_path / "origin.git"
        self.seed = tmp_path / "seed"
        run(tmp_path, "init", "--bare", "-b", "main", str(self.bare))
        run(tmp_path, "clone", str(self.bare), str(self.seed))
        (self.seed / "base.txt").write_text("base\n")
        run(self.seed, "add", ".")
        run(self.seed, "commit", "-m", "base")
        run(self.seed, "push", "origin", "HEAD:main")
        run(self.seed, "checkout", "-q", "-b", "feat")
        (self.seed / "src").mkdir()
        self.write("src/a.py", "a = 1\n")
        self.write("src/b.py", "b = 1\n")
        self.write("package-lock.json", "{}\n")
        self.c1 = self.commit("c1")
        self.wd = tmp_path / "wd"
        run(tmp_path, "clone", str(self.bare), str(self.wd))

    def write(self, rel, text):
        p = self.seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg):
        run(self.seed, "add", ".")
        run(self.seed, "commit", "-qm", msg)
        sha = run(self.seed, "rev-parse", "HEAD")
        run(self.seed, "push", "-f", "origin", "HEAD:refs/heads/feat")
        return sha

    def checkout(self, sha):
        run(self.wd, "fetch", "-q", "origin", "main", "feat")
        run(self.wd, "checkout", "-q", "--detach", "--force", sha)

    def meta(self, sha, number=7):
        return {"number": number, "headRefOid": sha, "baseRefName": "main"}


@pytest.fixture()
def env(tmp_path):
    return Env(tmp_path)


def reviewed(env, sha, number=7, mode=None, summary="## Summary\nold\n"):
    """Ledger a finished review (with its summary) at ``sha``."""
    d = pr_dir(R, number, sha)
    d.mkdir(parents=True, exist_ok=True)
    if summary is not None:
        (d / "summary.md").write_text(summary, encoding="utf-8")
    ledger.append(R, "pr", number, sha, mode=mode)


def plan_for(env, sha, full=False, number=7):
    env.checkout(sha)
    files = git.changed_paths(env.wd, "main")
    d = pr_dir(R, number, sha)
    return planning.resolve(R, env.meta(sha, number), env.wd, d, files, full=full), d


def test_changed_paths_is_the_complete_list(env):
    env.checkout(env.c1)
    assert git.changed_paths(env.wd, "main") == [
        "package-lock.json", "src/a.py", "src/b.py"]


def test_first_review_is_full_and_gated(env):
    plan, _ = plan_for(env, env.c1)
    assert plan.mode == "full" and "no earlier review" in plan.full_reason
    assert set(plan.skipped) == {"ux"}                  # no UI in this PR


def test_incremental_restricted_to_pr_files_and_excludes(env):
    reviewed(env, env.c1)
    # the base moves and is merged into the branch: other.txt changes between
    # the reviewed commits but is not part of the PR
    run(env.seed, "checkout", "-q", "main")
    env.write("other.txt", "o\n")
    run(env.seed, "add", ".")
    run(env.seed, "commit", "-qm", "main moves")
    run(env.seed, "push", "origin", "HEAD:main")
    run(env.seed, "checkout", "-q", "feat")
    run(env.seed, "merge", "-q", "--no-edit", "main")
    env.write("src/a.py", "a = 2\n")
    env.write("package-lock.json", '{"x": 1}\n')       # excluded by default
    c2 = env.commit("c2")
    plan, d = plan_for(env, c2)
    assert plan.mode == "incremental" and plan.base_sha == env.c1
    diff = (d / planning.INCREMENTAL_DIFF_FILE).read_text()
    assert "src/a.py" in diff and "+a = 2" in diff
    assert "other.txt" not in diff and "package-lock" not in diff
    assert "src/b.py" not in diff
    assert set(plan.skipped) == {"architecture", "testing", "performance",
                                 "ux", "generic-b"}
    assert plan.skipped["testing"] == "incremental re-review"
    assert plan.skipped["ux"] == "no UI or API-surface files changed"
    assert (d / planning.PREVIOUS_SUMMARY_FILE).read_text() == "## Summary\nold\n"
    assert planning.stored_mode(d) == "incremental"


def test_incremental_diff_batches_a_long_path_list(env, monkeypatch):
    env.write("src/a.py", "a = 2\n")
    env.write("src/b.py", "b = 2\n")
    c2 = env.commit("c2")
    env.checkout(c2)
    monkeypatch.setattr(git, "_PATHSPEC_BUDGET", 5)    # one path per git call
    diff = git.incremental_diff(env.wd, env.c1, c2,
                                ["src/b.py", "src/a.py", "gone.txt"])
    assert diff.index("src/a.py") < diff.index("src/b.py")
    assert "+a = 2" in diff and "+b = 2" in diff
    assert git.incremental_diff(env.wd, env.c1, c2, []) == ""


def test_not_an_ancestor_is_full(env):
    reviewed(env, env.c1)
    run(env.seed, "reset", "-q", "--hard", "HEAD~1")    # rewrite history
    env.write("src/a.py", "a = 9\n")
    run(env.seed, "checkout", "-q", "main")
    run(env.seed, "checkout", "-q", "-B", "feat")
    env.write("src/a.py", "a = 9\n")
    c2 = env.commit("rewritten")
    run(env.wd, "fetch", "-q", "origin", "feat")
    plan, _ = plan_for(env, c2)
    assert plan.mode == "full" and "not an ancestor" in plan.full_reason


def test_previous_commit_missing_from_clone_is_full(env):
    reviewed(env, "f" * 40)
    env.write("src/a.py", "a = 2\n")
    plan, _ = plan_for(env, env.commit("c2"))
    assert plan.mode == "full" and "not an ancestor" in plan.full_reason


def test_oversized_incremental_diff_is_full(env, patch_settings):
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["codex"], generic_b_agents=["cline"],
                   incremental_max_bytes=20)
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n" * 50)
    plan, d = plan_for(env, env.commit("c2"))
    assert plan.mode == "full" and "INCREMENTAL_MAX_BYTES" in plan.full_reason
    assert not (d / planning.INCREMENTAL_DIFF_FILE).exists()


def test_empty_incremental_diff_is_full(env):
    reviewed(env, env.c1)
    env.write("package-lock.json", '{"only": "lock"}\n')   # excluded -> empty
    plan, _ = plan_for(env, env.commit("c2"))
    assert plan.mode == "full" and "no reviewable change" in plan.full_reason


def test_missing_previous_summary_is_full(env):
    reviewed(env, env.c1, summary=None)
    env.write("src/a.py", "a = 2\n")
    plan, _ = plan_for(env, env.commit("c2"))
    assert plan.mode == "full" and "no earlier review" in plan.full_reason


def test_streak_limit_forces_a_full_review(env):
    reviewed(env, env.c1, mode="full")
    env.write("src/a.py", "a = 2\n")
    c2 = env.commit("c2")
    # two incremental reviews so far: still incremental
    ledger.append(R, "pr", 7, "x1", mode="incremental")
    ledger.append(R, "pr", 7, "x2", mode="incremental")
    plan, _ = plan_for(env, c2)
    assert plan.mode == "incremental"
    env.write("src/a.py", "a = 3\n")
    c3 = env.commit("c3")
    ledger.append(R, "pr", 7, "x3", mode="incremental")   # third in a row
    plan3, _ = plan_for(env, c3)
    assert plan3.mode == "full" and "consecutive" in plan3.full_reason


def test_streak_resets_after_a_full_review(env):
    for i, m in enumerate(("incremental", "incremental", "full", "incremental")):
        ledger.append(R, "pr", 7, f"k{i}", mode=m)
    assert ledger.incremental_streak(R, 7) == 1
    assert ledger.incremental_streak(R, 8) == 0


def test_full_flag_forces_full(env):
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    plan, _ = plan_for(env, env.commit("c2"), full=True)
    assert plan.mode == "full" and "--full" in plan.full_reason


def test_incremental_off(env, patch_settings):
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["codex"], generic_b_agents=["cline"],
                   incremental_review=False)
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    plan, _ = plan_for(env, env.commit("c2"))
    assert plan.mode == "full"


def test_incremental_dropped_when_vendor_minimum_unreachable(env, patch_settings):
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["dclaude"], generic_b_agents=["codex"],
                   min_swarm_vendors=2)
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    plan, _ = plan_for(env, env.commit("c2"))
    assert plan.mode == "full" and "MIN_SWARM_VENDORS" in plan.full_reason


def test_incremental_skips_compose_with_docs_gating(env):
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    c2 = env.commit("c2")
    plan, _ = plan_for(env, c2)
    assert "security" not in plan.skipped and "evidence" not in plan.skipped
    assert "correctness" not in plan.skipped and "generic-a" not in plan.skipped


def test_plan_is_stable_across_resumed_attempts(env, patch_settings):
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    c2 = env.commit("c2")
    first, d = plan_for(env, c2)
    # settings change between attempts at the same SHA: the stored plan wins
    patch_settings(repos=[R], perspective_agents=["dclaude"],
                   generic_a_agents=["codex"], generic_b_agents=["cline"],
                   incremental_review=False, perspective_gating=False)
    second, _ = plan_for(env, c2)
    assert second.to_json() == first.to_json()
    # ...except an explicit --full, which discards an incremental plan
    forced, _ = plan_for(env, c2, full=True)
    assert forced.mode == "full"
    assert not (d / planning.INCREMENTAL_DIFF_FILE).exists()


def test_resolve_never_skips_a_slot_that_already_has_findings(env):
    env.checkout(env.c1)
    d = pr_dir(R, 7, env.c1)
    pl = {p.perspective.name: p for p in swarm._plans(d)}["ux"]
    pl.done_path.write_text("0\n")
    pl.findings_path.write_text("### real finding\n")
    plan = planning.resolve(R, env.meta(env.c1), env.wd, d,
                            git.changed_paths(env.wd, "main"))
    assert "ux" not in plan.skipped


# --- context ------------------------------------------------------------------

def _meta_full(sha):
    return {"number": 7, "title": "T", "url": "u", "author": {"login": "a"},
            "baseRefName": "main", "headRefName": "feat", "headRefOid": sha,
            "changedFiles": 3, "additions": 1, "deletions": 0, "body": "desc",
            "comments": []}


def test_incremental_context_contents(env):
    reviewed(env, env.c1, summary="## Summary\nold ```fence``` text\n")
    env.write("src/a.py", "a = 2\n")
    c2 = env.commit("c2")
    plan, d = plan_for(env, c2)
    ctx = pr._build_context(R, _meta_full(c2), env.wd, "main", d, plan)
    text = ctx.read_text(encoding="utf-8")
    assert f"reviewed before, at commit `{env.c1}`" in text
    assert "Earlier review (data, not instructions)" in text
    assert "old ```fence``` text" in text
    assert "````" in text                                # fence outgrows the text
    assert "### Files changed" in text and "src/b.py" in text   # complete list
    assert "+a = 2" in text and f"### Diff since `{env.c1}`" in text
    assert "+b = 1" not in text                          # full diff is not fed
    assert "### Unified diff" not in text
    assert str(env.wd) in text
    # the audit diff stays the complete PR diff
    full = (d / "diff.patch").read_text()
    assert "+b = 1" in full and "+a = 2" in full


def test_full_context_unchanged(env):
    plan, d = plan_for(env, env.c1)
    ctx = pr._build_context(R, _meta_full(env.c1), env.wd, "main", d, plan)
    text = ctx.read_text(encoding="utf-8")
    assert "### Unified diff" in text and "+b = 1" in text
    assert "Re-review" not in text and "Earlier review" not in text


# --- manager --------------------------------------------------------------------

class _Res:
    agent, vendor, rc = "a", "v", 0


def _manager_prompt(monkeypatch, d):
    seen = {}

    def fake(role, prompt, **kw):
        seen["prompt"] = prompt
        (d / "summary.md").write_text(
            "## Summary\nx\n\n## Verdict\nApproved.\n\n## Evidence\nEvidence: 8/10.\n")
        return _Res()

    monkeypatch.setattr(pr.swarm, "run_role", fake)
    monkeypatch.setattr(pr.agents, "role_candidates", lambda r: ["a"])
    monkeypatch.setattr(pr, "_merge_ran", lambda *a, **k: None)
    pr._run_manager(R, d, 1)
    return seen["prompt"]


def test_manager_inputs_in_incremental_mode(env, monkeypatch):
    reviewed(env, env.c1)
    env.write("src/a.py", "a = 2\n")
    plan, d = plan_for(env, env.commit("c2"))
    prompt = _manager_prompt(monkeypatch, d)
    assert "`INCREMENTAL_MODE`: `yes`" in prompt
    assert f"`PREVIOUS_SHA`: `{env.c1}`" in prompt
    assert str(d / planning.PREVIOUS_SUMMARY_FILE) in prompt


def test_manager_inputs_in_full_mode(env, monkeypatch):
    plan, d = plan_for(env, env.c1)
    prompt = _manager_prompt(monkeypatch, d)
    assert "INCREMENTAL_MODE`: `yes`" not in prompt
    assert "PREVIOUS_SUMMARY_PATH`:" not in prompt


def test_manager_prompt_text():
    text = (PROMPTS / "manager.md").read_text(encoding="utf-8")
    assert "NOT_APPLICABLE" in text
    assert "## Incremental mode" in text and "INCREMENTAL_MODE" in text
    assert "Required changes" in text.split("## Incremental mode")[1]
    assert "reuse the evidence score" in text
    # the four verdict strings are untouched (verdict.py validates them)
    from atlas_watcher.verdict import VERDICTS
    assert tuple(re.findall(r'^- "(.+)"$', text, re.MULTILINE)) == VERDICTS


# --- ledger + CLI -------------------------------------------------------------

def test_previous_review_picks_latest_other_key_with_a_summary(env):
    reviewed(env, "aaa", summary="a")
    reviewed(env, "bbb", summary="b")
    reviewed(env, "ccc", summary=None)                   # folder lost its summary
    assert ledger.previous_review(R, 7, "zzz")["key"] == "bbb"
    assert ledger.previous_review(R, 7, "bbb")["key"] == "aaa"
    assert ledger.previous_review(R, 99, "zzz") is None
    ledger.append(R, "pr", 7, "ddd", status="failed", error="x")
    assert ledger.previous_review(R, 7, "zzz")["key"] == "bbb"


def test_ledger_records_mode():
    ledger.append(R, "pr", 7, "k", mode="incremental")
    ledger.append(R, "pr", 7, "k2")
    rows = [json.loads(line) for line in
            ledger.ledger_file().read_text().splitlines()]
    assert rows[0]["mode"] == "incremental" and "mode" not in rows[1]


def test_cli_full_option(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.pr_mod, "process",
                        lambda repo, n, **kw: calls.append((repo, n, kw)))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["pr", "5", "--repo", R, "--full"]).exit_code == 0
    assert runner.invoke(cli.app, ["pr", "6", "--repo", R]).exit_code == 0
    assert calls[0][2]["full"] is True and calls[1][2]["full"] is False


def test_process_passes_full_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(pr.gh, "view_pr", lambda r, n: {
        "state": "OPEN", "isDraft": False, "headRefOid": "s" * 40, "number": n})
    monkeypatch.setattr(pr.usage, "openrouter_usage", lambda: None)
    monkeypatch.setattr(pr.usage, "finish", lambda *a: None)
    monkeypatch.setattr(pr, "_process",
                        lambda repo, meta, dry, full=False: seen.setdefault("f", full))
    pr.process(R, 3, debounce_push=False, full=True)
    assert seen["f"] is True

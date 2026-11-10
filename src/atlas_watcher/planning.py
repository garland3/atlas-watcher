"""Which of the nine review slots run for one PR head SHA.

The nine slots are fixed (``swarm.PERSPECTIVES``), and every slot still gets a
``perspectives/<name>.md``. A slot may however be SKIPPED, with a harness
written marker (``swarm.write_skip_markers``) instead of an agent launch:

* **gating** (``PERSPECTIVE_GATING``): a deterministic check on the PR's
  complete changed-file list. ``ux`` is skipped when no file looks like UI or
  API surface; a docs-only PR runs only ``evidence``, ``generic-a`` and
  ``generic-b``. ``security`` and ``correctness`` are never gated for a
  non-docs PR, and anything ambiguous runs.
* **incremental re-review** (``INCREMENTAL_REVIEW``): when the PR already has
  a ``done`` review at an earlier head SHA that is an ancestor of the new one,
  only ``INCREMENTAL_PERSPECTIVES`` run, over the change since that commit.

The decision is computed once per (PR, head SHA) and persisted as
``review-plan.json`` in the review folder BEFORE anything launches. A resumed
run reads it back instead of recomputing, so a slot can never flip between
skipped and launched across attempts at the same SHA.

Both reductions check that the slots that remain can still reach
``MIN_SWARM_VENDORS`` from their role lists; if not, the reduction is dropped.
Nothing here is ever posted: the planned mode never appears in a comment.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import agents, git, ledger, swarm
from .config import settings
from .log import log
from .paths import pr_dir

PLAN_FILE = "review-plan.json"
INCREMENTAL_DIFF_FILE = "incremental.diff"
PREVIOUS_SUMMARY_FILE = "previous-summary.md"

# Slots that still run for a docs-only PR.
DOCS_ONLY_SLOTS = ("evidence", "generic-a", "generic-b")

_SLOT_ROLE = {p.name: p.role for p in swarm.PERSPECTIVES}
_ALL_SLOTS = tuple(_SLOT_ROLE)


# --- globs -----------------------------------------------------------------

@lru_cache(maxsize=512)
def _compile(pattern: str) -> tuple[re.Pattern[str], bool]:
    """(regex, basename_only). A glob with no slash matches the basename at
    any depth; otherwise it is anchored at the repo root unless it starts
    with ``**/``. ``**`` crosses directories, ``*`` and ``?`` do not."""
    pat = pattern.lstrip("/")
    out, i = [], 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("/.*")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("".join(out), re.IGNORECASE), "/" not in pat


def glob_match(path: str, pattern: str) -> bool:
    rx, basename_only = _compile(pattern)
    target = path.rsplit("/", 1)[-1] if basename_only else path
    return rx.fullmatch(target) is not None


def matches_any(path: str, patterns: list[str]) -> bool:
    return any(glob_match(path, p) for p in patterns)


# --- vendor reachability ---------------------------------------------------

def slots_reachable(run_slots) -> bool:
    """True if the role lists behind ``run_slots`` span at least
    ``MIN_SWARM_VENDORS`` distinct vendors (the same static test the config
    loader applies to the whole swarm)."""
    roles = {_SLOT_ROLE[n] for n in run_slots}
    vendors = {agents.vendor_of(a) for r in roles
               for a in agents.role_candidates(r)}
    return len(vendors) >= settings.min_swarm_vendors


# --- gating ----------------------------------------------------------------

def decide_gating(files: list[str]) -> tuple[dict[str, str], dict]:
    """``(skipped slot -> reason, info)`` for a PR's complete file list."""
    info: dict = {"enabled": settings.perspective_gating,
                  "changed_files": len(files), "applied": False}
    if not settings.perspective_gating:
        info["reason"] = "PERSPECTIVE_GATING is off"
        return {}, info
    if not files:
        info["reason"] = "no changed files listed; nothing gated"
        return {}, info
    if all(matches_any(f, settings.gating_docs_paths) for f in files):
        kind, reason = "docs-only", "docs-only change"
        skips = {n: reason for n in _ALL_SLOTS if n not in DOCS_ONLY_SLOTS}
    elif not any(matches_any(f, settings.gating_ui_paths) for f in files):
        kind, reason = "no-ui", "no UI or API-surface files changed"
        skips = {"ux": reason}
    else:
        info["reason"] = "ambiguous or UI files present; every slot runs"
        return {}, info
    if not slots_reachable([n for n in _ALL_SLOTS if n not in skips]):
        info["reason"] = (f"{kind} would leave fewer than MIN_SWARM_VENDORS="
                          f"{settings.min_swarm_vendors} reachable; not gated")
        return {}, info
    info.update(applied=True, kind=kind, reason=reason, skipped=sorted(skips))
    return skips, info


# --- the plan ----------------------------------------------------------------

@dataclass
class Plan:
    mode: str = "full"                      # "full" | "incremental"
    skipped: dict[str, str] = field(default_factory=dict)
    gating: dict = field(default_factory=dict)
    base_sha: str | None = None             # incremental only
    full_reason: str = ""                   # why not incremental
    diff_bytes: int = 0

    @property
    def incremental(self) -> bool:
        return self.mode == "incremental"

    def to_json(self) -> dict:
        return {"version": 1, "mode": self.mode, "skipped": self.skipped,
                "gating": self.gating, "base_sha": self.base_sha,
                "full_reason": self.full_reason, "diff_bytes": self.diff_bytes}


def plan_path(sha_dir: Path) -> Path:
    return sha_dir / PLAN_FILE


def load_plan(sha_dir: Path) -> Plan | None:
    """The persisted plan for this review folder, or None if absent/invalid."""
    try:
        raw = json.loads(plan_path(sha_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (not isinstance(raw, dict) or raw.get("mode") not in ("full", "incremental")
            or not isinstance(raw.get("skipped"), dict)):
        return None
    return Plan(mode=raw["mode"],
                skipped={str(k): str(v) for k, v in raw["skipped"].items()
                         if k in _SLOT_ROLE},
                gating=raw.get("gating") if isinstance(raw.get("gating"), dict) else {},
                base_sha=raw.get("base_sha"),
                full_reason=str(raw.get("full_reason") or ""),
                diff_bytes=int(raw.get("diff_bytes") or 0))


def stored_mode(sha_dir: Path) -> str:
    """Mode recorded for this review folder (``full`` if there is no plan)."""
    p = load_plan(sha_dir)
    return p.mode if p else "full"


def _artifacts_present(sha_dir: Path) -> bool:
    return ((sha_dir / INCREMENTAL_DIFF_FILE).is_file()
            and (sha_dir / PREVIOUS_SUMMARY_FILE).is_file())


def _try_incremental(repo: str, meta: dict, workdir: Path, sha_dir: Path,
                     files: list[str], gating_skips: dict[str, str],
                     ) -> tuple[Plan | None, str]:
    """``(plan, "")`` for an incremental review, else ``(None, why not)``."""
    number, sha = meta["number"], meta["headRefOid"]
    if not settings.incremental_review:
        return None, "INCREMENTAL_REVIEW is off"
    prev = ledger.previous_review(repo, number, sha)
    if prev is None:
        return None, "no earlier review with a summary"
    streak = ledger.incremental_streak(repo, number)
    if streak >= settings.incremental_max_streak:
        return None, (f"{streak} consecutive incremental reviews; "
                      f"full review to bound drift")
    old = str(prev["key"])
    try:
        previous_summary = (pr_dir(repo, number, old) / "summary.md"
                            ).read_text(encoding="utf-8")
    except OSError:
        return None, "earlier summary unreadable"
    if not git.is_ancestor(workdir, old, sha):
        return None, "earlier reviewed commit is not an ancestor (rebase or force-push)"
    try:
        diff = git.incremental_diff(workdir, old, sha, files,
                                    settings.diff_exclude_paths)
    except subprocess.CalledProcessError as e:
        return None, f"incremental diff failed: {e.returncode}"
    size = len(diff.encode("utf-8"))
    if not diff.strip():
        return None, "no reviewable change since the earlier review"
    if size > settings.incremental_max_bytes:
        return None, (f"incremental diff {size} bytes exceeds "
                      f"INCREMENTAL_MAX_BYTES={settings.incremental_max_bytes}")
    run = [n for n in settings.incremental_perspectives if n not in gating_skips]
    if not run or not slots_reachable(run):
        return None, ("incremental slots cannot reach MIN_SWARM_VENDORS="
                      f"{settings.min_swarm_vendors}")
    skips = dict(gating_skips)
    for n in _ALL_SLOTS:
        if n not in run and n not in skips:
            skips[n] = "incremental re-review"
    sha_dir.mkdir(parents=True, exist_ok=True)
    (sha_dir / INCREMENTAL_DIFF_FILE).write_text(diff, encoding="utf-8")
    (sha_dir / PREVIOUS_SUMMARY_FILE).write_text(previous_summary,
                                                 encoding="utf-8")
    return Plan(mode="incremental", skipped=skips, base_sha=old,
                diff_bytes=size), ""


def resolve(repo: str, meta: dict, workdir: Path, sha_dir: Path,
            files: list[str], full: bool = False) -> Plan:
    """The plan for this head SHA: read back from the review folder if one was
    already persisted (determinism across resumed attempts), else computed
    now and persisted. ``full`` forbids incremental mode only.

    The workdir must be checked out at the new head.
    """
    stored = load_plan(sha_dir)
    if stored is not None and not (full and stored.incremental) and (
            not stored.incremental or _artifacts_present(sha_dir)):
        return stored

    gating_skips, ginfo = decide_gating(files)
    plan, why = (None, "forced full review (--full)") if full else \
        _try_incremental(repo, meta, workdir, sha_dir, files, gating_skips)
    if plan is None:
        plan = Plan(mode="full", skipped=dict(gating_skips), full_reason=why)
        for stale in (INCREMENTAL_DIFF_FILE, PREVIOUS_SUMMARY_FILE):
            (sha_dir / stale).unlink(missing_ok=True)
    plan.gating = ginfo
    # A slot that already holds real findings (a folder from before this
    # feature, or a swarm resumed after a plan was lost) is never skipped.
    for name in list(plan.skipped):
        if swarm.slot_completed(sha_dir, name):
            del plan.skipped[name]
    sha_dir.mkdir(parents=True, exist_ok=True)
    plan_path(sha_dir).write_text(json.dumps(plan.to_json(), indent=2),
                                  encoding="utf-8")
    log(f"review plan: mode={plan.mode}, skipped={sorted(plan.skipped)}"
        + (f", full because: {plan.full_reason}" if plan.full_reason else ""))
    return plan

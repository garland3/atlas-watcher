"""Housekeeping for the audit record: classify and delete runtime debris.

Debris = files under ``reviews/`` that are not durable record (see
``audit.DATA_GITIGNORE``). Classification is purely by relative path, so the
durable files (metadata.json, perspectives/<name>.md, summary.md, ...) can
never match.

Deletion is restricted to *finished* items: ``ledger.terminal_item_dirs``.
Reasons: a resumable swarm reads ``.sentinels/`` (``swarm._agent_completed``)
and ``*.rerun-bak`` to avoid re-running agents, and
``ledger._failure_was_limit`` reads ``*.log`` / ``*.raw.txt`` /
``.logs/*.log`` to reclassify ``failed`` rows. Neither applies once an item
is ``done``/``security_blocked`` with posted.json/blocked.json on disk.
"""
from __future__ import annotations

import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import ledger
from .paths import reviews_dir

DEBRIS_DIRS = {".logs", ".runners", ".sentinels"}
DEBRIS_SUFFIXES = (".log", ".raw.txt", ".signed", ".rerun-bak")


def is_debris(rel: str | PurePosixPath) -> bool:
    """True if a path (relative, any prefix) is runtime debris."""
    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    name = parts[-1]
    if any(p in DEBRIS_DIRS for p in parts[:-1]):
        return True
    if name.endswith(DEBRIS_SUFFIXES):
        return True
    return name.startswith(".") and name.endswith(".prompt.md")


@dataclass
class PruneResult:
    files: list[Path] = field(default_factory=list)
    bytes: int = 0
    items: int = 0
    skipped_items: int = 0


def _item_dirs(root: Path):
    """Every PR-sha / issue-snapshot folder under reviews/."""
    for kind, prefix in (("prs", "PR-"), ("issues", "ISSUE-")):
        for d in root.glob(f"*/*/{kind}/{prefix}*/*"):
            if d.is_dir() and not d.is_symlink():
                yield d


def prune(days: int, dry_run: bool = False,
          now: float | None = None) -> PruneResult:
    """Delete debris older than ``days`` from finished items."""
    root = reviews_dir()
    res = PruneResult()
    if not root.is_dir():
        return res
    cutoff = (now if now is not None else time.time()) - days * 86400
    finished = ledger.terminal_item_dirs()
    for item in _item_dirs(root):
        if item not in finished:
            res.skipped_items += 1
            continue
        hit = False
        for path in sorted(item.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            if not is_debris(path.relative_to(item).as_posix()):
                continue
            st = path.stat()
            if st.st_mtime > cutoff:
                continue
            hit = True
            res.files.append(path)
            res.bytes += st.st_size
            if not dry_run:
                path.unlink()
        if hit:
            res.items += 1
        if hit and not dry_run:
            for sub in item.rglob("*"):
                if sub.is_dir() and sub.name in DEBRIS_DIRS:
                    try:
                        sub.rmdir()  # only succeeds when empty
                    except OSError:
                        pass
    return res


def untrack_commands(audit_root: Path, chunk: int = 50) -> list[str]:
    """`git rm --cached` commands for tracked debris. Read-only: runs only
    ``git ls-files``; never alters the index."""
    out = subprocess.run(
        ["git", "-C", str(audit_root), "ls-files", "-z", "--", "reviews"],
        check=True, capture_output=True, text=True).stdout
    tracked = [p for p in out.split("\0") if p and is_debris(p)]
    root = shlex.quote(str(audit_root))
    return [
        f"git -C {root} rm --cached -q -- "
        + " ".join(shlex.quote(p) for p in tracked[i:i + chunk])
        for i in range(0, len(tracked), chunk)
    ]

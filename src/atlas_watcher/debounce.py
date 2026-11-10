"""Push debounce for PRs, on the watcher's own observations.

Authors often push several commits in a row; reviewing every head SHA wastes
a full swarm on all but the last. A SHA is eligible only once the watcher has
*seen it as the head* for ``PR_DEBOUNCE_SECS``. Commit timestamps are
author-controlled and say nothing about when the push happened, so the first
sighting is recorded here instead.

Each scan is a fresh process (cron), so the state is a small JSON file under
``logs/`` (ephemeral runtime state, like the cooldown; never the audit repo)::

    {"<repo>#<pr>": {"sha": "...", "first_seen": ts, "last_seen": ts}}

One entry per PR, so a newer head replaces the old SHA. Entries not seen for
:data:`MAX_AGE_SECS` (closed or merged PRs) are pruned. A missing or corrupt
file is treated as empty, which only delays reviews by one debounce window.
"""
from __future__ import annotations

import json
import os
import time

from .config import settings
from .log import log
from .paths import debounce_file

MAX_AGE_SECS = 3 * 86_400


def _now() -> float:
    return time.time()


def _load() -> dict:
    try:
        data = json.loads(debounce_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("sha"), str)
            and isinstance(v.get("first_seen"), (int, float))
            and isinstance(v.get("last_seen"), (int, float))}


def _save(state: dict) -> None:
    path = debounce_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def settled(repo: str, pr_number: int, sha: str) -> bool:
    """Record this sighting of (repo, PR, head sha); True once the head has
    been unchanged for ``PR_DEBOUNCE_SECS`` as observed by this watcher."""
    window = settings.pr_debounce_secs
    if window <= 0:
        return True
    now = _now()
    state = _load()
    state = {k: v for k, v in state.items()
             if now - v["last_seen"] <= MAX_AGE_SECS}
    key = f"{repo}#{pr_number}"
    entry = state.get(key)
    if entry is None or entry["sha"] != sha:
        entry = {"sha": sha, "first_seen": now, "last_seen": now}
    entry["last_seen"] = now
    state[key] = entry
    try:
        _save(state)
    except OSError as e:
        # Fail open: with no memory a PR could otherwise be debounced forever.
        log(f"could not write debounce state ({e!r}) — not debouncing")
        return True
    waited = now - entry["first_seen"]
    if waited >= window:
        log(f"{repo} PR #{pr_number} @ {sha[:12]} stable for {int(waited)}s "
            f"— eligible")
        return True
    log(f"{repo} PR #{pr_number} @ {sha[:12]} first seen {int(waited)}s ago — "
        f"debouncing {int(window - waited)}s more so the push can settle")
    return False

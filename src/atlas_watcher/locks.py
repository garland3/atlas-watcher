"""Advisory file locks so two watcher processes never race.

cron wraps `scan` in `flock -n`, but a manual `atlas-watcher pr N` run during
a pass bypasses that. Two things are protected, both with ``fcntl.flock``
(released automatically if the process dies):

* **ledger writes** -- :func:`ledger_lock` serialises ``ledger.append`` and
  ``ledger.reconcile`` (an append must not land in the middle of a rewrite);
* **a repo's clone** -- :func:`repo_lock` (CLAUDE.md rule 11: one working tree
  per repo, so only one process may check out / review in it at a time). A
  second process waits ``REPO_LOCK_WAIT_SECS`` and then gets a
  :class:`RepoBusyError` naming the situation, instead of racing.

Lock files live in ``logs/locks/`` (local runtime state, never the audit repo).
"""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .config import settings
from .paths import lock_dir


class RepoBusyError(RuntimeError):
    """Another watcher process is working on this repo's clone."""


def _open(name: str):
    d = lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    return open(Path(d) / name, "a+")


@contextmanager
def ledger_lock():
    """Exclusive lock around a ledger append or rewrite (blocking; held for
    milliseconds)."""
    f = _open("ledger.lock")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        f.close()      # closing releases the flock


@contextmanager
def repo_lock(repo: str, wait_secs: float | None = None):
    """Exclusive per-repo lock; raises :class:`RepoBusyError` after waiting
    ``wait_secs`` (default ``REPO_LOCK_WAIT_SECS``)."""
    wait = settings.repo_lock_wait_secs if wait_secs is None else wait_secs
    f = _open(repo.replace("/", "__") + ".lock")
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RepoBusyError(
                        f"another atlas-watcher process is working on {repo} "
                        f"(waited {wait:g}s); retry when it finishes") from None
                time.sleep(min(0.5, max(0.01, wait / 10)))
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
        yield
    finally:
        f.close()

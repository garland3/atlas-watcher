"""Append-only JSONL ledger driving idempotency."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Literal

from . import cooldown, locks
from .config import settings
from .paths import issue_dir, ledger_file, pr_dir

Kind = Literal["pr", "issue"]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def append(repo: str, kind: Kind, number: int, key: str,
           status: str = "done", error: str | None = None,
           vendors: list[str] | None = None,
           mode: str | None = None) -> None:
    """Append one record. Caller is responsible for idempotency check.

    ``vendors`` records the vendors that actually produced the review (see
    ``agents.json`` / metadata.json ``ran``), so a weak failover review is
    visible in the audit log without opening the review folder.
    """
    ledger_file().parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": _now(),
        "repo": repo,
        "kind": kind,
        "number": number,
        "key": key,
        "status": status,
    }
    if error is not None:
        record["error"] = error
    if vendors:
        record["vendors"] = sorted(set(vendors))
    if mode:
        # "full" | "incremental": lets the incremental streak be computed.
        record["mode"] = mode
    with locks.ledger_lock(), ledger_file().open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


# Statuses that should stop the watcher from re-processing an item.
_TERMINAL_STATUSES = {"done", "security_blocked"}


_cache: dict = {"key": None, "rows": []}


def _iter_rows():
    """Yield parsed ledger rows, tolerating blank/malformed lines.

    The parsed file is cached on (path, inode, mtime, size): one pass parses
    it once however many ``has_done`` / ``failure_count`` / ``retry_ready``
    calls it makes, and any append or rewrite invalidates it. Rows are shared
    with the cache: callers must not mutate them.
    """
    path = ledger_file()
    try:
        st = path.stat()
    except OSError:
        return
    key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    if _cache["key"] != key:
        rows = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        _cache["key"], _cache["rows"] = key, rows
    yield from _cache["rows"]


def _repo_matches(rec: dict, repo: str, default_repo: str | None) -> bool:
    """Backward-compat: rows written before the multi-repo migration have no
    ``repo`` field. Those match only the default repo (``settings.repos[0]``)
    — that's where the data originally came from."""
    rec_repo = rec.get("repo")
    return rec_repo == repo or (rec_repo is None and repo == default_repo)


def has_done(repo: str, kind: Kind, number: int, key: str) -> bool:
    """True if (repo, kind, number, key) has already reached a terminal state.

    Terminal = any status in :data:`_TERMINAL_STATUSES` (``done`` for
    successfully-posted reviews, ``security_blocked`` for items the
    security triage refused to process).
    """
    default_repo = settings.repos[0] if settings.repos else None
    return any(
        True for rec in _iter_rows()
        if rec.get("kind") == kind
        and rec.get("number") == number
        and rec.get("key") == key
        and rec.get("status") in _TERMINAL_STATUSES
        and _repo_matches(rec, repo, default_repo)
    )


def has_attempt(repo: str, kind: Kind, number: int, key: str) -> bool:
    """True if a ``failed`` or ``deferred`` row exists at exactly this key
    (an earlier attempt started, so this is a retry)."""
    default_repo = settings.repos[0] if settings.repos else None
    return any(
        True for rec in _iter_rows()
        if rec.get("kind") == kind
        and rec.get("number") == number
        and rec.get("key") == key
        and rec.get("status") in ("failed", "deferred")
        and _repo_matches(rec, repo, default_repo)
    )


def last_terminal_status(repo: str, kind: Kind, number: int) -> str | None:
    """Status of the most recent terminal row for this item at ANY key
    (``done`` / ``security_blocked``), or None if it never reached one.
    Legacy rows without a ``repo`` field belong to the default repo."""
    default_repo = settings.repos[0] if settings.repos else None
    last = None
    for rec in _iter_rows():
        if (rec.get("kind") == kind and rec.get("number") == number
                and rec.get("status") in _TERMINAL_STATUSES
                and _repo_matches(rec, repo, default_repo)):
            last = rec["status"]
    return last


def previous_review(repo: str, number: int, key: str) -> dict | None:
    """The most recent ``done`` row for this PR at a DIFFERENT key (head SHA)
    whose review folder still holds a non-empty ``summary.md``, or None."""
    default_repo = settings.repos[0] if settings.repos else None
    found = None
    for rec in _iter_rows():
        if (rec.get("kind") == "pr" and rec.get("number") == number
                and rec.get("status") == "done" and rec.get("key")
                and rec.get("key") != key
                and _repo_matches(rec, repo, default_repo)):
            summary = pr_dir(repo, number, str(rec["key"])) / "summary.md"
            try:
                if summary.is_file() and summary.stat().st_size > 0:
                    found = rec
            except OSError:
                continue
    return found


def incremental_streak(repo: str, number: int) -> int:
    """How many of this PR's most recent ``done`` reviews, back to back, were
    incremental (rows without a ``mode`` are full reviews)."""
    default_repo = settings.repos[0] if settings.repos else None
    streak = 0
    for rec in _iter_rows():
        if (rec.get("kind") == "pr" and rec.get("number") == number
                and rec.get("status") == "done"
                and _repo_matches(rec, repo, default_repo)):
            streak = streak + 1 if rec.get("mode") == "incremental" else 0
    return streak


def ever_terminal(repo: str, kind: Kind, number: int) -> bool:
    """True if the item reached a terminal state at any key."""
    return last_terminal_status(repo, kind, number) is not None


def _failed_rows(repo: str, kind: Kind, number: int, key: str) -> list[dict]:
    """Failed attempts that count against the retry budget.

    A ``failed`` row whose transcripts show an agent limit is excluded: it
    should have been ``deferred``, and was only recorded as a failure because
    the detector didn't know that wording yet. Excluding it here means a
    detector fix un-sticks those items on the next pass with no ledger edit.
    """
    default_repo = settings.repos[0] if settings.repos else None
    rows = [
        rec for rec in _iter_rows()
        if rec.get("kind") == kind
        and rec.get("number") == number
        and rec.get("key") == key
        and rec.get("status") == "failed"
        and _repo_matches(rec, repo, default_repo)
    ]
    # The item's logs are overwritten by each attempt, so they describe only
    # the MOST RECENT one: only the last failed row may be reclassified from
    # them. (Reading them for every row let one stale limit line exempt all
    # of an item's failures, so it retried without bound.)
    if rows and _failure_was_limit(rows[-1]):
        rows = rows[:-1]
    return rows


def failure_count(repo: str, kind: Kind, number: int, key: str) -> int:
    """Number of failed attempts recorded for (repo, kind, number, key)."""
    return len(_failed_rows(repo, kind, number, key))


def retries_exhausted(repo: str, kind: Kind, number: int, key: str) -> bool:
    """True once an item has failed ``settings.max_retries`` times at the
    same key. Exhausted items are skipped until the key changes (new PR
    commit / new issue comment) or the ``failed`` rows are removed from
    the ledger.

    Rate-limit pauses are recorded as ``deferred`` (not ``failed``), so
    infrastructure problems never count here.
    """
    return failure_count(repo, kind, number, key) >= settings.max_retries


def _parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def deferred_streak(repo: str, kind: Kind, number: int,
                    key: str) -> list[dict]:
    """Consecutive ``deferred`` rows at the tail of this item's history.

    The streak restarts after any non-deferred row for the same key (a
    failure, a success), so only an uninterrupted run of deferrals backs off.
    Deferred rows never count toward ``max_retries``.
    """
    default_repo = settings.repos[0] if settings.repos else None
    streak: list[dict] = []
    for rec in _iter_rows():
        if (rec.get("kind") != kind or rec.get("number") != number
                or rec.get("key") != key
                or not _repo_matches(rec, repo, default_repo)):
            continue
        if rec.get("status") == "deferred":
            streak.append(rec)
        else:
            streak = []
    return streak


def _failed_retry_at(repo: str, kind: Kind, number: int,
                     key: str) -> datetime | None:
    rows = _failed_rows(repo, kind, number, key)
    if not rows:
        return None
    times = [t for t in (_parse_ts(r.get("ts", "")) for r in rows) if t]
    if not times:
        return None
    delay = min(
        settings.retry_backoff_base_secs * (2 ** (len(rows) - 1)),
        settings.retry_backoff_max_secs,
    )
    return max(times) + timedelta(seconds=delay)


def _deferred_retry_at(repo: str, kind: Kind, number: int,
                       key: str) -> datetime | None:
    rows = deferred_streak(repo, kind, number, key)
    times = [t for t in (_parse_ts(r.get("ts", "")) for r in rows) if t]
    if not times:
        return None
    # Exponent is capped before shifting so a long streak cannot build a
    # huge integer.
    delay = min(
        settings.deferred_backoff_base_secs * (2 ** min(len(rows) - 1, 30)),
        settings.deferred_backoff_max_secs,
    )
    return max(times) + timedelta(seconds=delay)


def next_retry_at(repo: str, kind: Kind, number: int, key: str) -> datetime | None:
    """When the item may next be attempted, or None if nothing gates it.

    Two independent gates, the later one wins:

    * failures: ``base * 2^(failures-1)`` after the most recent ``failed``
      row, capped at ``retry_backoff_max_secs``;
    * deferrals: ``deferred_base * 2^(n-1)`` after the most recent of ``n``
      consecutive ``deferred`` rows, capped at ``deferred_backoff_max_secs``
      (kept short: a deferral should self-heal when a vendor cooldown lifts).
    """
    gates = [g for g in (_failed_retry_at(repo, kind, number, key),
                         _deferred_retry_at(repo, kind, number, key)) if g]
    return max(gates) if gates else None


def retry_ready(repo: str, kind: Kind, number: int, key: str) -> bool:
    """False while a previously failed item is still in its backoff window."""
    ready_at = next_retry_at(repo, kind, number, key)
    return ready_at is None or datetime.now(UTC) >= ready_at


def _has_terminal_evidence(rec: dict) -> bool:
    """True if the row is backed by an artifact on disk proving the work
    actually completed.

    For ``done`` rows, that's ``posted.json`` (real upstream comment, or
    a deliberate NO_COMMENT outcome on issues).
    For ``security_blocked`` rows, that's ``blocked.json``.
    """
    kind = rec.get("kind")
    number = rec.get("number")
    key = rec.get("key", "")
    status = rec.get("status")
    repo = rec.get("repo") or (settings.repos[0] if settings.repos else "")
    if not repo or kind not in ("pr", "issue"):
        return False
    base = (pr_dir(repo, int(number), str(key))
            if kind == "pr"
            else issue_dir(repo, int(number), str(key)))

    if status == "security_blocked":
        return (base / "blocked.json").is_file()

    posted = base / "posted.json"
    if not posted.is_file():
        return False
    try:
        data = json.loads(posted.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if kind == "pr":
        return bool(data.get("comment_url"))
    if data.get("dry_run") is True:
        return False
    return True


def _item_dir(rec: dict):
    repo = rec.get("repo") or (settings.repos[0] if settings.repos else "")
    kind = rec.get("kind")
    if not repo or kind not in ("pr", "issue"):
        return None
    number, key = int(rec.get("number")), str(rec.get("key", ""))
    return pr_dir(repo, number, key) if kind == "pr" else issue_dir(repo, number, key)


def _failure_was_limit(rec: dict) -> bool:
    """True if a ``failed`` row was really an agent rate/session limit.

    Happens when a CLI words its limit message in a way the detector did not
    yet know, so the run failed downstream (e.g. "manager did not produce
    summary.md") instead of deferring. The agent transcripts are overwritten
    on each attempt, so they describe the most recent one. Matching is
    anchored: a real CLI limit message opens its line.
    """
    base = _item_dir(rec)
    if base is None or not base.is_dir():
        return False
    logs = [*base.glob("*.log"), *base.glob("*.raw.txt"),
            *base.glob("perspectives/.logs/*.log")]
    for path in logs:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if cooldown.classify_limit(text, anchored=True):
            return True
    return False


def terminal_item_dirs() -> set:
    """Item folders whose ledger state is terminal AND backed by on-disk
    evidence (``posted.json`` / ``blocked.json``).

    Only these are finished: nothing will resume a swarm in them or
    reclassify a failure from their transcripts, so their runtime debris is
    safe to prune. Items with no terminal row, or whose row lacks evidence
    (dry run, partial run), are excluded.
    """
    dirs = set()
    for rec in _iter_rows():
        if rec.get("status") not in _TERMINAL_STATUSES:
            continue
        try:
            base = _item_dir(rec)
            if base is not None and _has_terminal_evidence(rec):
                dirs.add(base)
        except (TypeError, ValueError):
            continue
    return dirs


def reconcile() -> tuple[int, int]:
    """Drop ``done`` rows that have no posted.json evidence on disk, and the
    most recent ``failed`` row of an item whose transcripts show an agent
    limit (it should have been ``deferred`` and must not count against the
    retry budget; older failed rows are not judged from the current logs).

    Returns ``(kept_count, dropped_count)``. Other rows and malformed
    lines are kept untouched. The ledger is rewritten atomically (temp file
    + ``os.replace``) under the ledger lock.
    """
    if not ledger_file().is_file():
        return 0, 0
    with locks.ledger_lock():
        parsed: list[tuple[str, dict | None]] = []
        for raw in ledger_file().read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                parsed.append((line, json.loads(line)))
            except json.JSONDecodeError:
                parsed.append((line, None))
        last_failed: dict[tuple, int] = {}
        for n, (_, rec) in enumerate(parsed):
            if rec and rec.get("status") == "failed":
                last_failed[_item_key(rec)] = n
        kept: list[str] = []
        dropped = 0
        for n, (line, rec) in enumerate(parsed):
            if rec is None:
                kept.append(line)
                continue
            if (rec.get("status") in _TERMINAL_STATUSES
                    and not _has_terminal_evidence(rec)):
                dropped += 1
                continue
            if (rec.get("status") == "failed"
                    and last_failed.get(_item_key(rec)) == n
                    and _failure_was_limit(rec)):
                dropped += 1
                continue
            kept.append(line)
        path = ledger_file()
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(("\n".join(kept) + "\n") if kept else "",
                       encoding="utf-8")
        os.replace(tmp, path)
    return len(kept), dropped


def clear_failed(repo: str, kind: Kind, number: int, key: str) -> int:
    """Remove the ``failed`` rows of exactly one (repo, kind, number, key).

    The operator tool behind the UI's "clear failures": with the rows gone the
    retry budget and backoff reset and the next pass retries the item. Only
    ``failed`` rows are touched (never ``done``/``deferred``/anything else,
    never another key or item); legacy rows with no ``repo`` count as the
    first configured repo, as everywhere in this module. Holds the ledger
    lock and rewrites atomically (temp file + ``os.replace``), exactly like
    :func:`reconcile`. Returns the number of rows removed; the file is not
    rewritten when that is zero.
    """
    path = ledger_file()
    if not path.is_file():
        return 0
    default_repo = settings.repos[0] if settings.repos else None
    removed = 0
    with locks.ledger_lock():
        kept: list[str] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if (isinstance(rec, dict) and rec.get("status") == "failed"
                    and rec.get("kind") == kind
                    and rec.get("number") == number
                    and rec.get("key") == key
                    and _repo_matches(rec, repo, default_repo)):
                removed += 1
                continue
            kept.append(line)
        if removed:
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(("\n".join(kept) + "\n") if kept else "",
                           encoding="utf-8")
            os.replace(tmp, path)
            _cache["key"] = None      # the stat key changes anyway; be explicit
    return removed


def _item_key(rec: dict) -> tuple:
    repo = rec.get("repo") or (settings.repos[0] if settings.repos else "")
    return (repo, rec.get("kind"), rec.get("number"), rec.get("key"))


def open_items() -> list[dict]:
    """Items whose latest key has not reached a terminal state but has
    failed or deferred rows: what `atlas-watcher status` reports.

    Each entry: repo, kind, number, key, state (``exhausted`` | ``backoff`` |
    ``deferred`` | ``retryable``), failures, deferred (consecutive deferred
    rows), retry_at (ISO or None), error (last recorded) and ``stuck``.
    """
    default_repo = settings.repos[0] if settings.repos else ""
    latest: dict[tuple, dict] = {}
    terminal: set[tuple] = set()
    for rec in _iter_rows():
        item = (rec.get("repo") or default_repo, rec.get("kind"),
                rec.get("number"))
        if rec.get("status") in _TERMINAL_STATUSES:
            terminal.add(item + (rec.get("key"),))
        latest[item] = rec
    out = []
    for item, rec in latest.items():
        repo, kind, number = item
        key = rec.get("key")
        if item + (key,) in terminal or rec.get("status") not in (
                "failed", "deferred"):
            continue
        failures = failure_count(repo, kind, number, key)
        streak = deferred_streak(repo, kind, number, key)
        when = next_retry_at(repo, kind, number, key)
        if retries_exhausted(repo, kind, number, key):
            state = "exhausted"
        elif when and when > datetime.now(UTC):
            state = "backoff"
        elif rec.get("status") == "deferred":
            state = "deferred"
        else:
            state = "retryable"
        out.append({
            "repo": repo, "kind": kind, "number": number, "key": key,
            "state": state, "failures": failures, "deferred": len(streak),
            "retry_at": when.isoformat(timespec="seconds") if when else None,
            "error": (rec.get("error") or "")[:160],
            "stuck": len(streak) > settings.stuck_deferred_count,
        })
    out.sort(key=lambda d: (d["repo"], d["kind"], d["number"]))
    return out

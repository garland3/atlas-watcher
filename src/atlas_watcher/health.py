"""Per-pass summary, operator alerts and the state behind `atlas-watcher status`.

Ephemeral runtime state in ``logs/health.json`` (never the audit repo)::

    {"last_pass": {"ts": ..., "summary": {...}, "line": "..."},
     "bad_passes": 2,
     "alerts": {"<key>": <last sent ts>}}

Alerts go through :mod:`notify` (off unless ``NOTIFY_URL`` is set) and carry
only harness-authored text: repo, kind, number, counts. Never upstream
content. Each alert key is rate-limited to once per ``ALERT_INTERVAL_SECS``
so a persistent problem does not page every 15 minutes.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from . import notify
from .config import settings
from .log import log
from .paths import health_file


def _now() -> float:
    return time.time()


def _load() -> dict:
    try:
        data = json.loads(health_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state: dict) -> None:
    path = health_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def alert(key: str, message: str) -> bool:
    """Send ``message`` unless an alert with this ``key`` went out within
    ``ALERT_INTERVAL_SECS``. True if sent. Never raises."""
    try:
        if not settings.notify_url.strip():
            return False
        state = _load()
        alerts = state.setdefault("alerts", {})
        now = _now()
        if now - float(alerts.get(key, 0)) < settings.alert_interval_secs:
            return False
        if not notify.send(message):
            return False
        alerts[key] = now
        # forget alerts old enough to be irrelevant
        state["alerts"] = {k: v for k, v in alerts.items()
                           if now - float(v) < 30 * 86_400}
        _save(state)
        return True
    except Exception as e:  # noqa: BLE001 - alerting never fails a pass
        log(f"alert skipped: {type(e).__name__}")
        return False


@dataclass
class PassStats:
    seen: int = 0
    reviewed: int = 0
    failed: int = 0
    deferred: int = 0
    blocked: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    list_failures: list[str] = field(default_factory=list)   # "<repo> PRs"
    truncated: list[str] = field(default_factory=list)       # "<repo> PRs"
    repos: set[str] = field(default_factory=set)
    stopped: str = ""

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def result(self, outcome: str) -> None:
        """Count a ``process()`` return value."""
        if outcome == "blocked":
            self.blocked += 1
        elif outcome.startswith("skipped:"):
            self.skip(outcome.split(":", 1)[1])
        else:                       # "done" / "dry-run"
            self.reviewed += 1

    def error(self, exc: BaseException) -> None:
        from .locks import RepoBusyError
        from .swarm import DEFERRED_ERRORS
        if isinstance(exc, RepoBusyError):
            self.skip("busy")        # another process has the clone: no row
        elif isinstance(exc, DEFERRED_ERRORS):
            self.deferred += 1
        else:
            self.failed += 1

    def all_lists_failed(self) -> bool:
        failed_repos = {f.rsplit(" ", 1)[0] for f in self.list_failures}
        return bool(self.repos) and failed_repos >= self.repos

    def only_failures(self) -> bool:
        return self.failed > 0 and self.reviewed == 0 and self.blocked == 0

    def as_dict(self) -> dict:
        return {"seen": self.seen, "reviewed": self.reviewed,
                "skipped": dict(self.skipped), "failed": self.failed,
                "deferred": self.deferred, "blocked": self.blocked,
                "list_failures": list(self.list_failures),
                "truncated": list(self.truncated), "stopped": self.stopped}

    def line(self) -> str:
        skipped = ", ".join(f"{k}={v}" for k, v in sorted(self.skipped.items()))
        parts = [f"seen={self.seen}", f"reviewed={self.reviewed}",
                 f"skipped={sum(self.skipped.values())}"
                 + (f" ({skipped})" if skipped else ""),
                 f"failed={self.failed}", f"deferred={self.deferred}",
                 f"blocked={self.blocked}"]
        if self.list_failures:
            parts.append(f"LIST FAILURES: {', '.join(self.list_failures)}")
        if self.truncated:
            parts.append(f"LIST MAY BE TRUNCATED at {settings.list_limit}: "
                         f"{', '.join(self.truncated)}")
        if self.stopped:
            parts.append(f"stopped early: {self.stopped}")
        return "pass summary: " + "; ".join(parts)


def record_pass(stats: PassStats) -> None:
    """Persist the pass summary, update the failed-pass counter and send any
    alerts the pass warrants. Never raises."""
    try:
        state = _load()
        state["last_pass"] = {"ts": _now(), "summary": stats.as_dict(),
                              "line": stats.line()}
        state["bad_passes"] = (int(state.get("bad_passes", 0)) + 1
                               if stats.only_failures() else 0)
        bad = state["bad_passes"]
        _save(state)
        if stats.all_lists_failed():
            alert("list-failures",
                  "Pass could not list PRs/issues on any watched repo "
                  "(GitHub or network problem). See the watcher log.")
        if bad >= settings.alert_failed_passes:
            alert("failed-passes",
                  f"{bad} consecutive passes produced only failures and no "
                  f"reviews. See `atlas-watcher status`.")
    except Exception as e:  # noqa: BLE001
        log(f"could not record pass health: {type(e).__name__}")


def item_exhausted(repo: str, kind: str, number: int, attempts: int) -> None:
    alert(f"exhausted:{repo}:{kind}:{number}",
          f"Gave up on {kind} {repo}#{number} after {attempts} failed "
          f"attempts. See the audit ledger.")


def all_cooling(until: str) -> None:
    alert("all-cooling",
          f"Every role's agents are cooling down; the pass stopped "
          f"(resumes {until}).")

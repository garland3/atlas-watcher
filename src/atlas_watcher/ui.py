"""Local, read-mostly web UI: ``atlas-watcher ui``.

A stdlib ``ThreadingHTTPServer`` serving one HTML page (``ui_static/index.html``)
and a handful of JSON endpoints built on the same functions the CLI uses
(``ledger``, ``cooldown``, ``health``, ``debounce``, ``usage``, ``agents``,
``paths``). It is an OPERATOR tool for the machine it runs on:

* read-only, with exactly one mutation: ``POST /api/clear-failures`` removes
  the ``failed`` ledger rows of one item at one key (``ledger.clear_failed``);
* bound to loopback unless ``--allow-remote`` is given (there is NO
  authentication, so that flag is a footgun by design);
* every Host header is checked (DNS rebinding), the POST needs a per-run
  random token header AND a same-origin ``Origin``;
* everything read from review folders / the ledger is untrusted text. The
  server only ever returns it as JSON strings; the page renders it with
  ``textContent``. The CSP forbids anything not served by this origin.

Review-folder lookups resolve through ``paths.py`` only and are validated
(repo must be a configured repo, key must be a hex SHA or ``comments:<n>``).
Settings are redacted: no setting or environment value whose NAME looks like
a credential is ever emitted, and ``secrets.env`` is never read here.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets as _secrets
import socket
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import agents, cooldown, debounce, health, ledger, paths, usage
from .config import settings
from .log import log
from .post import find_secrets
from .verdict import extract_verdict

STATIC_DIR = Path(__file__).resolve().parent / "ui_static"
TOKEN_HEADER = "X-Atlas-UI-Token"
MAX_BODY_BYTES = 4096
MAX_FILE_BYTES = 200_000          # per review file shown in the UI
MAX_ERROR_CHARS = 300
PAGE_MAX = 500
KINDS = ("pr", "issue")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_COMMENTS_RE = re.compile(r"^comments:[0-9]{1,9}$")
_SENSITIVE_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL",
                                re.IGNORECASE)
# JSON/ENV-style `"apiKey": "value"` / `token=value` fragments inside a longer
# string (e.g. OPENCODE_CONFIG_CONTENT): mask the value.
_INLINE_SECRET_RE = re.compile(
    r"""(?ix)
    (["']?[\w.-]*(?:key|token|secret|password|credential)[\w.-]*["']?
     \s*[:=]\s*)
    (["']?)[^\s"',}]{3,}\2""")
REDACTED = "[redacted]"
# Settings whose value is a secret-in-practice although the NAME is innocent
# (an ntfy topic URL is a bearer capability).
_ALWAYS_REDACT = frozenset({"notify_url"})


class UIError(Exception):
    """A request problem with an HTTP status; the message is safe to return."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# --- input validation ------------------------------------------------------

def _validate_repo(repo: Any) -> str:
    if not isinstance(repo, str) or repo not in settings.repos:
        raise UIError(400, "unknown repo")
    paths.repo_slug(repo)          # defence in depth: owner/name shape
    return repo


def _validate_kind(kind: Any) -> str:
    if kind not in KINDS:
        raise UIError(400, "kind must be pr or issue")
    return kind


def _validate_number(number: Any) -> int:
    if isinstance(number, bool):
        raise UIError(400, "number must be an integer")
    if isinstance(number, str) and re.fullmatch(r"[0-9]{1,9}", number):
        number = int(number)
    if not isinstance(number, int):
        raise UIError(400, "number must be an integer")
    n = number
    if not 0 < n < 10**9:
        raise UIError(400, "number out of range")
    return n


def _validate_key(kind: str, key: Any) -> str:
    if not isinstance(key, str):
        raise UIError(400, "bad key")
    ok = bool(_SHA_RE.match(key)) if kind == "pr" else bool(_COMMENTS_RE.match(key))
    if not ok:
        raise UIError(400, "bad key")
    return key


def _item_dir(repo: str, kind: str, number: int, key: str) -> Path:
    """The review folder for a VALIDATED item, resolved through paths.py and
    proven to live under the reviews directory (symlink-safe)."""
    d = (paths.pr_dir(repo, number, key) if kind == "pr"
         else paths.issue_dir(repo, number, key))
    root = paths.reviews_dir().resolve()
    resolved = d.resolve()
    if not resolved.is_relative_to(root):
        raise UIError(400, "path escapes the reviews directory")
    return resolved


# --- tolerant file readers -------------------------------------------------

def _read_text(path: Path, limit: int = MAX_FILE_BYTES) -> str | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as f:
            data = f.read(limit + 1)
    except OSError:
        return None
    text = data[:limit].decode("utf-8", errors="replace")
    if len(data) > limit:
        text += "\n[... truncated ...]"
    return text


def _read_json(path: Path) -> Any:
    text = _read_text(path, 2_000_000)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return (datetime.fromtimestamp(float(ts), tz=UTC)
                .isoformat(timespec="seconds"))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# --- ledger snapshot -------------------------------------------------------

class _Snapshot:
    """One pass over the ledger: per-item rows, latest row, raw failed counts."""

    def __init__(self) -> None:
        self.default_repo = settings.repos[0] if settings.repos else ""
        self.rows: list[dict] = []
        self.items: dict[tuple, list[dict]] = {}
        self.failed_at: dict[tuple, int] = {}
        for rec in ledger._iter_rows():
            if not isinstance(rec, dict):
                continue
            kind, number = rec.get("kind"), rec.get("number")
            if (kind not in KINDS or isinstance(number, bool)
                    or not isinstance(number, int)):
                continue
            repo = rec.get("repo") or self.default_repo
            if not isinstance(repo, str) or not repo:
                continue
            self.rows.append(rec)
            self.items.setdefault((repo, kind, number), []).append(rec)
            if rec.get("status") == "failed":
                k = (repo, kind, number, rec.get("key"))
                self.failed_at[k] = self.failed_at.get(k, 0) + 1
        self.open = {(i["repo"], i["kind"], i["number"]): i
                     for i in ledger.open_items()}

    def item_view(self, item: tuple) -> dict:
        repo, kind, number = item
        rec = self.items[item][-1]
        key = rec.get("key")
        key_s = key if isinstance(key, str) else ""
        op = self.open.get(item)
        failed = self.failed_at.get((repo, kind, number, key), 0)
        vendors = rec.get("vendors")
        return {
            "repo": repo, "kind": kind, "number": number,
            "key": key_s, "key_short": key_s[:12],
            "status": str(rec.get("status", "")),
            "state": op["state"] if op else "",
            "ts": str(rec.get("ts", "")),
            "mode": str(rec.get("mode") or ""),
            "vendors": ([str(v) for v in vendors]
                        if isinstance(vendors, list) else []),
            "error": str(rec.get("error") or "")[:MAX_ERROR_CHARS],
            "failures": failed,
            "can_clear": failed > 0 and rec.get("status") != "done",
            "rows": len(self.items[item]),
        }


def _parse_ts(ts: Any) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


# --- endpoints -------------------------------------------------------------

def api_overview() -> dict:
    snap = _Snapshot()
    now = datetime.now(UTC)
    windows = {"24h": now - timedelta(hours=24), "7d": now - timedelta(days=7)}
    counts = {w: {"done": 0, "failed": 0, "deferred": 0,
                  "security_blocked": 0, "incremental": 0}
              for w in windows}
    hourly_start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
    hourly = [{"hour": (hourly_start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00Z"),
               "done": 0, "failed": 0, "deferred": 0, "security_blocked": 0}
              for i in range(24)]
    for rec in snap.rows:
        t = _parse_ts(rec.get("ts"))
        status = rec.get("status")
        if t is None or status not in ("done", "failed", "deferred",
                                       "security_blocked"):
            continue
        for w, since in windows.items():
            if t >= since:
                counts[w][status] += 1
                if status == "done" and rec.get("mode") == "incremental":
                    counts[w]["incremental"] += 1
        idx = int((t - hourly_start).total_seconds() // 3600)
        if 0 <= idx < 24:
            hourly[idx][status] += 1

    state = health._load()
    last = state.get("last_pass")
    last_pass = None
    if isinstance(last, dict):
        last_pass = {"iso": _iso(last.get("ts")), "line": str(last.get("line", "")),
                     "summary": last.get("summary") if isinstance(
                         last.get("summary"), dict) else {}}

    open_items = []
    for i in snap.open.values():
        view = snap.item_view((i["repo"], i["kind"], i["number"]))
        open_items.append({**view, "state": i["state"],
                           "deferred": i["deferred"],
                           "retry_at": i["retry_at"], "stuck": i["stuck"],
                           "error": str(i["error"])[:MAX_ERROR_CHARS]})
    summary = {s: sum(1 for i in open_items if i["state"] == s)
               for s in ("exhausted", "backoff", "deferred", "retryable")}
    summary["stuck"] = sum(1 for i in open_items if i["stuck"])

    debounced = []
    t_now = debounce._now()
    for k, v in sorted(debounce._load().items()):
        left = settings.pr_debounce_secs - (t_now - v["first_seen"])
        if left > 0:
            debounced.append({"pr": k, "sha": v["sha"][:12],
                              "seconds_left": int(left)})

    return {
        "now": now.isoformat(timespec="seconds"),
        "last_pass": last_pass,
        "bad_passes": int(state.get("bad_passes", 0) or 0),
        "counts": counts,
        "hourly": hourly,
        "cooldowns": _cooldown_list(),
        "open_items": open_items,
        "open_summary": summary,
        "debounced": debounced,
        "watched_repos": list(settings.repos),
        "ledger_rows": len(snap.rows),
    }


def _cooldown_list() -> list[dict]:
    # Read without pruning (cooldown.active_all() rewrites the file when it
    # finds expired entries; the UI stays read-only).
    out = []
    for vendor, st in sorted(cooldown._load().items()):
        if not isinstance(st, dict) or not cooldown._live(st):
            continue
        out.append({"vendor": vendor, "until": _iso(st.get("until_ts")),
                    "reason": str(st.get("reason", ""))[:MAX_ERROR_CHARS],
                    "consecutive": st.get("consecutive")})
    return out


def api_items(query: dict[str, list[str]]) -> dict:
    def one(name: str) -> str:
        return (query.get(name) or [""])[0]

    snap = _Snapshot()
    repo, status, kind = one("repo"), one("status"), one("kind")
    q = one("q").strip().lstrip("#")
    try:
        limit = max(1, min(int(one("limit") or 100), PAGE_MAX))
        offset = max(0, int(one("offset") or 0))
    except ValueError:
        raise UIError(400, "bad limit/offset") from None
    views = [snap.item_view(i) for i in snap.items]
    views.sort(key=lambda v: v["ts"], reverse=True)
    statuses = sorted({v["status"] for v in views} | {"exhausted", "backoff"})
    if repo:
        views = [v for v in views if v["repo"] == repo]
    if kind in KINDS:
        views = [v for v in views if v["kind"] == kind]
    if status:
        views = [v for v in views if status in (v["status"], v["state"])]
    if q:
        views = [v for v in views if q == str(v["number"])
                 or v["key"].lower().startswith(q.lower())]
    return {"total": len(views), "offset": offset, "limit": limit,
            "items": views[offset:offset + limit],
            "repos": sorted({r for r, _, _ in snap.items}),
            "statuses": statuses}


def _agents_view(item_dir: Path) -> list[dict]:
    raw = _read_json(item_dir / "agents.json")
    if not isinstance(raw, dict):
        meta = _read_json(item_dir / "metadata.json")
        ran = meta.get("ran") if isinstance(meta, dict) else None
        raw = ran.get("perspectives") if isinstance(ran, dict) else None
    if not isinstance(raw, dict):
        return []
    from .config import SLOT_NAMES
    order = [n for n in SLOT_NAMES if n in raw] + sorted(
        n for n in raw if n not in SLOT_NAMES)
    out = []
    for name in order:
        rec = raw[name]
        if not isinstance(rec, dict):
            continue
        out.append({"slot": str(name), "agent": str(rec.get("agent") or ""),
                    "vendor": str(rec.get("vendor") or ""),
                    "skipped": bool(rec.get("skipped")),
                    "reason": str(rec.get("reason") or "")[:MAX_ERROR_CHARS],
                    "stub": bool(rec.get("stub")),
                    "salvaged": bool(rec.get("salvaged"))})
    return out


def _security_view(item_dir: Path) -> dict | None:
    sec = _read_json(item_dir / "security.json")
    if not isinstance(sec, dict):
        return None
    heur = sec.get("heuristic_verdict")
    model = sec.get("model_verdict")
    return {
        "decision": str(sec.get("decision", "")),
        "risk": str(sec.get("final_risk", "")),
        "score": sec.get("final_score"),
        "exempt": bool(sec.get("exempt")),
        "downgraded": bool(sec.get("block_downgraded_to_warn")),
        "fallback_upgraded": bool(sec.get("fallback_upgraded_to_warn")),
        "signals": ([str(s) for s in heur.get("signals", [])]
                    if isinstance(heur, dict)
                    and isinstance(heur.get("signals"), list) else []),
        "triage_agent": str(model.get("agent", "")) if isinstance(model, dict) else "",
        "categories": ([str(c) for c in model.get("categories", [])]
                       if isinstance(model, dict)
                       and isinstance(model.get("categories"), list) else []),
        "ts": str(sec.get("ts", "")),
    }


def api_review(query: dict[str, list[str]]) -> dict:
    def one(name: str) -> str:
        return (query.get(name) or [""])[0]

    repo = _validate_repo(one("repo"))
    kind = _validate_kind(one("kind"))
    number = _validate_number(one("number"))
    key = _validate_key(kind, one("key"))
    d = _item_dir(repo, kind, number, key)
    snap = _Snapshot()
    history = [{"key": str(r.get("key", "")), "status": str(r.get("status", "")),
                "ts": str(r.get("ts", "")), "mode": str(r.get("mode") or "")}
               for r in snap.items.get((repo, kind, number), [])][-100:]
    summary = _read_text(d / "summary.md")
    comment = _read_text(d / "comment.md")
    verdict = None
    if summary:
        try:
            verdict = extract_verdict(summary)
        except Exception:  # noqa: BLE001 - any parse problem: just no verdict
            verdict = None
    meta = _read_json(d / "metadata.json")
    ran = meta.get("ran") if isinstance(meta, dict) else None
    plan = ran.get("plan") if isinstance(ran, dict) else None
    if not isinstance(plan, dict):
        plan = None
    usage_data = None
    if (d / "usage.json").is_file():
        usage_data = usage.summarize(usage._load(d))
    posted = _read_json(d / "posted.json")
    url = None
    if isinstance(posted, dict):
        u = posted.get("comment_url")
        if isinstance(u, str) and u.startswith("https://github.com/"):
            url = u
    return {
        "repo": repo, "kind": kind, "number": number, "key": key,
        "exists": d.is_dir(),
        "agents": _agents_view(d),
        "plan": plan,
        "usage": usage_data,
        "security": _security_view(d),
        "security_md": _read_text(d / "security.md"),
        "verdict": verdict,
        "summary": summary,
        "comment": comment,
        "posted": ({"url": url, "dry_run": bool(posted.get("dry_run")),
                    "security_decision": str(posted.get("security_decision", ""))}
                   if isinstance(posted, dict) else None),
        "blocked": isinstance(_read_json(d / "blocked.json"), dict),
        "history": history,
    }


def api_vendors() -> dict:
    cds = {c["vendor"]: c for c in _cooldown_list()}
    roles = []
    vendor_roles: dict[str, set[str]] = {}
    for role in agents.ALL_ROLES:
        cands = []
        will_run = None
        for name in agents.role_candidates(role):
            vendor = agents.vendor_of(name)
            cd = cds.get(vendor) or cds.get("*")
            cands.append({"agent": name, "vendor": vendor,
                          "cooling": cd is not None})
            vendor_roles.setdefault(vendor, set()).add(role)
            if will_run is None and cd is None:
                will_run = name
        roles.append({"role": role, "candidates": cands, "will_run_on": will_run})
    vendors = []
    for vendor in sorted(set(vendor_roles) | set(cds)):
        cd = cds.get(vendor)
        vendors.append({"vendor": vendor, "cooling": cd is not None,
                        "until": cd["until"] if cd else None,
                        "reason": cd["reason"] if cd else "",
                        "consecutive": cd["consecutive"] if cd else None,
                        "roles": sorted(vendor_roles.get(vendor, ()))})
    return {"vendors": vendors, "roles": roles,
            "note": "will_run_on ignores whether each CLI is installed"}


def api_costs(query: dict[str, list[str]]) -> dict:
    raw = (query.get("days") or ["7"])[0]
    if raw not in ("1", "7", "30"):
        raise UIError(400, "days must be 1, 7 or 30")
    return usage.collect_costs(int(raw))


def api_security() -> dict:
    snap = _Snapshot()
    blocked, warned = [], []
    cutoff = datetime.now(UTC) - timedelta(days=7)
    seen: set[tuple] = set()
    for item, rows in snap.items.items():
        repo, kind, number = item
        last = rows[-1]
        key = last.get("key")
        if not isinstance(key, str):
            continue
        try:
            _validate_key(kind, key)
            d = _item_dir(repo, kind, number, key)
        except UIError:
            continue
        if last.get("status") == "security_blocked":
            blocked.append({"repo": repo, "kind": kind, "number": number,
                            "key": key, "ts": str(last.get("ts", "")),
                            "security": _security_view(d),
                            "text": _read_text(d / "security.md")})
    blocked.sort(key=lambda b: b["ts"], reverse=True)
    for rec in snap.rows:
        if rec.get("status") != "done":
            continue
        t = _parse_ts(rec.get("ts"))
        key = rec.get("key")
        if t is None or t < cutoff or not isinstance(key, str):
            continue
        repo = rec.get("repo") or snap.default_repo
        ident = (repo, rec["kind"], rec["number"], key)
        if ident in seen:
            continue
        seen.add(ident)
        try:
            _validate_key(rec["kind"], key)
            d = _item_dir(repo, rec["kind"], rec["number"], key)
        except UIError:
            continue
        sec = _security_view(d)
        if sec and sec["decision"] == "warn":
            warned.append({"repo": repo, "kind": rec["kind"],
                           "number": rec["number"], "key": key,
                           "ts": str(rec.get("ts", "")), "security": sec,
                           "text": _read_text(d / "security.md")})
    warned.sort(key=lambda b: b["ts"], reverse=True)
    return {"blocked": blocked[:200], "warned": warned[:200]}


def _redact_string(value: str) -> str:
    if find_secrets(value):
        return REDACTED
    return _INLINE_SECRET_RE.sub(lambda m: m.group(1) + REDACTED, value)


def redact(name: str, value: Any) -> Any:
    """Redact one setting. Anything whose NAME looks like a credential is
    replaced wholesale; strings are additionally scanned for credential
    shapes and for the literal values of credential-named environment
    variables (``post.find_secrets``)."""
    if name in _ALWAYS_REDACT or _SENSITIVE_NAME_RE.search(name):
        return REDACTED if value not in (None, "", [], {}) else ""
    if isinstance(value, dict):
        return {str(k): redact(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact(name, v) for v in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


def api_settings() -> dict:
    data = settings.model_dump(mode="json")
    out = {name: redact(name, value) for name, value in sorted(data.items())}
    return {"settings": out,
            "audit_root": str(paths.data_root()),
            "audit_initialized": (paths.data_root() / ".git").exists()}


def api_clear_failures(body: Any) -> dict:
    if not isinstance(body, dict):
        raise UIError(400, "JSON object expected")
    repo = _validate_repo(body.get("repo"))
    kind = _validate_kind(body.get("kind"))
    number = _validate_number(body.get("number"))
    key = _validate_key(kind, body.get("key"))
    snap = _Snapshot()
    if not snap.failed_at.get((repo, kind, number, key)):
        raise UIError(404, "no failed rows for that item at that key")
    removed = ledger.clear_failed(repo, kind, number, key)
    log(f"ui: cleared {removed} failed row(s) for {kind} #{number} in {repo}")
    return {"removed": removed}


GET_ROUTES = {
    "/api/overview": lambda q: api_overview(),
    "/api/items": api_items,
    "/api/review": api_review,
    "/api/vendors": lambda q: api_vendors(),
    "/api/costs": api_costs,
    "/api/security": lambda q: api_security(),
    "/api/settings": lambda q: api_settings(),
}


# --- HTTP layer ------------------------------------------------------------

_ORIGIN_RE = re.compile(
    r"^https?://(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*|\[[0-9A-Fa-f:]+\])"
    r"(?::[0-9]{1,5})?$")


def validate_frame_ancestors(origins: list[str]) -> list[str]:
    """Return the origins, or raise ``ValueError`` on any malformed entry.

    Each must be ``http(s)://host[:port]``: no path, wildcard, quote,
    semicolon or whitespace (they would alter the CSP).
    """
    out = []
    for o in origins:
        if not isinstance(o, str) or not _ORIGIN_RE.match(o):
            raise ValueError(
                f"bad UI_FRAME_ANCESTORS entry {o!r}: expected "
                "http(s)://host[:port] with no path, wildcard or spaces")
        out.append(o)
    return out


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_bind(host: str, allow_remote: bool) -> None:
    """Raise ``ValueError`` for a non-loopback host without ``--allow-remote``."""
    if not is_loopback(host) and not allow_remote:
        raise ValueError(
            f"refusing to bind {host!r}: it is not a loopback address and the "
            "UI has NO authentication. Pass --allow-remote to override.")


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], allow_remote: bool = False):
        check_bind(addr[0], allow_remote)
        self.frame_ancestors = validate_frame_ancestors(
            list(settings.ui_frame_ancestors))
        self.allow_remote = allow_remote
        self.token = _secrets.token_urlsafe(32)
        self.page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        if addr[0].count(":") > 1:          # IPv6 literal
            self.address_family = socket.AF_INET6
        super().__init__(addr, _Handler)

    def allowed_hosts(self) -> set[str] | None:
        """Host header values accepted, or None (any) with --allow-remote."""
        if self.allow_remote:
            return None
        port = self.server_address[1]
        return {f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")}


class _Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "atlas-watcher-ui"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:   # noqa: A002
        sys.stderr.write("ui: " + (fmt % args) + "\n")

    # -- helpers
    def _send(self, status: int, body: bytes, ctype: str,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not self.server.frame_ancestors:
            # X-Frame-Options cannot express an allowlist, so it is only sent
            # when nobody may frame the page.
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        allowed = self.server.allowed_hosts()
        return allowed is None or self.headers.get("Host", "") in allowed

    def _page(self) -> None:
        nonce = _secrets.token_urlsafe(16)
        html = (self.server.page.replace("__NONCE__", nonce)
                .replace("__TOKEN__", self.server.token))
        csp = ("default-src 'none'; "
               f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
               "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
               "form-action 'none'; frame-ancestors "
               + (" ".join(self.server.frame_ancestors) or "'none'"))
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                   {"Content-Security-Policy": csp})

    # -- verbs
    def do_GET(self) -> None:   # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "bad Host header"})
        url = urlsplit(self.path)
        if url.path == "/":
            return self._page()
        handler = GET_ROUTES.get(url.path)
        if handler is None:
            return self._json(404, {"error": "not found"})
        try:
            self._json(200, handler(parse_qs(url.query)))
        except UIError as e:
            self._json(e.status, {"error": e.message})
        except Exception as e:  # noqa: BLE001
            log(f"ui: {url.path} failed: {e!r}")
            self._json(500, {"error": "internal error"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "bad Host header"})
        if urlsplit(self.path).path != "/api/clear-failures":
            return self._json(404, {"error": "not found"})
        # Cross-site protection: random per-run token in a custom header (a
        # cross-origin page cannot set it without a CORS preflight, which we
        # never grant) AND a same-origin Origin.
        if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""),
                                   self.server.token):
            return self._json(403, {"error": "missing or bad token"})
        origin = self.headers.get("Origin")
        if origin != f"http://{self.headers.get('Host', '')}":
            return self._json(403, {"error": "bad Origin"})
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in (
                "same-origin", "none"):
            return self._json(403, {"error": "cross-site request"})
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._json(415, {"error": "application/json required"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json(411, {"error": "Content-Length required"})
        if not 0 <= length <= MAX_BODY_BYTES:
            return self._json(413, {"error": "body too large"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "invalid JSON"})
        try:
            self._json(200, api_clear_failures(body))
        except UIError as e:
            self._json(e.status, {"error": e.message})
        except Exception as e:  # noqa: BLE001
            log(f"ui: clear-failures failed: {e!r}")
            self._json(500, {"error": "internal error"})

    def _no(self) -> None:
        self._json(405, {"error": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = _no   # noqa: N815

    def do_OPTIONS(self) -> None:   # noqa: N802
        # No CORS, ever: a preflight gets nothing to approve.
        self._no()


def serve(host: str, port: int, allow_remote: bool = False) -> None:
    server = UIServer((host, port), allow_remote)
    if not is_loopback(host):
        log("WARNING: the UI has NO authentication and is bound to "
            f"{host}; anyone who can reach it can read review data and "
            "clear failures.")
    log(f"atlas-watcher UI on http://{host}:{server.server_address[1]}/ "
        "(Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

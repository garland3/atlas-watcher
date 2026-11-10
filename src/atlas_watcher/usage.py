"""Token and cost telemetry (optional, best effort, never fatal).

Two independent sources, both recorded in the item's audit folder:

1. **Per-agent usage.** Agent CLIs that can report it are launched in a
   structured output mode; afterwards :func:`unwrap_file` extracts the usage
   and rewrites the captured stdout back to the PLAIN TEXT the CLI would have
   printed, so every downstream consumer (limit/auth classifiers, the
   security and issue parsers, ``output_ok``) sees exactly what it always
   did. Supported formats (see ``FORMATS``):

   - ``claude-json``: ``claude --print --output-format json`` prints one
     result object (``result``, ``usage``, ``total_cost_usd``,
     ``modelUsage``). Shape confirmed from a real run.
   - ``opencode-json``: ``opencode run --format json`` prints JSONL events
     carrying ``sessionID`` and the text parts but NO token counts; usage
     comes from ``opencode session export <id> --standalone`` (``info.tokens``
     and ``info.cost``). Both shapes confirmed from a real run.
   - ``codex-jsonl``: ``codex exec --json`` JSONL events. Only the ``error``
     and ``turn.failed`` shapes were observed (the account was capped);
     ``item.completed`` / ``turn.completed`` usage are parsed from the
     documented shape and are UNVERIFIED. Never used for the triage roles,
     whose stdout is parsed.

   An agent with no entry here (grok, cline, anything custom) records
   nothing. A parse failure leaves the captured file untouched.

2. **Vendor-level OpenRouter spend.** When the key named by
   ``DIRECT_TRIAGE_KEY_ENV`` is a real OpenRouter key, ``GET /api/v1/key``
   (``data.usage``, cumulative USD) is read before and after an item; the
   delta is recorded. The key is only ever sent to ``OPENROUTER_KEY_URL``
   over https, with redirects refused, and is never logged.

Records accumulate in ``<item dir>/usage.json`` (survives the metadata.json
rewrite at the start of a review) and are mirrored into ``metadata.json``
``ran.usage`` by :func:`sync_ran`.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import audit
from .config import settings
from .log import log
from .paths import reviews_dir

FORMATS = ("claude-json", "opencode-json", "codex-jsonl")
USAGE_FILE = "usage.json"


# --- which agents / how to launch -----------------------------------------

def detect(tokens: list[str]) -> str | None:
    """The structured format a command supports, from its argv alone."""
    if not tokens:
        return None
    exe = os.path.basename(tokens[0])
    if exe == "claude" and ("--print" in tokens or "-p" in tokens):
        if not any(t.startswith("--output-format") for t in tokens):
            return "claude-json"
    elif exe == "opencode" and len(tokens) > 1 and tokens[1] == "run":
        if "--format" not in tokens:
            return "opencode-json"
    elif exe == "codex" and len(tokens) > 1 and tokens[1] == "exec":
        if "--json" not in tokens:
            return "codex-jsonl"
    return None


def format_for(agent: str, *, tools: bool = True,
               parsed_stdout: bool = False) -> str | None:
    """The structured format to launch ``agent`` with, or None.

    ``parsed_stdout`` marks roles whose stdout IS the result (the triage
    roles). The unwrap is verified for claude and opencode; codex's text
    event shape is not, so codex stays plain there.
    """
    if not settings.usage_capture:
        return None
    from . import agents  # local: agents does not import this module
    try:
        fmt = detect(shlex.split(agents.command_of(agent, tools=tools)))
    except ValueError:
        return None
    if fmt == "codex-jsonl" and parsed_stdout:
        return None
    return fmt


def add_flags(tokens: list[str], fmt: str | None) -> list[str]:
    """Append the structured-output flags for ``fmt`` (None = unchanged)."""
    if fmt == "claude-json":
        return [*tokens, "--output-format", "json"]
    if fmt == "opencode-json":
        return [*tokens, "--format", "json"]
    if fmt == "codex-jsonl":
        return [*tokens, "--json"]
    return list(tokens)


# --- parsing --------------------------------------------------------------

@dataclass
class Parsed:
    text: str
    usage: dict[str, Any] | None = None
    session_id: str | None = None


def _num(v: Any) -> float | int | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _entry(**fields: Any) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


def parse_claude(raw: str) -> Parsed | None:
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if isinstance(obj, list):  # tolerate an event array: take the result item
        obj = next((o for o in obj if isinstance(o, dict)
                    and o.get("type") == "result"), None)
    if not isinstance(obj, dict) or obj.get("type") != "result":
        return None
    u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    models = obj.get("modelUsage")
    model = next(iter(models), None) if isinstance(models, dict) and models else None
    result = obj.get("result")
    return Parsed(
        text=result if isinstance(result, str) else "",
        usage=_entry(
            model=model,
            input_tokens=_num(u.get("input_tokens")),
            output_tokens=_num(u.get("output_tokens")),
            cache_read_tokens=_num(u.get("cache_read_input_tokens")),
            cache_write_tokens=_num(u.get("cache_creation_input_tokens")),
            cost_usd=_num(obj.get("total_cost_usd")),
        ) or None,
    )


def parse_opencode(raw: str) -> Parsed | None:
    texts: list[str] = []
    extra: list[str] = []
    sid: str | None = None
    recognized = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            extra.append(line)  # e.g. a CLI error printed to stdout
            continue
        if not isinstance(ev, dict):
            extra.append(line)
            continue
        recognized = recognized or "type" in ev
        sid = sid or (ev.get("sessionID") if isinstance(ev.get("sessionID"), str)
                      else None)
        typ = str(ev.get("type", ""))
        if typ == "text":
            part = ev.get("part")
            t = part.get("text") if isinstance(part, dict) else None
            if isinstance(t, str):
                texts.append(t)
        elif "error" in typ:
            extra.append(line)  # keep verbatim so limit classifiers see it
    if not recognized and not extra:
        return None
    return Parsed(text="\n".join([*texts, *extra]), session_id=sid)


def parse_codex(raw: str) -> Parsed | None:
    texts: list[str] = []
    extra: list[str] = []
    usage: dict[str, Any] | None = None
    recognized = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            extra.append(line)
            continue
        if not isinstance(ev, dict):
            extra.append(line)
            continue
        typ = ev.get("type")
        recognized = recognized or isinstance(typ, str)
        if typ == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" \
                    and isinstance(item.get("text"), str):
                texts.append(item["text"])
        elif typ == "turn.completed" and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            usage = _entry(
                input_tokens=_num(u.get("input_tokens")),
                output_tokens=_num(u.get("output_tokens")),
                cache_read_tokens=_num(u.get("cached_input_tokens")),
            ) or None
        elif typ == "error" and isinstance(ev.get("message"), str):
            extra.append(ev["message"])
        elif typ == "turn.failed":
            err = ev.get("error")
            msg = err.get("message") if isinstance(err, dict) else None
            extra.append(msg if isinstance(msg, str) else s)
    if not recognized and not extra:
        return None
    return Parsed(text="\n".join([*texts, *extra]), usage=usage)


def fetch_opencode_usage(session_id: str, binary: str | None) -> dict[str, Any] | None:
    """Per-session tokens/cost via ``opencode session export`` (local read,
    no model call). Any failure returns None."""
    exe = binary or "opencode"
    try:
        proc = subprocess.run(
            [exe, "session", "export", session_id, "--standalone"],
            capture_output=True, text=True, timeout=30, check=False,
            stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            return None
        info = json.loads(proc.stdout).get("info") or {}
        tok = info.get("tokens") or {}
        cache = tok.get("cache") or {}
        model = info.get("model") or {}
        return _entry(
            model=model.get("id") if isinstance(model, dict) else None,
            input_tokens=_num(tok.get("input")),
            output_tokens=_num(tok.get("output")),
            reasoning_tokens=_num(tok.get("reasoning")),
            cache_read_tokens=_num(cache.get("read")),
            cache_write_tokens=_num(cache.get("write")),
            cost_usd=_num(info.get("cost")),
        ) or None
    except Exception:  # noqa: BLE001 - telemetry must never fail an item
        return None


def unwrap_file(path: Path, fmt: str, *, binary: str | None = None
                ) -> dict[str, Any] | None:
    """Replace structured stdout in ``path`` with its plain text; return the
    usage dict (or None). Leaves the file untouched when it cannot be parsed
    and never raises."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        if not raw.strip():
            return None
        parser = {"claude-json": parse_claude, "opencode-json": parse_opencode,
                  "codex-jsonl": parse_codex}.get(fmt)
        parsed = parser(raw) if parser else None
        if parsed is None:
            return None
        text = parsed.text
        path.write_text(text if text.endswith("\n") or not text else text + "\n",
                        encoding="utf-8")
        usage = parsed.usage
        if usage is None and fmt == "opencode-json" and parsed.session_id:
            usage = fetch_opencode_usage(parsed.session_id, binary)
        return usage
    except Exception as e:  # noqa: BLE001
        log(f"usage: could not unwrap {path.name}: {type(e).__name__}")
        return None


# --- the per-item record --------------------------------------------------

def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(item_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((item_dir / USAGE_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("entries", [])
            data.setdefault("vendor_costs", [])
            return data
    except (OSError, ValueError):
        pass
    return {"entries": [], "vendor_costs": []}


def _save(item_dir: Path, data: dict[str, Any]) -> None:
    item_dir.mkdir(parents=True, exist_ok=True)
    (item_dir / USAGE_FILE).write_text(json.dumps(data, indent=2),
                                       encoding="utf-8")


def record(item_dir: Path | None, *, role: str, agent: str, vendor: str,
           usage: dict[str, Any] | None, source: str,
           slot: str | None = None) -> None:
    """Append one agent's usage to the item. No usage, no record."""
    if item_dir is None or not usage:
        return
    try:
        data = _load(item_dir)
        data["entries"].append({
            "ts": _now(), "role": role, "agent": agent, "vendor": vendor,
            "source": source, **({"slot": slot} if slot else {}), **usage})
        _save(item_dir, data)
    except Exception as e:  # noqa: BLE001
        log(f"usage: could not record: {type(e).__name__}")


def record_vendor_cost(item_dir: Path | None, vendor: str,
                       usd: float | None) -> None:
    if item_dir is None or usd is None:
        return
    try:
        data = _load(item_dir)
        data["vendor_costs"].append(
            {"ts": _now(), "vendor": vendor, "cost_usd": round(usd, 6)})
        _save(item_dir, data)
    except Exception as e:  # noqa: BLE001
        log(f"usage: could not record vendor cost: {type(e).__name__}")


def summarize(data: dict[str, Any]) -> dict[str, Any]:
    entries = data.get("entries", [])
    totals: dict[str, float] = {}
    for e in entries:
        for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                  "cache_write_tokens", "reasoning_tokens", "cost_usd"):
            v = _num(e.get(k))
            if v is not None:
                totals[k] = totals.get(k, 0) + v
    out: dict[str, Any] = {"entries": entries, "totals": totals}
    if data.get("vendor_costs"):
        out["vendor_costs"] = data["vendor_costs"]
    return out


def sync_ran(item_dir: Path | None) -> None:
    """Mirror the item's usage.json into metadata.json ``ran.usage``."""
    if item_dir is None or not (item_dir / USAGE_FILE).is_file():
        return
    try:
        audit.merge_ran(item_dir, "usage", summarize(_load(item_dir)))
    except Exception as e:  # noqa: BLE001
        log(f"usage: could not sync metadata: {type(e).__name__}")


# --- OpenRouter key-info snapshot -----------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def openrouter_key_info() -> dict[str, Any] | None:
    """The ``data`` object of the OpenRouter key-info endpoint, or None.

    Returns None when the key is absent, is not an OpenRouter key (so another
    vendor's key is never sent to this host), the URL is not https, or
    anything fails.
    """
    if not settings.usage_openrouter:
        return None
    key = os.environ.get(settings.direct_triage_key_env, "").strip()
    url = settings.openrouter_key_url
    if not key or not key.startswith("sk-or-"):
        return None
    if urllib.parse.urlparse(url).scheme != "https":
        return None
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {key}",
                      "Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(req, timeout=5) as resp:
            data = json.loads(resp.read())["data"]
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - includes HTTP errors; never log the key
        return None


def openrouter_usage() -> float | None:
    """Cumulative USD usage of the configured OpenRouter key, or None."""
    data = openrouter_key_info()
    return _num(data.get("usage")) if data else None


def openrouter_exhausted(data: dict[str, Any] | None) -> str | None:
    """A reason string if the key-info ``data`` shows a spent key limit.

    Uses only the documented fields of ``GET /api/v1/key``: ``limit`` (the
    key's credit limit, ``null`` when unlimited), ``limit_remaining``
    (``null`` when unlimited) and ``usage``. An unlimited key, or any
    missing/odd field, is NOT exhausted. A key that is unlimited but whose
    account balance is spent cannot be seen here; that is still discovered
    from agent output.
    """
    if not data:
        return None
    limit = _num(data.get("limit"))
    if limit is None:
        return None                      # unlimited key
    remaining = _num(data.get("limit_remaining"))
    if remaining is None:
        used = _num(data.get("usage"))
        if used is None or used < limit:
            return None
        return "OpenRouter key credit limit reached"
    return "OpenRouter key credit limit reached" if remaining <= 0 else None


def preflight_openrouter() -> bool:
    """At the start of a pass: if the OpenRouter key's limit is spent, record
    the vendor cooldown so no agents launch against it. True if recorded.
    Absent key, endpoint error or unlimited key do nothing."""
    from . import cooldown
    vendor = settings.direct_triage_vendor
    reason = openrouter_exhausted(openrouter_key_info())
    if reason is None or cooldown.active_for(vendor):
        return False
    # No reset time is guessed (limit_reset is only a period name): the
    # ordinary exponential backoff applies and the next pass re-checks.
    cooldown.record(vendor, cooldown.LimitInfo(
        reason=reason, reset_ts=None, strong=False))
    return True


def finish(item_dir: Path | None, before: float | None) -> None:
    """Close out an item: record the OpenRouter spend since ``before`` and
    mirror usage.json into metadata.json. Never raises."""
    try:
        if item_dir is not None and item_dir.is_dir():
            record_vendor_cost(item_dir, "openrouter", openrouter_delta(before))
            sync_ran(item_dir)
    except Exception as e:  # noqa: BLE001
        log(f"usage: finish skipped: {type(e).__name__}")


def openrouter_delta(before: float | None) -> float | None:
    """Spend since ``before`` (a prior :func:`openrouter_usage`)."""
    if before is None:
        return None
    after = openrouter_usage()
    if after is None or after < before:
        return None
    return after - before


# --- reporting ------------------------------------------------------------

_SUM_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens",
               "cache_write_tokens", "reasoning_tokens", "cost_usd")


def _item_usages():
    """Yield ``(repo, ran.usage dict)`` for every item with recorded usage."""
    root = reviews_dir()
    if not root.is_dir():
        return
    for meta in root.glob("*/*/*/*/*/metadata.json"):
        rel = meta.relative_to(root).parts  # owner, name, prs|issues, id, key, f
        try:
            ran = json.loads(meta.read_text(encoding="utf-8")).get("ran") or {}
        except (OSError, ValueError, AttributeError):
            continue
        u = ran.get("usage") if isinstance(ran, dict) else None
        if isinstance(u, dict):
            yield f"{rel[0]}/{rel[1]}", u


def collect_costs(days: int, now: datetime | None = None) -> dict[str, Any]:
    """Totals of recorded usage from the last ``days`` days, grouped by day,
    repo, role, agent and vendor. ``vendor_cost_usd`` (the OpenRouter key
    delta) is reported separately: it overlaps the per-agent costs, so the
    two are never added together."""
    now = now or datetime.now(UTC)
    since = (now.timestamp() - days * 86400)
    groups: dict[str, dict[str, dict[str, float]]] = {
        k: {} for k in ("day", "repo", "role", "agent", "vendor")}
    total: dict[str, float] = {"calls": 0}
    vendor_cost: dict[str, dict[str, float]] = {"day": {}, "repo": {}}

    def add(bucket: dict[str, float], e: dict[str, Any]) -> None:
        bucket["calls"] = bucket.get("calls", 0) + 1
        for f in _SUM_FIELDS:
            v = _num(e.get(f))
            if v is not None:
                bucket[f] = bucket.get(f, 0) + v

    def ts_of(e: dict[str, Any]) -> float | None:
        try:
            return datetime.strptime(e["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    for repo, u in _item_usages():
        for e in u.get("entries") or []:
            t = ts_of(e) if isinstance(e, dict) else None
            if t is None or t < since:
                continue
            keys = {"day": e["ts"][:10], "repo": repo,
                    "role": str(e.get("role", "?")),
                    "agent": str(e.get("agent", "?")),
                    "vendor": str(e.get("vendor", "?"))}
            add(total, e)
            for dim, key in keys.items():
                add(groups[dim].setdefault(key, {}), e)
        for e in u.get("vendor_costs") or []:
            t = ts_of(e) if isinstance(e, dict) else None
            v = _num(e.get("cost_usd")) if t is not None else None
            if t is None or t < since or v is None:
                continue
            for dim, key in (("day", e["ts"][:10]), ("repo", repo)):
                vendor_cost[dim][key] = vendor_cost[dim].get(key, 0) + v
    return {"days": days, "total": total, "groups": groups,
            "vendor_cost_usd": vendor_cost,
            "vendor_cost_total_usd": sum(vendor_cost["day"].values())}

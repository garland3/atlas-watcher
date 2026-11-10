"""Direct, tool-less model call for the classifier roles.

Security triage and issue triage only turn text into text; they need no
shell, no filesystem and no agent CLI. When ``DIRECT_TRIAGE`` is on and the
API key is present in the harness environment, they use this module: one
chat-completions request to an OpenAI-compatible endpoint, stdlib only.

HTTP status is mapped deterministically (no output scraping):

- 402 / 429  -> per-vendor cooldown (honoring ``Retry-After``) and
                :class:`swarm.AgentLimitError`;
- 401 / 403  -> :class:`DirectAuthError`; the caller falls back to the CLI path;
- anything else (network, timeout, 5xx, malformed body) -> :class:`DirectError`,
  an ordinary triage failure.

The key is read from the environment variable NAMED by
``DIRECT_TRIAGE_KEY_ENV`` and only ever placed in the Authorization header;
it is never logged, and redirects are refused so the header cannot be
forwarded to another host.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import cooldown, swarm, usage
from .swarm import AgentLimitError
from .config import settings
from .log import log


class DirectError(RuntimeError):
    """An ordinary failure of the direct call (not a limit, not auth)."""


class DirectAuthError(DirectError):
    """The endpoint rejected the credentials (401/403)."""


@dataclass(frozen=True)
class DirectResult:
    text: str
    model: str
    vendor: str
    usage: dict | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def available() -> bool:
    """Direct triage is enabled, keyed, and its vendor is not cooling down.

    A cooling vendor returns False so the caller uses the CLI path (whose
    candidates have their own cooldown checks) instead of failing.
    """
    if not settings.direct_triage:
        return False
    if not os.environ.get(settings.direct_triage_key_env, "").strip():
        return False
    return cooldown.active_for(settings.direct_triage_vendor) is None


def _check_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise DirectError(
            "DIRECT_TRIAGE_URL must be https (or http on localhost)")


def _retry_after(headers) -> float | None:
    raw = (headers.get("Retry-After") or "").strip() if headers else ""
    try:
        secs = float(raw)
    except ValueError:
        return None
    return secs if secs > 0 else None


def complete(prompt: str, *, timeout: float, json_mode: bool = False
             ) -> DirectResult:
    """One chat-completions request; returns the assistant text."""
    key = os.environ.get(settings.direct_triage_key_env, "").strip()
    if not key:
        raise DirectAuthError("no API key in the environment")
    url = settings.direct_triage_url
    _check_url(url)
    model = settings.direct_triage_model
    vendor = settings.direct_triage_vendor
    body: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        status = e.code
        if status in (402, 429):
            wait = _retry_after(e.headers)
            reason = f"direct triage HTTP {status} ({vendor})"
            cooldown.record(vendor, cooldown.LimitInfo(
                reason=reason,
                reset_ts=(time.time() + wait) if wait else None,
                strong=False))
            raise AgentLimitError(reason) from None
        if status in (401, 403):
            raise DirectAuthError(f"HTTP {status}") from None
        # 3xx lands here too (redirects are refused on purpose).
        raise DirectError(f"HTTP {status}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # Type only: keep logs terse and free of anything request-shaped.
        raise DirectError(f"request failed: {type(e).__name__}") from None
    try:
        data = json.loads(payload)
        text = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise DirectError("malformed response body") from None
    if not isinstance(text, str) or not text.strip():
        raise DirectError("empty completion")
    log(f"direct triage: {model} on {vendor} returned {len(text)} chars")
    return DirectResult(text=text, model=model, vendor=vendor,
                        usage=_usage_of(data, model))


def _usage_of(data: object, model: str) -> dict | None:
    """Token counts (and cost, when the endpoint reports one) from the
    response's OpenAI-style ``usage`` object; None when absent."""
    try:
        u = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(u, dict):
            return None
        out = {"model": model}
        for dst, src in (("input_tokens", "prompt_tokens"),
                         ("output_tokens", "completion_tokens"),
                         ("cost_usd", "cost")):
            v = u.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[dst] = v
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class TriageRun:
    """How a classifier role ran: which path, which agent/model, its rc."""
    rc: int
    agent: str
    vendor: str
    source: str  # "direct" | "cli"
    model: str | None = None


def run_classifier(role: str, prompt: str, out_file: Path,
                   log_file: Path | None, *, json_mode: bool, timeout: float,
                   output_ok: Callable[[Path], bool] | None = None,
                   usage_dir: Path | None = None) -> TriageRun:
    """Run a tool-less classifier role: direct API call when available,
    otherwise the agent-CLI path in a fresh EMPTY temporary directory (so an
    agent that has just read untrusted text has none of the harness's files
    in reach). Output lands in ``out_file`` either way.
    """
    if available():
        try:
            res = complete(prompt, timeout=timeout, json_mode=json_mode)
        except DirectAuthError:
            log(f"{role}: direct triage credentials rejected; "
                f"using the agent-CLI path")
        except AgentLimitError:
            raise
        except DirectError as e:
            log(f"WARN: {role}: direct triage failed: {e}")
            out_file.write_text("", encoding="utf-8")
            return TriageRun(1, "direct", settings.direct_triage_vendor,
                             "direct", settings.direct_triage_model)
        else:
            out_file.write_text(res.text, encoding="utf-8")
            usage.record(usage_dir, role=role, agent="direct",
                         vendor=res.vendor, usage=res.usage, source="direct")
            return TriageRun(0, "direct", res.vendor, "direct", res.model)
    # run_role always launches in a fresh empty scratch directory with no
    # writable output dir, so the CLI path never runs in the harness's cwd.
    result = swarm.run_role(
        role, prompt, out_file, log_file=log_file,
        raise_on_failure=False, output_ok=output_ok, usage_dir=usage_dir)
    return TriageRun(result.rc, result.agent, result.vendor, "cli")

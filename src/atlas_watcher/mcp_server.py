"""Read-only MCP server (stdio) that shows the watcher web UI in a chat canvas.

``atlas-watcher mcp``. Stdout carries only the MCP protocol; the project
logger writes to stderr. FastMCP is imported here only, so the rest of the CLI
does not pay for it.

Tools never change anything. ``open_dashboard`` returns an iframe pointing at
``UI_PUBLIC_URL`` (the UI itself must be running: ``atlas-watcher ui``);
``watcher_status`` returns plain data built by the same functions as the UI's
``/api/overview``, in-process.
"""
from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from fastmcp import FastMCP

from . import ui
from .config import settings

VIEWS = ("overview", "items", "vendors", "costs", "security", "settings")
PROBE_TIMEOUT_SECS = 2.0
TITLE = "Atlas Watcher"
SANDBOX = "allow-scripts allow-same-origin allow-forms"
_MAX_EXHAUSTED = 20
_MAX_ERROR_CHARS = 200

mcp = FastMCP("atlas-watcher")


def _ui_url(view: str) -> str:
    return settings.ui_public_url.rstrip("/") + "/#" + view


def _ui_answers(url: str) -> bool:
    """True if something answers HTTP at ``url`` within the probe timeout."""
    if urlsplit(url).scheme not in ("http", "https"):
        return False
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_SECS):
            return True
    except urllib.error.HTTPError:
        return True          # it answered, just not with 2xx
    except (OSError, ValueError):
        return False


@mcp.tool
def open_dashboard(view: str = "overview") -> dict[str, Any]:
    """Open the Atlas Watcher dashboard (review bot status) in the canvas.

    view: one of overview, items, vendors, costs, security, settings.
    """
    if view not in VIEWS:
        raise ValueError(f"unknown view {view!r}; choose one of: {', '.join(VIEWS)}")
    url = _ui_url(view)
    if not _ui_answers(url):
        return {"results": {"content": (
            "The Atlas Watcher UI is not running, so there is nothing to "
            "display. The operator should start it with `atlas-watcher ui`.")},
            "artifacts": []}
    return {
        "results": {"content": f"Opened the Atlas Watcher dashboard ({view} view) "
                               "in the canvas panel."},
        "artifacts": [],
        "display": {"open_canvas": True, "type": "iframe", "url": url,
                    "title": TITLE, "sandbox": SANDBOX},
    }


@mcp.tool
def watcher_status() -> dict[str, Any]:
    """Summarize the review bot: last pass, 24 h counts, cooling vendors, stuck items."""
    o = ui.api_overview()
    exhausted = [
        {"repo": i.get("repo"), "kind": i.get("kind"), "number": i.get("number"),
         "error": ui._redact_string(str(i.get("error", "")))[:_MAX_ERROR_CHARS]}
        for i in o["open_items"] if i.get("state") == "exhausted"
    ]
    c = o["counts"]["24h"]
    return {"results": {
        "now": o["now"],
        "last_pass": o["last_pass"],
        "counts_24h": {k: c[k] for k in
                       ("done", "failed", "deferred", "security_blocked")},
        "cooldowns": [{**cd, "reason": ui._redact_string(str(cd.get("reason", "")))}
                      for cd in o["cooldowns"]],
        "exhausted_count": len(exhausted),
        "exhausted": exhausted[:_MAX_EXHAUSTED],
    }}


def run() -> None:
    mcp.run(show_banner=False)

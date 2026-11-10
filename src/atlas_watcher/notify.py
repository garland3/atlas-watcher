"""Optional operator notification (ntfy-style plain-text POST).

Off unless ``NOTIFY_URL`` is set. Callers must pass only harness-authored
text (repo, kind, number, tier) -- never upstream content. Failures are
logged and swallowed: a notification must never fail an item.
"""
from __future__ import annotations

import urllib.parse
import urllib.request

from .config import settings
from .log import log


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send(message: str, title: str = "atlas-watcher") -> bool:
    """POST ``message``; True if delivered. Never raises."""
    url = settings.notify_url.strip()
    if not url:
        return False
    try:
        if urllib.parse.urlparse(url).scheme not in ("http", "https"):
            raise ValueError("NOTIFY_URL must be http(s)")
        req = urllib.request.Request(
            url, data=message.encode("utf-8"), method="POST",
            headers={"Title": title.encode("ascii", "replace").decode(),
                     "Content-Type": "text/plain; charset=utf-8"})
        with urllib.request.build_opener(_NoRedirect).open(
                req, timeout=10) as resp:
            resp.read()
        return True
    except Exception as e:  # noqa: BLE001 - never fail the item
        log(f"notify failed: {type(e).__name__}")
        return False


def security_blocked(repo: str, kind: str, number: int, tier: str) -> bool:
    return send(f"Security-blocked {kind} {repo}#{number} (risk: {tier}). "
                f"Nothing was posted; see the audit repo.")

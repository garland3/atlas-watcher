"""Validation of the manager's ``## Verdict`` section.

The merge gate downstream reads the verdict line and recognizes only these
four strings, so a summary with anything else must fail the item instead of
being posted. ``prompts/manager.md`` lists the same strings; a test keeps the
two in agreement.
"""
from __future__ import annotations

import re

VERDICTS: tuple[str, ...] = (
    "Block — critical issues found.",
    "Request changes.",
    "Approved with nits.",
    "Approved.",
)

_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")


class InvalidVerdictError(RuntimeError):
    """The summary has no single, exactly-worded Verdict section."""


def extract_verdict(summary: str) -> str:
    """Return the verdict line, or raise :class:`InvalidVerdictError`."""
    sections: list[list[str]] = []
    current: list[str] | None = None
    in_fence = False
    for line in summary.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        if not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                current = [] if m.group(1).strip().lower() == "verdict" else None
                if current is not None:
                    sections.append(current)
                continue
        if current is not None:
            current.append(line)
    if not sections:
        raise InvalidVerdictError("summary has no '## Verdict' section")
    if len(sections) > 1:
        raise InvalidVerdictError(
            f"summary has {len(sections)} '## Verdict' sections; expected one")
    lines = [ln.strip() for ln in sections[0] if ln.strip()]
    if len(lines) != 1 or lines[0] not in VERDICTS:
        raise InvalidVerdictError(
            "the Verdict section must contain exactly one of the four "
            "recognized verdict lines")
    return lines[0]

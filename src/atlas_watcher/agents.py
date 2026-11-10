"""Agent registry and role routing.

Every review role (the 7 specialist perspectives, the two generic slots, the
manager, and the two triage roles) is backed by an ORDERED list of candidate
agents. This module resolves a role's list to the agent that should run right
now:

- a candidate whose CLI binary is missing is skipped (preflighted with
  ``command -v`` so a missing CLI fails over *before* launch), and
- a candidate whose vendor is cooling down (per-agent cooldown, see
  :mod:`atlas_watcher.cooldown`) is skipped.

Among the usable candidates the earliest one wins — the list order is the
operator's preference — except during failover, where a candidate on a vendor
not yet represented in the swarm is preferred, so failover grows vendor
diversity toward ``MIN_SWARM_VENDORS`` when it can.
"""
from __future__ import annotations

import functools
import shlex
import subprocess
import urllib.request

from . import cooldown
from .config import (
    AGENT_COMMAND_FIELDS, AGENT_VENDORS, BUILTIN_AGENT_DEFAULTS,
    INHERIT_API_KEY_VARS, settings,
)

# Role name -> Settings field holding its ordered candidate list.
ROLE_FIELDS: dict[str, str] = {
    "perspective": "perspective_agents",
    "generic-a": "generic_a_agents",
    "generic-b": "generic_b_agents",
    "manager": "manager_agents",
    "security-triage": "security_triage_agents",
    "issue-triage": "issue_triage_agents",
}

ALL_ROLES: tuple[str, ...] = tuple(ROLE_FIELDS)
# Roles a PR review needs, in the order they run. Every one must have a
# usable candidate before an item is worth starting.
PR_ROLES: tuple[str, ...] = ("security-triage", "perspective",
                             "generic-a", "generic-b", "manager")
# Roles an issue triage needs.
ISSUE_ROLES: tuple[str, ...] = ("security-triage", "issue-triage")


def known_agents() -> set[str]:
    return set(AGENT_COMMAND_FIELDS) | set(settings.agent_commands)


def role_candidates(role: str) -> list[str]:
    """The ordered fallback list configured for ``role``."""
    return list(getattr(settings, ROLE_FIELDS[role]))


def command_of(agent: str, tools: bool = True) -> str:
    """Resolve an agent name to its CLI command.

    AGENT_COMMANDS wins over the built-ins, so an operator can repoint an
    existing name or register a new CLI entirely from config. ``tools=False``
    asks for the variant used by the triage roles (no tools at all); an agent
    without one runs its normal command.
    """
    spec = settings.agent_commands.get(agent)
    if spec:
        return (spec.notools_command if not tools and spec.notools_command
                else spec.command)
    attr = AGENT_COMMAND_FIELDS.get(agent)
    if attr:
        if not tools:
            variant = getattr(settings, attr.replace("_cmd", "_notools_cmd"), "")
            if variant:
                return variant
        return getattr(settings, attr)
    known = sorted(known_agents())
    raise ValueError(
        f"unknown agent: {agent!r}; built-ins/config: {', '.join(known)}"
    )


def launch_spec(agent: str) -> dict[str, list[str]]:
    """``env`` / ``binds`` / ``binds_rw`` for an agent: its AGENT_COMMANDS
    entry, falling back per field to the built-in default for that name. With
    AGENT_INHERIT_API_KEY the vendor's API-key variables join ``env``."""
    entry = settings.agent_commands.get(agent)
    default = BUILTIN_AGENT_DEFAULTS.get(agent, {})
    out = {k: list(getattr(entry, k, None) or default.get(k, []))
           for k in ("env", "binds", "binds_rw")}
    out["binds"] += settings.agent_sandbox_binds
    if settings.agent_inherit_api_key:
        out["env"] += INHERIT_API_KEY_VARS.get(vendor_of(agent), [])
    return out


def vendor_of(agent: str) -> str:
    """The vendor whose account/limits this agent runs on.

    A vendor, not an agent name, is what cooldowns key on and what diversity
    counts: two agents on the same account share one limit, and two agents on
    different accounts are the diversity the swarm is after.
    """
    spec = settings.agent_commands.get(agent)
    if spec and spec.vendor:
        return spec.vendor
    if agent in AGENT_VENDORS:
        return AGENT_VENDORS[agent]
    # A CLI registered in AGENT_COMMANDS without a vendor statement is its
    # own account: key cooldowns and diversity on the agent name itself.
    return agent


@functools.lru_cache(maxsize=None)
def _resolve_binary(bin0: str) -> str | None:
    probe = subprocess.run(
        ["bash", "-lc", f"command -v {shlex.quote(bin0)}"],
        capture_output=True, text=True, check=False,
    )
    lines = probe.stdout.strip().splitlines()
    path = lines[-1] if probe.returncode == 0 and lines else ""
    return path if path.startswith("/") else None


def binary_path(agent: str) -> str | None:
    """Absolute path of the agent's executable, resolved the way runners
    resolve it (``bash -lc``, so a profile-provided PATH counts), or None.

    Launch uses this path so the agent is found even though the environment
    it starts in is scrubbed (and, under the sandbox, so the exact file can be
    bound in). Shell functions/aliases do not count: only a real file.
    """
    try:
        bin0 = shlex.split(command_of(agent).strip())[0]
    except (ValueError, IndexError):
        return None
    return _resolve_binary(bin0)


@functools.lru_cache(maxsize=None)
def binary_available(agent: str) -> bool:
    """Preflight: can this agent's CLI be launched at all?

    Probed through ``bash -lc`` because that is how runners execute agents,
    so the probe sees the same PATH they will. Cached per agent: presence
    does not change within a run. Call ``binary_available.cache_clear()``
    in tests.
    """
    try:
        cmd = command_of(agent).strip()
    except ValueError:
        # Not a known agent at all — treat exactly like a missing binary so
        # a typo'd entry fails over instead of crashing the pass.
        return False
    if not cmd:
        return False
    try:
        bin0 = shlex.split(cmd)[0]
    except ValueError:
        return False
    probe = subprocess.run(
        ["bash", "-lc", f"command -v {shlex.quote(bin0)} >/dev/null 2>&1"],
        capture_output=True, check=False,
    )
    if probe.returncode != 0:
        return False
    spec = settings.agent_commands.get(agent)
    if spec and spec.health:
        return _healthy(spec.health)
    return True


def _healthy(url: str, timeout: float = 5.0) -> bool:
    """Is the model server behind an agent answering? Any 2xx counts.

    A down local server would otherwise surface as an ordinary agent failure
    (connection refused), which never fails over; treating it like a missing
    binary moves the role to its next candidate before launch.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (OSError, ValueError):
        return False


def pick(
    candidates: list[str],
    *,
    exclude_agents: frozenset[str] | set[str] = frozenset(),
    seen_vendors: frozenset[str] | set[str] = frozenset(),
    require_unseen_vendor: bool = False,
) -> tuple[str | None, str | None]:
    """Choose which candidate should run a role right now.

    Returns ``(agent, None)`` on success, or ``(None, reason)`` when every
    candidate is unusable, where reason is:

    - ``"cooldown"`` — at least one candidate has its binary present but its
      vendor is cooling down. The role can become runnable on its own when
      the cooldown expires (self-healing), so callers should defer/skip.
    - ``"missing"`` — no candidate is cooling; the binaries are simply absent
      (or the list names unknown agents). That is a configuration error that
      no amount of waiting fixes, so callers should fail loudly.

    ``exclude_agents`` drops candidates that already failed with an
    infrastructure error during this run (they must not be retried in-loop).
    Its presence marks this as a *failover* pick: then, and only then, a
    candidate on a vendor not yet in ``seen_vendors`` (vendors already
    represented in the swarm) is preferred over an earlier candidate on a
    vendor the swarm already has, so failover grows diversity toward
    MIN_SWARM_VENDORS. The initial pick never reorders: the operator's list
    order is the preference.

    ``require_unseen_vendor`` only considers candidates on vendors NOT in
    ``seen_vendors``: it is how a diversity re-run forces a completed slot
    onto a vendor the record does not cover yet — a re-run on the slot's
    current vendor would reproduce the same record and never grow
    diversity. Here ``seen_vendors`` is an eligibility filter, not just a
    preference.
    """
    available: list[str] = []
    cooling = False
    for agent in candidates:
        if require_unseen_vendor and vendor_of(agent) in seen_vendors:
            continue
        if not binary_available(agent):
            continue
        is_cooling = cooldown.active_for(vendor_of(agent)) is not None
        if is_cooling:
            # Counts toward the block reason even if the agent already
            # failed this run: a limit-exhausted role is still cooling, and
            # cooling is the self-healing way to be blocked.
            cooling = True
        if agent in exclude_agents or is_cooling:
            continue
        available.append(agent)
    if not available:
        return None, ("cooldown" if cooling else "missing")
    if exclude_agents and seen_vendors and not require_unseen_vendor:
        for agent in available:
            if vendor_of(agent) not in seen_vendors:
                return agent, None
    return available[0], None


def refresh_binaries() -> None:
    """Forget cached preflight results.

    ``binary_available`` caches per process; a CLI installed while a
    long-running ``loop`` is live would otherwise stay "missing" until
    restart. Call once per scan pass.
    """
    binary_available.cache_clear()
    _resolve_binary.cache_clear()


def roles_ready_at(roles: tuple[str, ...] | list[str]) -> float | None:
    """When ALL of these roles can run again, or None if nothing blocks them.

    A role becomes runnable at the earliest reset among ITS cooling
    candidates; the whole set is ready at the LATEST of those per-role
    moments (reporting the global minimum would promise a resume time
    earlier than the item can actually run). Roles with no cooling
    candidate are ready now and don't push the time out; roles blocked
    without any cooldown (missing binaries) never heal and are ignored
    here — callers surface those as failures, not as a wait.
    """
    ready: float | None = None
    for role in roles:
        resets = [
            state["until_ts"]
            for agent in role_candidates(role)
            if binary_available(agent)
            and (state := cooldown.active_for(vendor_of(agent)))
        ]
        if not resets:
            continue
        role_ready = min(resets)
        ready = role_ready if ready is None else max(ready, role_ready)
    return ready

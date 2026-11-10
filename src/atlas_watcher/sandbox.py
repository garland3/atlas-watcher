"""Hardened agent launch: scrubbed environment, placeholders, optional bwrap.

Every agent is started through :func:`wrap`, from both launch paths
(``swarm._write_runner`` for tmux windows, ``swarm._launch_single`` for the
manager and triage roles). The result is one shell command string::

    env -i <allowlisted vars> <fixed vars> [bwrap ... --] <agent argv>

``env -i`` is the INNERMOST wrapper, run after any ``bash -lc`` profile
sourcing and after tmux handed the runner its server's environment, so the
scrub cannot be undone by a profile re-exporting what was removed.

What this does NOT do: restrict the network. Plain bubblewrap cannot filter
egress, so with ``AGENT_SANDBOX=bwrap`` the agent still has the network (it
needs the model endpoint). A prompt injection could still exfiltrate
anything the agent can read: the PR checkout, its prompt, and the login
files bound in for it. See README "Hardening the agents".
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

from . import agents, usage
from .config import settings

_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Roles that run with no tools and no filesystem beyond a scratch tmpfs.
NOTOOLS_ROLES = frozenset({"security-triage", "issue-triage"})

# Mounted read-only in every sandbox. /etc is selective: enough for DNS, TLS
# and user lookups, not the whole directory.
_SYSTEM_RO = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt")
_ETC_RO = (
    "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd",
    "/etc/group", "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d",
    "/etc/localtime", "/etc/ssl", "/etc/ca-certificates",
    "/etc/ca-certificates.conf", "/etc/pki", "/etc/alternatives",
    "/run/systemd/resolve",
)
# Scratch cwd inside the sandbox (on the private /tmp tmpfs).
SANDBOX_CWD = "/tmp/.agent-cwd"


class SandboxError(RuntimeError):
    """The sandbox was requested but cannot be provided. Never downgraded to
    an unsandboxed run."""


def preflight() -> str | None:
    """Return the bwrap path when the sandbox is on; raise if it cannot run.

    Call at the start of a pass; ``wrap`` calls it again for every launch, so
    an agent can never start unsandboxed when the setting is on.
    """
    if settings.agent_sandbox != "bwrap":
        return None
    path = shutil.which("bwrap")
    if not path:
        raise SandboxError(
            "AGENT_SANDBOX=bwrap but `bwrap` (bubblewrap) is not installed; "
            "install it or set AGENT_SANDBOX=off. Refusing to run agents "
            "unsandboxed.")
    return path


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _covered(path: str, bound: list[str]) -> bool:
    return any(path == b or path.startswith(b.rstrip("/") + "/")
               for b in (*bound, *_SYSTEM_RO))


def bwrap_argv(*, bwrap: str = "bwrap", home: str, checkout: str | None,
               out_dir: str | None, ro_binds: list[str],
               rw_binds: list[str], binary: str | None = None,
               binary_link: str | None = None) -> list[str]:
    """The bubblewrap command line (up to, not including, ``--``).

    - system dirs read-only, selective read-only /etc, fresh /proc and /dev;
    - private tmpfs /tmp and tmpfs HOME: the real home is not visible, so
      ``~/.ssh``, ``~/.config/gh`` and the audit repo's ``.git`` do not exist;
    - the PR checkout read-only, at its real path (the prompt names it);
    - exactly one writable directory, ``out_dir`` (none for triage roles);
    - operator binds (read-only unless listed in ``rw_binds``) for the CLI's
      install and login state; missing sources are skipped;
    - new PID/IPC/UTS namespaces, ``--die-with-parent``, ``--new-session``.
    The network namespace is deliberately NOT unshared.
    """
    argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid",
            "--unshare-ipc", "--unshare-uts"]
    for d in _SYSTEM_RO:
        argv += ["--ro-bind-try", d, d]
    for f in _ETC_RO:
        argv += ["--ro-bind-try", f, f]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
             "--tmpfs", home, "--dir", SANDBOX_CWD]
    bound: list[str] = []
    if checkout:
        argv += ["--ro-bind", checkout, checkout]
        bound.append(checkout)
    if out_dir:
        argv += ["--bind", out_dir, out_dir]
        bound.append(out_dir)
    for b in ro_binds:
        argv += ["--ro-bind-try", b, b]
        bound.append(b)
    for b in rw_binds:
        argv += ["--bind-try", b, b]
        bound.append(b)
    if binary:
        real = os.path.realpath(binary)
        if not _covered(real, bound):
            argv += ["--ro-bind", real, real]
            bound.append(real)
        link = binary_link or binary
        if link != real and not _covered(link, bound):
            argv += ["--symlink", real, link]
    argv += ["--chdir", SANDBOX_CWD]
    return argv


def env_words(agent: str, tools: bool = True) -> list[str]:
    """Shell words for ``env -i``: allowlisted variables forwarded only when
    set (evaluated by the launching shell, at the innermost point), plus the
    fixed variables and the opencode permission config."""
    spec = agents.launch_spec(agent)
    words: list[str] = []
    for name in dict.fromkeys([*settings.agent_env_allowlist, *spec["env"]]):
        if not _VAR_RE.match(name):
            raise ValueError(f"invalid environment variable name: {name!r}")
        words.append('${%s+"%s=$%s"}' % (name, name, name))
    fixed = dict(settings.agent_fixed_env)
    cfg = (settings.opencode_config_content if tools
           else settings.opencode_config_content_notools)
    if cfg:
        fixed["OPENCODE_CONFIG_CONTENT"] = cfg
    for name, value in fixed.items():
        if not _VAR_RE.match(name):
            raise ValueError(f"invalid environment variable name: {name!r}")
        words.append(f"{name}={shlex.quote(value)}")
    return words


def substitute(tokens: list[str], *, out_dir: str | None,
               checkout: str | None) -> list[str]:
    """Fill ``{out_dir}`` / ``{checkout}`` in already-split argv tokens (so a
    path with spaces stays one argument). The manager has no checkout: there
    ``{checkout}`` is the review folder, its only readable tree."""
    checkout = checkout or out_dir
    values = {"{out_dir}": out_dir, "{checkout}": checkout}
    out = []
    for tok in tokens:
        for key, val in values.items():
            if key in tok:
                if not val:
                    raise ValueError(
                        f"agent command uses {key} but this launch has no "
                        f"such directory (give the agent a notools command)")
                tok = tok.replace(key, val)
        out.append(tok)
    return out


def wrap(agent: str, *, checkout: Path | None = None,
         out_dir: Path | None = None, tools: bool = True,
         usage_format: str | None = None) -> str:
    """Full launch command for ``agent`` (see module docstring).

    ``usage_format`` (from ``usage.format_for``) appends the CLI's structured
    output flags; the caller then unwraps stdout with ``usage.unwrap_file``.
    """
    tokens = shlex.split(agents.command_of(agent, tools=tools))
    if not tokens:
        raise ValueError(f"agent {agent!r} has an empty command")
    tokens = substitute(tokens, out_dir=str(out_dir) if out_dir else None,
                        checkout=str(checkout) if checkout else None)
    tokens = usage.add_flags(tokens, usage_format)
    resolved = agents.binary_path(agent)
    if resolved:
        tokens[0] = resolved
    env = " ".join(["env", "-i", *env_words(agent, tools)])
    bwrap = preflight()
    if bwrap is None:
        return f"{env} {shlex.join(tokens)}"
    if not resolved:
        raise SandboxError(f"cannot resolve the executable for {agent!r}; "
                           "refusing to guess its path inside the sandbox")
    spec = agents.launch_spec(agent)
    argv = bwrap_argv(
        bwrap=bwrap, home=os.path.expanduser("~"),
        checkout=str(checkout) if checkout else None,
        out_dir=str(out_dir) if out_dir else None,
        ro_binds=[_expand(b) for b in spec["binds"]],
        rw_binds=[_expand(b) for b in spec["binds_rw"]],
        binary=resolved)
    return f"{env} {shlex.join(argv)} -- {shlex.join(tokens)}"


# --- sandbox-check --------------------------------------------------------

def probe_script(ssh_dir: str, checkout: str, out_dir: str) -> str:
    """Harmless shell probe run inside the sandbox in place of an agent."""
    q = shlex.quote
    return (
        f'if ls {q(ssh_dir)} >/dev/null 2>&1; then echo SSH=visible; '
        f'else echo SSH=hidden; fi; '
        f'if touch {q(checkout)}/.probe 2>/dev/null; then '
        f'rm -f {q(checkout)}/.probe; echo CHECKOUT=writable; '
        f'else echo CHECKOUT=readonly; fi; '
        f'if touch {q(out_dir)}/.probe 2>/dev/null; then '
        f'rm -f {q(out_dir)}/.probe; echo OUT=writable; '
        f'else echo OUT=readonly; fi'
    )


def check_command(agent: str, argv: list[str], *, checkout: Path,
                  out_dir: Path) -> str:
    """Launch string running ``argv`` in ``agent``'s sandbox (its binds and
    env). Always bwrap, whatever AGENT_SANDBOX says: this is what
    sandbox-check exercises before the operator turns the setting on."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxError("bwrap (bubblewrap) is not installed")
    spec = agents.launch_spec(agent)
    resolved = agents.binary_path(agent)
    argv_real = [a for a in argv]
    argv_real = [resolved if a == "{agent}" and resolved else a
                 for a in argv_real]
    bwrap_cmd = bwrap_argv(
        bwrap=bwrap, home=os.path.expanduser("~"), checkout=str(checkout),
        out_dir=str(out_dir),
        ro_binds=[_expand(b) for b in spec["binds"]],
        rw_binds=[_expand(b) for b in spec["binds_rw"]],
        binary=resolved)
    env = " ".join(["env", "-i", *env_words(agent)])
    return f"{env} {shlex.join(bwrap_cmd)} -- {shlex.join(argv_real)}"

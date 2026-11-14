"""Typer CLI entry point.

    atlas-watcher scan                     # one pass over every repo in REPOS
    atlas-watcher loop                     # poll forever
    atlas-watcher pr 42                    # one PR on the default repo
    atlas-watcher pr 42 --repo o/r         # one PR on a specific repo
    atlas-watcher issue 99                 # one issue on the default repo
    atlas-watcher audit-init               # bootstrap the audit-record repo
    atlas-watcher sync                     # commit & push the audit trail
    atlas-watcher config                   # show resolved settings
    atlas-watcher ui                       # local web dashboard (read-only)
    atlas-watcher mcp                      # stdio MCP server (dashboard in a chat canvas)
"""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import typer

from . import agents, audit, debounce, health, locks, prune as prune_mod, cooldown, gh, issue as issue_mod, ledger as ledger_mod, pr as pr_mod, sandbox, usage as usage_mod
from .config import settings
from .log import log
from .paths import data_root

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Multi-repo review bot. Posts as the configured BOT_NAME.")


def _resolve_repo(repo: str | None) -> str:
    return repo or settings.default_repo


@app.command()
def pr(
    number: int = typer.Argument(..., help="PR number"),
    repo: str = typer.Option(None, "--repo", "-r",
                             help="owner/name; defaults to first in REPOS"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Run the swarm but don't post the comment."),
    full: bool = typer.Option(False, "--full",
                              help="Force a full review of the whole PR "
                                   "(no incremental re-review)."),
) -> None:
    """Review one PR."""
    # An explicit operator request: no push-settling wait.
    try:
        pr_mod.process(_resolve_repo(repo), number, dry_run=dry_run,
                       debounce_push=False, full=full)
    except locks.RepoBusyError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(75)


@app.command()
def issue(
    number: int = typer.Argument(..., help="Issue number"),
    repo: str = typer.Option(None, "--repo", "-r",
                             help="owner/name; defaults to first in REPOS"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Triage but don't post the clarifier."),
) -> None:
    """Triage one issue."""
    # An explicit operator request: skip the trigger rule.
    issue_mod.process(_resolve_repo(repo), number, dry_run=dry_run,
                      check_trigger=False)


def _item_roles(repo: str, roles: tuple[str, ...]) -> tuple[str, ...]:
    """The roles an item on ``repo`` actually needs.

    A SECURITY_EXEMPT_REPOS repo never runs security triage, so a cooling
    triage vendor must not hold its items back.
    """
    if settings.security_exempt(repo):
        return tuple(r for r in roles if r != "security-triage")
    return roles


def _scan_repo(repo: str, dry_run: bool,
               stats: health.PassStats | None = None) -> None:
    stats = stats if stats is not None else health.PassStats()
    stats.repos.add(repo)
    log(f"scan: {repo}")
    try:
        prs = gh.list_open_prs(repo)
    except Exception as e:
        log(f"{repo}: list PRs failed: {e!r}")
        stats.list_failures.append(f"{repo} PRs")
        prs = []
    if len(prs) >= settings.list_limit:
        log(f"{repo}: PR list hit LIST_LIMIT={settings.list_limit}; older "
            f"open PRs may not be seen — raise LIST_LIMIT")
        stats.truncated.append(f"{repo} PRs")
    for n in prs:
        if _blocked_pass():
            stats.stopped = "every role cooling down"
            return
        stats.seen += 1
        if _skip_item(repo, f"PR #{n}",
                      _item_roles(repo, agents.PR_ROLES)):
            stats.skip("cooldown")
            continue
        try:
            stats.result(pr_mod.process(repo, n, dry_run=dry_run))
        except Exception as e:
            stats.error(e)
            log(f"{repo} PR #{n} failed: {e!r}")

    try:
        issues = gh.list_open_issues(repo)
    except Exception as e:
        log(f"{repo}: list issues failed: {e!r}")
        stats.list_failures.append(f"{repo} issues")
        issues = []
    if len(issues) >= settings.list_limit:
        log(f"{repo}: issue list hit LIST_LIMIT={settings.list_limit}; older "
            f"open issues may not be seen — raise LIST_LIMIT")
        stats.truncated.append(f"{repo} issues")
    for n in issues:
        if _blocked_pass():
            stats.stopped = "every role cooling down"
            return
        stats.seen += 1
        if _skip_item(repo, f"issue #{n}",
                      _item_roles(repo, agents.ISSUE_ROLES)):
            stats.skip("cooldown")
            continue
        try:
            stats.result(issue_mod.process(repo, n, dry_run=dry_run))
        except Exception as e:
            stats.error(e)
            log(f"{repo} issue #{n} failed: {e!r}")


def _blocked_pass() -> bool:
    """True only when NO role can run — the only thing that stops a pass.

    Per-vendor cooldowns pause individual roles, not the whole watcher: a
    pass stops only when every role's candidate list is cooling down. If
    some other role is still runnable (issues need different roles than
    PRs), the pass continues and per-item skipping handles the rest. Roles
    blocked by missing binaries do not stop the pass either — those items
    fail loudly through the normal path instead.
    """
    reasons = []
    for role in agents.ALL_ROLES:
        _, reason = agents.pick(agents.role_candidates(role))
        reasons.append(reason)
    if any(reason is None for reason in reasons):
        return False  # at least one role can run — keep going
    if "cooldown" not in reasons:
        return False  # all blocked by config errors — let items fail loudly
    ready = agents.roles_ready_at(agents.ALL_ROLES)
    until = (datetime.fromtimestamp(ready, tz=UTC).astimezone()
             .isoformat(timespec="seconds") if ready else "unknown")
    log(f"no role can run: every role's agents are cooling down — "
        f"stopping this pass (resumes {until})")
    health.all_cooling(until)
    return True


def _skip_item(repo: str, label: str, roles: tuple[str, ...]) -> bool:
    """True if some role this item needs is fully cooling down.

    The item is skipped WITHOUT a ledger row: like the old global-cooldown
    gate, this is a self-healing pause, not a failure. Roles blocked by
    missing binaries are NOT skipped here — the run raises a real error so
    the misconfiguration surfaces in the ledger and logs.
    """
    reasons = []
    for role in roles:
        _, reason = agents.pick(agents.role_candidates(role))
        reasons.append(reason)
    if not any(reason == "cooldown" for reason in reasons):
        return False
    ready = agents.roles_ready_at(roles)
    until = (datetime.fromtimestamp(ready, tz=UTC).astimezone()
             .isoformat(timespec="seconds") if ready else "unknown")
    log(f"{repo} {label}: some roles' agents are cooling down — skipping "
        f"until {until}")
    return True


def _one_pass(dry_run: bool) -> health.PassStats:
    stats = health.PassStats()
    agents.refresh_binaries()
    sandbox.preflight()   # AGENT_SANDBOX=bwrap without bwrap: fail loudly
    try:
        if usage_mod.preflight_openrouter():
            log("OpenRouter key credit limit is spent: vendor paused up front")
    except Exception as e:  # noqa: BLE001 - a preflight never stops a pass
        log(f"openrouter preflight skipped: {type(e).__name__}")
    if _blocked_pass():
        stats.stopped = "every role cooling down"
    else:
        log(f"scan start: {len(settings.repos)} repo(s) — {settings.repos}")
        for repo in settings.repos:
            _scan_repo(repo, dry_run, stats)
            if _blocked_pass():
                stats.stopped = "every role cooling down"
                break
        if not dry_run:
            if settings.prune_after_scan:
                try:
                    res = prune_mod.prune(settings.prune_days)
                    log(f"prune: removed {len(res.files)} file(s), "
                        f"{res.bytes} bytes")
                except Exception as e:
                    log(f"prune failed: {e!r}")
            try:
                audit.sync()
            except Exception as e:
                log(f"audit sync failed: {e!r}")
    log(stats.line())
    if not dry_run:
        health.record_pass(stats)
    log("scan done")
    return stats


@app.command()
def scan(
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Run end to end but don't post or push."),
) -> None:
    """One pass over every configured repo's open PRs and issues."""
    _one_pass(dry_run=dry_run)


@app.command()
def loop(
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Loop forever but don't post or push."),
) -> None:
    """Poll forever, sleeping POLL_INTERVAL_SECS between passes."""
    while True:
        try:
            _one_pass(dry_run=dry_run)
        except Exception as e:
            log(f"pass failed: {e!r}")
        log(f"sleeping {settings.poll_interval_secs}s")
        time.sleep(settings.poll_interval_secs)


def _run_check(cmd: str) -> tuple[int, str]:
    import subprocess
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                       timeout=60, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


@app.command("sandbox-check")
def sandbox_check() -> None:
    """Verify the bwrap sandbox for every configured agent (no model calls).

    For each agent runs, inside its sandbox: `<cli> --version`, plus probes
    that ~/.ssh is unreadable, a read-only checkout cannot be written and the
    one output directory can. Run this before setting AGENT_SANDBOX=bwrap.
    """
    import os
    import tempfile
    from pathlib import Path

    try:
        if not __import__("shutil").which("bwrap"):
            raise sandbox.SandboxError("bwrap (bubblewrap) is not installed")
    except sandbox.SandboxError as e:
        log(str(e))
        raise typer.Exit(1)
    names = sorted({a for r in agents.ALL_ROLES
                    for a in agents.role_candidates(r)})
    ssh = os.path.expanduser("~/.ssh")
    rows, failed = [], False
    with tempfile.TemporaryDirectory(prefix="atlas-sbx-") as tmp:
        checkout, out = Path(tmp, "checkout"), Path(tmp, "out")
        checkout.mkdir()
        out.mkdir()
        for agent in names:
            if not agents.binary_path(agent):
                rows.append((agent, "SKIP", "CLI not installed", "-", "-", "-"))
                continue
            def run(argv):
                return _run_check(sandbox.check_command(
                    agent, argv, checkout=checkout, out_dir=out))
            rc, ver = run(["{agent}", "--version"])
            _, probe = run(["bash", "-c", sandbox.probe_script(
                ssh, str(checkout), str(out))])
            ok = (rc == 0 and "SSH=hidden" in probe
                  and "CHECKOUT=readonly" in probe and "OUT=writable" in probe)
            failed |= not ok
            rows.append((
                agent, "PASS" if ok else "FAIL",
                (ver.splitlines() or ["(no output)"])[0][:40],
                "ok" if "SSH=hidden" in probe else "VISIBLE",
                "ok" if "CHECKOUT=readonly" in probe else "WRITABLE",
                "ok" if "OUT=writable" in probe else "READONLY"))
    print(f"{'agent':<12}{'result':<7}{'--version':<42}{'~/.ssh':<9}"
          f"{'checkout ro':<13}{'out dir rw'}")
    for r in rows:
        print(f"{r[0]:<12}{r[1]:<7}{r[2]:<42}{r[3]:<9}{r[4]:<13}{r[5]}")
    print("\nNOT checked: network (still shared), or that the CLI can log in /"
          " run a model through its binds.")
    if failed:
        raise typer.Exit(1)


@app.command()
def sync() -> None:
    """Commit and push reviews/ and ledger/ to the audit repo."""
    audit.sync()


@app.command("cooldown")
def cooldown_cmd(
    clear: bool = typer.Option(False, "--clear",
                               help="Clear active cooldowns (debugging only)."),
) -> None:
    """Show the per-vendor agent rate-limit cooldowns.

    Cooldowns are keyed by vendor: a limit on one vendor pauses only that
    vendor. Recovery is automatic — each expires on its own and the next
    scan resumes. --clear exists only for debugging stuck timers.
    """
    if clear:
        cooldown.clear()
        typer.echo("cooldowns cleared")
        return
    states = cooldown.active_all()
    if not states:
        typer.echo("no active cooldown")
        return
    for vendor, state in sorted(states.items()):
        until = (datetime.fromtimestamp(state["until_ts"], tz=UTC)
                 .astimezone().isoformat(timespec="seconds"))
        typer.echo(f"{vendor}: cooldown until {until} "
                   f"(consecutive={state.get('consecutive')})")
        typer.echo(f"  reason: {state.get('reason')}")


def status_lines() -> list[str]:
    """The text of `atlas-watcher status` (separate for testing)."""
    out: list[str] = []
    state = health._load()
    last = state.get("last_pass")
    if last:
        when = (datetime.fromtimestamp(float(last["ts"]), tz=UTC).astimezone()
                .isoformat(timespec="seconds"))
        out.append(f"last pass: {when}")
        out.append(f"  {last.get('line', '')}")
    else:
        out.append("last pass: none recorded yet")
    bad = int(state.get("bad_passes", 0))
    if bad:
        out.append(f"  consecutive passes with only failures: {bad}")

    out.append("cooldowns:")
    cds = cooldown.active_all()
    for vendor, st in sorted(cds.items()):
        until = (datetime.fromtimestamp(st["until_ts"], tz=UTC).astimezone()
                 .isoformat(timespec="seconds"))
        out.append(f"  {vendor}: until {until} ({st.get('reason')})")
    if not cds:
        out.append("  none")

    items = ledger_mod.open_items()
    for state_name, title in (("exhausted", "exhausted (gave up; new push/"
                               "comment or ledger edit to retry)"),
                              ("backoff", "in retry backoff"),
                              ("deferred", "deferred (waiting on infrastructure)"),
                              ("retryable", "failed, retryable now")):
        group = [i for i in items if i["state"] == state_name]
        out.append(f"{title}: {len(group) or 'none'}")
        for i in group:
            out.append(
                f"  {i['repo']} {i['kind']} #{i['number']} @ "
                f"{str(i['key'])[:12]}: failures={i['failures']} "
                f"deferred={i['deferred']}"
                + (f" retry_at={i['retry_at']}" if i["retry_at"] else "")
                + (f" last error: {i['error']}" if i["error"] else ""))
    stuck = [i for i in items if i["stuck"]]
    out.append(f"stuck (deferred more than {settings.stuck_deferred_count} "
               f"times in a row): {len(stuck) or 'none'}")
    for i in stuck:
        out.append(f"  {i['repo']} {i['kind']} #{i['number']}: "
                   f"deferred {i['deferred']} times")

    now = debounce._now()
    waiting = []
    for k, v in sorted(debounce._load().items()):
        left = settings.pr_debounce_secs - (now - v["first_seen"])
        if left > 0:
            waiting.append(f"  {k} @ {v['sha'][:12]}: {int(left)}s left")
    out.append(f"debounced PRs (push still settling): {len(waiting) or 'none'}")
    out.extend(waiting)
    return out


@app.command()
def status() -> None:
    """Show the last pass, active cooldowns, items in backoff / exhausted /
    deferred, debounced PRs and anything stuck."""
    for line in status_lines():
        typer.echo(line)


@app.command("audit-init")
def audit_init() -> None:
    """Create and initialize the audit-record repo at AUDIT_DIR.

    Idempotent, local-only: it never pushes and never rewrites history. After
    running it, create the private GitHub repo AUDIT_REPO and push once by
    hand; from then on ``sync`` keeps it current.
    """
    root = audit.ensure_repo()
    typer.echo(f"audit record repo: {root}")
    typer.echo(f"remote origin    : git@github.com:{settings.audit_repo}.git")
    typer.echo("")
    typer.echo("Next: create that repo on GitHub as PRIVATE (it contains "
               "verbatim upstream diffs), then push once:")
    typer.echo(f"  git -C {root} add -A && git -C {root} commit -m 'initial audit record'")
    typer.echo(f"  git -C {root} push -u origin main")


@app.command("ui")
def ui_cmd(
    host: str = typer.Option("127.0.0.1", "--host",
                             help="Address to bind (loopback by default)."),
    port: int = typer.Option(8787, "--port", min=0, max=65535),
    allow_remote: bool = typer.Option(
        False, "--allow-remote",
        help="Allow a non-loopback --host. The UI has NO authentication."),
) -> None:
    """Serve the local web dashboard (read-only, one 'clear failures' action)."""
    from . import ui as ui_mod
    try:
        ui_mod.check_bind(host, allow_remote)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    ui_mod.serve(host, port, allow_remote)


@app.command("mcp")
def mcp_cmd() -> None:
    """Run the read-only MCP server on stdio (shows the UI in a chat canvas)."""
    from . import mcp_server
    mcp_server.run()


@app.command()
def config() -> None:
    """Print resolved settings."""
    typer.echo(settings.model_dump_json(indent=2))
    typer.echo(f"# resolved audit record root: {data_root()}")
    typer.echo(f"# initialized: {audit.is_initialized()}")


@app.command("reconcile-ledger")
def reconcile_ledger() -> None:
    """Drop ``done`` rows that have no posted.json on disk, and ``failed``
    rows that were really agent limits.

    Useful after dry-runs or partial runs left the ledger thinking work
    was finished when it wasn't actually posted upstream, or after a limit
    message the detector missed burned an item's retry budget.
    """
    kept, dropped = ledger_mod.reconcile()
    typer.echo(f"kept {kept} rows; dropped {dropped} rows lacking posted.json "
               "or misrecorded agent limits")


@app.command()
def costs(
    days: int = typer.Option(7, "--days", min=1,
                             help="Look back this many days."),
    as_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
) -> None:
    """Total the token/cost usage recorded in the audit repo.

    Per-agent usage comes from each item's metadata.json ``ran.usage``
    (only agents whose CLI reports it). The OpenRouter key delta is a
    separate, vendor-level figure that overlaps the per-agent costs.
    """
    res = usage_mod.collect_costs(days)
    if as_json:
        typer.echo(json.dumps(res, indent=2, sort_keys=True))
        return

    def row(label: str, b: dict) -> str:
        return (f"  {label:<34} calls={int(b.get('calls', 0)):>4}  "
                f"in={int(b.get('input_tokens', 0)):>10}  "
                f"out={int(b.get('output_tokens', 0)):>9}  "
                f"cache_r={int(b.get('cache_read_tokens', 0)):>10}  "
                f"${b.get('cost_usd', 0):.4f}")

    typer.echo(f"usage over the last {days} day(s)")
    typer.echo(row("TOTAL", res["total"]))
    for dim in ("day", "repo", "role", "agent", "vendor"):
        typer.echo(f"\nby {dim}")
        for key, b in sorted(res["groups"][dim].items()):
            typer.echo(row(key, b))
    vc = res["vendor_cost_usd"]
    if vc["day"]:
        typer.echo(f"\nOpenRouter key spend (vendor-level; overlaps the "
                   f"above): ${res['vendor_cost_total_usd']:.4f}")
        for key, v in sorted(vc["day"].items()):
            typer.echo(f"  {key:<34} ${v:.4f}")
        for key, v in sorted(vc["repo"].items()):
            typer.echo(f"  {key:<34} ${v:.4f}")


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


@app.command()
def prune(
    days: int = typer.Option(None, "--days", min=0,
                             help="Delete debris older than this many days "
                                  "(default: PRUNE_DAYS, 14)."),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Only report counts and bytes."),
) -> None:
    """Delete runtime debris from FINISHED review folders.

    Removes transcripts, runners, sentinels, generated prompts, *.raw.txt,
    *.signed and *.rerun-bak older than --days, but only inside items whose
    ledger state is terminal (done / security_blocked) and backed by
    posted.json / blocked.json. Durable record is never touched.
    """
    res = prune_mod.prune(settings.prune_days if days is None else days,
                          dry_run=dry_run)
    verb = "would remove" if dry_run else "removed"
    typer.echo(f"{verb} {len(res.files)} file(s), {_human(res.bytes)} "
               f"across {res.items} finished item(s); "
               f"skipped {res.skipped_items} unfinished item(s)")


@app.command("untrack-ignored")
def untrack_ignored() -> None:
    """PRINT `git rm --cached` commands for tracked files that are debris.

    Read-only: lists files already committed to the audit repo that match the
    ignored debris patterns and prints the commands that would untrack them.
    It never touches the index or history; run the commands yourself.
    """
    if not audit.is_initialized():
        typer.echo(f"{data_root()} is not a git repo", err=True)
        raise typer.Exit(1)
    cmds = prune_mod.untrack_commands(data_root())
    if not cmds:
        typer.echo("# no tracked debris files")
        return
    typer.echo(f"# {len(cmds)} command(s); review, run them, then commit")
    for c in cmds:
        typer.echo(c)

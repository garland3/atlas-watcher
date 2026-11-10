"""Git checkout helpers. One persistent clone per upstream repo.

Security model: the clone's `.git/` is writable by the review agents, so any
repo-local git config or hook is attacker-influenced. Every harness git
invocation therefore (a) overrides the known execution vectors with `-c`
(command-line config beats `.git/config`), and (b) `sanitize_git_dir` runs
before each checkout to strip hooks and any config key we did not expect.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

from .config import settings
from .errors import TransientInfraError, is_transient_stderr
from .log import log

# `-c` overrides outrank the repo-local `.git/config`.
_HARDENING = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.sshCommand=ssh",
    "-c", "core.pager=cat",
    "-c", "core.editor=true",
    "-c", "core.askPass=",
    "-c", "protocol.ext.allow=never",
    "-c", "uploadpack.packObjectsHook=",
    "-c", "diff.external=",
    "-c", "submodule.recurse=false",
    "-c", "fetch.recurseSubmodules=false",
    "-c", "gc.auto=0",
    "-c", "maintenance.auto=false",
]


def _env() -> dict[str, str]:
    env = dict(os.environ)
    for var in ("GIT_EXTERNAL_DIFF", "GIT_SSH", "GIT_ASKPASS", "SSH_ASKPASS",
                "GIT_PROXY_COMMAND", "GIT_CONFIG_PARAMETERS", "GIT_EDITOR",
                "GIT_SEQUENCE_EDITOR"):
        env.pop(var, None)
    env.update({
        "GIT_PAGER": "cat",
        "GIT_SSH_COMMAND": "ssh",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    return env


def _argv(workdir: Path, *args: str) -> list[str]:
    return ["git", "-C", str(workdir), *_HARDENING, *args]


def _run(argv: list[str], *, network: bool = False,
         **kwargs) -> subprocess.CompletedProcess:
    """``subprocess.run`` with a timeout. A timeout always raises
    :class:`TransientInfraError`; with ``network=True`` so does a failure
    whose stderr looks like a transport problem (fetch / clone)."""
    kwargs.setdefault("timeout", settings.git_timeout_secs)
    try:
        return subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as e:
        raise TransientInfraError(
            f"`{' '.join(argv[:2])}` timed out after {kwargs['timeout']}s"
        ) from e
    except subprocess.CalledProcessError as e:
        if network and is_transient_stderr(e.stderr):
            raise TransientInfraError(
                f"git/gh network operation failed (rc={e.returncode}): "
                f"{str(e.stderr or '').strip()[-200:]}") from e
        raise


def _git(workdir: Path, *args: str) -> str:
    # `fetch` is the only harness git command that touches the network.
    return _run(
        _argv(workdir, *args), network=args[:1] == ("fetch",),
        check=True, capture_output=True, text=True, env=_env(),
    ).stdout


# Repo-local config keys we expect. Anything else is logged and removed.
_SAFE_KEY = re.compile(
    r"^(core\.(repositoryformatversion|filemode|bare|logallrefupdates|"
    r"ignorecase|precomposeunicode|symlinks)"
    r"|remote\.[^.=\s]+\.(url|fetch|tagopt)"
    r"|branch\.[^=\s]+\.(remote|merge|vscode-merge-base))$",
    re.IGNORECASE,
)


def sanitize_git_dir(workdir: Path) -> list[str]:
    """Strip execution vectors from the clone's `.git/`; return what was removed.

    Removes every non-`.sample` file under `.git/hooks` and unsets every
    repo-local config key outside a small allowlist (hooksPath, fsmonitor,
    sshCommand, credential.helper, filter.*, include.path, ...). Each removal
    is logged: it means a previous review tampered with the clone.
    """
    removed: list[str] = []
    git_dir = workdir / ".git"
    hooks = git_dir / "hooks"
    if hooks.is_dir() and not hooks.is_symlink():
        for entry in hooks.iterdir():
            if entry.name.endswith(".sample") and not entry.is_symlink():
                continue
            log(f"git: WARNING: removing unexpected hook {entry} from {workdir}")
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed.append(f"hook:{entry.name}")
    elif hooks.is_symlink():
        log(f"git: WARNING: {hooks} is a symlink; replacing with empty dir")
        hooks.unlink()
        hooks.mkdir()
        removed.append("hook:<symlink>")

    # Files beside config that can also redefine behaviour.
    for name in ("config.worktree", "info/attributes"):
        extra = git_dir / name
        if extra.exists() or extra.is_symlink():
            log(f"git: WARNING: removing unexpected {extra}")
            extra.unlink()
            removed.append(f"file:{name}")

    out = _run(
        _argv(workdir, "config", "--local", "--list", "-z"),
        capture_output=True, text=True, env=_env(), check=False,
    ).stdout
    keys = []
    for item in out.split("\0"):
        if item:
            keys.append(item.split("\n", 1)[0])
    for key in dict.fromkeys(keys):
        if _SAFE_KEY.match(key):
            continue
        log(f"git: WARNING: removing unexpected config key {key!r} from {workdir}/.git/config")
        _run(
            _argv(workdir, "config", "--local", "--unset-all", key),
            capture_output=True, env=_env(), check=False,
        )
        removed.append(f"config:{key}")
    return removed


def ensure_clone(repo: str, workdir: Path) -> None:
    """Clone the repo into `workdir` if it isn't already there.

    The clone is kept across runs — we never rm it. If `workdir` exists
    but is not a git repo, we treat it as junk and replace it.
    """
    if (workdir / ".git").is_dir():
        return
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.parent.mkdir(parents=True, exist_ok=True)
    _run(
        ["gh", "repo", "clone", repo, str(workdir), "--", "--quiet"],
        check=True,
    )


def reset_worktree(workdir: Path) -> None:
    """Discard any local modifications left behind in the shared clone.

    The clone is reused across every review, and agents routinely run tools
    (`uv sync`, formatters, build steps) that rewrite tracked files such as
    `uv.lock`. A single leftover modification would make a later checkout
    abort, which silently wedges the watcher for all PRs. `-x` also removes
    ignored files (so one review cannot leave payloads for the next) and the
    doubled force removes nested git repos. Nothing in this workdir is ever
    authored by us, so discarding is always safe.
    """
    _git(workdir, "reset", "--hard", "--quiet")
    _run(
        _argv(workdir, "clean", "-qffdx"),
        check=False, capture_output=True, env=_env(),
    )


def _remove_pr_branches(workdir: Path) -> None:
    """Delete legacy local `pr-<n>` branches (we now check out detached)."""
    out = _git(workdir, "for-each-ref", "--format=%(refname)", "refs/heads/pr-*")
    for ref in out.split():
        _run(_argv(workdir, "update-ref", "-d", ref),
                       check=False, capture_output=True, env=_env())


def checkout_pr(repo: str, workdir: Path, pr_number: int, base_ref: str,
                expected_sha: str) -> None:
    """Check out exactly `expected_sha` (detached) in `workdir`.

    `expected_sha` is the head SHA the caller recorded from GitHub. The commit
    is fetched by SHA first; if the server refuses that, `pull/<n>/head` is
    fetched and verified. If the author has pushed since (so the ref no longer
    points at `expected_sha`) this raises rather than review a different commit.
    """
    ensure_clone(repo, workdir)
    sanitize_git_dir(workdir)
    reset_worktree(workdir)
    # origin/<base> is what diff_against_base compares against.
    _git(workdir, "fetch", "--quiet", "--force", "--no-tags", "origin",
         f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}")
    try:
        _git(workdir, "fetch", "--quiet", "--no-tags", "origin", expected_sha)
    except (subprocess.CalledProcessError, TransientInfraError) as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise  # a hang is not a refusal; do not fetch again blindly
        log(f"git: by-SHA fetch refused; falling back to pull/{pr_number}/head")
        _git(workdir, "fetch", "--quiet", "--force", "--no-tags", "origin",
             f"pull/{pr_number}/head")
    try:
        _git(workdir, "checkout", "--detach", "--force", "--quiet", expected_sha)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"{repo}#{pr_number}: commit {expected_sha} is no longer available "
            f"(the PR head moved after metadata was read?): {exc.stderr.strip()}"
        ) from exc
    head = _git(workdir, "rev-parse", "HEAD").strip()
    if head != expected_sha:
        raise RuntimeError(
            f"{repo}#{pr_number}: checked out {head}, expected {expected_sha}"
        )
    _remove_pr_branches(workdir)


def export_tree(repo: str, workdir: Path, dest: Path) -> None:
    """Materialize the checked-out commit into `dest` with no `.git`.

    `dest` must not exist or must be empty. The caller owns `dest`.
    """
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError(f"{repo}: export destination {dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    data = _run(
        _argv(workdir, "archive", "--format=tar", "HEAD"),
        check=True, capture_output=True, env=_env(),
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def _exclude_specs(exclude: list[str] | None) -> list[str]:
    """Git pathspecs that drop ``exclude`` globs (``**/`` matches any depth,
    including the repo root) from a diff."""
    if not exclude:
        return []
    return ["--", ".", *(f":(exclude,glob){p}" for p in exclude)]


def diff_against_base(workdir: Path, base_ref: str,
                      exclude: list[str] | None = None) -> str:
    """Unified diff of the PR against its base. ``exclude`` is a list of git
    glob pathspecs left out of the output (the audit record passes none)."""
    return _git(workdir, "diff", "--no-ext-diff", "--no-textconv",
                f"origin/{base_ref}...HEAD", *_exclude_specs(exclude))


def omitted_files(workdir: Path, base_ref: str, exclude: list[str]) -> list[str]:
    """Changed files that ``exclude`` removes from the diff text."""
    if not exclude:
        return []
    base = ["diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
            f"origin/{base_ref}...HEAD"]
    allf = _git(workdir, *base).split("\0")
    kept = set(_git(workdir, *base, *_exclude_specs(exclude)).split("\0"))
    return [f for f in allf if f and f not in kept]


def truncate_diff(diff: str, max_bytes: int) -> tuple[str, dict]:
    """Cut a unified diff to at most ``max_bytes`` at a file boundary, or at a
    hunk boundary inside the file that does not fit (never mid-hunk).

    Returns ``(text, info)``; ``info`` is empty when nothing was cut, else
    ``{"dropped_bytes", "dropped_files", "partial_file", "total_bytes"}``.
    Files after the first one that does not fit are dropped too, so the
    included part is a contiguous prefix of the diff.
    """
    raw = diff.encode("utf-8")
    if len(raw) <= max_bytes:
        return diff, {}
    # Split into per-file chunks at "diff --git" line starts.
    chunks = [c for c in re.split(r"(?m)^(?=diff --git )", diff) if c]
    out: list[str] = []
    used = 0
    partial: str | None = None
    kept_files = 0
    for i, chunk in enumerate(chunks):
        size = len(chunk.encode("utf-8"))
        if used + size <= max_bytes:
            out.append(chunk)
            used += size
            kept_files += 1
            continue
        # Does not fit: keep the header plus whole hunks that fit.
        parts = re.split(r"(?m)^(?=@@ )", chunk)
        header, hunks = parts[0], parts[1:]
        budget = max_bytes - used - len(header.encode("utf-8"))
        if hunks and budget > 0:
            taken = []
            for h in hunks:
                hs = len(h.encode("utf-8"))
                if hs > budget:
                    break
                taken.append(h)
                budget -= hs
            if taken:
                text = header + "".join(taken)
                out.append(text)
                used += len(text.encode("utf-8"))
                m = re.match(r"diff --git a/(\S+)", header)
                partial = m.group(1) if m else "(unknown)"
                kept_files += 1
        break
    text = "".join(out)
    info = {
        "total_bytes": len(raw),
        "dropped_bytes": len(raw) - len(text.encode("utf-8")),
        "dropped_files": len(chunks) - kept_files + (1 if partial else 0),
        "partial_file": partial,
    }
    return text, info


def name_status_against_base(workdir: Path, base_ref: str) -> str:
    return _git(workdir, "diff", "--no-ext-diff", "--no-textconv",
                "--name-status", f"origin/{base_ref}...HEAD")


def changed_paths(workdir: Path, base_ref: str) -> list[str]:
    """Every path the PR touches against its base, complete (not the trimmed
    diff). Renames are reported as a delete plus an add, so both the old and
    the new path appear."""
    out = _git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-only",
               "--no-renames", "-z", f"origin/{base_ref}...HEAD")
    return sorted({f for f in out.split("\0") if f})


def has_commit(workdir: Path, sha: str) -> bool:
    return _run(
        _argv(workdir, "cat-file", "-e", f"{sha}^{{commit}}"),
        capture_output=True, env=_env(), check=False,
    ).returncode == 0


def is_ancestor(workdir: Path, ancestor: str, descendant: str) -> bool:
    """True if ``ancestor`` is an ancestor of ``descendant``. False for a
    rebase / force-push, and for a commit that is not in the clone."""
    if not (has_commit(workdir, ancestor) and has_commit(workdir, descendant)):
        return False
    return _run(
        _argv(workdir, "merge-base", "--is-ancestor", ancestor, descendant),
        capture_output=True, env=_env(), check=False,
    ).returncode == 0


# Bytes of pathspec arguments per `git diff` call (well under ARG_MAX).
_PATHSPEC_BUDGET = 60_000


def incremental_diff(workdir: Path, old: str, new: str, paths: list[str],
                     exclude: list[str] | None = None) -> str:
    """Unified diff of what changed between two reviewed commits, restricted to
    ``paths`` (the PR's own files) and minus the ``exclude`` globs the full
    diff also drops. ``git diff`` has no pathspec-file option, so a big PR is
    split into runs of literal pathspecs that fit the command line; paths are
    sorted, so the concatenated output keeps git's file order."""
    if not paths:
        return ""
    excl = [f":(exclude,glob){p}" for p in (exclude or [])]
    budget = _PATHSPEC_BUDGET
    batches: list[list[str]] = [[]]
    used = 0
    for p in sorted(paths):
        spec = f":(literal){p}"
        if batches[-1] and used + len(spec) > budget:
            batches.append([])
            used = 0
        batches[-1].append(spec)
        used += len(spec) + 1
    return "".join(
        _git(workdir, "diff", "--no-ext-diff", "--no-textconv", old, new,
             "--", *batch, *excl)
        for batch in batches)


def strip_agent_config(repo: str, workdir: Path, names: list[str]) -> list[str]:
    """Delete agent-config files/dirs from the checked-out tree, at any depth.

    A PR can add or edit ``AGENTS.md``, ``.claude/``, ``.mcp.json``,
    ``.opencode/`` and friends. Reviewer CLIs treat those as instructions or
    even executable config, and the security triage never sees them. Call
    this after the diff/context has been built (the diff comes from commits,
    so it still shows such changes) and before any agent runs.

    ``names`` are basenames, matched case-insensitively at every depth.
    ``.git`` is never entered or touched. A symlink with a matching name is
    unlinked, never followed (and symlinked directories are not descended).
    Returns the removed paths relative to ``workdir``. The next
    ``checkout_pr`` -> ``reset_worktree`` (``git reset --hard``) restores any
    tracked file or directory removed here.
    """
    wanted = {n.lower() for n in names} - {".git"}
    removed: list[str] = []
    for dirpath, dirnames, filenames in os.walk(workdir, followlinks=False):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in [*dirnames, *filenames]:
            if name.lower() not in wanted:
                continue
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_dir():
                path.unlink()
            else:
                shutil.rmtree(path)
            if name in dirnames:
                dirnames.remove(name)
            removed.append(str(path.relative_to(workdir)))
    return sorted(removed)

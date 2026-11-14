# atlas-watcher

Automated multi-repo review bot, posting back as **AGENT-REVIEW-BOT-3**.

- **PRs:** checks out the head commit, runs a nine-slot review swarm in tmux
  (seven specific perspectives — security, correctness, architecture, testing,
  performance, UX, and a sufficiency-of-evidence score — plus two cross-tool
  generic reviewers). Each agent writes
  its own findings file. To cut cost a slot can be skipped with a marker: `ux`
  when no UI-looking file changed, six slots for a docs-only PR, and all but
  four for a re-review of an already-reviewed PR (which reviews only the
  change since the last reviewed commit; `pr <n> --full` forces a full
  review). A manager agent synthesizes one combined comment,
  and the harness posts the comment upstream and pushes the audit trail.
- **Issues:** triages each new issue, archives a long internal analysis here,
  and posts back a short clarifying question only when the issue is too vague
  to act on.
- **Audit trail:** every prompt, perspective report, summary, and posted
  comment is committed to this repo, organized as
  `reviews/<owner>/<name>/{prs,issues}/...` in the audit-record repo.

## Quick start

This is a Python project managed with [`uv`](https://docs.astral.sh/uv/).

```bash
gh auth status                                    # must be logged in
uv sync                                           # install deps into .venv

uv run atlas-watcher --help
uv run atlas-watcher scan                         # one pass over every repo in REPOS
uv run atlas-watcher loop                         # poll forever
uv run atlas-watcher pr 42 --dry-run              # try one PR on the default repo
uv run atlas-watcher pr 42 --full                 # force a full review (no incremental)
uv run atlas-watcher pr 42 --repo other/repo      # specify a non-default repo
uv run atlas-watcher issue 99                     # triage one issue (bypasses the trigger rule)
uv run atlas-watcher costs --days 7               # total recorded token/cost usage
```

## Configuring multiple repos

`config.env` defines `REPOS` as a comma-separated list of `owner/name`
entries. The first entry is the **default repo** used by single-target
commands when `--repo` is omitted.

```env
REPOS=sandialabs/atlas-ui-3,myorg/another-repo,foo/bar
```

`uv run atlas-watcher scan` walks every repo in order and processes PRs
then issues for each. The audit trail is namespaced per repo, and ledger
rows include the repo so PR numbers can never collide across them.

Per-repo clones live under `workdir/<owner>/<name>/` and are kept across
runs — the orchestrator clones once and only fetches on subsequent scans.

## Running on a 15-minute cron

The `scan` subcommand runs one pass and exits, which is what cron wants.
Wrap it in `flock` so a slow run doesn't stack up if the next tick fires
before the previous finished:

```cron
# crontab -e — run scan every 15 minutes; one at a time only
*/15 * * * * /usr/bin/flock -n /tmp/atlas-watcher.lock /home/garlan/.local/bin/uv --directory /home/garlan/git/atlas-watcher run atlas-watcher scan >> /home/garlan/git/atlas-watcher/logs/cron.log 2>&1
```

Notes:

- Replace `/home/garlan/...` paths with whatever your install actually uses.
  Find your `uv` with `which uv`.
- `uv --directory <path> run` lets cron invoke `atlas-watcher` without
  `cd`-ing first; uv will pick up `.venv` from that directory.
- `flock -n` makes the new tick exit immediately if the previous run is
  still going. Use `-w 60` instead if you want the new tick to wait up to
  a minute before giving up.
- The watcher writes structured logs to stderr; cron captures stderr into
  `logs/cron.log` (gitignored). Rotate it with `logrotate` if it grows.
- Cron jobs run with a minimal environment. If your `uv`, `gh`, `tmux`,
  `claude`, `codex`, `cline`, or `opencode` binaries live in user-specific
  paths, set `PATH` at the top of the crontab:
  ```
  PATH=/home/garlan/.local/bin:/home/garlan/.nvm/versions/node/v22.22.1/bin:/usr/bin:/bin
  ```
- The same authenticated GitHub user (`gh auth status`) needs comment
  access on **every** repo in `REPOS`.

To verify cron picked up the schedule:

```bash
crontab -l
tail -f logs/cron.log
```

For a one-shot dry run from cron's environment:

```bash
env -i HOME=$HOME PATH=/home/garlan/.local/bin:/usr/bin:/bin \
  /home/garlan/.local/bin/uv --directory /home/garlan/git/atlas-watcher \
  run atlas-watcher scan --dry-run
```

If that succeeds, the real cron line will too.

## Web UI

```bash
uv run atlas-watcher ui                  # http://127.0.0.1:8787/
uv run atlas-watcher ui --port 9000
```

A local dashboard over the same data as `status`, `costs` and `config`:
Overview (last pass, 24h/7d ledger counts, cooldowns, items in backoff or
exhausted), Items (filter by repo, status and kind), Review detail (slots,
plan, usage, security verdict, the posted text), Vendors (cooldowns and the
role fallback lists), Costs, Security queue and Settings.

It is read-only with one exception: **Clear failures** on a failed item
removes that item's `failed` ledger rows at its current key, so the next pass
retries it. Config editing, cooldown clearing and triggering scans are not
available.

It binds to `127.0.0.1` and has no authentication, so a non-loopback `--host`
is refused unless you pass `--allow-remote`. Settings are shown with anything
named like a key, token, secret, password or credential redacted. The page is
one file with inline CSS/JS and makes no outside requests.


### Showing the UI in a chat canvas (MCP)

```bash
uv run atlas-watcher mcp     # stdio MCP server; tools: open_dashboard, watcher_status
```

`open_dashboard(view)` returns the UI as an iframe (`view` is one of overview,
items, vendors, costs, security, settings; it becomes the URL fragment), and
`watcher_status()` returns last-pass and 24 h counts as plain data. Both are
read-only. Settings (in `config.env` / `config.local.env`):

- `UI_PUBLIC_URL` (default `http://127.0.0.1:8787`): the URL handed to the chat
  app. `atlas-watcher ui` must already be running there; otherwise the tool
  says so and returns no iframe.
- `UI_FRAME_ANCESTORS` (default empty): origins allowed to frame the UI, e.g.
  `https://atlas.example.com`. Empty keeps `X-Frame-Options: DENY`.

The UI has no login: keep `UI_PUBLIC_URL` on loopback and register the MCP
server for admins only.

## Configuration

Edit `config.env` (or override in `config.local.env`, gitignored). See the
header of that file for every knob. Notable ones:

- `REPOS` — comma-separated list of `owner/name` repos to watch.
- `AUDIT_REPO` — GitHub remote of the separate, private audit-record repo
  (`garland3/ATLAS-WATCHER-LOGS`).
- `AUDIT_DIR` — local path of that repo (default `../ATLAS-WATCHER-LOGS`).
  Bootstrap it once with `uv run atlas-watcher audit-init`.
- `BOT_NAME` — comment-body signature.
- `PR_DEBOUNCE_SECS` — a PR head SHA is reviewed only after the watcher has
  seen it unchanged this long (default 1200; 0 disables), so a burst of
  pushes costs one review. `atlas-watcher pr <n>` bypasses it.

Issues are re-triaged on a new comment only when it can change the outcome:
a new issue, or the issue author replying after the bot's clarifying
question (or commenting on a security-blocked issue). The bot's own comments,
third parties, and the author commenting on an issue the bot judged clear
do not trigger one. `atlas-watcher issue <n>` bypasses this.
- `DCLAUDE_CMD`, `CODEX_CMD`, `CLINE_CMD`, `OPENCODE_CMD` — agent CLI
  commands (placeholders `{out_dir}` and `{checkout}` are substituted at
  launch; `DCLAUDE_NOTOOLS_CMD`, `CODEX_NOTOOLS_CMD` are the triage variants).
- `OPENCODE_CONFIG_CONTENT` — JSON merged over your opencode config for
  every agent run. The default denies the subagent tool (so reviewers can't
  spawn sub-agents that re-read the whole PR), shell and web access, and caps
  agentic iterations (`agent(s).build.steps`, 80; 5 for the no-tools triage
  variant). Empty disables it.
- `DEFERRED_BACKOFF_BASE_SECS` / `DEFERRED_BACKOFF_MAX_SECS` (900 / 7200) —
  per-item backoff for items that keep being deferred (never counts toward
  `MAX_RETRIES`).
- `DIFF_EXCLUDE_PATHS` — lockfiles, minified/generated files, snapshots and
  vendored/build dirs whose diff is left out of the agents' prompt (the audit
  `diff.patch` stays complete; the context lists what was omitted). An
  oversized diff is cut at a file/hunk boundary with an explicit note.
- `USAGE_CAPTURE`, `USAGE_OPENROUTER` — record per-agent tokens/cost (claude,
  opencode, codex swarm) and the OpenRouter key spend per item; report with
  `uv run atlas-watcher costs --days 7`.
- `AGENT_SANDBOX` (`off` | `bwrap`), `AGENT_SANDBOX_BINDS`,
  `AGENT_ENV_ALLOWLIST`, `AGENT_FIXED_ENV`, `STRIP_AGENT_CONFIG`,
  `AGENT_CONFIG_PATHS` — see "Hardening the agents" below.
- `PERSPECTIVE_AGENTS`, `GENERIC_A_AGENTS`, `GENERIC_B_AGENTS`,
  `MANAGER_AGENTS`, `SECURITY_TRIAGE_AGENTS`, `ISSUE_TRIAGE_AGENTS` —
  ordered fallback lists per role. The first candidate whose binary exists
  and whose vendor is not cooling down runs the role; rate limits, auth
  errors and missing binaries fail over to the next candidate (ordinary
  failures never do). `MANAGER_AGENTS` supersedes `MANAGER_AGENT`.
- `MIN_SWARM_VENDORS` — a review must draw on findings from at least this
  many distinct vendors before the manager runs; a swarm that cannot reach
  the minimum is deferred rather than posted as a single-vendor review.
- `PERSPECTIVE_GATING`, `GATING_UI_PATHS`, `GATING_DOCS_PATHS` — skip the
  `ux` slot when no changed file looks like UI; a docs-only PR runs only
  evidence and both generic reviewers. Anything ambiguous runs.
- `INCREMENTAL_REVIEW`, `INCREMENTAL_MAX_BYTES` (40000),
  `INCREMENTAL_MAX_STREAK` (3), `INCREMENTAL_PERSPECTIVES` — re-review a PR
  already reviewed at an earlier ancestor commit on the change since then,
  with only those slots; falls back to a full review for a rewritten history,
  an empty or oversized change, or every `INCREMENTAL_MAX_STREAK`-th time.
  Posted comments never mention any of this.
- `MANAGER_AGENT` — legacy single setting for the manager CLI; superseded by
  `MANAGER_AGENTS` and still honored when that is unset.
- `AGENT_COMMANDS` — optional JSON map of extra agent names to commands (a
  string, or an object with `command` and an optional `vendor`), so a new
  CLI can fill any role without a code change.
- `SECURITY_EXEMPT_REPOS` — globs (e.g. `myorg/*`) for trusted repos that
  skip the prompt-injection security triage. Empty by default: triage runs
  on every repo.
- `DIRECT_TRIAGE` (default off), `DIRECT_TRIAGE_URL`, `DIRECT_TRIAGE_MODEL`,
  `DIRECT_TRIAGE_KEY_ENV`, `DIRECT_TRIAGE_VENDOR` — run security and issue
  triage as one direct API call (no agent CLI, no tools). To enable: set
  `DIRECT_TRIAGE=true` in `config.local.env` and export the key named by
  `DIRECT_TRIAGE_KEY_ENV` (default `OPENROUTER_API_KEY`) in the environment
  of the process that runs the watcher. Without the key the agent-CLI path
  runs as before. `SECURITY_TIMEOUT_SECS` caps the request.
- Robustness: comments carry a hidden idempotency marker so a retry never
  double-posts; network/GitHub/git transport errors and timeouts defer
  instead of failing (`GH_TIMEOUT_SECS`, `GIT_TIMEOUT_SECS`); hung agents get
  SIGKILL after `AGENT_KILL_GRACE_SECS`; each pass logs a summary line;
  `uv run atlas-watcher status` shows backoff/exhausted/deferred/stuck items;
  `ALERT_INTERVAL_SECS`, `ALERT_FAILED_PASSES`, `STUCK_DEFERRED_COUNT`,
  `LIST_LIMIT`, `REPO_LOCK_WAIT_SECS` tune alerts, listing and locking.
- `NOTIFY_URL` — optional ntfy-style URL; when set, a security-blocked item
  POSTs one plain-text line (repo, kind, number, risk tier) to it.
- `AGENT_TIMEOUT_SECS` — per-agent wall-clock cap (code default 1800s; the
  tracked `config.env` sets 5000s, so one hung swarm can hold a pass ~83
  minutes). SIGTERM at the cap, SIGKILL `AGENT_KILL_GRACE_SECS` (30s) later.
- `PRUNE_AFTER_SCAN` / `PRUNE_DAYS` — optionally delete old runtime debris
  (transcripts, runners, sentinels, `*.signed`, ...) from finished reviews
  after each pass (default off / 14 days). Run by hand with
  `uv run atlas-watcher prune [--dry-run] [--days N]`;
  `uv run atlas-watcher untrack-ignored` prints (never runs) the
  `git rm --cached` commands for debris already committed to the audit repo.
- `POLL_INTERVAL_SECS` — sleep between passes in `loop` mode (code default
  900s / 15 min, matching the cron cadence; the tracked `config.env` sets
  5000s).

## Hardening the agents

The agents read untrusted PR text and code, so they are constrained in layers.
None of this restricts the network (see "Remaining gap").

1. **Minimal environment (always on).** Every agent starts under `env -i` with
   `AGENT_ENV_ALLOWLIST` (PATH, HOME, LANG, TERM, USER, proxies, cert paths),
   `AGENT_FIXED_ENV`, and the credential names the agent declares (`env` on
   its `AGENT_COMMANDS` entry; built-ins: `OPENROUTER_API_KEY` for opencode).
   The scrub is the innermost exec, after login-profile sourcing. Your GitHub
   token, SSH agent and cloud keys never reach an agent. `AGENT_INHERIT_API_KEY=true`
   additionally forwards `ANTHROPIC_API_KEY` to anthropic-vendor agents only.
2. **No shell for reviewers (always on).**

   | CLI | Reviewers | Triage roles | Evidence |
   |---|---|---|---|
   | claude | `--tools Read,Grep,Glob,Write --permission-mode acceptEdits --permission-prompts none --add-dir {checkout} --add-dir {out_dir} --setting-sources user --strict-mcp-config` | `--tools ""` (no tools) | flags from `claude --help` |
   | opencode (also `deepseek`, `glm`) | `OPENCODE_CONFIG_CONTENT` denies `bash`/`shell`, `task`/`subagent`, `webfetch`, `websearch`, `browser`; env `OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_DISABLE_CLAUDE_CODE=1` | denies `*` plus every tool | key aliases confirmed with `opencode debug config`; env names found in the binary |
   | grok | `--disallowed-tools run_terminal_cmd,web_search,web_fetch,task --no-subagents` | also `write,search_replace` | tool ids from grok's headless docs (`~/.grok/docs`) |
   | codex | `--sandbox workspace-write --add-dir {out_dir} --ignore-rules --skip-git-repo-check` | `--sandbox read-only --ignore-rules --skip-git-repo-check` | codex has no way to remove its shell tool; only its own sandbox limits it |
   | cline | unchanged (no restriction known) | unchanged | not verified |

   The flags above were checked against each CLI's `--help`/docs, but the
   restricted claude, grok and codex invocations have **not** been run against
   a live model; run one real PR with `--dry-run` before relying on them.
3. **Empty cwd + stripped config.** Agents start in a fresh empty directory
   and are told the checkout path in the prompt. After the diff/context is
   built, `AGENT_CONFIG_PATHS` (AGENTS.md, CLAUDE.md, `.claude/`, `.mcp.json`,
   `opencode.json`, `.opencode/`, `.codex/`, `.cursor/`, ...) are deleted from
   the working tree (never `.git`; symlinks unlinked, not followed). The next
   `checkout_pr` resets the tree. Why: in a probe, claude executed a
   project-level hook and spawned a project `.mcp.json` server in headless mode,
   opencode loaded project instructions and launched its project MCP server, and
   grok auto-trusts every folder under an already-trusted one (this repo's
   `workdir/` is such a folder).
4. **bubblewrap sandbox (`AGENT_SANDBOX=bwrap`, default `off`).** Checkout
   read-only at its real path, one writable directory (`perspectives/` for
   swarm agents, the review folder for the manager, none for triage), tmpfs
   `HOME` and `/tmp`, read-only system dirs and a minimal `/etc`, new PID/IPC/UTS
   namespaces, `--die-with-parent`. `~/.ssh`, `~/.config/gh`, the audit repo's
   `.git` and this repo do not exist inside. Missing `bwrap` with the setting on
   is a hard error, never an unsandboxed run.

### Where the CLIs keep their state (directory names only) and the binds

| CLI | Install | Login/state | Default bind (tracked) |
|---|---|---|---|
| claude | `~/.local/bin/claude` -> `~/.local/share/claude/versions/<v>` (bound automatically from the resolved path) | `~/.claude/.credentials.json`, `~/.claude.json` | `~/.claude/.credentials.json` read-write |
| codex | node script in the node install (`#!/usr/bin/env node`) | `~/.codex/auth.json` | `~/.codex/auth.json` read-write |
| grok | `~/.grok/bin/grok` -> `~/.grok/downloads/...` | `~/.grok/auth.json` (or `XAI_API_KEY`) | `~/.grok/auth.json` read-write (in `config.env`) |
| opencode | `~/.opencode/bin/opencode` | provider key from env (`OPENROUTER_API_KEY`) and/or `~/.config/opencode/` | env var only |

Login files are bound read-write because the CLIs refresh tokens in place; only
the single file is exposed. A single-file bind can fail on an atomic-rename token
refresh; if a CLI starts failing auth after a while, bind its parent state
directory instead (more exposure: sessions, history).

Machine-specific binds go in `config.local.env`, for example:

```env
AGENT_SANDBOX_BINDS=/home/you/.nvm/versions/node/v22.22.1   # codex is a node script
# a bigger opencode state/config bind, read-only, only if its login lives there:
# AGENT_COMMANDS={"deepseek": {"command": "...", "vendor": "openrouter", "env": ["OPENROUTER_API_KEY"], "binds": ["~/.config/opencode/opencode.jsonc"]}}
```

### Turning the sandbox on safely

1. `sudo apt install bubblewrap` (or equivalent); `bwrap --version`.
2. Put machine-specific binds in `config.local.env` (above).
3. `uv run atlas-watcher sandbox-check` -> every installed agent must show
   PASS (`--version` runs inside the sandbox, `~/.ssh` hidden, checkout
   read-only, output dir writable). It runs no model.
4. With `AGENT_SANDBOX=bwrap` in `config.local.env`, run one PR with
   `uv run atlas-watcher pr <n> --dry-run` and read the per-agent logs under
   `perspectives/.logs/` for auth failures, nested-sandbox errors (codex
   starts its own sandbox inside bwrap; if it fails, override `CODEX_CMD` with
   `--dangerously-bypass-approvals-and-sandbox`, acceptable only because bwrap
   is the outer sandbox) and missing-file errors (add binds).
5. Only then let cron run with the setting on. Turn it back to `off` to roll back.

### Remaining gap

The network is shared. Plain bwrap cannot limit egress to the model endpoint,
so a successfully injected agent can still send out anything it can read: the
checkout, its prompt, and the login files bound in for it. A network-level
egress filter (a netns with a proxy allowlist, or a firewall rule per UID) is
the next step and is not implemented.

## How it works (and why)

See [CLAUDE.md](./CLAUDE.md) — the full operations manual, including
identity rules, repo layout, idempotency model, multi-repo clone strategy,
and editing guidelines for anyone (human or agent) modifying this repo.

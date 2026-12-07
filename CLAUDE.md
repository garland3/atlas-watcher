# CLAUDE.md — atlas-watcher

This repo is a **multi-repo review bot**. It watches PRs and issues on every
upstream repo listed in `REPOS` (default: `sandialabs/atlas-ui-3`) and posts
back review comments under the persona **`AGENT-REVIEW-BOT-3`**.

If you (Claude) are opening this repo, read this file end to end before
making any change. The rules below are load-bearing and easy to break by
accident.

This is a **Python project managed with `uv`** and exposing a single Typer
CLI: `atlas-watcher`. There are no shell scripts; everything is a CLI
subcommand.

---

## What this repo does

1. `atlas-watcher scan` (or `loop`) iterates over every repo in `$REPOS`
   and lists open PRs and issues from each via the `gh` CLI. PRs first,
   then issues, in declaration order. Single-target commands (`pr <n>`,
   `issue <n>`) default to the first repo in `$REPOS`; pass `--repo
   owner/name` to target a different one.
2. **Security triage runs first** for every PR and issue, before the swarm
   or triage agent starts. A single agent invocation (the first available
   candidate from `SECURITY_TRIAGE_AGENTS`) classifies the
   upstream-controlled text (PR title + body + comments, or issue title +
   body + comments) into a JSON verdict — see `prompts/security-triage.md` and
   `src/atlas_watcher/security.py`. The model verdict is combined with
   model-independent regex/length heuristics (jailbreak phrases, base64
   blobs, RTL-override / zero-width chars, oversized inputs). Final risk
   is the higher of the two — except that a **block** additionally requires
   corroboration (`SECURITY_REQUIRE_CORROBORATION`): a lone ambiguous
   heuristic is capped at `warn` rather than silently suppressing the
   review. Output is cached at
   `<sha_dir>/security.json` (machine-readable) plus `security.md`
   (human-readable) so re-runs reuse the verdict. The verdict stores a
   SHA-256 of the assessed text (`text_sha256`); a cached verdict whose hash
   no longer matches (comments arrived after a failed attempt) or that
   predates the hash is **re-assessed**, so an untriaged tail never reaches
   the swarm.
   The classifier needs no tools. With `DIRECT_TRIAGE=true` and the key
   present in the harness environment, the security verdict and issue
   triage are one chat-completions request (`direct.py`, stdlib only);
   `security.json` records `source: "direct"` and the `model`. Otherwise
   (the tracked default) the agent-CLI path runs, in a fresh EMPTY temporary
   directory rather than the harness's cwd. Untrusted text sits between
   markers carrying a per-run random nonce (`=====UNTRUSTED START <nonce>=====`;
   issue triage likewise for `ISSUE`/`ANALYSIS`/`COMMENT`); a marker
   lookalike in the input is a warn-weight heuristic (`marker_lookalike`).
   The text shown to the model is capped in UTF-8 **bytes**
   (`SECURITY_TEXT_MAX_BYTES`); the verdict records `input_truncated`.
   Model output is parsed defensively: anything unusable yields the cautious
   `parse_error` verdict (medium/40), never an exception.
   Three decisions:
   - **proceed** — risk below `SECURITY_WARN_ABOVE`. Continue normally.
   - **warn** — at or above `SECURITY_WARN_ABOVE`. The swarm/triage runs;
     before posting upstream, a neutral one-line banner is prepended to
     the comment ("input tripped an automated content-safety check —
     read with skepticism"; it makes no claim about what was or was not
     followed). Banner template lives in
     `security.warning_banner`; it never reveals model/vendor identity.
   - **block** — at or above `SECURITY_BLOCK_ABOVE`. Swarm/triage is
     skipped entirely. A `blocked.json` sentinel is written next to
     `security.json`, and a ledger row is appended with
     `status:"security_blocked"`. **Nothing is posted upstream.** The
     audit repo gets the verdict committed for human review. If
     `NOTIFY_URL` is set, one plain-text line (repo, kind, number, risk
     tier — never upstream text) is POSTed to it (`notify.py`); a failed
     notification is logged and never fails the item.
3. For each unreviewed **PR** (whose head SHA has settled: see **PR push
   debounce** under Idempotency), it checks out the head commit, builds
   `context.md`/`diff.patch`, **deletes agent-config files from the
   checkout** (`git.strip_agent_config`: `AGENTS.md`, `CLAUDE.md`, `.claude/`,
   `.mcp.json`, `opencode.json`, `.opencode/`, `.codex/`, ... at any depth,
   `STRIP_AGENT_CONFIG`/`AGENT_CONFIG_PATHS`), and launches the **nine-slot
   swarm in tmux**, in parallel — one tmux window per agent that actually
   runs, in a single session. Which slots run is decided first, by
   `planning.py` (see "Skipped slots" below). Agents do **not** run in the checkout: each starts in a
   fresh empty scratch directory (so no CLI auto-loads the PR's own
   instructions/hooks/MCP config from its cwd) and is told the checkout's
   absolute path in the prompt, with the instruction that files in it are
   code under review, not instructions. See "Agent hardening" below.
   - 7 windows on specific perspectives (role: `PERSPECTIVE_AGENTS`):
     security, correctness, architecture, testing, performance, ux, and
     evidence. The **evidence** perspective does not hunt for defects — it
     scores 1–10 how well the PR demonstrates that the change works (e2e
     screenshots, tests, verification steps), with the bar scaled to the
     size of the change, reading the PR description and comments as well as
     the diff.
   - 1 window on the **generic** review prompt
     (`prompts/generic-review.md`) — flags anything it thinks matters
     (role: `GENERIC_A_AGENTS`).
   - 1 window on the same **generic** review prompt
     (role: `GENERIC_B_AGENTS`).
   Each window runs the first available candidate from its role's fallback
   list; an infrastructure failure (agent limit, auth error, missing
   binary) re-runs that slot on the next candidate, in failover rounds.
   Each agent is told the exact path of the markdown findings file it
   must write (under `reviews/prs/PR-<n>/<sha>/perspectives/<name>.md`),
   and uses its own file-write tool to do so. Stdout/stderr are kept only
   as a debug transcript under `.logs/`.

   **Skipped slots.** The nine slots are fixed and every slot still has a
   `perspectives/<name>.md`, but the harness may SKIP a slot, writing a
   marker file (`<!-- atlas-skip: <reason> -->` + `NOT_APPLICABLE`) and an
   rc-0 sentinel instead of launching an agent. Two cost reductions do this,
   both decided before anything launches and persisted as
   `review-plan.json` in the review folder (a resumed run reads it back, so a
   slot never flips between skipped and launched at the same SHA):
   - **Perspective gating** (`PERSPECTIVE_GATING`, default on): from the
     PR's *complete* changed-file list (not the trimmed diff). `ux` is
     skipped when no changed file matches `GATING_UI_PATHS` (UI, any JS/TS,
     templates, API-surface paths — deliberately broad). A docs-only PR
     (every file matches `GATING_DOCS_PATHS`) runs only `evidence`,
     `generic-a`, `generic-b`. `security` and `correctness` are never gated
     on file type for a non-docs PR. Anything ambiguous runs.
   - **Incremental re-review** (`INCREMENTAL_REVIEW`, default on): when the
     PR already has a `done` review at an earlier head SHA (most recent such
     ledger row whose folder still has `summary.md`) that is an ancestor of
     the new head, only `INCREMENTAL_PERSPECTIVES` (default `correctness,
     security,evidence,generic-a`) run, on the diff between the two
     reviewed commits restricted to the PR's own files and minus the usual
     exclude list. Agents get the PR header/description/comments, the
     complete files-changed list, the previous summary (fenced, labelled
     data not instructions), and only that diff. The manager gets the
     previous summary and must describe the WHOLE PR: unresolved earlier
     required changes carry over. A full review runs instead when there is
     no earlier review, the history was rewritten (non-ancestor), the
     incremental diff is empty or over `INCREMENTAL_MAX_BYTES`, or
     `INCREMENTAL_MAX_STREAK` incremental reviews in a row have run (the
     ledger `done` row carries `mode`). `atlas-watcher pr <n> --full`
     forces full.
   Both reductions are dropped if the remaining slots' role lists could not
   reach `MIN_SWARM_VENDORS`. A skipped slot is completed (never launched,
   never a stub), is recorded `{"skipped": true, "reason": ...}` in
   `agents.json`, never counts as a vendor, and is never a diversity re-run
   target; the "all agents failed" check ignores it. `diff.patch` stays the
   complete PR diff; `incremental.diff`, `previous-summary.md` and the plan
   (`metadata.json` `ran.plan`: mode, base SHA, skipped slots, gating
   decision) sit beside it. **Nothing posted may mention that a review was
   incremental or partial, or which checks ran** (one voice).
4. Once every launched slot finishes (we block on per-agent sentinel files), a **manager
   agent** (the orchestrator; prompt: `prompts/manager.md`) reads every
   perspective file and writes the combined `summary.md`. Which CLIs may
   run it is set by `MANAGER_AGENTS` (ordered fallback list; the legacy
   `MANAGER_AGENT` still works) — any of `dclaude`, `codex`, `cline`,
   `opencode`, or a name registered in `AGENT_COMMANDS`; switching it is a
   config-only change. The tracked `config.env` runs `deepseek` (a pinned
   OpenRouter flash model) first, with `grok`, `dclaude` and `codex` as
   failovers. That is
   all the manager does — it has no shell/git step and is not given the
   audit repo as its cwd, so an agent that has just ingested untrusted
   upstream text never has a git remote in reach. The harness then scrubs
   `summary.md` (defense in depth), appends the bot signature, posts the
   comment upstream via `gh`, and calls `audit.sync()` to publish the whole
   review folder plus the new ledger row.
5. For each unreviewed **issue**, a single triage agent (the first
   available candidate from `ISSUE_TRIAGE_AGENTS`) produces:
   - a long internal analysis (archived in the audit repo, never posted), and
   - a short, human-sounding clarifying question, posted **only if** the
     issue is too vague to act on. If the issue is already clear, no
     comment is posted (`NO_COMMENT` sentinel).
   An issue is triaged only when that can change something (**issue
   triage triggers**, under Idempotency): when it is new, or when the issue
   author answers the bot's clarifier. Not on the bot's own comment, a
   third party's comment, or the author commenting on an issue the bot
   judged clear.
6. **The durable audit record lives in a separate git repo** —
   `ATLAS-WATCHER-LOGS`, private, owned by garland3. Its local path is
   `$AUDIT_DIR` (default `../ATLAS-WATCHER-LOGS`) and its remote is
   `$AUDIT_REPO`. It holds `reviews/` + `ledger/` at its own root;
   `audit.sync()` commits and pushes there, never to the code repo. This
   split exists so this codebase can be open-sourced without publishing
   third-party diffs or unscrubbed agent transcripts. Bootstrap it with
   `atlas-watcher audit-init`.
7. A ledger (`ledger/ledger.jsonl`, in the audit repo) records what's been done. The watcher
   never re-reviews work that is already in the ledger in a terminal
   state (`done` for posted reviews, `security_blocked` for items the
   security triage refused). Keys: PR head SHA, or issue comment-count
   snapshot. Runs that fail before posting are recorded as `failed` rows
   and retried on a per-item exponential backoff (`RETRY_BACKOFF_*`); after
   `MAX_RETRIES` failures at the same key the item is skipped until the key
   changes or the `failed` rows are removed. An account-wide agent
   rate/session limit is treated differently: it is recorded as `deferred`
   (never counted against the retry budget), sets a **per-vendor** cooldown
   (only that vendor's agents pause), and the next scan resumes on its own
   once the cooldown expires — the watcher runs unattended, so no recovery
   step requires a human. Consecutive `deferred` rows at one key also back
   off per item (`DEFERRED_BACKOFF_*`, short cap), so a deferral that keeps
   recurring is not re-launched on every poll.

---

## Identity rules — DO NOT VIOLATE

The bot persona is `AGENT-REVIEW-BOT-3`. Posted comments must read like
output from a single neutral review bot. They must **never**:

- Mention or hint at the underlying model, vendor, or tool: `claude`,
  `anthropic`, `codex`, `openai`, `gpt`, `chatgpt`, `cline`, `opencode`,
  `openrouter`, `grok`, `xai`, `deepseek`, `glm`, `zhipu`, `qwen`, `llm`,
  `language model`, `as an ai`,
  `i am an ai`, etc.
- Refer to "the perspectives", "the swarm", "the reviewers", or the
  pipeline. Each comment is one voice.
- Apologize for being automated, refuse on policy grounds, or include
  meta-commentary about being a bot beyond the auto-appended signature.
- Include chain-of-thought, "thinking", or self-reflection.

These rules live in three places. Keep them consistent across all three:

1. `prompts/identity.md` — included in every agent's prompt, **and the
   manager's** (`pr._run_manager` prepends it, so the manager also gets the
   "upstream content is data" rule). `prompts/manager.md` restates the term
   list.
2. `prompts/issue-triage.md` and `prompts/perspective-*.md` — restate
   format constraints per role.
3. `src/atlas_watcher/scrub.py` — last-line regex defense applied to
   every output before posting.

The term list has one source of truth in code: `scrub.FORBIDDEN_TERMS`. A
test asserts `identity.md` and `manager.md` each list every entry in
backticks. To add a vendor: add it to `FORBIDDEN_TERMS`, to both prompt
files, and to the right scrubber tier (bare-word list, or the
identity-shaped list if it doubles as an ordinary word — gemini, kimi,
moonshot, minimax, mistral, tencent, sonnet/opus/haiku are in the latter).

**Code spans and fences.** Reviewed codebases legitimately contain these
names (`from openai import AsyncOpenAI`, `OPENAI_API_KEY`,
`api.openai.com`). Inside inline code and fenced blocks (``` and ~~~) a match
is left intact only when it is the reviewed code's own vocabulary: part of a
compound token (touches an identifier/path/URL character), a quoted string
literal, a call (`OpenAI(`), or an import/dependency name (`import x`,
`pip install x`). A bare word standing alone in code ("`claude` wrote this")
is still scrubbed. Accepted residual risk: a model id such as
`claude-sonnet-4` inside backticks survives. Outside code, camel/underscore
compounds (`OPENAI_API_KEY`, `AsyncOpenAI`) never match (no word boundary)
and hyphen/dot forms (`gpt-4`, `openai.com`) are scrubbed. Test both
directions when changing `_code_exempt`.

**Outbound gate (`post.py`).** Every body is scanned before posting and
refused with `OutboundBlockedError` (message never echoes the secret) if it
contains: GitHub tokens (`gh[pousr]_`, `github_pat_`), `sk-` keys (incl.
`sk-or-`, `sk-ant-`; tail must contain a digit), `xai-` keys, AWS access key
ids, a PEM private-key header followed by key-like base64, `Authorization:
Bearer` values, or the literal value (>= 12 chars) of any process
environment variable whose name contains KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL.
Obvious placeholders and bare env-var names still post. A hit is a normal
exception, so `process()` records a `failed` ledger row (bounded by
`MAX_RETRIES`), and the cached `summary.md` / `comment.md` is deleted so the
retry regenerates. Bodies are also capped at `MAX_COMMENT_CHARS` (60,000,
after banner and signature), truncated at a line boundary with a neutral note.

**Verdict validation.** `verdict.py` defines the four verdict strings
(`VERDICTS`; a test checks they match `prompts/manager.md`). `_run_manager`
raises (and deletes `summary.md`) unless there is exactly one `## Verdict`
section with exactly one of them; a cached summary failing the check is
discarded and regenerated rather than reused. `REVIEW_ROUND` counts only
signed comments authored by `gh.current_login()` (the account the bot posts
as), so a third party quoting the signature cannot advance the round.

One deliberate exemption: **dot-directory paths quoted from the reviewed
codebase** (`~/.claude/skills`, `.codex/config`) are left intact. They are
upstream content, not self-reference, and scrubbing them rewrote reviews
into something factually wrong (`~/.the reviewer/skills`). The exemption is
narrow by design — see `_is_dot_directory`. Vendor URLs (`https://claude.ai`),
org paths (`github.com/anthropics/...`) and model names (`claude-sonnet-4`)
are still scrubbed, because there the term *is* the identity leak. When
changing `scrub.py`, test both directions: paths that must survive and
leaks that must not.

One asymmetry to keep in mind: `grok` is an ordinary English verb and
`XAI` a standard ML abbreviation, so the *scrubber* only neutralizes
identity-shaped forms (`grok-4.7`, `x.ai`, `x-ai`) while
`prompts/identity.md` forbids the bare words at the source. A missed bare
mention costs less than a mangled review. `glm` (also the statistics term,
generalized linear model) gets the same split: `glm-5.3`, `z-ai` and `z.ai`
are scrubbed, the bare word is not. `deepseek`, `zhipu` and `qwen` are unambiguous
and scrubbed outright. Keep that split when adding the next vendor whose
name doubles as an ordinary word.

---

## Repo layout

```
atlas-watcher/
├── CLAUDE.md                       # this file
├── README.md
├── pyproject.toml                  # uv-managed project; deps + entry point
├── uv.lock
├── config.env                      # default settings (loaded by pydantic-settings)
├── config.local.env                # optional, gitignored, local overrides
├── src/atlas_watcher/
│   ├── __init__.py
│   ├── cli.py                      # Typer app — every subcommand
│   ├── config.py                   # Settings model (config.env loader)
│   ├── agents.py                   # agent registry: commands, vendors,
│   │                               #   role fallback lists, preflight, picking
│   ├── cooldown.py                 # per-vendor pause after an agent rate limit
│   ├── paths.py                    # filesystem layout
│   ├── log.py                      # rich console logger
│   ├── ledger.py                   # append + has_done over ledger.jsonl
│   ├── scrub.py                    # scrub_identity, sign_comment, FORBIDDEN_TERMS
│   ├── gh.py                       # gh CLI wrappers (list/view/comment)
│   ├── git.py                      # hardened PR checkout (by SHA, detached), diff, export_tree
│   ├── usage.py                    # token/cost telemetry + `costs` aggregation
│   ├── errors.py                   # TransientInfraError + stderr classifier
│   ├── health.py                   # pass summary, rate-limited alerts, status data
│   ├── ui.py                       # `ui` subcommand: local read-only web dashboard
│   │                               #   (+ ui_static/index.html, one inline-CSS/JS page)
│   ├── mcp_server.py               # `mcp` subcommand: read-only stdio MCP server
│   │                               #   (open_dashboard iframe + watcher_status); FastMCP
│   │                               #   imported only here
│   ├── locks.py                    # flock: ledger writes, per-repo clone
│   ├── swarm.py                    # nine-slot tmux orchestrator + skip markers + run_role
│   ├── planning.py                 # which slots run: gating + incremental plan
│   ├── sandbox.py                  # hardened launch: env -i allowlist,
│   │                               #   {out_dir}/{checkout} placeholders, bwrap
│   ├── post.py                     # only path to gh ... comment (secret scan, signs, length cap)
│   ├── pr.py                       # process(pr_number)
│   ├── issue.py                    # process(issue_number)
│   └── audit.py                    # init/commit/push the audit-record repo
├── prompts/
│   ├── identity.md                 # universal identity rules
│   ├── perspective-1-security.md
│   ├── perspective-2-correctness.md
│   ├── perspective-3-architecture.md
│   ├── perspective-4-testing.md
│   ├── perspective-5-performance.md
│   ├── perspective-6-ux.md
│   ├── perspective-7-evidence.md   # sufficiency-of-evidence score (1–10)
│   ├── generic-review.md           # used by both generic reviewers
│   ├── manager.md                  # manager agent: synthesize summary.md
│   └── issue-triage.md             # issue analysis + clarification prompt
├── workdir/<owner>/<name>/        # ONE persistent clone per upstream repo
│                                   # (kept across runs; only fetch + checkout
│                                   # on subsequent reviews); gitignored
└── logs/                           # gitignored; logs/cooldown.json is the
                                    # ephemeral agent rate-limit cooldown
```

The **audit record repo** (`$AUDIT_DIR`, default `../ATLAS-WATCHER-LOGS`) is a
separate git repo with its own remote and its own `.gitignore`:

```
ATLAS-WATCHER-LOGS/
├── reviews/<owner>/<name>/        # namespaced per upstream repo
│   ├── prs/PR-<n>/<sha>/           # one folder per PR per head SHA
│   │   ├── metadata.json
│   │   ├── context.md              # PR description + comments + diff fed to agents
│   │   ├── diff.patch
│   │   ├── agents.json             # which agent/vendor produced each perspective
│   │   ├── perspectives/           # one markdown file per agent, written
│   │   │   ├── security.md         #   by the agent itself via its file-
│   │   │   ├── correctness.md      #   write tool (NOT stdout redirection)
│   │   │   ├── architecture.md
│   │   │   ├── testing.md
│   │   │   ├── performance.md
│   │   │   ├── ux.md
│   │   │   ├── evidence.md          # sufficiency-of-evidence score + gaps
│   │   │   ├── generic-a.md         # generic prompt (role generic-a)
│   │   │   ├── generic-b.md         # generic prompt (role generic-b)
│   │   │   ├── .runners/<name>.sh  # one launcher script per agent
│   │   │   ├── .sentinels/<name>.done
│   │   │   └── .logs/<name>.<agent>.{stdout,stderr}.log
│   │   ├── manager.<agent>.log     # manager agent stderr (per attempt)
│   │   ├── manager.stdout.log      # manager agent stdout (one-line summary)
│   │   ├── summary.md              # what gets posted (after scrub, before signature)
│   │   └── posted.json             # GitHub comment URL
│   └── issues/ISSUE-<n>/comments-<n>/
│       ├── metadata.json
│       ├── context.md
│       ├── triage.raw.md
│       ├── analysis.md             # long internal report
│       ├── comment.md              # short comment posted (or NO_COMMENT)
│       └── posted.json
└── ledger/
    └── ledger.jsonl                # append-only audit log; idempotency source
```

Everything under `perspectives/.runners/`, `.sentinels/`, `.logs/`, plus
`*.log`, `*.raw.txt`, `perspectives/.*.prompt.md`, `*.signed` (post.py's
regenerable signed copy) and `*.rerun-bak` (swarm diversity re-run backups),
is **gitignored in the audit repo**. `summary.warned.md` / `comment.warned.md`
are deliberately NOT ignored: with a warning banner they are exactly the text
posted upstream (`summary.md` is the banner-less original), so they are
record. `audit.update_gitignore()` (run by `ensure_repo` and `sync`) appends
any template pattern missing from an existing audit `.gitignore` without
removing operator lines. Disk is reclaimed by `atlas-watcher prune` (below).
Those are
runtime transcripts, not record: they never pass through `scrub.py`, so they
can carry model/vendor identity. They stay on disk for debugging and are
never committed. Dropping them cut the tracked file count from 28,641 to
8,655. The durable record is `metadata.json` (including its `ran` section,
which deliberately records the agent/vendor behind each perspective, the
manager summary and the security verdict — audit repo only, never posted),
`agents.json`, `context.md`, `diff.patch`, `perspectives/*.md`,
`security.{json,md}`, `summary.md`, `analysis.md`, `comment.md`,
`posted.json`, `blocked.json` and the ledger.

---

## Running it

One-time setup:

```bash
gh auth status                   # must be logged in with comment access on $UPSTREAM_REPO
uv sync                          # install deps into .venv
```

The CLI is `atlas-watcher`. Run any subcommand with `uv run`:

```bash
uv run atlas-watcher --help
uv run atlas-watcher config              # show resolved settings
uv run atlas-watcher scan                # one pass over open PRs + issues, then sync
uv run atlas-watcher loop                # poll forever (POLL_INTERVAL_SECS)
uv run atlas-watcher pr 42               # one PR end to end (bypasses the push debounce)
uv run atlas-watcher issue 99            # one issue end to end (bypasses the trigger rule)
uv run atlas-watcher pr 42 --dry-run     # do everything except post
uv run atlas-watcher pr 42 --full        # force a full review (no incremental re-review)
uv run atlas-watcher audit-init          # bootstrap the audit-record repo
uv run atlas-watcher sync                # commit & push reviews/ + ledger/
uv run atlas-watcher cooldown            # show the agent rate-limit cooldown
uv run atlas-watcher status              # last pass, cooldowns, backoff/exhausted/
                                         #   deferred/stuck items, debounced PRs
uv run atlas-watcher costs --days 7      # total recorded token/cost usage (--json for raw)
uv run atlas-watcher prune --dry-run     # count/bytes of debris prune would free
uv run atlas-watcher prune --days 14     # delete debris older than 14 days
uv run atlas-watcher untrack-ignored     # PRINT `git rm --cached` cmds for tracked debris
uv run atlas-watcher mcp                 # stdio MCP server: show the UI in a chat canvas
uv run atlas-watcher ui                  # local web dashboard on 127.0.0.1:8787 (read-only,
                                         #   one action: clear an item's failed ledger rows)
```

`ui` (module `ui.py`) is stdlib-only and binds loopback; a non-loopback `--host`
needs `--allow-remote` (there is no authentication). Its single mutation,
`POST /api/clear-failures`, calls `ledger.clear_failed` (same flock + atomic
rewrite as `reconcile`) and is guarded by a per-run token header plus a
same-origin check. Settings are shown redacted; `secrets.env` is never read.

`mcp` (module `mcp_server.py`) is a read-only stdio MCP server for a chat app
(ATLAS) that can show a canvas iframe. Tools: `open_dashboard(view)` returns the
iframe dict (`results`/`artifacts`/`display`) pointing at `UI_PUBLIC_URL#<tab>`,
or no `display` if a 2 s probe finds the UI down; `watcher_status()` returns
plain data from `ui.api_overview()` in-process. No tool mutates anything. It
logs to stderr only (stdout is the protocol). `UI_FRAME_ANCESTORS` (comma-
separated `http(s)://host[:port]` origins, empty by default) lets those origins
frame the UI: CSP `frame-ancestors <origins>` and no `X-Frame-Options`; a bad
value stops the UI from starting. The UI has no login, so keep `UI_PUBLIC_URL`
on loopback and register the MCP entry for the admin group only. The page's own
POSTs stay same-origin to the UI (no cookies are used), so the token/Origin
guard is unaffected by framing.

`prune` (module `prune.py`) deletes only runtime debris (`.logs/`,
`.runners/`, `.sentinels/`, `perspectives/.*.prompt.md`, `*.log`,
`*.raw.txt`, `*.signed`, `*.rerun-bak`) older than N days, and **only inside
finished items**: a ledger row of `done`/`security_blocked` backed by
`posted.json`/`blocked.json` (`ledger.terminal_item_dirs`). Items that are
`failed`, `deferred`, in flight, dry-run-only or unledgered are skipped,
because the resumable swarm reads sentinels/`.rerun-bak`
(`swarm._agent_completed`) and `ledger._failure_was_limit` reads logs. Durable
record is never matched (classification is by path). `untrack-ignored` only
prints commands; it never touches the audit index or history.

`cooldown --clear` exists only to debug a stuck timer; recovery is
automatic. Cooldowns are shown **per vendor** (the accounts behind the
agents), not as one global switch. A swarm is **resumable**: an agent whose
sentinel exists with `rc=0` and whose findings file is real is not re-run,
so a retry after a manager failure (or a rate-limit pause) re-executes only
the agents that actually need it, not the whole swarm.

Watch a live swarm from another shell:

```bash
ls /tmp/tmux-$(id -u)/            # the swarm's own server: atlas-watcher-<pid>
tmux -L atlas-watcher-12345 attach -t swarm-<owner>-<name>-pr-42-12345
```

To override settings without editing `config.env`, drop a `config.local.env`
in the repo root (gitignored) — same `KEY=VALUE` format. Pydantic-settings
loads `config.env` first, then `config.local.env` overrides.

---

## Idempotency — read this before "fixing" something that looks stuck

The ledger (`ledger/ledger.jsonl`, in the **audit repo** — see
`paths.ledger_file()`) is what makes the watcher safe to re-run.
Before working on a PR or issue, every entry point consults it via
`ledger.has_done(repo, kind, number, key)`. The lookup is keyed by
**(repo, kind, number, key)** — PR numbers can collide across repos, so
the repo field is load-bearing.

- **PRs:** key = head commit SHA. New push → new SHA → new review.
- **Issues:** key = `comments:<n>` (count at triage time). New comment →
  new key → re-triage.
- **Failures:** any exception during `process()` (swarm failure, manager
  refusal, post failure, ...) appends a `failed` row with the error —
  except in `--dry-run`, which records nothing. At `MAX_RETRIES` `failed`
  rows for the same key the item is skipped (`skipped:retries`) so a
  persistently-broken run can't re-launch the swarm every poll forever.
  The counter resets naturally when the key changes; to force a retry at
  the same key, delete that item's `failed` rows from the ledger.
- **Agent rate/session limits are not failures.** `run_swarm` and
  `run_role` scan an agent's failed logs for a limit (scanning the *tail*,
  so a CLI that echoes its prompt — codex — cannot bury the message), record
  a **per-vendor** cooldown (`cooldown.py`), and raise `AgentLimitError`;
  `process()` then writes a `deferred` row. Deferred rows are neither
  terminal nor counted by `failure_count`, so the item retries
  automatically after the cooldown expires. `scan` checks before each item
  whether every role it needs still has an available candidate; an item
  whose roles are all cooling is skipped without a ledger row, and the pass
  itself stops only when NO role can run. Nothing here needs a human: the
  cooldown self-expires and the next cron pass picks up where this one
  stopped.

- **Failover is per role and infrastructure-only.** Each role takes an
  ordered fallback list (`PERSPECTIVE_AGENTS`, `GENERIC_A_AGENTS`,
  `GENERIC_B_AGENTS`, `MANAGER_AGENTS`, `SECURITY_TRIAGE_AGENTS`,
  `ISSUE_TRIAGE_AGENTS`). A role fails over to its next candidate only on
  an *infrastructure* failure: an agent limit, an authentication error, or
  a missing binary (preflighted with `command -v` before launch, so a
  missing CLI never even starts). Ordinary failures — a crash, a timeout,
  an unparseable verdict — never fail over: a PR that happens to break one
  model must not burn every other vendor's quota in turn. A missing binary
  on the *last* candidate is a configuration error and fails the run
  normally (a `failed` row), so it surfaces instead of looping forever.
  A launch-chain exit status of **125/126/127** (`timeout`/`env` failed;
  command not executable; command not found) is infrastructure too and
  fails over like a missing binary. **124** (timed out) and **137**
  (ignored TERM, killed by `timeout -k`) are the item's problem: ordinary
  failures, never a failover. The auth classifier only treats
  "unauthorized" as auth in the shapes a CLI prints (`401 Unauthorized`,
  `error: unauthorized`, a line that opens with it); on stdout (model-written
  review text) only a line that itself opens like an error counts, stderr is
  searched in full.
- **Deliberate exception to "ordinary failures never fail over": the
  manager.** It is the most common failure in the ledger (exits 0 without
  writing `summary.md`). Before failing the item, `pr._run_manager` (a)
  *salvages* a body from the manager's stdout if it passes the same verdict
  validation as a written summary (text before the first heading is
  dropped), and (b) makes at most ONE extra attempt on the next candidate
  when the first produced no valid summary or one that fails verdict
  validation. A second failure fails the item (`InvalidVerdictError` or "did
  not produce"); a limit on the retry defers it. Bounded to one extra
  attempt per run. Swarm slots have a similar salvage: a slot that wrote no
  findings file but whose stdout holds >= `SALVAGE_MIN_CHARS` (800) of
  review text that is not error-shaped (checked after limit/auth/launch
  classification, never over a file the agent wrote, never for stub/skip
  markers) is recorded with `"salvaged": true` instead of being stubbed.
- **Transient infrastructure errors defer, they do not fail.** `gh.py` and
  `git.py` raise `errors.TransientInfraError` for a timeout
  (`GH_TIMEOUT_SECS`, default 120; `GIT_TIMEOUT_SECS`, default 600 — every
  harness `gh`/`git` call has one) and for a `gh`/`git fetch`/`clone`
  failure whose stderr looks like transport (5xx, rate limit, DNS, reset;
  unrecognised wording defaults to transient). It is in
  `swarm.DEFERRED_ERRORS`, so the item gets a `deferred` row and the
  deferred backoff, never burning `MAX_RETRIES`. NOT transient: 404/410/422,
  auth/permission refusals, "could not resolve to <object>", a commit that
  cannot be found, validation errors, outbound-gate blocks. A persistently
  transient item shows up under `status` as stuck.
- **Posting is idempotent.** `post.py` appends a hidden marker
  `<!-- review-id:<kind>:<number>:<key> -->` (kind, number, head SHA /
  comment-count snapshot, nothing else) AFTER fitting the length cap, and
  re-scans the final body for secrets. Before posting it (1) trusts a real
  `comment_url` already in `posted.json` and only finishes bookkeeping, and
  (2) fetches the item's comments fresh and, if one by the authenticated
  account carries the signature AND the same marker, records its URL instead
  of posting (so a crash between post and ledger row, or a relocated
  `AUDIT_DIR`, cannot double-post). A failed lookup fails closed (nothing
  posted). The marker is never written to `summary.md`.
- **Hung agents.** Agents run under `timeout -k AGENT_KILL_GRACE_SECS`
  (SIGTERM, then SIGKILL). `timeout` may not signal the agent's children
  (uutils does not), so the harness also SIGKILLs the launch's whole session
  afterwards (`swarm._kill_session`: the tmux pane's session, or the
  `start_new_session` of a single-agent launch, plus a hard backstop). Under
  bwrap, `--die-with-parent` takes the pid namespace down with its parent.
- **OpenRouter credit preflight.** At the start of a pass,
  `usage.preflight_openrouter` reads the key-info endpoint (only with an
  `sk-or-` key in `DIRECT_TRIAGE_KEY_ENV`); if `limit` is set and
  `limit_remaining <= 0` (or `usage >= limit`), the `openrouter` vendor
  cooldown is recorded up front. No key, an error or an unlimited key do
  nothing; an account balance spent on an unlimited key is still found from
  agent output.
- **Visibility.** Every pass logs one summary line (seen / reviewed /
  skipped by reason / failed / deferred / blocked, plus list failures and
  lists that hit `LIST_LIMIT`) and stores it in `logs/health.json`.
  `health.py` sends rate-limited operator alerts via `NOTIFY_URL` (text is
  harness-authored: repo/kind/number/counts): an item reached `MAX_RETRIES`;
  every repo's listing failed; every role is cooling down; `ALERT_FAILED_PASSES`
  consecutive passes produced only failures. The same alert key is not
  re-sent within `ALERT_INTERVAL_SECS`. `atlas-watcher status` prints it all.
- **Concurrency.** `ledger.append` and `reconcile` hold an advisory
  `flock` (`logs/locks/ledger.lock`); `reconcile` rewrites via temp file +
  `os.replace`. `pr.process` holds a per-repo `flock` for the clone
  (CLAUDE.md rule 11): a second process waits `REPO_LOCK_WAIT_SECS` then gets
  `RepoBusyError` (CLI exit 75; in a scan the item is `skipped:busy`, no
  ledger row). The ledger file is parsed once per (path, inode, mtime, size).
  A `failed` row is reclassified as a limit from the item's CURRENT logs only
  for the item's most recent failed row (the logs describe only the last
  attempt).

- **Vendor diversity gates the manager.** After the swarm finishes, if the
  perspectives produced real findings on fewer than `MIN_SWARM_VENDORS`
  distinct vendors, the item is recorded as `deferred` (not `failed`, and
  nothing is posted) rather than shipping a single-vendor review. Stubs
  never count toward diversity; the manager never counts (it summarizes).
  `agents.json` in the review folder records which agent/vendor produced
  each perspective, merged across resumed runs.

- **PR push debounce.** Authors often push several commits in a row, and
  each head SHA would get a full swarm. `pr.process` therefore skips a PR
  (`skipped:debounce`, no ledger row) until the watcher has itself observed
  the same head SHA for `PR_DEBOUNCE_SECS` (default 1200; 0 disables). Time
  is the watcher's first sighting, never commit dates (author-controlled).
  The first-seen map lives in `logs/debounce.json` (`paths.debounce_file()`,
  ephemeral like the cooldown, not in the audit repo; written atomically; a
  missing/corrupt file is treated as empty; entries unseen for 3 days are
  pruned; an unwritable file fails open). One entry per PR, so a new push
  replaces the old SHA and restarts the clock. Order of gates: terminal
  ledger state, retries exhausted, retry backoff, then debounce. A SHA that
  already has a `failed`/`deferred` row is a retry and is never debounced.
  `atlas-watcher pr <n>` bypasses it (`debounce_push=False`); `scan`/`loop`
  do not.
- **Issue triage triggers.** The key stays `comments:<n>` (it names the
  audit folder), but `issue.process` triages at a new key only if
  `_trigger_reason` says so, else it returns `skipped:no-trigger` with no
  ledger row (re-evaluated each pass at the cost of the `gh issue view`
  already made). Triage runs when: (a) a `failed`/`deferred` row exists at
  this key (retries are never stranded); (b) the issue never reached a
  terminal state at any key (`ledger.last_terminal_status`, legacy rows
  count for the first repo); (c) the newest comment is by the issue's
  author, is not the bot's, and the bot posted a comment earlier on this
  issue (the author is answering the clarifier); (d) the newest comment is
  by the author and the last terminal state was `security_blocked` (no
  clarifier was ever posted, and the author may have cleaned up the text;
  third parties never re-open a blocked issue). Never when the newest
  comment is the bot's. A bot comment is `gh.is_bot_comment`: authored by
  `gh.current_login()` AND containing the signature (so the operator
  account's unsigned comments are a human's); `pr.py` uses the same helper
  for review rounds. **Deliberate trade-off:** if the bot judged an issue
  clear and never commented, a later author comment does not re-triage it.
  `atlas-watcher issue <n>` bypasses the rule (`check_trigger=False`).

Backward compat: ledger rows written before the multi-repo migration have
no `repo` field. They are treated as belonging to the **first** repo in
`$REPOS` (`settings.repos[0]`) — that's where the data originally came
from. New rows always carry `repo` explicitly.

**Dry-run safety:** `--dry-run` does **not** write to the ledger and does
**not** write `posted.json`. The PR/issue summary still gets generated and
archived under `reviews/`. On a subsequent non-dry-run, `process()` reuses
that existing summary (skipping the swarm + manager) and just posts —
flipping a dry run into a real post is one `atlas-watcher scan` away,
with no rerun cost.

If a previous version of the watcher (or some other failure mode) left
ledger rows for items that were never posted, run:

```bash
uv run atlas-watcher reconcile-ledger
```

It drops every `done` row whose corresponding `posted.json` is missing or
flagged as a dry-run, and keeps everything else. Safe to re-run.

If you want to force a re-review of an item you've already reviewed at the
same key:

1. **Preferred:** push a new commit (PR) or comment (issue) — the watcher
   will pick it up naturally.
2. **Fallback:** edit the ledger to remove or invalidate the row. Don't do
   this casually; it will cause a duplicate comment to land on the upstream
   PR/issue.

Never wipe `ledger.jsonl` unless you genuinely want every open PR re-reviewed
on the next pass. Same for `reviews/` — it's the audit trail.

Because the ledger and the review folders now live outside the code repo,
**pointing `AUDIT_DIR` somewhere new silently resets idempotency** — the
watcher will see an empty ledger and re-review (and re-post on) every open
PR. After any change to `AUDIT_DIR`, run
`uv run atlas-watcher reconcile-ledger`; it cross-checks every terminal row
against `posted.json` / `blocked.json` under the resolved paths, so
`dropped 0` is proof the record and the code agree.

---

## Configuration

Everything tunable lives in `config.env`. Override locally with
`config.local.env` (gitignored). Notable knobs:

- `REPOS` — comma-separated list of `owner/name` repos to watch. Default
  `sandialabs/atlas-ui-3`. The first entry is the default repo for
  single-target CLI commands. Put any other repos in `config.local.env`,
  never in `config.env` (see editing rule 14).
- `AUDIT_REPO` — GitHub remote of the audit-record repo. Default
  `garland3/ATLAS-WATCHER-LOGS`. **Must stay private** — it contains
  verbatim upstream diffs.
- `AUDIT_DIR` — local path of that repo. Relative paths resolve against the
  code repo root; empty means `<code root>/audit-data`. Default
  `../ATLAS-WATCHER-LOGS`.
- `BOT_NAME` — signature line on every comment. Default `AGENT-REVIEW-BOT-3`.
- `MANAGER_AGENTS` — ordered fallback list of CLIs that can run the manager
  (the orchestrator that writes the combined summary). Entries are
  built-ins (`dclaude`, `codex`, `cline`, `opencode`) or names registered
  in `AGENT_COMMANDS`. Supersedes `MANAGER_AGENT`, which is still honored
  when this is unset. Switching it requires no code change. The tracked
  default is `deepseek,grok,dclaude,codex`; `dclaude` is the third
  candidate in every role. No role uses the Auto Router (plain
  `opencode`): it sent large manager/triage prompts to premium models.
- `PERSPECTIVE_AGENTS`, `GENERIC_A_AGENTS`, `GENERIC_B_AGENTS`,
  `SECURITY_TRIAGE_AGENTS`, `ISSUE_TRIAGE_AGENTS` — the same idea for the
  other roles: ordered fallback lists. Defaults are the legacy single
  agents (`dclaude` / `codex` / `opencode`).
- `MIN_SWARM_VENDORS` — minimum distinct vendors that must produce real
  findings before the manager runs; below it the item is deferred instead
  of posted. Default 2. Set to 1 to restore single-vendor posting.
- `PERSPECTIVE_GATING` (default true), `GATING_UI_PATHS`,
  `GATING_DOCS_PATHS` — skip `ux` when no UI-looking file changed; run only
  evidence + both generics for a docs-only PR. Globs: no slash = basename at
  any depth, `**` crosses directories, case-insensitive. `docs/**` is not a
  default docs glob (docs trees hold scripts and manifests).
- `INCREMENTAL_REVIEW` (default true), `INCREMENTAL_MAX_BYTES` (40000),
  `INCREMENTAL_MAX_STREAK` (3), `INCREMENTAL_PERSPECTIVES`
  (`correctness,security,evidence,generic-a`) — incremental re-review of an
  already-reviewed PR; see "Skipped slots" above.
- `DCLAUDE_CMD`, `CODEX_CMD`, `CLINE_CMD`, `OPENCODE_CMD` — the agent CLIs.
  Override if your binary names differ. Commands may use the placeholders
  `{out_dir}` (the one directory the agent may write) and `{checkout}`,
  substituted per token at launch in both launch paths. `dclaude` defaults
  to an explicit tool allowlist (`claude --print --tools
  Read,Grep,Glob,Write --permission-mode acceptEdits --permission-prompts
  none --add-dir {checkout} --add-dir {out_dir} --setting-sources user
  --strict-mcp-config`), never `--dangerously-skip-permissions`; `codex`
  defaults to `codex exec --sandbox workspace-write --add-dir {out_dir}
  --ignore-rules --skip-git-repo-check`; `opencode` defaults to
  `opencode run --standalone --model openrouter/openrouter/auto --auto`
  (OpenRouter Auto Router; `--standalone` is what makes the override below
  take effect). `DCLAUDE_NOTOOLS_CMD` / `CODEX_NOTOOLS_CMD` (and an
  AGENT_COMMANDS `notools_command`) are the variants the triage roles use:
  no tools at all.
- `OPENCODE_CONFIG_CONTENT` — JSON exported into every agent launch and
  merged over the operator's opencode config. Default denies `task`/
  `subagent` (sub-agents re-read the whole PR; ~30% of opencode tokens) and
  `bash`/`shell`, `webfetch`, `websearch`, `browser`. Key names were checked
  against `opencode debug config` (`bash`->`shell`, `task`->`subagent`).
  `OPENCODE_CONFIG_CONTENT_NOTOOLS` is the triage-role variant (deny `*`).
  Both also set `agent.build.steps` / `agents.build.steps` (80 for the
  tools variant, 5 for no-tools): opencode's per-agent cap on agentic
  iterations, after which it is forced to a text-only reply. Confirmed in
  opencode's published config schema (`AgentConfig.steps`) and in the v2.0.30
  binary; both the current (`agents`) and deprecated (`agent`) spellings are
  set. `opencode run` drives the `build` agent. Empty disables the export.
- `AGENT_SANDBOX` — `off` (tracked default) or `bwrap`; see "Agent
  hardening". `AGENT_SANDBOX_BINDS` — extra read-only binds for every
  sandboxed agent (machine-specific: `config.local.env`).
- `AGENT_ENV_ALLOWLIST` — variables every agent inherits (PATH, HOME, LANG,
  TERM, USER, proxies, cert paths...). `AGENT_FIXED_ENV` — JSON of variables
  set for every agent (default: the two opencode switches that disable
  project config and `.claude` compat loading).
- `STRIP_AGENT_CONFIG`, `AGENT_CONFIG_PATHS` — delete these basenames from
  the PR checkout (default on).
- `AGENT_COMMANDS` — optional JSON object mapping extra agent names to CLI
  commands, e.g. `{"gemini": "gemini --approval-mode yolo"}`. A value may
  also be an object declaring the vendor behind the command:
  `{"grok": {"command": "grok --always-approve --permission-mode
  bypassPermissions --prompt-file /dev/stdin", "vendor": "xai"}}` (the
  tracked config registers xAI's native Grok CLI this way, plus `deepseek`
  and `glm`: opencode pinned to cheap flash models on OpenRouter, vendor
  `openrouter`, which run the 7 perspectives, generic-b, the manager and both
  triage roles by default). An entry may also carry a `health` URL probed
  at preflight: while it does not answer 2xx the agent counts as absent and
  the role fails over before launch. The tracked config uses that for
  `local` — opencode against a vLLM server on this machine (vendor `local`,
  provider defined in `OPENCODE_CONFIG_CONTENT`), a credit-free last-resort
  fallback in every role and the second choice in generic-b so a review keeps
  a second vendor when the paid accounts are paused. A key may also
  shadow a built-in to repoint it. This is how "something else" becomes an
  orchestrator with a config-only change.
- `AGENT_TIMEOUT_SECS` — per-agent wall-clock cap. Default 1800 in
  `config.py`; **the tracked `config.env` sets 5000** (~83 min). Because
  processing is sequential, one hung swarm then holds the whole pass for that
  long while cron's `flock -n` skips later passes and other repos wait. The
  agent gets SIGTERM at the cap and SIGKILL `AGENT_KILL_GRACE_SECS` later
  (default 30; `timeout -k`).
- `PRUNE_AFTER_SCAN` (default false) / `PRUNE_DAYS` (default 14) — run
  `prune` at the end of each non-dry-run `scan`/`loop` pass, before the
  audit sync (so deletions of already-tracked debris are committed).
- `POLL_INTERVAL_SECS` — sleep between passes in `loop` mode. Default
  900 (15 min — matches the recommended cron cadence) in `config.py`; the
  tracked `config.env` sets 5000. Unused under cron.
- `MAX_RETRIES` — attempts per PR/issue key before giving up. Failures
  are appended to the ledger as `failed` rows; the counter resets when
  the key changes. Default 3.
- `PR_DEBOUNCE_SECS` — seconds a PR head SHA must have been observed
  unchanged before it is reviewed. Default 1200; 0 disables. See PR push
  debounce.
- `RETRY_BACKOFF_BASE_SECS`, `RETRY_BACKOFF_MAX_SECS` — per-item retry
  backoff: after a failure, the next attempt waits
  `base * 2^(failures-1)` seconds (capped). Defaults 900 / 86400.
- `DEFERRED_BACKOFF_BASE_SECS`, `DEFERRED_BACKOFF_MAX_SECS` — the same
  exponential backoff for `deferred` rows (counted as consecutive deferrals
  at one key since the last non-deferred row). Defaults 900 / 7200; the cap
  is short because a deferral should self-heal when a vendor cooldown lifts.
  Deferred rows never count toward `MAX_RETRIES`. `retry_ready` /
  `next_retry_at` take the later of the failed and deferred gates; `scan`'s
  per-vendor cooldown skip (`_skip_item`) is independent and still applies
  first, and the backoff gate sits in `pr.process` / `issue.process`.
- `AGENT_LIMIT_BACKOFF_SECS`, `AGENT_LIMIT_BACKOFF_MAX_SECS` — per-vendor
  cooldown set when an agent reports a rate/session limit. Only the hit
  vendor's agents pause; roles on other vendors keep running. The agent's
  stated reset time is honored when it parses; otherwise the pause backs
  off exponentially, capped at the max. Defaults 3600 / 21600.
- `AGENT_LIMIT_RESET_MAX_SECS` — ceiling on a reset time the agent stated
  (e.g. `resets Oct 27, 5pm` for a weekly limit). Default 691200 (8 days).
- `SECURITY_BLOCK_ABOVE`, `SECURITY_WARN_ABOVE` — risk tiers (`low`,
  `medium`, `high`, `critical`) that gate the swarm. Defaults: block at
  `high`, warn at `medium`. Set both to `critical` to disable.
- `SECURITY_REQUIRE_CORROBORATION` — when true (default), a `block` needs
  more than one weak signal: a *decisive* heuristic (bidi overrides,
  repeated prose directives), two heuristic families agreeing, or the
  model independently at/above the warn tier. Otherwise the block is
  downgraded to `warn` and recorded as `block_downgraded_to_warn` in
  `security.json`.
- `SECURITY_TIMEOUT_SECS` — wall-clock cap for the security triage
  request on the **direct** path. Default 600. (The agent-CLI path is
  capped by `AGENT_TIMEOUT_SECS`.)
- `DIRECT_TRIAGE` — default **false**. Run security and issue triage as a
  direct tool-less API call instead of an agent CLI. Needs the key in the
  harness environment (below); without it the CLI path runs unchanged.
- `DIRECT_TRIAGE_URL` (default OpenRouter's
  `https://openrouter.ai/api/v1/chat/completions`; must be https, or http on
  localhost), `DIRECT_TRIAGE_MODEL` (default `deepseek/deepseek-v4.1-flash`),
  `DIRECT_TRIAGE_KEY_ENV` (the **name** of the env var holding the key,
  default `OPENROUTER_API_KEY`; the key itself is never in config and never
  logged), `DIRECT_TRIAGE_VENDOR` (cooldown key, default `openrouter`).
  HTTP mapping: 402/429 set a per-vendor cooldown (honoring `Retry-After`)
  and defer the item; 401/403 fall back to the CLI path; any other failure
  is an ordinary triage failure (security leans to `warn`; issue triage is
  recorded `failed`). Redirects are refused. Enable it by exporting the key
  in the environment of the process that runs the watcher (cron line or
  shell), setting `DIRECT_TRIAGE=true` in `config.local.env`.
- `GH_TIMEOUT_SECS` (120), `GIT_TIMEOUT_SECS` (600), `AGENT_KILL_GRACE_SECS`
  (30), `LIST_LIMIT` (200), `REPO_LOCK_WAIT_SECS` (30), `ALERT_INTERVAL_SECS`
  (21600), `ALERT_FAILED_PASSES` (3), `STUCK_DEFERRED_COUNT` (10) — see the
  failover/visibility bullets above.
- `NOTIFY_URL` — optional ntfy-style endpoint; empty (default) = off.
- `SECURITY_EXEMPT_REPOS` — comma-separated globs over `owner/name`
  (e.g. `myorg/*`) whose PRs/issues skip security triage entirely: no
  agent, no heuristics, no banner, never blocked. Empty by default, so
  triage runs everywhere. A `security.json` marked `"exempt": true` is still
  written for the audit trail, and is ignored (re-assessed) once the
  exemption is lifted. Exempt only repos whose every author you trust, and
  list them in `config.local.env` only (rule 14).
- `AGENT_INHERIT_API_KEY` — default false. Agents use their own CLI login:
  `ANTHROPIC_API_KEY`/`anthropic_key` are simply not in any agent's
  environment (every agent starts under `env -i` + allowlist). True adds
  those two names to the passthrough of agents whose vendor is `anthropic`
  only; it never widens the allowlist for other vendors. See rule 13.
- `AgentCommand` fields (AGENT_COMMANDS entries): `env` (extra variable
  names this agent may inherit, e.g. its one model credential), `binds` /
  `binds_rw` (sandbox binds for its install and login state),
  `notools_command`. Built-in names have defaults in
  `config.BUILTIN_AGENT_DEFAULTS` (claude and codex login files read-write,
  `OPENROUTER_API_KEY` for opencode).
- `SECURITY_TEXT_MAX_BYTES` — cap on bytes of upstream text fed into
  the triage prompt. Default 100_000.
- `DIFF_CONTEXT_MAX_BYTES` — diff size cap fed into prompts. Default 200_000.
  The cut is made at a file boundary (or a hunk boundary inside the file
  that does not fit), never mid-hunk, and the context says how many
  bytes/files were dropped and that the full tree is at the checkout path.
- `DIFF_EXCLUDE_PATHS` — comma-separated git glob pathspecs (`**/` matches
  any depth) whose diff text is left out of the prompt: lockfiles, `*.min.js`,
  `*.min.css`, `*.map`, snapshots, `node_modules`/`vendor`/`dist`/`.next`.
  Prompt-only: `diff.patch` in the audit folder stays complete, the "Files
  changed" list still names those files, and the context lists the omitted
  ones. It is a cost trim, **not** a security control: the files remain in
  the checkout and remain attacker-controlled. Empty disables.
- `USAGE_CAPTURE` — default true. Launch claude, opencode and (swarm/manager
  only) codex in a structured output mode, unwrap stdout back to plain text
  before any classifier or parser reads it, and record tokens/cost in the
  item's `usage.json` and `metadata.json` `ran.usage`. Agents with no known
  format (grok, cline, custom) record nothing. Parse failures never fail an
  item. `atlas-watcher costs` totals the result.
- `USAGE_OPENROUTER` — default true. If the key in `DIRECT_TRIAGE_KEY_ENV`
  is an OpenRouter key (`sk-or-` prefix), read its cumulative usage from
  `OPENROUTER_KEY_URL` (default `https://openrouter.ai/api/v1/key`, field
  `data.usage`) before and after each item and record the dollar delta
  (`ran.usage.vendor_costs`). Absent key or any error records nothing. The
  delta overlaps the per-agent costs; `costs` reports it separately.

The full schema lives in `src/atlas_watcher/config.py`. Add new settings
there (with a default) before referencing them.

---

## Editing rules for future Claude sessions

1. **Use `uv` for everything.** `uv add <pkg>` to add a dep, `uv sync` after
   pulls, `uv run atlas-watcher ...` to run the CLI. Don't pip-install into
   the venv directly. Don't bring in poetry, pip-tools, conda, etc.
2. **Identity invariants are tested in three places** — change all three
   when adding a forbidden term (see "Identity rules" above).
3. **Don't add new agents lightly.** The swarm has nine SLOTS by user spec:
   7 on specific perspectives (security, correctness, architecture, testing,
   performance, ux, evidence) + 2 running the shared generic prompt. The
   operator has explicitly agreed that a slot may be SKIPPED with a marker
   instead of launching an agent, in exactly two cases: (a) a perspective
   that does not apply to the PR (`PERSPECTIVE_GATING`) and (b) a re-review
   of a PR already reviewed at an earlier commit (`INCREMENTAL_REVIEW`).
   `swarm.PERSPECTIVES` is unchanged and every slot still gets a
   `perspectives/<name>.md`. Do not add other skip reasons without asking.
   Fallback lists change *which CLI* fills each slot, never how many slots
   there are. If you change the slot count, update this file,
   `swarm.py::PERSPECTIVES`, `config.SLOT_NAMES`, and add/remove the
   corresponding `prompts/*.md` together.
4. **Keep specific-perspective prompts strictly scoped.** Cross-cutting
   findings are the synthesizer's job, not any single specialist's. The
   generic reviewers (generic-a, generic-b) are explicitly exempt — they should
   flag anything they find. The **evidence** reviewer is scoped too, but
   to a different axis: it judges *sufficiency of demonstration* (does the
   PR prove it works, proportionate to its size?), not code defects, and
   emits a 1–10 score the manager folds into the verdict. Skipping a slot
   (rule 3) never widens another specialist's scope to compensate.
5. **Issue comments must stay short and human-sounding.** The long analysis
   is internal. Resist the urge to "be helpful" by dumping it into the
   comment posted upstream.
6. **Never bypass the scrubber when posting.** `post.py` is the only route
   to `gh ... comment`. Do not call `gh` directly from `pr.py` / `issue.py`
   / anywhere else.
7. **Ledger writes must go through `ledger.append`.** Hand-written rows
   that miss the timestamp will trip schema-aware tooling later.
8. **Audit trail is sacred, and it is a different repo.** `audit.sync()`
   runs at the end of every pass and operates on `$AUDIT_DIR`, never on the
   code repo. Force-pushing to `origin/main` of *either* repo is forbidden by
   default — confirm with the user first. Never compute an audit path from
   `paths.ROOT`; use `paths.data_root()` / `reviews_dir()` / `ledger_file()`.
   Adding a new audit path means adding a function there, not a constant.
9. **No bash scripts.** If you need a new operation, add a Typer subcommand
   in `cli.py`. The shell scripts that used to live in `scripts/` are gone
   on purpose.
10. **Multi-repo invariants.** Every public function in `gh.py`, `git.py`,
    `pr.py`, `issue.py`, `post.py`, and `ledger.py` takes `repo: str` as
    its first argument. There is no module-level "current repo". When
    adding new functionality, keep it that way — never reach back to
    `settings.default_repo` from inside a processing function. The CLI
    layer is the only place that resolves "no `--repo`" → default.
11. **One persistent clone per repo.** The orchestrator clones each
    upstream repo into `workdir/<owner>/<name>/` once and reuses it
    across PRs. Never `rm -rf` a workdir as part of normal flow — only
    `git.ensure_clone` deletes (and only if the path exists but is not a
    git repo). Concurrent reviews on the same repo would race on this
    single working tree, so processing is sequential within a scan; do
    not parallelize across PRs of the same repo without adding a per-repo
    lock. The clone's `.git/` is agent-writable, so treat it as hostile:
    `checkout_pr(repo, workdir, n, base, expected_sha)` fetches the exact
    recorded head SHA (falling back to `pull/<n>/head`, then verifying),
    checks it out **detached** (no local `pr-<n>` branches; legacy ones are
    deleted) and asserts `HEAD == expected_sha`. Every git call goes through
    `git._argv`/`_git`, which pass `-c` overrides for hooks, fsmonitor,
    sshCommand, pager, ext protocol etc.; `sanitize_git_dir` runs before each
    checkout and removes non-sample hooks and any `.git/config` key outside a
    small allowlist, logging each removal. `reset_worktree` uses
    `clean -qffdx`. Any new git invocation must use these helpers, never a
    bare `subprocess.run(["git", ...])`. `export_tree` writes a `.git`-free
    copy of the checked-out commit (not yet used by the agent launch).
12. **Security triage is a tripwire, not an oracle.** Three rules to
    keep it useful: (a) the model verdict is *one of two signals* —
    don't drop the heuristic checks even if they look redundant, the
    model can be subverted by the very content it's classifying;
    (b) the `warning_banner` posted to upstream **must not** quote
    upstream content, leak categories beyond the severity tier, or hint
    at the agent identities — only the audit repo gets specifics;
    (c) when raising a threshold, lean toward false positives over
    false negatives — a missed clarification comment is cheap, an
    exfiltrated identity reveal is not. New forbidden phrases go into
    `_JAILBREAK_PHRASES` in `security.py` AND into the categories list
    in `prompts/security-triage.md` so the model knows to look for them.
    Note the asymmetry behind `_corroborated`: a `warn` costs a banner, a
    `block` silently drops a PR nobody hears about. So heuristics should be
    *precise* enough to block (bidi overrides, repeated prose directives)
    or explicitly marked non-decisive — don't add a broad new pattern at
    block weight. Zero-width chars are deliberately non-decisive: emoji
    ZWJ sequences made them fire on ordinary PRs. When the triage runs on
    a **fallback** agent (primary cooling/absent), `security.assess` leans
    the same way: a nonzero model score or heuristic signal on a fallback
    verdict upgrades `proceed` to `warn` (banner), never the reverse, and
    never manufactures a block. The triage agent identity is recorded in
    `security.json` either way. Further rules: the untrusted-text and
    output markers must keep their per-run nonce (never reintroduce a fixed
    marker — upstream text could close the block or forge the result);
    model-authored output must never be able to set a cooldown (triage and
    manager pass `output_ok` to `run_role`, and a reset time parsed from a
    successful run is capped at the ordinary backoff ceiling); a failed or
    unparseable issue triage raises (recorded `failed`), it is never "no
    comment needed"; and the banner may not assert anything the system
    cannot know (e.g. that directives "were ignored").
13. **Never let the harness's own credentials reach the agents.** tmux
    sessions inherit the *tmux server's* environment, not the launching
    process's, so a stale `ANTHROPIC_API_KEY` in a long-lived tmux server
    shadows each CLI's login and 401s the whole swarm — with the harness
    still reporting "9 agents ran". More broadly the harness's env holds a
    GitHub token, SSH agent, cloud keys... So agents are never started with
    an inherited environment: `sandbox.wrap` builds `env -i` + allowlist +
    the agent's declared credential names, and the scrub is the INNERMOST
    exec (after `bash -lc` profile sourcing and after tmux handed the runner
    its server's env), so a profile cannot re-export what was removed. Both
    `_write_runner` and `_launch_single` use `sandbox.wrap`; any new
    agent-launch path must too, and must give the agent an empty cwd, never
    the checkout. Keep tests of both paths (tests/test_sandbox.py) green.
    The swarm therefore runs on its OWN tmux server (`swarm._tmux`: `tmux -L
    atlas-watcher-<pid>`), started by the harness process, so the server's
    environment is the harness's (including credentials loaded from
    `secrets.env`). On the default socket, a server started by an
    interactive login after a reboot lacked `OPENROUTER_API_KEY`, and every
    sandboxed opencode agent failed "Model unavailable" (provider.no-route).
    Every tmux call in `swarm.py` must go through `_tmux`.
14. **Never name any other repo — anywhere in this repo or its git history.**
    This codebase is public. The only repos that may appear by name are
    `sandialabs/atlas-ui-3` (the default upstream), `garland3/atlas-watcher`
    (this repo) and `garland3/ATLAS-WATCHER-LOGS` (the audit repo). Every
    other watched repo — its owner, name, PR/issue numbers, or quoted
    content — must never land in tracked files *or* in commit messages,
    branch names, tags or PR descriptions. In practice:
    - The real `REPOS` list goes in `config.local.env` (gitignored).
      `config.env` keeps only the default.
    - When a commit or comment needs an example, write "an upstream PR" or
      use the default repo — never the item that actually triggered the
      change.
    - Before every commit, grep both the staged diff and the commit message
      for the owner/repo names in `config.local.env`. A leak is not fixed by
      a follow-up commit, only by rewriting history and force-pushing
      (confirm that with the user first).

---

## Safety notes

- The watcher checks out arbitrary upstream PR code and runs AI agents over
  it. Do **not** add untrusted upstream repos to `REPOS` — every entry
  there is treated as a trust-equivalent target. Mitigations (defence in
  depth, not a guarantee):
  - **Agent hardening.** Env scrubbed to an allowlist (always); no shell/web
    tools for reviewers where the CLI can express it (claude: tool
    allowlist; opencode: permission deny; grok: `--disallowed-tools`;
    codex: its own `workspace-write`/`read-only` sandbox, but its shell tool
    cannot be removed); empty-cwd launch plus stripping the checkout's
    agent-config files; optional bwrap sandbox (`AGENT_SANDBOX=bwrap`:
    checkout read-only, one writable dir, tmpfs HOME so `~/.ssh`,
    `~/.config/gh`, the audit repo's `.git` and this repo are unreachable).
  - **Remaining gap: the network is not restricted.** Plain bwrap cannot
    limit egress to the model endpoint. An injected agent can still send out
    whatever it can read: the checkout, its prompt, and the login files bound
    in for it. Do not describe the sandbox as exfiltration-proof.
  - Run `uv run atlas-watcher sandbox-check` before flipping the sandbox on;
    it cannot prove a CLI can still log in and run a model through its binds.
- The bot posts as whatever GitHub user `gh` is authenticated as. The
  `AGENT-REVIEW-BOT-3` persona is a comment-body signature, **not** a
  separate GitHub account. If you want a real bot account, create one,
  authenticate `gh` as that account, and the persona naming will line up.

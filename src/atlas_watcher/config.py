"""Settings loaded from config.env (and optional config.local.env override)."""
from __future__ import annotations

import fnmatch
from typing import Annotated

from pydantic import BaseModel, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .paths import ROOT


# Built-in agent name -> Settings field holding its CLI command. AGENT_COMMANDS
# can override any of these or add new names, all from config.
AGENT_COMMAND_FIELDS: dict[str, str] = {
    "dclaude": "dclaude_cmd",
    "codex": "codex_cmd",
    "cline": "cline_cmd",
    "opencode": "opencode_cmd",
}

# Built-in agent name -> the vendor whose account/limits it runs on. Used to
# key per-agent cooldowns (a limit on one vendor pauses only that vendor) and
# to count MIN_SWARM_VENDORS diversity. An agent registered in AGENT_COMMANDS
# defaults to its own name as vendor unless the entry declares one.
AGENT_VENDORS: dict[str, str] = {
    "dclaude": "anthropic",
    "codex": "openai",
    "cline": "cline",
    "opencode": "openrouter",
}


# Per-built-in-agent defaults for AgentCommand.env/binds/binds_rw, used when
# an agent has no AGENT_COMMANDS entry (or the entry leaves them empty).
# Only the CLIs' standard, non-machine-specific locations belong here;
# anything else (an nvm-installed node, a custom CODEX_HOME) goes in
# config.local.env. Login files are bound read-write because the CLIs refresh
# tokens in place; only that single file is exposed, not the directory.
BUILTIN_AGENT_DEFAULTS: dict[str, dict[str, list[str]]] = {
    "dclaude": {"binds_rw": ["~/.claude/.credentials.json"]},
    "codex": {"binds_rw": ["~/.codex/auth.json"]},
    "opencode": {"env": ["OPENROUTER_API_KEY"]},
}

# Vendor -> variable names added to the passthrough when AGENT_INHERIT_API_KEY
# is true (the operator deliberately drives that vendor by API key).
INHERIT_API_KEY_VARS: dict[str, list[str]] = {
    "anthropic": ["ANTHROPIC_API_KEY", "anthropic_key"],
}


# The nine review slots (kept equal to swarm.PERSPECTIVES by a test; config.py
# cannot import swarm without a cycle).
SLOT_NAMES: tuple[str, ...] = (
    "security", "correctness", "architecture", "testing", "performance",
    "ux", "evidence", "generic-a", "generic-b")


class AgentCommand(BaseModel):
    """One AGENT_COMMANDS entry: the CLI command plus optional vendor.

    A bare string in AGENT_COMMANDS is normalized to ``{"command": ...}``.
    ``vendor`` overrides the default vendor for cooldown keying and diversity
    counting — set it when a custom command drives a known vendor's account.
    ``health`` is an optional URL probed during preflight (any 2xx = up): an
    agent backed by a local model server is then skipped, like a missing
    binary, while that server is down, instead of failing ordinarily.
    """
    command: str
    vendor: str | None = None
    health: str | None = None
    # Variant of ``command`` for roles that need NO tools (security / issue
    # triage: prompt in, text out). Falls back to ``command``.
    notools_command: str | None = None
    # Names of the environment variables this agent may inherit beyond the
    # global AGENT_ENV_ALLOWLIST (typically its one model credential).
    env: list[str] = []
    # Extra sandbox binds (AGENT_SANDBOX=bwrap): where the CLI keeps its
    # install and login state. ``~`` is expanded. Read-only unless listed in
    # ``binds_rw``. Empty -> the built-in default for a built-in agent name.
    binds: list[str] = []
    binds_rw: list[str] = []


def _parse_agent_commands(v) -> dict:
    """Accept ``{"name": "cmd"}`` and ``{"name": {"command": ..., "vendor": ...}}``."""
    if isinstance(v, dict):
        return {
            name: ({"command": val} if isinstance(val, str) else val)
            for name, val in v.items()
        }
    return v


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(ROOT / "config.env", ROOT / "config.local.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Comma-separated list of "owner/name" repos to watch. The first entry is
    # the "default repo" used by single-repo CLI commands when --repo is omitted.
    repos: Annotated[list[str], NoDecode] = ["sandialabs/atlas-ui-3"]

    audit_repo: str = "garland3/ATLAS-WATCHER-LOGS"

    # Filesystem root of the durable audit record (reviews/ + ledger/). This is
    # a SEPARATE git repo from the codebase, so the code can be open-sourced
    # without publishing third-party diffs or raw agent transcripts. Relative
    # paths resolve against the code repo root; empty means "<code root>/
    # audit-data". Bootstrap it with `atlas-watcher audit-init`.
    audit_dir: str = ""
    bot_name: str = "AGENT-REVIEW-BOT-3"

    # Which CLI runs the manager (the orchestrator that reads the perspective
    # reports and writes the final summary). Use any built-in below, or a name
    # registered in AGENT_COMMANDS. Changing this is all it takes to switch
    # the orchestrator between claude/codex/cline/opencode/anything else.
    # Superseded by manager_agents below; kept so old configs keep working.
    manager_agent: str = "dclaude"

    # Agent commands may use the placeholders {out_dir} (the one directory the
    # agent may write: perspectives/ for swarm agents, the review folder for
    # the manager) and {checkout} (the PR checkout; the review folder for the
    # manager). They are shell-quoted and substituted at launch.
    #
    # claude: an explicit tool allowlist (no Bash, no WebFetch) instead of
    # --dangerously-skip-permissions. --permission-prompts none denies anything
    # not allowed; acceptEdits lets Write land in the --add-dir directories.
    # --setting-sources user / --strict-mcp-config keep project settings,
    # hooks and MCP servers out. See README "Hardening the agents".
    dclaude_cmd: str = (
        "claude --print --tools Read,Grep,Glob,Write "
        "--permission-mode acceptEdits --permission-prompts none "
        "--add-dir {checkout} --add-dir {out_dir} "
        "--setting-sources user --strict-mcp-config"
    )
    # Triage roles need no tools at all.
    dclaude_notools_cmd: str = (
        'claude --print --tools "" --permission-prompts none '
        "--setting-sources user --strict-mcp-config"
    )
    # codex: its own sandbox, writes limited to cwd + {out_dir}; project
    # execpolicy .rules ignored.
    codex_cmd: str = (
        "codex exec --sandbox workspace-write --add-dir {out_dir} --ignore-rules --skip-git-repo-check"
    )
    codex_notools_cmd: str = "codex exec --sandbox read-only --ignore-rules --skip-git-repo-check"
    # cline reads the prompt from stdin; it has no --print flag (that was a
    # copy of the dclaude invocation and made every generic-b agent exit 1).
    cline_cmd: str = "cline --auto-approve true"
    # OpenCode reads the prompt from stdin. The model id is provider/model,
    # so OpenRouter's Auto Router is "openrouter/openrouter/auto".
    # --standalone runs a private server per invocation: without it `opencode
    # run` attaches to the background service, which ignores this process's
    # OPENCODE_CONFIG_CONTENT (below).
    opencode_cmd: str = (
        "opencode run --standalone --model openrouter/openrouter/auto --auto"
    )
    # Exported as OPENCODE_CONFIG_CONTENT into every agent launch (merged over
    # the operator's own opencode config). The default denies the subagent
    # ("task") tool: reviewers spawning their own sub-agents re-read the same
    # PR context and were ~30% of all opencode tokens. Empty disables it.
    # It also denies shell and web access (permission keys verified against
    # `opencode debug config`: bash->shell, task->subagent are aliases).
    # "steps" caps agentic iterations per run (then a forced text-only
    # reply). It is an AgentConfig field in opencode's published schema
    # (https://opencode.ai/config.json) and the v2.0.30 binary reads it
    # (`steps ?? maxSteps`); `agent` is the deprecated spelling of `agents`,
    # both are set so either version honours it. `opencode run` drives the
    # "build" agent.
    opencode_config_content: str = (
        '{"permission":{"task":"deny","subagent":"deny","bash":"deny",'
        '"shell":"deny","webfetch":"deny","websearch":"deny","browser":"deny"},'
        '"agent":{"build":{"steps":150}},"agents":{"build":{"steps":150}}}'
    )
    # Same, for the triage roles: no tools of any kind.
    opencode_config_content_notools: str = (
        '{"permission":{"*":"deny","task":"deny","subagent":"deny",'
        '"bash":"deny","shell":"deny","webfetch":"deny","websearch":"deny",'
        '"browser":"deny","edit":"deny","write":"deny","patch":"deny",'
        '"read":"deny","grep":"deny","glob":"deny","list":"deny",'
        '"external_directory":"deny"},'
        '"agent":{"build":{"steps":5}},"agents":{"build":{"steps":5}}}'
    )

    # Extra agent commands as a JSON object, e.g.
    #   AGENT_COMMANDS={"gemini": "gemini --approval-mode yolo"}
    # Keys may also shadow a built-in, so the same CLI can be repointed at a
    # different binary/flags without touching the code. A value may also be an
    # object declaring the vendor whose account the command drives:
    #   AGENT_COMMANDS={"opencode-grok": {"command":
    #       "opencode run --model openrouter/x-ai/grok-4.7 --auto",
    #       "vendor": "xai"}}
    # The vendor keys per-agent cooldowns and MIN_SWARM_VENDORS counting.
    agent_commands: dict[str, AgentCommand] = {}

    # --- role fallback lists -------------------------------------------------
    # Each role takes an ORDERED list of agents (built-ins or AGENT_COMMANDS
    # keys). The first candidate that is usable (binary present, vendor not
    # cooling down) runs the role; on an infrastructure failure — an agent
    # rate/session limit, an auth error, or a missing binary — the role fails
    # over to the next candidate. Ordinary failures do NOT fail over: a PR
    # that breaks one model must not burn every other vendor's quota in turn.
    perspective_agents: Annotated[list[str], NoDecode] = ["dclaude"]
    generic_a_agents: Annotated[list[str], NoDecode] = ["codex"]
    generic_b_agents: Annotated[list[str], NoDecode] = ["opencode"]
    manager_agents: Annotated[list[str], NoDecode] = []  # empty -> [manager_agent]
    security_triage_agents: Annotated[list[str], NoDecode] = ["dclaude"]
    issue_triage_agents: Annotated[list[str], NoDecode] = ["dclaude"]

    # A review must draw on findings from at least this many distinct vendors
    # before the manager synthesizes it. A swarm that cannot reach the
    # minimum (every non-primary candidate is capped/absent) is deferred
    # instead of posting a single-vendor review. Agents that produced only a
    # stub don't count; the manager never counts (it summarizes, not reviews).
    min_swarm_vendors: int = 2

    # Agents authenticate through their own CLI login. An ANTHROPIC_API_KEY in
    # the inherited environment silently takes precedence over that login, so
    # a stale key 401s every agent. We unset it in each runner by default; set
    # this true only if you deliberately drive the agents by API key.
    agent_inherit_api_key: bool = False

    # --- agent hardening -------------------------------------------------
    # "off" or "bwrap". bwrap wraps every agent launch in bubblewrap: PR
    # checkout read-only, one writable output dir, tmpfs HOME, private /tmp,
    # new PID namespace. The network stays SHARED (plain bwrap cannot filter
    # it). Verify with `atlas-watcher sandbox-check` before turning it on.
    agent_sandbox: str = "off"
    # Extra read-only binds for EVERY sandboxed agent (e.g. the node install
    # that a node-script CLI needs). Machine-specific: set it in
    # config.local.env. Per-agent binds live on AgentCommand / the built-in
    # defaults above.
    agent_sandbox_binds: Annotated[list[str], NoDecode] = []
    # Every agent starts under `env -i` plus these variables (when set) plus
    # the agent's own AgentCommand.env names. Applied in both launch paths,
    # after any profile sourcing, whether or not the sandbox is on.
    agent_env_allowlist: Annotated[list[str], NoDecode] = [
        "PATH", "HOME", "LANG", "LC_ALL", "TERM", "USER", "LOGNAME", "SHELL",
        "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy",
        "https_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
    ]
    # Fixed variables set for every agent (not inherited). The opencode
    # switches stop it loading project config and ~/.claude compat files.
    agent_fixed_env: dict[str, str] = {
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    }
    # Remove agent-config files/dirs from the PR checkout (any depth) after the
    # diff/context is built, so a PR cannot write into the reviewers'
    # instruction channel. `.git` is never touched.
    strip_agent_config: bool = True
    agent_config_paths: Annotated[list[str], NoDecode] = [
        "AGENTS.md", "AGENT.md", "Agents.md", "CLAUDE.md", "Claude.md",
        "CLAUDE.local.md", "GEMINI.md", ".claude", ".mcp.json", "opencode.json",
        "opencode.jsonc", ".opencode", ".codex", ".grok", ".clinerules",
        ".cline", ".cursor", ".cursorrules", ".windsurfrules",
        "copilot-instructions.md",
    ]

    agent_timeout_secs: int = 1800
    # After AGENT_TIMEOUT_SECS the agent gets SIGTERM; if it (or a child)
    # ignores that, SIGKILL follows this many seconds later (`timeout -k`).
    agent_kill_grace_secs: int = 30
    # Timeouts for every harness `gh` call and every `git` call (fetch/clone
    # included). A timeout is a transient infrastructure error: the item is
    # deferred, not failed. Keep git's generous: a first clone can be large.
    gh_timeout_secs: int = 120
    git_timeout_secs: int = 600
    poll_interval_secs: int = 900  # 15 min by default — matches the cron cadence

    # Housekeeping: delete runtime debris (transcripts, runners, sentinels,
    # generated prompts, *.signed, *.rerun-bak) older than prune_days from
    # FINISHED items. `scan` runs it at the end of a pass only if
    # prune_after_scan is true. Off by default.
    prune_after_scan: bool = False
    prune_days: int = 14

    # Max attempts per (repo, kind, number, key) before the watcher gives up.
    # Each failure is appended to the ledger as a "failed" row; once the count
    # hits this cap the item is skipped until the key changes (new PR commit /
    # new issue comment) or the "failed" rows are removed from the ledger.
    max_retries: int = 3

    # Cap the diff size we feed agents so prompts stay tractable.
    diff_context_max_bytes: int = 200_000
    # Git glob pathspecs whose diff TEXT is left out of the prompt context
    # (lockfiles, minified/generated output, snapshots, vendored/build dirs).
    # Only the prompt is trimmed: diff.patch in the audit folder stays
    # complete, the "Files changed" list still names these files, and the
    # context lists what was omitted. Not a security control: the files are
    # still in the checkout and still attacker-controlled. Empty disables.
    diff_exclude_paths: Annotated[list[str], NoDecode] = [
        "**/package-lock.json", "**/npm-shrinkwrap.json", "**/yarn.lock",
        "**/pnpm-lock.yaml", "**/bun.lockb", "**/uv.lock", "**/poetry.lock",
        "**/Pipfile.lock", "**/Cargo.lock", "**/go.sum", "**/Gemfile.lock",
        "**/composer.lock", "**/*.min.js", "**/*.min.css", "**/*.map",
        "**/__snapshots__/**", "**/*.snap", "**/node_modules/**",
        "**/vendor/**", "**/dist/**", "**/.next/**",
    ]

    # --- cost reduction: skipped slots ---------------------------------------
    # The nine review SLOTS are fixed, but a slot may be SKIPPED with a
    # harness-written marker instead of launching an agent: (a) a perspective
    # that cannot apply to this PR (PERSPECTIVE_GATING) and (b) the slots a
    # re-review of an already-reviewed PR does not need (INCREMENTAL_REVIEW).
    # See planning.py. Anything ambiguous runs.
    perspective_gating: bool = True
    # `ux` is skipped when NO changed file matches one of these globs. Broad on
    # purpose (any JS/TS, API-surface and template path counts): a match only
    # means "ux runs". A glob without a slash matches the basename at any
    # depth; `**` crosses directories; matching is case-insensitive.
    gating_ui_paths: Annotated[list[str], NoDecode] = [
        "*.tsx", "*.jsx", "*.vue", "*.svelte", "*.astro", "*.css", "*.scss",
        "*.sass", "*.less", "*.html", "*.htm", "*.ejs", "*.hbs", "*.jinja",
        "*.jinja2", "*.j2", "*.erb", "*.twig", "*.svg", "*.png", "*.jpg",
        "*.jpeg", "*.gif", "*.webp", "*.ico",
        "*.js", "*.ts", "*.mjs", "*.cjs",
        "*.proto", "*.graphql", "*.gql", "openapi*", "swagger*",
        "**/frontend/**", "**/front-end/**", "**/client/**", "**/ui/**",
        "**/web/**", "**/webapp/**", "**/www/**", "**/public/**",
        "**/static/**", "**/assets/**", "**/templates/**", "**/views/**",
        "**/components/**", "**/pages/**", "**/styles/**", "**/layouts/**",
        "**/api/**", "**/routes/**", "**/routers/**", "**/endpoints/**",
    ]
    # A PR whose every changed file matches one of these is "docs-only": only
    # evidence, generic-a and generic-b run. `docs/**` is deliberately NOT a
    # default (docs trees hold conf.py, scripts and package manifests); only
    # prose and images under it count.
    gating_docs_paths: Annotated[list[str], NoDecode] = [
        "*.md", "*.mdx", "*.rst", "*.adoc", "LICENSE*", "COPYING*",
        "CHANGELOG*", "NEWS*", "AUTHORS*", "CONTRIBUTORS*",
        "changelog.d/**", "changes/**", "newsfragments/**", ".changeset/**",
        "docs/**/*.png", "docs/**/*.jpg", "docs/**/*.jpeg", "docs/**/*.gif",
        "docs/**/*.svg", "docs/**/*.webp",
    ]
    # Re-review of a PR already reviewed at an earlier head SHA: review only
    # the change since that commit with the INCREMENTAL_PERSPECTIVES slots.
    incremental_review: bool = True
    incremental_max_bytes: int = 40_000
    # After this many consecutive incremental reviews the next one is full.
    incremental_max_streak: int = 3
    incremental_perspectives: Annotated[list[str], NoDecode] = [
        "correctness", "security", "evidence", "generic-a"]

    # Agent rate/session limits are account-wide, not per item. When an agent
    # reports one the watcher sets a global cooldown and skips whole passes
    # until it expires, instead of launching swarms that are certain to fail.
    # The reset time named by the agent is honored when it parses; otherwise
    # the pause backs off exponentially (base * 2^(consecutive-1)), capped.
    # Because cron may fire every 15 min, these are the only backstop against a
    # tight retry loop while the account is capped.
    agent_limit_backoff_secs: int = 3600
    agent_limit_backoff_max_secs: int = 21_600
    # Ceiling on a reset time the agent *stated* (and we parsed). Longer than
    # the backoff cap so a weekly limit is waited out in one pause instead of
    # relaunching a doomed swarm every few hours.
    agent_limit_reset_max_secs: int = 691_200

    # PR push debounce: a PR head SHA is reviewed only once the watcher has
    # observed it unchanged for this many seconds (authors push several
    # commits in a row). 0 disables. Measured by the watcher's own clock, not
    # commit dates.
    pr_debounce_secs: int = 1200

    # Per-item retry backoff. An item that failed is not retried until
    # base * 2^(failures-1) seconds have elapsed, capped. Failure kinds that
    # are not the item's fault (a rate limit) are recorded as "deferred" and
    # do not consume this budget at all.
    retry_backoff_base_secs: int = 900
    retry_backoff_max_secs: int = 86_400
    # Per-item backoff for ``deferred`` rows (infrastructure pauses). Short cap:
    # a deferral should self-heal once a vendor cooldown lifts.
    deferred_backoff_base_secs: int = 900
    deferred_backoff_max_secs: int = 7_200

    # Security triage thresholds. Risk levels are ordered low < medium < high < critical.
    # If the verdict is at or above security_block_above the swarm/triage is skipped
    # and no upstream comment is posted. If at or above security_warn_above, the
    # comment is posted with a neutral "this content tripped a content-safety check"
    # banner prepended. Set to "critical" to disable the warn/block behavior
    # respectively; set both to "low" for maximum sensitivity.
    security_block_above: str = "high"
    security_warn_above: str = "medium"
    security_timeout_secs: int = 600
    # Cap on UTF-8 BYTES of upstream text shown to the triage model (the
    # heuristics always see the whole text). The verdict records truncation.
    security_text_max_bytes: int = 100_000

    # Direct (tool-less) triage. A classifier needs no tools, so when this is
    # on AND the key is present in the harness environment, the security and
    # issue triage run as one chat-completions request instead of a full
    # agent CLI. Off by default: the operator opts in by also exporting the
    # key. direct_triage_key_env holds the NAME of the environment variable,
    # never the key. 401/403 fall back to the agent-CLI path; 402/429 set a
    # cooldown on direct_triage_vendor and defer the item.
    direct_triage: bool = False
    direct_triage_url: str = "https://openrouter.ai/api/v1/chat/completions"
    direct_triage_model: str = "deepseek/deepseek-v4.1-flash"
    direct_triage_key_env: str = "OPENROUTER_API_KEY"
    direct_triage_vendor: str = "openrouter"

    # Token/cost telemetry (usage.py). USAGE_CAPTURE launches agents whose CLI
    # supports it in a structured output mode and records their usage in the
    # item's usage.json / metadata.json ran.usage (stdout is unwrapped back to
    # plain text first). USAGE_OPENROUTER reads the cumulative spend of the
    # OpenRouter key named by direct_triage_key_env before/after each item.
    usage_capture: bool = True
    usage_openrouter: bool = True
    openrouter_key_url: str = "https://openrouter.ai/api/v1/key"

    # Optional operator notification (ntfy-style: POST a plain-text line).
    # Empty = off. Used when an item is security-blocked, which is otherwise
    # silent. The message carries repo/kind/number/tier only.
    notify_url: str = ""
    # Operator alerts (health.py) go through notify_url and are rate-limited:
    # the same alert is not re-sent within alert_interval_secs. A pass that
    # produced only failures counts toward alert_failed_passes consecutive
    # such passes before one alert. An item deferred more than
    # stuck_deferred_count times in a row is listed as stuck by `status`.
    alert_interval_secs: int = 21_600
    alert_failed_passes: int = 3
    stuck_deferred_count: int = 10
    # `gh pr/issue list --limit`. A list that comes back this long may be
    # truncated; the pass summary says so (raise it for busier repos).
    list_limit: int = 200
    # How long a process waits for another one using the same repo clone
    # (e.g. a manual `pr N` during a pass) before giving up with a clear error.
    repo_lock_wait_secs: int = 30

    # Require corroboration before a *block*. With this on, a lone ambiguous
    # heuristic (one quoted jailbreak phrase, a stray zero-width char) is
    # capped at "warn" — the review still runs, with the banner — unless the
    # heuristic is decisive (bidi overrides, repeated prose directives), a
    # second heuristic family agrees, or the model independently reaches the
    # warn tier. Set false to restore the old "any single signal blocks"
    # behaviour.
    security_require_corroboration: bool = True

    # Repos whose PRs/issues skip security triage entirely (no agent, no
    # heuristics, no banner, never blocked). Comma-separated fnmatch globs
    # over "owner/name", e.g. "myorg/*". Empty (the default) means triage
    # runs on every repo. Only exempt repos whose authors you trust — e.g.
    # private repos where every contributor is you. List them in
    # config.local.env, never config.env (editing rule 14).
    security_exempt_repos: Annotated[list[str], NoDecode] = []

    # Web UI (`atlas-watcher ui`) as seen by the `mcp` subcommand and by a
    # framing parent. UI_PUBLIC_URL is where the MCP server tells a chat app
    # to load the UI (keep it loopback: the UI has no login).
    # UI_FRAME_ANCESTORS: comma-separated origins (scheme://host[:port]) that
    # may frame the UI; empty = nobody may (X-Frame-Options DENY).
    ui_public_url: str = "http://127.0.0.1:8787"
    ui_frame_ancestors: Annotated[list[str], NoDecode] = []

    @field_validator("agent_env_allowlist", "agent_config_paths",
                     "agent_sandbox_binds", "diff_exclude_paths",
                     "gating_ui_paths", "gating_docs_paths",
                     "incremental_perspectives", mode="before")
    @classmethod
    def _parse_csv(cls, v):
        if isinstance(v, str):
            return [r.strip() for r in v.split(",") if r.strip()]
        return v

    @field_validator("repos", "security_exempt_repos", "ui_frame_ancestors",
                     mode="before")
    @classmethod
    def _parse_repos(cls, v):
        if isinstance(v, str):
            return [r.strip() for r in v.split(",") if r.strip()]
        return v

    @field_validator("agent_commands", mode="before")
    @classmethod
    def _parse_agent_commands_values(cls, v):
        return _parse_agent_commands(v)

    @field_validator(
        "perspective_agents", "generic_a_agents", "generic_b_agents",
        "manager_agents", "security_triage_agents", "issue_triage_agents",
        mode="before",
    )
    @classmethod
    def _parse_agent_lists(cls, v):
        if isinstance(v, str):
            return [a.strip() for a in v.split(",") if a.strip()]
        return v

    @model_validator(mode="after")
    def _check_agents(self):
        known = set(AGENT_COMMAND_FIELDS) | set(self.agent_commands)
        if self.manager_agent not in known:
            raise ValueError(
                f"MANAGER_AGENT={self.manager_agent!r} is not a known agent; "
                f"use one of {', '.join(sorted(known))} or add it to "
                f"AGENT_COMMANDS"
            )
        # MANAGER_AGENTS supersedes MANAGER_AGENT; an empty list means "use
        # the old single setting" so existing configs keep working.
        if not self.manager_agents:
            self.manager_agents = [self.manager_agent]
        lists = {
            "PERSPECTIVE_AGENTS": self.perspective_agents,
            "GENERIC_A_AGENTS": self.generic_a_agents,
            "GENERIC_B_AGENTS": self.generic_b_agents,
            "MANAGER_AGENTS": self.manager_agents,
            "SECURITY_TRIAGE_AGENTS": self.security_triage_agents,
            "ISSUE_TRIAGE_AGENTS": self.issue_triage_agents,
        }
        for name, agents in lists.items():
            unknown = [a for a in agents if a not in known]
            if unknown:
                raise ValueError(
                    f"{name} names unknown agent(s) {unknown}; use one of "
                    f"{', '.join(sorted(known))} or add them to AGENT_COMMANDS"
                )
        if self.agent_sandbox not in ("off", "bwrap"):
            raise ValueError("AGENT_SANDBOX must be 'off' or 'bwrap'")
        if self.min_swarm_vendors < 1:
            raise ValueError("MIN_SWARM_VENDORS must be >= 1")
        bad = [n for n in self.incremental_perspectives if n not in SLOT_NAMES]
        if bad or not self.incremental_perspectives:
            raise ValueError(
                f"INCREMENTAL_PERSPECTIVES must be a non-empty subset of "
                f"{', '.join(SLOT_NAMES)}; got {self.incremental_perspectives}")
        if self.incremental_max_streak < 1 or self.incremental_max_bytes < 1:
            raise ValueError("INCREMENTAL_MAX_STREAK and INCREMENTAL_MAX_BYTES "
                             "must be >= 1")
        # The swarm can only ever cover the vendors named by its role lists:
        # no run can reach MIN_SWARM_VENDORS distinct vendors if the union of
        # those lists' vendors is smaller. Reject that at load time rather
        # than deferring every item with a misleading "wait for capped
        # vendors" message — the lists are static, so waiting cannot fix
        # them. (Binary availability is checked later, per pass: a missing
        # CLI is a failover/live problem, not a config problem.)
        swarm_vendors: set[str] = set()
        for agent in (*self.perspective_agents, *self.generic_a_agents,
                      *self.generic_b_agents):
            spec = self.agent_commands.get(agent)
            if spec and spec.vendor:
                swarm_vendors.add(spec.vendor)
            elif agent in AGENT_VENDORS:
                swarm_vendors.add(AGENT_VENDORS[agent])
            else:
                # An agent registered in AGENT_COMMANDS without a vendor
                # statement is its own account (see agents.vendor_of).
                swarm_vendors.add(agent)
        if len(swarm_vendors) < self.min_swarm_vendors:
            raise ValueError(
                f"swarm role lists cover {len(swarm_vendors)} vendor(s) "
                f"{sorted(swarm_vendors)} but MIN_SWARM_VENDORS="
                f"{self.min_swarm_vendors}; add candidates on more vendors "
                f"to PERSPECTIVE_AGENTS/GENERIC_A_AGENTS/GENERIC_B_AGENTS or "
                f"lower MIN_SWARM_VENDORS"
            )
        return self

    def security_exempt(self, repo: str) -> bool:
        """True if ``repo`` matches a SECURITY_EXEMPT_REPOS glob."""
        return any(fnmatch.fnmatchcase(repo.lower(), pat.lower())
                   for pat in self.security_exempt_repos)

    @property
    def default_repo(self) -> str:
        if not self.repos:
            raise RuntimeError("no repos configured; set REPOS in config.env")
        return self.repos[0]


def load_secrets_file(path: str | None = None) -> list[str]:
    """Load ``KEY=VALUE`` lines from the operator's secrets file into the
    process environment, without overriding variables already set.

    cron does not source an interactive shell's rc, so a model credential
    exported only there (e.g. OPENROUTER_API_KEY) never reaches the harness.
    Agents receive credentials only by name through the env allowlist, so
    the harness must hold them. The file lives OUTSIDE the repo (default
    ``~/.config/atlas-watcher/secrets.env``; override with
    ``ATLAS_WATCHER_SECRETS``), should be mode 0600, and is never logged.
    Returns the NAMES that were loaded.
    """
    import os
    from pathlib import Path
    target = Path(path or os.environ.get("ATLAS_WATCHER_SECRETS")
                  or "~/.config/atlas-watcher/secrets.env").expanduser()
    loaded: list[str] = []
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return loaded
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.removeprefix("export ").strip()
        value = value.strip().strip("'\"")
        if name.isidentifier() and value and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


load_secrets_file()
settings = Settings()

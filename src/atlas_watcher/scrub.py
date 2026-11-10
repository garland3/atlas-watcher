"""Last-line defense: strip identity leaks from agent output before posting."""
from __future__ import annotations

import re

from .config import settings

# Single source of truth for what must never be named. Every entry is a term
# that prompts/identity.md and prompts/manager.md must list verbatim (a test
# enforces it). The scrubber below does NOT scrub every one of these as a bare
# word -- see the tiers -- but the prompts forbid all of them at the source,
# and this tuple is what keeps the three places in step.
FORBIDDEN_TERMS: tuple[str, ...] = (
    "claude", "anthropic", "codex", "openai", "gpt", "chatgpt", "cline",
    "opencode", "openrouter", "grok", "xai", "x.ai", "deepseek", "glm",
    "zhipu", "z.ai", "qwen", "gemini", "kimi", "moonshot", "minimax",
    "mistral", "hunyuan", "hy4", "tencent", "sonnet", "opus", "haiku",
    "llm", "language model", "large language model", "ai assistant",
    "as an ai", "i am an ai", "my training", "my knowledge cutoff",
)

# Tier 1: unambiguous vendor/product names, scrubbed as bare words.
_FORBIDDEN_WORDS = (
    r"claude",
    r"anthropic",
    r"codex",
    r"openai",
    r"gpt",
    r"chatgpt",
    r"cline",
    r"opencode",
    r"openrouter",
    r"deepseek",
    r"zhipu",
    r"hunyuan",
    r"qwen\d*",          # model ids: "qwen3.8" has no boundary after "qwen"
)

# Tier 2: words that double as ordinary vocabulary or established technical
# terms, so only identity-shaped forms are scrubbed (model ids, domains, org
# ids). A missed bare mention costs less than a mangled review; the prompts
# still forbid the bare words at the source.
#   grok    - English verb             xai     - "explainable AI"
#   glm     - generalized linear model
#   gemini  - zodiac sign / gemini:// protocol
#   kimi    - a given name             moonshot - "a moonshot project"
#   minimax - the game-tree algorithm  mistral  - a wind
#   tencent - a company reviewed code may legitimately mention
#   sonnet/opus/haiku - a poem form / a musical work / a poem form
_VER = r"\d+(?:\.\d+)*"
_SHAPED_WORDS = (
    rf"grok[-_.\s]?{_VER}",        # grok-4, grok 4.7, grok4
    r"x\.ai",
    r"\bx-ai\b",
    rf"glm[-_.\s]?{_VER}",
    r"\bz\.ai\b",
    r"\bz-ai\b",
    rf"gemini[-_.\s]?(?:{_VER}|pro|flash|ultra|nano)\b",
    r"\bgoogle/gemini",
    rf"kimi[-_.\s]?k?{_VER}",
    r"moonshot[-_.]?ai\b",
    rf"moonshot[-_.\s]?v?{_VER}",
    rf"minimax[-_.\s]?m?{_VER}",
    r"minimaxi?[-_.]?(?:ai|io)\b",
    r"mistral[-_.]?ai\b",
    rf"mistral[-_.\s]?(?:{_VER}|large|small|medium|nemo)\b",
    r"\btencent/[\w.-]*",             # before the bare hy pattern: longest first
    r"\btencent[-_.\s]hy(?:unyuan)?(?:[-_.\s]?\d+(?:\.\d+)*)?",
    rf"\bhy[-_]?{_VER}",           # hy4, hy-4.1
    rf"\b(?:sonnet|opus|haiku)[-_.\s]?{_VER}",
)
# Trailing "s?" catches plurals/org forms ("anthropics", "codexes" → "codex"
# already matches); \b handles possessives ("claude's") on its own.
_WORD_RE = re.compile(rf"\b({'|'.join(_FORBIDDEN_WORDS)})s?\b", re.IGNORECASE)
_SHAPED_RE = re.compile("|".join(_SHAPED_WORDS), re.IGNORECASE)
_PHRASE_RES = [
    (re.compile(r"\b(large language model|language model)\b", re.IGNORECASE),
     "automated reviewer"),
    (re.compile(r"\bas an ai\b", re.IGNORECASE),
     "as an automated reviewer"),
    (re.compile(r"\bi am an ai\b", re.IGNORECASE),
     "this is an automated review"),
    (re.compile(r"\bmy training data\b", re.IGNORECASE),
     "the available context"),
    (re.compile(r"\bmy knowledge cutoff\b", re.IGNORECASE),
     "the available context"),
]


# Dot-directory names in the *reviewed* codebase (`~/.claude/skills`,
# `.codex/config`, `foo/.cline/`) are not identity leaks — they are quoted
# upstream paths. Scrubbing them silently corrupts the review into something
# factually wrong ("Default roots include `~/.the reviewer/skills`"), which is
# worse than useless on a PR that is *about* those directories.
#
# The exemption is deliberately narrow: the token must be a dot-directory —
# preceded by "." which itself starts the path segment ("/", "~", or the start
# of the token). That covers real paths while still scrubbing vendor URLs
# ("https://claude.ai", "github.com/anthropics/claude-code") and model names
# ("claude-sonnet-4", "gpt-4"), where the term IS the identity leak.
_TOKEN_BREAK = set(" \t\n\r\"'`()[]{}<>,;:|")


def _is_dot_directory(text: str, start: int, end: int) -> bool:
    """True if the match at [start, end) is a dot-directory path segment."""
    if start == 0 or text[start - 1] != ".":
        return False
    # The "." must begin a path segment, not be a mid-token separator
    # (which would make this "claude.ai" or "foo.claude-3").
    before_dot = text[start - 2] if start >= 2 else ""
    if before_dot not in ("", "/", "~") and before_dot not in _TOKEN_BREAK:
        return False
    # Must be followed by a path separator or the end of the token, so
    # ".claude-sonnet" is still scrubbed.
    nxt = text[end] if end < len(text) else ""
    return nxt in ("", "/") or nxt in _TOKEN_BREAK


# --- Code spans and fences -------------------------------------------------
#
# Reviewed codebases legitimately contain these names as identifiers
# (`from openai import AsyncOpenAI`, `OPENAI_API_KEY`, `api.openai.com`);
# scrubbing them rewrote reviews into "from the reviewer import ...". But a
# leak can also hide in a code span, so the exemption inside code is narrow:
# a match is left alone only when it is part of the reviewed code's own
# vocabulary, i.e. one of
#   * a compound token: the match touches an identifier/path/URL character
#     (`AsyncOpenAI`, `openai.com`, `gpt-4`, `@anthropic-ai/sdk`),
#   * a string literal: directly wrapped in quotes (`which("claude")`),
#   * an import/dependency name: follows `import`, `from`, `require`,
#     `use`, `using`, `pip install`, `npm install`, ...
# A bare word standing on its own in a span or fence ("`claude` wrote this",
# "# I am claude") is still scrubbed. Residual risk, accepted: a model id such
# as `claude-sonnet-4` inside backticks survives, since it is indistinguishable
# from reviewed code that names a model; prose outside code stays scrubbed and
# the prompts forbid it at the source.
#
# Identifier-shaped matches OUTSIDE code are unchanged: the \b anchors mean
# camel/underscore compounds (`OPENAI_API_KEY`, `openai_client.py`,
# `AsyncOpenAI`) never match, while hyphen/dot/slash forms (`gpt-4`,
# `openai.com`) do, as before.
_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./@:\\"
)
_QUOTES = "\"'"
_CALL_AFTER = "("
_IMPORT_BEFORE_RE = re.compile(
    r"(?:\b(?:import|from|require|use|using|extern\s+crate|include)\s+|"
    r"\b(?:pip3?|uv|npm|pnpm|yarn|cargo|go|gem|apt(?:-get)?)\s+"
    r"(?:install|add|get|i)\s+(?:-\S+\s+)*)\S*$",
    re.IGNORECASE,
)


def _code_exempt(text: str, start: int, end: int) -> bool:
    """True if a match inside code is the reviewed code's own vocabulary."""
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    if before in _QUOTES and after in _QUOTES and before and after:
        return True
    if after and after in _CALL_AFTER:      # constructor/call: OpenAI(...)
        return True
    if before and before in _IDENT_CHARS:
        return True
    if after and after in _IDENT_CHARS:
        # Sentence punctuation is not a compound: '.' or ':' only count when
        # more identifier text follows.
        if after in ".:":
            return end + 1 < len(text) and text[end + 1] in _IDENT_CHARS
        return True
    line_start = text.rfind("\n", 0, start) + 1
    return bool(_IMPORT_BEFORE_RE.search(text[line_start:start]))


_FENCE_RE = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?"
    r"(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)",
    re.DOTALL | re.MULTILINE,
)
_SPAN_RE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<body>(?:(?!\n[ \t]*\n).)+?)(?<!`)(?P=ticks)(?!`)",
    re.DOTALL,
)


def _scrub_tokens(text: str, in_code: bool) -> str:
    def _replace(m: re.Match[str]) -> str:
        if _is_dot_directory(m.string, m.start(), m.end()):
            return m.group(0)
        if in_code and _code_exempt(m.string, m.start(), m.end()):
            return m.group(0)
        return "the reviewer"
    return _SHAPED_RE.sub(_replace, _WORD_RE.sub(_replace, text))


def _scrub_prose(text: str) -> str:
    """Scrub text containing no fences; inline code spans use the code rule."""
    out: list[str] = []
    pos = 0
    for m in _SPAN_RE.finditer(text):
        out.append(_scrub_tokens(text[pos:m.start()], False))
        ticks = m.group("ticks")
        out.append(ticks + _scrub_tokens(m.group("body"), True) + ticks)
        pos = m.end()
    out.append(_scrub_tokens(text[pos:], False))
    return "".join(out)


def scrub_identity(text: str) -> str:
    """Return text with forbidden identity tokens neutralized.

    Dot-directory paths quoted from the reviewed codebase are left intact —
    see :func:`_is_dot_directory`. Identifier-shaped matches inside code
    spans and fenced blocks are left intact — see :func:`_code_exempt`.
    """
    out: list[str] = []
    pos = 0
    for m in _FENCE_RE.finditer(text):
        out.append(_scrub_prose(text[pos:m.start()]))
        out.append(_scrub_tokens(m.group(0), True))
        pos = m.end()
    out.append(_scrub_prose(text[pos:]))
    result = "".join(out)
    for pattern, replacement in _PHRASE_RES:
        result = pattern.sub(replacement, result)
    return result


def signature_text() -> str:
    """The signature line :func:`sign_comment` appends to every post."""
    return f"_Posted automatically by **{settings.bot_name}**_"


def sign_comment(body: str) -> str:
    """Append the bot signature."""
    return f"{body.rstrip()}\n\n---\n{signature_text()}\n"

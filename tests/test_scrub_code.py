"""Scrubber: code spans/fences, identifier shapes, new vendors, single source."""
import re
from pathlib import Path

import pytest

from atlas_watcher.scrub import FORBIDDEN_TERMS, scrub_identity

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


@pytest.mark.parametrize("code", [
    "`from openai import AsyncOpenAI`",
    "`import anthropic`",
    "`OPENAI_API_KEY`",
    "`pip install openai`",
    "`client = OpenAI(base_url=\"https://api.openai.com/v1\")`",
    "`model=\"gpt-4\"`",
    "`npm i @anthropic-ai/sdk`",
    "`shutil.which(\"claude\")`",
    "`openai_client.py`",
])
def test_identifiers_in_code_spans_survive(code):
    assert scrub_identity(code) == code


def test_identifiers_in_fenced_blocks_survive():
    for fence in ("```", "~~~"):
        text = (f"Imports:\n{fence}python\nfrom openai import AsyncOpenAI\n"
                f"key = os.environ[\"OPENAI_API_KEY\"]\nurl = 'api.openai.com'\n"
                f"{fence}\nDone.")
        assert scrub_identity(text) == text


def test_self_reference_inside_code_is_still_scrubbed():
    assert "claude" not in scrub_identity("This was written by `claude`.").lower()
    out = scrub_identity("```\n# I am claude and I reviewed this\n```")
    assert "claude" not in out.lower()
    assert "codex" not in scrub_identity("`codex` produced this review").lower()


def test_prose_outside_code_still_scrubbed_next_to_code():
    out = scrub_identity("Uses `from openai import X` but openai wrote this.")
    assert "`from openai import X`" in out
    assert "but the reviewer wrote this" in out


def test_unclosed_fence_treated_as_code_to_end():
    text = "```python\nfrom openai import AsyncOpenAI\n"
    assert scrub_identity(text) == text


def test_identifier_shapes_outside_code_current_behavior():
    # Underscore/camel compounds have no word boundary, so they never match.
    for ident in ("OPENAI_API_KEY", "openai_client.py", "AsyncOpenAI",
                  "ANTHROPIC_API_KEY"):
        assert scrub_identity(f"see {ident} here") == f"see {ident} here"
    # Hyphen/dot forms outside code are scrubbed (the term is the leak).
    assert "gpt" not in scrub_identity("call gpt-4 here").lower()
    assert "openai" not in scrub_identity("https://api.openai.com").lower()


@pytest.mark.parametrize("leak", [
    "gemini-2.5-pro", "Gemini 3 Pro", "google/gemini-flash", "kimi-k2",
    "Kimi K2.5", "moonshotai/kimi-k2", "moonshot-v1", "MiniMax-M2", "minimax.io",
    "mistral-large", "Mistral 7", "mistralai/x", "mistral.ai", "hy4",
    "hunyuan-a13b", "Hunyuan", "tencent/hy4", "tencent-hy4", "sonnet-5",
    "Opus 5.5", "haiku-4", "claude-sonnet-4",
])
def test_new_vendor_and_tier_forms_scrubbed(leak):
    out = scrub_identity(f"model {leak} reviewed it")
    assert "the reviewer" in out
    low = out.lower()
    for term in ("gemini", "kimi", "moonshot", "minimax", "mistral",
                 "hunyuan", "sonnet", "opus", "haiku", "tencent", "hy4"):
        assert term not in low, (leak, out)
    assert not re.search(r"the reviewer[.\d]", out), out  # version consumed


@pytest.mark.parametrize("text", [
    "Write a sonnet, then an opus for the haiku contest.",
    "The Gemini protocol serves gemini:// capsules.",
    "A mistral wind blew; a moonshot project; Kimi is a name.",
    "The minimax algorithm prunes with alpha-beta.",
    "Tencent Cloud COS is supported by the storage adapter.",
])
def test_ordinary_uses_of_ambiguous_words_survive(text):
    assert scrub_identity(text) == text


@pytest.mark.parametrize("prompt", ["identity.md", "manager.md"])
def test_prompts_list_every_forbidden_term(prompt):
    text = (PROMPTS / prompt).read_text(encoding="utf-8").lower()
    missing = [t for t in FORBIDDEN_TERMS if f"`{t}`" not in text]
    assert not missing, f"{prompt} does not list: {missing}"

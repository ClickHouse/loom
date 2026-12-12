"""The coding-session prompt's USER CORRECTIONS section, the coverage sweep's copy of the
schema that leaves it out, and the fake model's answer to it. CH-free."""

from __future__ import annotations

import json

import pytest

from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app.extract.prompts import _build_extraction_user_prompt
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_RETRY_ADDENDUM,
    _CODING_SESSION_SYSTEM_PROMPT,
    USER_CORRECTIONS_BANNER,
)

PROMPT = _CODING_SESSION_SYSTEM_PROMPT


def test_section_after_output_schema() -> None:
    schema = PROMPT.index("\nOUTPUT SCHEMA\n")
    section = PROMPT.index(USER_CORRECTIONS_BANNER)
    assert schema < PROMPT.index("The example's fact in this schema:") < section
    assert PROMPT.count(USER_CORRECTIONS_BANNER) == 1
    body = PROMPT[section:]
    for field in (
        '"turn"',
        '"subject"',
        '"claim"',
        '"instruction"',
        '"contradicts"',
        '"stated_by"',
    ):
        assert field in body
    words = " ".join(body.split())
    assert 'starts with "loom:"' in words and "run the tests first" in words
    # A refusal that says what is right is a correction; a bare one is not.
    assert "plainly implies what is right" in words and '("no", "skip that", "not now")' in words


def test_prompt_ends_with_two_key_answer() -> None:
    tail = PROMPT.rstrip().splitlines()[-4:]
    assert '{"facts": [], "user_corrections": []}' in " ".join(tail)
    assert tail[-1] == "user corrected nothing. No markdown. No commentary. Only the JSON object."
    # The example item parses as the JSON the parser reads.
    example = next(line for line in PROMPT.splitlines() if line.startswith('{"turn": 1'))
    assert json.loads(example)["subject"] == "package_manager"


def test_retry_addendum_names_both_keys() -> None:
    assert '"facts": []' in _CODING_SESSION_RETRY_ADDENDUM
    assert '"user_corrections": []' in _CODING_SESSION_RETRY_ADDENDUM


def test_sweep_prompt_has_no_user_corrections() -> None:
    sweep = slim_sweep_system_prompt(PROMPT, "")
    assert "user_corrections" not in sweep and "USER CORRECTIONS" not in sweep


def test_sweep_schema_differs_only_in_two_lines() -> None:
    """The sweep copies the OUTPUT SCHEMA up to the section: its fact schema is the coding
    prompt's, whose only change is the two lines that now say "facts" is one key."""
    sweep = slim_sweep_system_prompt(PROMPT, "")
    start = PROMPT.rfind("=" * 62, 0, PROMPT.index("\nOUTPUT SCHEMA\n"))
    schema = PROMPT[start : PROMPT.index(USER_CORRECTIONS_BANNER)].rstrip()
    assert schema in sweep
    assert 'Return exactly one JSON object. Its "facts" key is a list of objects:' in schema
    assert '"facts": [] is the right value for a session that established nothing' in schema


def test_prompt_size_budget() -> None:
    # Most captures hold nothing to keep: this prompt is what their call costs.
    assert len(PROMPT) < 12_000
    assert len(PROMPT[PROMPT.index(USER_CORRECTIONS_BANNER) :]) < 1_600


@pytest.fixture
def no_customer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _named() -> None:
        return None

    monkeypatch.setattr(customer, "require", _named)


async def test_fake_llm_reports_correction(no_customer: None) -> None:
    turns = [
        {"role": "assistant", "content": "I'll install it with npm."},
        {"role": "user", "content": "no, use pnpm not npm"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "run the tests first"},
        {"role": "assistant", "content": "We could also pin every dependency."},
        {"role": "user", "content": "no, not now"},
    ]
    user = _build_extraction_user_prompt(turns, "2026-11-20", None)
    reply = json.loads((await FakeLLMClient().complete(PROMPT, user)).text)
    # A bare refusal says nothing about what is right: no correction.
    (item,) = reply["user_corrections"]
    assert item["turn"] == 1 and item["subject"] == "use_pnpm_not"
    assert item["instruction"] == "use pnpm not npm"
    # The conversation prompt asks for no corrections, so the fake reports none.
    other = json.loads(
        (await FakeLLMClient().complete("evidence-bound memory extractor", user)).text
    )
    assert "user_corrections" not in other


async def test_fake_llm_names_contradicted_memory(no_customer: None) -> None:
    # The fake names the first shown memory that shares a long word with the correction,
    # reading past the fence markers and the scope mark.
    turns = [
        {"role": "assistant", "content": "Deploying with the fabric script."},
        {"role": "user", "content": "no, the fabric script is gone; deploy with make release"},
    ]
    shown = [
        {"memory_key": "log_rotation", "value": "Logs rotate daily"},
        {"memory_key": "deploy_command", "value": "Deploy with the fabric script", "scope": "s|x"},
    ]
    user = _build_extraction_user_prompt(turns, "2026-11-20", shown)
    (item,) = json.loads((await FakeLLMClient().complete(PROMPT, user)).text)["user_corrections"]
    assert item["contradicts"] == 1
    bare = _build_extraction_user_prompt(turns, "2026-11-20", shown[:1])
    (item,) = json.loads((await FakeLLMClient().complete(PROMPT, bare)).text)["user_corrections"]
    assert item["contradicts"] is None

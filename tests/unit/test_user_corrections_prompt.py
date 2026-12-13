"""The USER CORRECTIONS section: sent only to a capture that counts user corrections, after
the coding-session prompt, which every other capture gets alone; the coverage sweep's copy
of the prompt leaves it out; and the fake model's answer to it. CH-free."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app.extract import extract_from_messages
from server.memory.app.extract.extract import _extraction_system_prompt
from server.memory.app.extract.prompts import _build_extraction_user_prompt, _retry_addendum
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_FIX_PROMPT,
    _CODING_SESSION_RETRY_ADDENDUM,
    _CODING_SESSION_SYSTEM_PROMPT,
    USER_CORRECTIONS_RETRY,
    USER_CORRECTIONS_SECTION,
)
from tests.unit.llm_fake import ScriptedLLM

SECTION = USER_CORRECTIONS_SECTION
PROMPT = _CODING_SESSION_SYSTEM_PROMPT + SECTION


def _system(ask: bool, *, fix_record: bool = False, custom: str = "") -> str:
    return _extraction_system_prompt(
        False,
        existing_memories=[{"memory_key": "k0", "value": "Use npm."}],
        namespace_categories=[{"name": "tooling", "description": "build tools"}],
        custom_instructions=custom,
        coding_session=True,
        fix_record=fix_record,
        ask_user_corrections=ask,
    )


@pytest.mark.parametrize("fix_record", [False, True])
def test_only_a_counting_capture_is_asked(fix_record: bool) -> None:
    """Any other capture is sent the coding-session prompt as it is, byte for byte; a
    counting one gets the same prompt with the section right after it, and the same tail
    (fence note, categories, instructions) after that."""
    coding = _CODING_SESSION_FIX_PROMPT if fix_record else _CODING_SESSION_SYSTEM_PROMPT
    plain = _system(False, fix_record=fix_record, custom="X")
    asked = _system(True, fix_record=fix_record, custom="X")
    assert plain.startswith(coding)
    for text in ("user_corrections", "USER CORRECTIONS"):
        assert text not in plain
    assert asked == coding + SECTION + plain[len(coding) :]
    assert _retry_addendum(True) == _CODING_SESSION_RETRY_ADDENDUM
    assert _retry_addendum(True, True) == _CODING_SESSION_RETRY_ADDENDUM + USER_CORRECTIONS_RETRY
    # A conversation capture has no such section to ask for.
    assert SECTION not in _extraction_system_prompt(
        False,
        existing_memories=None,
        namespace_categories=None,
        custom_instructions="",
        ask_user_corrections=True,
    )


async def test_extractor_sends_the_section_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = ScriptedLLM(['{"facts": [], "user_corrections": []}'], repeat_last=True)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    turns = [{"role": "user", "content": "Use pnpm here."}]
    for ask in (False, True):
        result = await extract_from_messages(
            turns,
            operator_policy="",
            judge=False,
            coding_session=True,
            ask_user_corrections=ask,
        )
        assert result.user_corrections == []
    plain, asked = (c.system for c in llm.calls)
    assert asked == plain + SECTION


def test_section_states_facts_are_unchanged() -> None:
    words = " ".join(SECTION.split())
    assert 'It changes nothing about "facts"' in words
    assert "the stage, decision and hedge rules included" in words
    for field in ('"turn"', '"subject"', '"claim"', '"instruction"', '"contradicts"'):
        assert field in SECTION
    assert '"stated_by"' in SECTION
    assert 'starts with "loom:"' in words and "run the tests first" in words
    # A refusal that says what is right is a correction; a bare one is not.
    assert "plainly implies what is right" in words and '("no", "skip that", "not now")' in words
    # The example item parses as the JSON the parser reads.
    example = next(line for line in SECTION.splitlines() if line.startswith('{"turn": 1'))
    assert json.loads(example)["subject"] == "package_manager"
    assert words.endswith(
        'Every answer has both keys: "user_corrections" is [] when no turn corrects you.'
    )


def test_sweep_keeps_everything_but_the_section() -> None:
    """The sweep is sent the prompt it would get without the section: the schema up to the
    end, the fence note, the categories and the caller's instructions included."""
    asked = _system(True, custom="X")
    sweep = slim_sweep_system_prompt(asked, "")
    assert sweep == slim_sweep_system_prompt(_system(False, custom="X"), "")
    assert "ADDITIONAL CALLER INSTRUCTIONS" in sweep and "USER CORRECTIONS" not in sweep
    assert "user_corrections" not in sweep


def test_prompt_size_budget() -> None:
    # The section is what a counting capture's call costs beyond any other capture's.
    assert len(SECTION) < 1_400
    assert len(PROMPT) < 11_500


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
    # A capture not asked for corrections gets none from the fake.
    other = json.loads((await FakeLLMClient().complete(_CODING_SESSION_SYSTEM_PROMPT, user)).text)
    assert "user_corrections" not in other


async def test_fake_llm_names_contradicted_memory(no_customer: None) -> None:
    # The fake names the first shown memory that shares a long word with the correction,
    # reading past the fence markers and the scope mark.
    turns = [
        {"role": "assistant", "content": "Deploying with the fabric script."},
        {"role": "user", "content": "no, the fabric script is gone; deploy with make release"},
    ]
    shown: list[dict[str, Any]] = [
        {"memory_key": "log_rotation", "value": "Logs rotate daily"},
        {"memory_key": "deploy_command", "value": "Deploy with the fabric script", "scope": "s|x"},
    ]
    user = _build_extraction_user_prompt(turns, "2026-11-20", shown)
    (item,) = json.loads((await FakeLLMClient().complete(PROMPT, user)).text)["user_corrections"]
    assert item["contradicts"] == 1
    bare = _build_extraction_user_prompt(turns, "2026-11-20", shown[:1])
    (item,) = json.loads((await FakeLLMClient().complete(PROMPT, bare)).text)["user_corrections"]
    assert item["contradicts"] is None

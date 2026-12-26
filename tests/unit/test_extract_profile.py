"""Write-time extraction density profiles: validation, settings default, and prompt wiring."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app.extract import extract_from_messages
from server.memory.app.extract.handler import _extract_request_pins
from server.memory.app.extract.prompts import _extraction_base_prompt, _resolve_extract_profile
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_SYSTEM_PROMPT,
    _EXTRACTION_SYSTEM_PROMPT,
    extraction_profile_block,
)
from server.settings import settings


class _Capture:
    provider = "scripted"
    model = "scripted-model"

    def __init__(self) -> None:
        self.systems: list[str] = []

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, object] | None = None,
    ) -> LLMResult:
        self.systems.append(system)
        return LLMResult(
            text='{"facts": []}',
            tokens_in=1,
            tokens_out=1,
            provider=self.provider,
            model=self.model,
        )


def _input(extract_profile: object = None) -> MemorySetFromMessagesInput:
    kwargs: dict[str, object] = {
        "org": "test-org",
        "namespace": "test-ns",
        "agent": "coder",
        "messages": [{"role": "user", "content": "We run migrations before deploy."}],
    }
    if extract_profile is not None:
        kwargs["extract_profile"] = extract_profile
    return MemorySetFromMessagesInput(**kwargs)  # type: ignore[arg-type]


def test_input_validation_accepts_valid_profiles_and_rejects_unknown() -> None:
    assert _input().extract_profile is None
    for profile in ("balanced", "quality", "compact"):
        assert _input(profile).extract_profile == profile
    with pytest.raises(ValidationError):
        _input("ultra")


def test_settings_default_and_override_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.memory_extract_profile == "balanced"
    assert _resolve_extract_profile(None) == "balanced"
    assert _resolve_extract_profile("compact") == "compact"
    monkeypatch.setattr(settings, "memory_extract_profile", "quality")
    assert _resolve_extract_profile(None) == "quality"
    assert _resolve_extract_profile("compact") == "compact"


def test_profile_blocks_balanced_quality_and_compact_proportional() -> None:
    assert extraction_profile_block("balanced", input_chars=600) == ""

    quality = extraction_profile_block("quality", input_chars=600)
    assert "EXTRACTION DENSITY PROFILE: QUALITY" in quality
    assert "multi-hop" in quality.lower()
    assert "temporal" in quality.lower()

    short_compact = extraction_profile_block("compact", input_chars=120)
    long_compact = extraction_profile_block("compact", input_chars=6000)
    assert "EXTRACTION DENSITY PROFILE: COMPACT" in short_compact
    assert "~20-word segment" in short_compact
    assert "~1000-word segment" in long_compact
    for term in ("constraints", "negations", "relational triples", "temporal qualifiers"):
        assert term in long_compact.lower()


def test_extraction_base_prompt_wires_profile_for_standard_and_coding_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_capture_structured_answers", False)
    assert _extraction_base_prompt(False, extract_profile="balanced") == _EXTRACTION_SYSTEM_PROMPT
    assert (
        _extraction_base_prompt(False, coding_session=True, extract_profile="balanced")
        == _CODING_SESSION_SYSTEM_PROMPT
    )

    quality_std = _extraction_base_prompt(False, extract_profile="quality", input_chars=300)
    compact_std = _extraction_base_prompt(False, extract_profile="compact", input_chars=300)
    assert "EXTRACTION DENSITY PROFILE: QUALITY" in quality_std
    assert "EXTRACTION DENSITY PROFILE: COMPACT" in compact_std

    compact_code = _extraction_base_prompt(
        False, coding_session=True, extract_profile="compact", input_chars=300
    )
    assert compact_code.startswith(_CODING_SESSION_SYSTEM_PROMPT)
    assert "EXTRACTION DENSITY PROFILE: COMPACT" in compact_code


def test_request_pins_forward_extract_profile() -> None:
    assert _extract_request_pins(_input())["extract_profile"] is None
    assert _extract_request_pins(_input("compact"))["extract_profile"] == "compact"


@pytest.mark.asyncio
async def test_extract_from_messages_uses_setting_default_and_per_call_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Capture()
    monkeypatch.setattr("server.memory.app.extract.client.get_llm_client", lambda: client)
    monkeypatch.setattr(settings, "memory_extract_profile", "compact")
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": "We run migrations before every deploy."}
    ]

    await extract_from_messages(msgs, judge=False, compact_prompt=False, operator_policy="")
    assert "EXTRACTION DENSITY PROFILE: COMPACT" in client.systems[-1]

    await extract_from_messages(
        msgs,
        judge=False,
        compact_prompt=False,
        operator_policy="",
        extract_profile="quality",
    )
    assert "EXTRACTION DENSITY PROFILE: QUALITY" in client.systems[-1]
    assert "EXTRACTION DENSITY PROFILE: COMPACT" not in client.systems[-1]

    await extract_from_messages(
        msgs,
        judge=False,
        compact_prompt=False,
        operator_policy="",
        extract_profile="balanced",
    )
    assert "EXTRACTION DENSITY PROFILE:" not in client.systems[-1]

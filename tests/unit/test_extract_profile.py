"""Write-time extraction density profiles: validation, settings default, and prompt wiring."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.identity.domain.ontology_offer import OfferedType
from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app.extract import extract_from_messages
from server.memory.app.extract.extract import _extraction_system_prompt
from server.memory.app.extract.handler import _extract_request_pins
from server.memory.app.extract.prompts import (
    _extraction_base_prompt,
    _resolve_extract_profile,
    entity_types_block,
)
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.domain.extraction_policy import with_policy
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_SYSTEM_PROMPT,
    _EXTRACTION_SYSTEM_PROMPT,
    ExtractProfile,
    extraction_profile_block,
)
from server.memory.domain.prompt_fence import FENCE_NOTE
from server.settings import settings


class _Capture:
    provider = "scripted"
    model = "scripted-model"

    def __init__(self, responses: list[str] | None = None) -> None:
        self.systems: list[str] = []
        self._responses = list(responses or [])

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, object] | None = None,
    ) -> LLMResult:
        self.systems.append(system)
        text = self._responses.pop(0) if self._responses else '{"facts": []}'
        return LLMResult(
            text=text,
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
    assert _extraction_base_prompt(False, profile_block="") == _EXTRACTION_SYSTEM_PROMPT
    assert (
        _extraction_base_prompt(False, coding_session=True, profile_block="")
        == _CODING_SESSION_SYSTEM_PROMPT
    )

    quality_std = _extraction_base_prompt(
        False, profile_block=extraction_profile_block("quality", input_chars=300)
    )
    compact_std = _extraction_base_prompt(
        False, profile_block=extraction_profile_block("compact", input_chars=300)
    )
    assert "EXTRACTION DENSITY PROFILE: QUALITY" in quality_std
    assert "EXTRACTION DENSITY PROFILE: COMPACT" in compact_std

    compact_code = _extraction_base_prompt(
        False,
        coding_session=True,
        profile_block=extraction_profile_block("compact", input_chars=300),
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


def test_slim_sweep_prompt_preserves_profile_block_once_and_orders_sections() -> None:
    compact_block = extraction_profile_block("compact", input_chars=600)
    types_block = entity_types_block(
        [OfferedType(name="service", description="A deployed service", aliases=(), parent="")], []
    )

    # Full and compact-examples standard prompts keep profile once, drop examples,
    # keep profile before types_block, and avoid extra blank lines.
    for use_compact in (False, True):
        base = _extraction_system_prompt(
            use_compact,
            existing_memories=None,
            namespace_categories=None,
            custom_instructions="caller note",
            types_block=types_block,
            profile_block=compact_block,
        )
        slim = slim_sweep_system_prompt(base, types_block, profile_block=compact_block)
        assert slim.count(compact_block) == 1
        assert "EXAMPLE 37" not in slim
        assert "caller note" not in slim
        assert slim.index("SECOND READING:") < slim.index(compact_block) < slim.index(types_block)
        assert slim.endswith(types_block)
        assert "\n\n\n" not in slim[slim.index("SECOND READING:") :]

        with_op = with_policy(slim, "Never store secrets.")
        assert with_op.index(compact_block) < with_op.index("OPERATOR EXTRACTION POLICY")

    # Balanced leaves the sweep prompt unchanged.
    balanced_base = _extraction_system_prompt(
        False,
        existing_memories=None,
        namespace_categories=None,
        custom_instructions="",
        profile_block="",
    )
    assert "EXTRACTION DENSITY PROFILE:" not in slim_sweep_system_prompt(
        balanced_base, "", profile_block=extraction_profile_block("balanced", input_chars=600)
    )

    # Fallback without OUTPUT SCHEMA never duplicates an existing profile block,
    # and includes it once when absent.
    fallback_with = "plain prompt\n\n" + compact_block
    assert (
        slim_sweep_system_prompt(fallback_with, "", profile_block=compact_block).count(
            compact_block
        )
        == 1
    )
    assert (
        slim_sweep_system_prompt("plain prompt", "", profile_block=compact_block).count(
            compact_block
        )
        == 1
    )


@pytest.mark.asyncio
async def test_coverage_sweep_and_retries_keep_extract_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = "Never store passwords."
    dense_msgs: list[dict[str, object]] = [
        {
            "role": "user",
            "content": (
                "Team ownership list:\n"
                "1. Alice owns the billing service and invoicing pipeline.\n"
                "2. Bob leads checkout flows and payment retries.\n"
                "3. Carol owns search indexing and relevance tuning.\n"
                "4. Dave maintains authentication tokens and sessions.\n"
                "5. Eve runs production deployments and rollback checks.\n"
                "6. Frank handles telemetry pipelines and dashboards.\n"
                "7. Grace reviews database migrations and schema changes.\n"
                "8. Heidi manages alerting policies and paging rotations.\n"
                "9. Ivan builds client SDKs and wire code generators.\n"
                "10. Judy tunes ClickHouse queries and table sorting keys.\n"
                "11. Mallory writes developer guides and API references.\n"
                "12. Nia audits security headers and tenant isolation."
            ),
        },
        {
            "role": "assistant",
            "content": "Noted the team responsibilities for the upcoming quarter.",
        },
    ]
    fact_json = (
        '{"facts": [{"key": "alice_role", "value": "Alice works on billing.", '
        '"source_message_indices": [0]}]}'
    )

    # Statement-dense auto-gate: sweep runs with coverage_sweep=None.
    client = _Capture(responses=[fact_json, '{"facts": []}'])
    monkeypatch.setattr("server.memory.app.extract.client.get_llm_client", lambda: client)
    monkeypatch.setattr(settings, "memory_extract_profile", "compact")
    await extract_from_messages(
        dense_msgs,
        judge=False,
        compact_prompt=False,
        coverage_sweep=None,
        operator_policy=policy,
    )
    assert len(client.systems) == 2
    for sys_prompt in client.systems:
        assert "EXTRACTION DENSITY PROFILE: COMPACT" in sys_prompt
        assert sys_prompt.index("EXTRACTION DENSITY PROFILE: COMPACT") < sys_prompt.index(
            "OPERATOR EXTRACTION POLICY"
        )
    assert "SECOND READING:" in client.systems[1]
    assert client.systems[1].count("EXTRACTION DENSITY PROFILE: COMPACT") == 1

    # Explicit sweep with quality profile keeps quality on both passes.
    q_client = _Capture(responses=[fact_json, '{"facts": []}'])
    monkeypatch.setattr("server.memory.app.extract.client.get_llm_client", lambda: q_client)
    await extract_from_messages(
        dense_msgs,
        judge=False,
        compact_prompt=False,
        coverage_sweep=True,
        operator_policy=policy,
        extract_profile="quality",
    )
    assert len(q_client.systems) == 2
    assert all("EXTRACTION DENSITY PROFILE: QUALITY" in s for s in q_client.systems)

    # Balanced override of a compact default keeps profile block out of both
    # first pass and sweep.
    monkeypatch.setattr(settings, "memory_extract_profile", "compact")
    b_client = _Capture(responses=[fact_json, '{"facts": []}'])
    monkeypatch.setattr("server.memory.app.extract.client.get_llm_client", lambda: b_client)
    await extract_from_messages(
        dense_msgs,
        judge=False,
        compact_prompt=False,
        coverage_sweep=True,
        operator_policy=policy,
        extract_profile="balanced",
    )
    assert len(b_client.systems) == 2
    assert "SECOND READING:" in b_client.systems[1]
    assert all("EXTRACTION DENSITY PROFILE:" not in s for s in b_client.systems)

    # Parse retry and zero-fact retry both preserve the active profile.
    retry_client = _Capture(responses=["not json", '{"facts": []}', '{"facts": []}'])
    monkeypatch.setattr("server.memory.app.extract.client.get_llm_client", lambda: retry_client)
    await extract_from_messages(
        [{"role": "user", "content": "We always run schema migrations before deploy."}],
        judge=False,
        compact_prompt=False,
        coverage_sweep=False,
        operator_policy=policy,
        extract_profile="compact",
    )
    assert len(retry_client.systems) == 3
    assert all("EXTRACTION DENSITY PROFILE: COMPACT" in s for s in retry_client.systems)


def test_deferred_extraction_queue_preserves_extract_profile() -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.app import extraction_queue

    req = _input("compact")
    payload, _, _ = extraction_queue.payload_for(
        req, scope=ReadFilters(scope="namespace", user_id=None, session_id=None)
    )
    rebuilt = extraction_queue.rebuild_input({"payload": payload})
    assert rebuilt.extract_profile == "compact"
    assert rebuilt.defer is False


@pytest.mark.parametrize("profile", ["compact", "quality"])
def test_coding_sweep_keeps_the_namespace_and_caller_instructions(profile: ExtractProfile) -> None:
    block = extraction_profile_block(profile, input_chars=600)
    base = _extraction_system_prompt(
        False,
        existing_memories=[{"memory_key": "k0", "value": "Existing fact."}],
        namespace_categories=[{"name": "release_policy", "description": "Release dates"}],
        custom_instructions="EXAMPLE: Only store release dates.",
        coding_session=True,
        profile_block=block,
    )
    slim = slim_sweep_system_prompt(base, "", profile_block=block)
    assert slim.count(block) == 1
    assert FENCE_NOTE in slim
    assert "release_policy" in slim
    assert "Only store release dates." in slim


@pytest.mark.parametrize("defer", [False, True])
def test_a_typed_record_cannot_silently_drop_a_profile(defer: bool) -> None:
    record = {
        **_input().model_dump(),
        "memory_key": "r",
        "record_schema": {"summary": "string"},
        "defer": defer,
    }
    assert MemorySetFromMessagesInput.model_validate(record).extract_profile is None
    with pytest.raises(ValidationError, match="extract_profile does not apply to record_schema"):
        MemorySetFromMessagesInput.model_validate({**record, "extract_profile": "compact"})

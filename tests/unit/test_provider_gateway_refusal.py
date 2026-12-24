"""A dashboard configuration the gateway check refuses applies nothing, and
what replaces it takes over the hold it keeps, through the real save, reset
and refresh paths over one store of configuration rows."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from server.core.model_work_gate import ModelWorkGate
from server.insights.api.models_provider_setup import (
    ProviderResetInput,
    ProviderSetupInput,
    ProviderValidation,
)
from server.insights.app import provider_activation as activation
from server.insights.app import provider_reset as reset
from server.insights.app import provider_runtime as runtime
from server.observability.problems import HealthState, collect_problems

# The parent a root configuration row names.
_ROOT = str(UUID(int=0))
_ENV = ("openai", "text-embedding-3-large", 3072, "", False)


def _setup(provider: str = "compatible", base_url: str = "https://gateway.example/v1") -> Any:
    model = "gemini-embedding-001" if provider == "gemini" else "text-embedding-3-small"
    embedding: dict[str, Any] = {"provider": provider, "model": model, "dimensions": 3072}
    if provider == "compatible":
        embedding["base_url"] = base_url
    return ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "openai", "model": "gpt-6-luna"},
            "embedding": embedding,
            "keys": {"openai": "k"},
        }
    )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The configuration rows, newest first, shared by save, reset and the
    runtime, with the runtime's settings behind a gateway at gateway.example
    and the environment embedding with OpenAI at 3072."""
    s = runtime.settings.model_copy(deep=True)
    s.inference_gateway_required = True
    s.inference_gateway_hosts = "gateway.example"
    s.openai_base_url = "https://gateway.example/v1"
    s.anthropic_base_url = "https://gateway.example"
    s.embedding_provider, s.embedding_model, s.embedding_dim = (
        "openai",
        "text-embedding-3-large",
        3072,
    )
    s.embedding_base_url, s.embedding_send_dimensions = "", False
    for module in (runtime, activation):
        monkeypatch.setattr(module, "settings", s)
    rows: list[dict[str, Any]] = []
    envelopes: dict[str, ProviderSetupInput] = {}

    async def configurations() -> list[dict[str, Any]]:
        return list(rows)

    async def write_configuration(row: dict[str, Any]) -> None:
        rows.insert(0, dict(row))

    def seal(setup: ProviderSetupInput, keys: Any) -> str:
        envelope = f"sealed-{len(envelopes)}"
        envelopes[envelope] = setup
        return envelope

    @asynccontextmanager
    async def lock() -> Any:
        yield None

    gate = ModelWorkGate()
    for module in (runtime, activation, reset):
        monkeypatch.setattr(module, "configurations", configurations)
        monkeypatch.setattr(module, "get_model_work_gate", lambda: gate, raising=False)
    for module in (activation, reset):
        monkeypatch.setattr(module, "write_configuration", write_configuration)
        monkeypatch.setattr(module, "configuration_lock", lock)
        monkeypatch.setattr(module, "rebuild_required", AsyncMock(return_value=True))
    open_envelope = Mock(side_effect=lambda envelope: envelopes[envelope])
    for module in (runtime, activation):
        monkeypatch.setattr(module, "open_configuration", open_envelope)
    monkeypatch.setattr(activation, "_open_active", open_envelope)
    monkeypatch.setattr(reset, "_open_active", open_envelope)
    monkeypatch.setattr(activation, "seal_configuration", seal)
    monkeypatch.setattr(
        activation,
        "validate_providers",
        AsyncMock(return_value=ProviderValidation(ready=True, checks=[])),
    )
    monkeypatch.setattr(activation, "provider_for", lambda _: "openai")
    monkeypatch.setattr(runtime, "_applied_version", "")
    monkeypatch.setattr(runtime, "_environment_settings", None)
    monkeypatch.setattr(runtime, "_maintenance_config_id", None)
    monkeypatch.setattr(runtime, "_refused", None)
    monkeypatch.setattr(runtime, "_refusal_logged", "")
    monkeypatch.setattr(runtime, "_refresh_calibration", AsyncMock())
    monkeypatch.setattr(runtime, "environment_embedding", lambda: _ENV)
    monkeypatch.setattr(reset, "environment_embedding", lambda: _ENV)
    # The environment's embedder has its key here, or a reset to it is refused.
    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
    yield {"rows": rows, "envelopes": envelopes, "gate": gate, "settings": s}
    runtime.llm_client.reset()
    runtime.embedder.reset()


def _commit(
    store: dict[str, Any], setup: ProviderSetupInput, version: int = 100, parent: str = _ROOT
) -> str:
    """A configuration committed (by another replica) and stored, after `parent` (a root
    row names the nil id, as the store does)."""
    envelope = f"committed-{version}"
    store["envelopes"][envelope] = setup
    config_id = str(uuid4())
    store["rows"].insert(
        0,
        {
            "config_id": config_id,
            "state": "active",
            "version": version,
            "envelope": envelope,
            "parent_id": parent,
        },
    )
    return config_id


@pytest.mark.parametrize(
    "refused",
    [
        _setup("compatible", "https://myres.openai.azure.com/openai"),
        _setup("compatible", "https://192.0.2.5/v1"),
        _setup("gemini"),
    ],
)
@pytest.mark.asyncio
async def test_a_configuration_off_the_gateway_applies_nothing_and_holds_model_work(
    store: dict[str, Any], refused: ProviderSetupInput
) -> None:
    s = store["settings"]
    before = s.model_dump(include={"embedding_provider", "embedding_base_url", "llm_model"})
    config_id = _commit(store, refused)
    await runtime.load_active_configuration()
    assert s.model_dump(include={"embedding_provider", "embedding_base_url", "llm_model"}) == before
    assert store["gate"].closed and runtime._maintenance_config_id == config_id
    # answered, not retried
    assert store["gate"].refusal == runtime.refused_configuration(hosts=True)
    if refused.embedding.provider == "compatible":
        assert "the saved embedding base URL" in runtime.refused_configuration()
    else:
        assert "the saved Gemini embedder" in runtime.refused_configuration()
    state = HealthState(env={}, refused_configuration=runtime.refused_configuration())
    assert "model_configuration_refused" in {p.code for p in collect_problems(s, state)}


@pytest.mark.parametrize("refused", [True, False], ids=["refused-saved-key", "nothing-saved"])
@pytest.mark.asyncio
async def test_a_refused_configuration_lets_a_process_without_the_key_start(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """The environment's OpenAI embedder has its key only in the refused configuration,
    whose keys are not installed. Model work is held, so nothing embeds, and the process
    starts for the dashboard that saves a replacement; with nothing saved it refuses."""
    from server import boot
    from server.core.provider_keys import provider_key
    from server.embedding import embedder

    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setattr(boot.settings, "embedding_provider", "")
    monkeypatch.setattr(boot.settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(embedder.gateway, "keyless", lambda: False)
    if refused:
        _commit(store, _setup("compatible", "https://192.0.2.5/v1"))
    await runtime.load_active_configuration()
    assert provider_key("openai") == ""
    if refused:
        assert runtime.refused_configuration() and store["gate"].closed
        boot.require_embedder()
    else:
        with pytest.raises(embedder.EmbedderKeyMissing):
            boot.require_embedder()


@pytest.mark.asyncio
async def test_a_configuration_at_the_gateway_applies(store: dict[str, Any]) -> None:
    s = store["settings"]
    _commit(store, _setup("compatible", "https://gateway.example/v1"))
    for _ in range(2):  # the second refresh resumes once the first has drained
        await runtime.load_active_configuration()
    assert s.embedding_base_url == "https://gateway.example/v1"
    assert runtime.refused_configuration() == "" and not store["gate"].closed


@pytest.mark.asyncio
async def test_a_reset_needing_a_rebuild_takes_over_a_refusals_hold(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    assert store["gate"].closed
    result = await reset.reset_configuration(ProviderResetInput(expected_version="100"))
    assert result.state == "queued"
    await runtime.load_active_configuration()  # no "does not own admission"
    queued = store["rows"][0]
    assert queued["state"] == "queued" and queued["parent_id"].hex == refused.replace("-", "")
    assert runtime._maintenance_config_id == str(queued["config_id"])
    assert store["gate"].closed
    assert store["gate"].refusal == ""  # a rebuild now holds, retried as one

    from server.insights.app import provider_coordinator

    reached: list[bool] = []

    async def coordinate_once(_rows: Any) -> None:
        reached.append(True)
        raise asyncio.CancelledError  # one refresh is enough

    monkeypatch.setattr(provider_coordinator, "coordinate_once", coordinate_once)
    with pytest.raises(asyncio.CancelledError):
        await runtime.refresh_loop()
    assert reached == [True]  # the rebuild can start


@pytest.mark.asyncio
async def test_a_reset_with_nothing_to_rebuild_reopens_model_work(store: dict[str, Any]) -> None:
    _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    assert store["gate"].closed and runtime.refused_configuration()
    reset.rebuild_required.return_value = False
    result = await reset.reset_configuration(ProviderResetInput(expected_version="100"))
    assert result.state == "active" and store["rows"][0]["state"] == "environment"
    await runtime.load_active_configuration()
    assert not store["gate"].closed
    assert runtime.refused_configuration() == ""
    assert store["settings"].embedding_model == "text-embedding-3-large"


@pytest.mark.asyncio
async def test_a_save_needing_a_rebuild_takes_over_a_refusals_hold(store: dict[str, Any]) -> None:
    _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    accepted = _setup("compatible", "https://gateway.example/v1").model_copy(
        update={"expected_version": "100"}
    )
    result = await activation.save_configuration(accepted)
    assert result.state == "queued"
    await runtime.load_active_configuration()
    assert runtime._maintenance_config_id == result.config_id and store["gate"].closed
    assert store["gate"].refusal == ""


@pytest.mark.asyncio
async def test_a_save_off_the_gateway_is_refused_before_it_is_stored(store: dict[str, Any]) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await activation.save_configuration(_setup("compatible", "https://192.0.2.5/v1"))
    assert refused.value.status_code == 422 and store["rows"] == []


async def _reset_without_rebuild(store: dict[str, Any]) -> None:
    reset.rebuild_required.return_value = False
    version = str(store["rows"][0]["version"])
    result = await reset.reset_configuration(ProviderResetInput(expected_version=version))
    assert result.state == "active"
    await runtime.load_active_configuration()
    assert not store["gate"].closed and runtime._maintenance_config_id is None


@pytest.mark.asyncio
async def test_a_save_after_a_reset_that_ended_a_refusals_hold_queues_cleanly(
    store: dict[str, Any],
) -> None:
    _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    await _reset_without_rebuild(store)
    activation.rebuild_required.return_value = True
    version = str(store["rows"][0]["version"])
    accepted = _setup("compatible", "https://gateway.example/v1").model_copy(
        update={"expected_version": version}
    )
    result = await activation.save_configuration(accepted)
    assert result.state == "queued"
    await runtime.load_active_configuration()  # nothing stale to hand over
    assert runtime._maintenance_config_id == result.config_id and store["gate"].closed


@pytest.mark.asyncio
async def test_a_refusal_committed_while_another_transition_holds_then_replaced(
    store: dict[str, Any],
) -> None:
    runtime._hold_admission("m")  # a transition this process is draining for
    refused = _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    assert store["gate"].closed and runtime.refused_configuration()
    # Refused, not asked to retry a rebuild that never ends.
    assert store["gate"].refusal == runtime.refused_configuration()
    assert runtime._maintenance_config_id == refused
    accepted = _setup("compatible", "https://gateway.example/v1").model_copy(
        update={"expected_version": "100"}
    )
    result = await activation.save_configuration(accepted)
    await runtime.load_active_configuration()  # the queued save takes the hold from m
    assert result.state == "queued" and runtime._maintenance_config_id == result.config_id
    assert store["gate"].refusal == ""


@pytest.mark.asyncio
async def test_a_second_refusal_after_the_first_hold_ended_holds_again(
    store: dict[str, Any],
) -> None:
    _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    await _reset_without_rebuild(store)
    second = _commit(store, _setup("compatible", "https://192.0.2.5/v1"), version=10**20)
    await runtime.load_active_configuration()
    assert store["gate"].closed and runtime._maintenance_config_id == second


@pytest.mark.asyncio
async def test_a_restart_with_a_refusal_committed_and_its_replacement_queued(
    store: dict[str, Any],
) -> None:
    refused = _commit(store, _setup("gemini"))
    queued = str(uuid4())
    store["rows"].insert(
        0, {"config_id": queued, "parent_id": refused, "state": "queued", "version": 101}
    )
    await runtime.load_active_configuration()  # a fresh process: nothing held yet
    assert runtime._maintenance_config_id == queued and store["gate"].closed
    assert store["gate"].refusal == ""  # a rebuild in progress, retried as one


@pytest.mark.asyncio
async def test_a_drain_for_a_row_the_load_missed_raises_once_then_the_next_refresh_hands_over(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.insights.app import provider_barrier

    monkeypatch.setattr(provider_barrier, "get_model_work_gate", lambda: store["gate"])
    for name in ("flush_registered_buffers", "_server_side_settled"):
        monkeypatch.setattr(provider_barrier, name, AsyncMock(return_value=True))
    monkeypatch.setattr(provider_barrier, "drain_task_sets", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_barrier, "record_participant", AsyncMock())
    _commit(store, _setup("gemini"))
    await runtime.load_active_configuration()
    result = await reset.reset_configuration(ProviderResetInput(expected_version="100"))
    queued = UUID(result.config_id)
    # The same tick's coordinate_once sees the queued row before any load has.
    with pytest.raises(ValueError, match="does not own admission"):
        await provider_barrier.acknowledge_drain(queued)
    await runtime.load_active_configuration()  # the next tick hands the gate over
    assert runtime._maintenance_config_id == str(queued)
    assert await provider_barrier.acknowledge_drain(queued)


def _logged(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == logger]


def _local_llm() -> ProviderSetupInput:
    """A setup whose local model server is off the gateway, over plain HTTP: refused for
    its host until LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED lists it, then for the gateway."""
    return ProviderSetupInput.model_validate(
        {
            "llm": {
                "provider": "local",
                "model": "custom:small",
                "base_url": "http://models.example:11434",
            },
            "embedding": {
                "provider": "compatible",
                "model": "text-embedding-3-small",
                "base_url": "https://gateway.example/v1",
            },
        }
    )


_HOST_ALLOWED = '{"models.example": "a lab server"}'


def test_a_live_setting_that_changes_the_reason_logs_the_refusal_again(
    store: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Each refresh pass runs the gateway check again on the refused routes. One reason
    is logged once; a live setting that changes it (here the local model server's host
    allowed, so the refusal moves on to the gateway) logs the new reason once."""
    setup = _local_llm()
    caplog.set_level(logging.ERROR, logger=runtime.log.name)
    assert runtime._refuse(setup, False, "c") and runtime._refuse(setup, False, "c")
    (first,) = _logged(caplog, runtime.log.name)
    assert first.endswith("list the local LLM host in LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED")
    store["settings"].model_endpoint_insecure_allowed = _HOST_ALLOWED
    assert runtime._refuse(setup, False, "c") and runtime._refuse(setup, False, "c")
    assert _logged(caplog, runtime.log.name) == [
        first,
        "saved model configuration not applied: LOOM_INFERENCE_GATEWAY_REQUIRED needs the "
        "saved local LLM base URL at a host in LOOM_INFERENCE_GATEWAY_HOSTS, not models.example",
    ]


@pytest.mark.parametrize("ended_by", ["reset", "accepted"])
@pytest.mark.asyncio
async def test_a_refusal_committed_again_after_its_end_is_logged_again(
    store: dict[str, Any], caplog: pytest.LogCaptureFixture, ended_by: str
) -> None:
    """Refresh passes over a refused configuration log its reason once, and the reason a
    live setting changes it to once. A reset to the environment, or a configuration the
    check accepts, ends the refusal, so the same configuration committed again logs its
    reason again. Fails when the reason this process last logged outlives what ended it,
    which leaves the second refusal unlogged."""
    caplog.set_level(logging.ERROR, logger=runtime.log.name)
    refused = _commit(store, _local_llm())
    for _ in range(2):
        await runtime.load_active_configuration()
    store["settings"].model_endpoint_insecure_allowed = _HOST_ALLOWED
    for _ in range(2):
        await runtime.load_active_configuration()
    first, second = _logged(caplog, runtime.log.name)
    assert first.endswith("list the local LLM host in LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED")
    assert second.endswith("in LOOM_INFERENCE_GATEWAY_HOSTS, not models.example")
    if ended_by == "reset":
        await _reset_without_rebuild(store)
    else:
        _commit(store, _setup("compatible", "https://gateway.example/v1"), 101, parent=refused)
        for _ in range(2):  # the second refresh resumes once the first has drained
            await runtime.load_active_configuration()
        assert runtime.refused_configuration() == "" and not store["gate"].closed
    assert _logged(caplog, runtime.log.name) == [first, second]
    _commit(store, _local_llm(), version=10**20)
    for _ in range(2):
        await runtime.load_active_configuration()
    assert _logged(caplog, runtime.log.name) == [first, second, second]
    assert store["gate"].closed and runtime.refused_configuration()


def test_the_boot_log_names_the_host_off_the_gateway(
    store: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """`/v1/health` names the host to a platform admin alone; the operator's log names it."""
    from server import boot

    assert runtime._refuse(_setup("compatible", "https://mirror.example/v1"), False, "c")
    caplog.set_level(logging.WARNING, logger=boot.__name__)
    boot.require_embedder()
    (line,) = _logged(caplog, boot.__name__)
    assert line.startswith("Embedder not checked") and line.endswith(", not mirror.example")
    assert "mirror.example" not in runtime.refused_configuration()

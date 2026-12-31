"""A main model without its key runs on the fake client, and says so; while the main
model has its key, the fake answers for no other model.

The OSS dev container boots keyless. `_build_llm_client` answers with
`FakeLLMClient` and logs one warning rather than raising at the first
extraction. That warning is the only sign that facts will not be extracted.
`provider_key_missing` is what `loom doctor` and the degraded banner read.
Both selectors (the default client and a stage's model override) share the
branch. On a server with a real main model, a fallback model without its key is
left out and a job's own model without its key refuses each call: an echo would
be stored as that model's answer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from server.core.errors import ProviderUnavailableError
from server.llm import client as llm_client
from server.llm.anthropic import AnthropicLLMClient
from server.llm.fake import FakeLLMClient, KeylessLLMClient
from server.llm.fallback import FallbackLLMClient
from server.settings import settings

KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


@pytest.fixture(autouse=True)
def _fresh_client_cache() -> Iterator[None]:
    llm_client.reset()
    yield
    llm_client.reset()


@pytest.mark.parametrize("provider", sorted(KEYS))
def test_a_keyless_provider_builds_the_fake_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, provider: str
) -> None:
    monkeypatch.delenv(KEYS[provider], raising=False)
    caplog.set_level(logging.WARNING, logger="server.llm.client")
    built = llm_client._build_llm_client(provider, "m", fake_label="fake-echo-1", warn="no key")
    assert isinstance(built, FakeLLMClient) and built.model == "fake-echo-1"
    assert [r.getMessage() for r in caplog.records] == ["no key"]
    assert llm_client.provider_key_missing(provider) is True


@pytest.mark.parametrize("provider", ["fake", "unknown"])
def test_only_keyed_providers_can_miss_a_key(provider: str) -> None:
    assert llm_client.provider_key_missing(provider) is False


def test_an_unknown_provider_is_an_error_not_a_silent_fake() -> None:
    with pytest.raises(ValueError, match="unknown llm provider"):
        llm_client._build_llm_client("mystery", "m", fake_label="f", warn="w")


def test_the_default_client_is_the_fake_under_the_resolved_provider(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    caplog.set_level(logging.WARNING, logger="server.llm.client")
    built = llm_client.get_llm_client()
    assert isinstance(built, FakeLLMClient) and built.model == "fake-echo-1"
    assert "LOOM_LLM_PROVIDER=openai but its API key is not set" in caplog.text
    assert llm_client.get_llm_client() is built, "the choice is made once per process"


def test_a_stage_override_on_a_keyless_provider_is_a_labelled_fake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    built = llm_client.get_llm_client_for_model("claude-haiku-4-5")
    assert isinstance(built, FakeLLMClient)
    # The label names the model the stage asked for, so a trace shows what did not run.
    assert built.model == "fake-echo-1[claude-haiku-4-5]"


def test_a_fallback_model_wraps_the_keyless_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "llm_fallback_model", "fake-echo-2")
    built = llm_client.get_llm_client()
    assert isinstance(built, FallbackLLMClient)
    assert isinstance(built.primary, FakeLLMClient)
    assert isinstance(built.secondary, FakeLLMClient) and built.secondary.model == "fake-echo-2"


@pytest.fixture
def keyed_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """An Anthropic main model with its key, on a server with no OpenAI key."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "claude-sonnet-5-5")
    monkeypatch.setattr(settings, "llm_fallback_model", "")


@pytest.mark.usefixtures("keyed_main")
@pytest.mark.parametrize("cached", [False, True])
def test_extraction_can_use_its_own_model(monkeypatch: pytest.MonkeyPatch, cached: bool) -> None:
    from server.memory.app.extract.client import _extractor_client

    main = llm_client.get_llm_client()
    updated = settings.model_copy(update={"memory_extract_model": "claude-haiku-4-5"})
    monkeypatch.setattr("server.settings.settings", updated)
    assert _extractor_client(llm_cache=cached).model == "claude-haiku-4-5"
    assert llm_client.get_llm_client() is main
    updated.memory_extract_model = ""
    assert _extractor_client(llm_cache=cached).model == main.model


@pytest.mark.usefixtures("keyed_main")
@pytest.mark.parametrize(
    ("fallback", "why"),
    [("gpt-6-luna", "OPENAI_API_KEY is not set"), ("fake-echo-1", "it is the fake model")],
)
def test_a_real_main_model_gets_no_fallback_the_fake_answers_for(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fallback: str, why: str
) -> None:
    monkeypatch.setattr(settings, "llm_fallback_model", fallback)
    caplog.set_level(logging.WARNING, logger="server.llm.client")
    built = llm_client.get_llm_client()
    assert isinstance(built, AnthropicLLMClient) and llm_client.get_llm_client() is built
    assert [r.getMessage() for r in caplog.records] == [
        f"LOOM_LLM_FALLBACK_MODEL={fallback} is left out for the model claude-sonnet-5-5: {why}"
    ]


@pytest.mark.usefixtures("keyed_main")
async def test_a_jobs_own_model_without_its_key_refuses_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "llm_fallback_model", "claude-haiku-4-5")
    caplog.set_level(logging.WARNING, logger="server.llm.client")
    built = llm_client.get_llm_client_for_model("gpt-5")
    # A fake by type and provider, so the jobs that skip the fake skip it.
    assert isinstance(built, FakeLLMClient) and built.provider == "fake"
    assert built.model == "gpt-5"
    with pytest.raises(llm_client.LLMKeyMissing) as refused:
        await built.complete("system", "user", max_tokens=8, temperature=0.0)
    assert (refused.value.code, refused.value.status_code) == ("PROVIDER_REFUSED", 503)
    assert refused.value.to_detail() == {
        "code": "PROVIDER_REFUSED",
        "message": "the model gpt-5 needs OPENAI_API_KEY, which is not set; nothing was sent",
        "provider": "openai",
        "model": "gpt-5",
    }
    assert [r.getMessage() for r in caplog.records] == [
        "OPENAI_API_KEY is not set: calls to the model gpt-5 are refused"
    ]


@pytest.mark.usefixtures("keyed_main")
async def test_an_extraction_the_main_model_cannot_serve_fails_and_returns_no_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.extract import extract_from_messages

    async def down(*_a: object, **_k: object) -> None:
        raise ProviderUnavailableError("the provider did not answer")

    monkeypatch.setattr(settings, "llm_fallback_model", "gpt-6-luna")
    monkeypatch.setattr(AnthropicLLMClient, "complete", down)
    with pytest.raises(ProviderUnavailableError):
        await extract_from_messages(
            [{"role": "user", "content": "I think Terraform timed out on the VPC module."}],
            operator_policy="",
        )


@pytest.mark.usefixtures("keyed_main")
async def test_an_ask_runs_without_a_cheap_or_mid_tier_that_has_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask.handler import _ask_clients

    async def unspent(*_a: object, **_k: object) -> float:
        return 0.0

    monkeypatch.setattr("server.observability.budget.namespace_budget_ratio", unspent)
    ask = MemoryAskInput(
        org="o", namespace="n", query="explain", allow_synthesis=True, llm_cache=False
    )

    async def tiers(cheap: str, mid: str, strong: str = "") -> list[type]:
        monkeypatch.setattr(settings, "memory_ask_synth_model_cheap", cheap)
        monkeypatch.setattr(settings, "memory_ask_synth_model", strong)
        llm, llm_cheap, llm_mid, *_ = await _ask_clients(
            ask.model_copy(update={"mid_model": mid}), settings
        )
        return [type(c) for c in (llm, llm_cheap, llm_mid)]

    keyed, off = AnthropicLLMClient, type(None)
    assert await tiers("gpt-6-luna", "gpt-5") == [keyed, off, off]
    assert await tiers("claude-haiku-4-5", "claude-opus-5-5") == [keyed, keyed, keyed]
    # The strong tier has no other to answer for it: its call is refused.
    assert await tiers("claude-haiku-4-5", "", strong="gpt-5") == [KeylessLLMClient, keyed, off]

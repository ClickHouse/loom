"""The description writer never runs on the fake LLM client.

With `llm.provider = fake` (or a keyed provider whose key is absent, which falls
back to the fake client) the fake's echo would be stored as the chunk's `llm`
description and embedded. The ingest pass gives those chunks structural context
instead, and `loom code describe` refuses to start. Under LOOM_LLM_PROVIDER=none the
pass describes nothing either, and the CLI commands that only call a model (`describe`,
`warm`, a period digest write) refuse unless an LLM saved in Models & keys is in force."""

from __future__ import annotations

import argparse
import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import pass_stream
from server.code.app.index.pass_budget import CodeIngestResult
from server.llm import client as llm_client
from server.settings import settings


def _stream() -> pass_stream.CommitStream:
    cfg = SimpleNamespace(
        org="o", namespace="ns", path_prefixes=(), embed_reuse_from=None, git_dir="/nowhere"
    )
    return pass_stream.CommitStream(cfg, None, "head", "base", ["sha"], CodeIngestResult())


@pytest.fixture
def prepare_env(monkeypatch: pytest.MonkeyPatch) -> None:
    async def under_cap(*_a: Any) -> bool:
        return False

    async def no_denylist(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "code_context_description_enabled", True)
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", under_cap)
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", no_denylist)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: object())


def _no_client() -> Any:
    raise AssertionError("the description writer must not build a client")


async def test_a_fake_provider_describes_nothing(
    monkeypatch: pytest.MonkeyPatch, prepare_env: None
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(llm_client, "get_llm_client", _no_client)
    stream = _stream()
    ctx = await stream._prepare()
    assert ctx["describe"] is False
    assert ctx["llm"] is None
    assert stream.result.note == "describe skipped: the llm provider is fake"


async def test_a_keyed_provider_without_its_key_describes_nothing(
    monkeypatch: pytest.MonkeyPatch, prepare_env: None
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(llm_client, "provider_key_missing", lambda _p: True)
    monkeypatch.setattr(llm_client, "get_llm_client", _no_client)
    ctx = await _stream()._prepare()
    assert ctx["describe"] is False
    assert ctx["llm"] is None


async def test_a_real_provider_still_describes(
    monkeypatch: pytest.MonkeyPatch, prepare_env: None
) -> None:
    real = object()
    monkeypatch.setattr(llm_client, "llm_is_fake", lambda: False)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: real)
    ctx = await _stream()._prepare()
    assert ctx["describe"] is True
    assert ctx["llm"] is real


async def test_the_describe_cli_refuses_a_fake_provider(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli import code_maintenance

    async def no_connect(*_a: Any) -> None:
        raise AssertionError("refused before connecting")

    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(llm_client, "get_llm_client", _no_client)
    monkeypatch.setattr(code_maintenance, "connect_code_plane", no_connect)
    assert await code_maintenance._describe(argparse.Namespace()) == 2
    assert "fake llm" in capsys.readouterr().err


async def test_no_server_llm_describes_nothing(
    monkeypatch: pytest.MonkeyPatch, prepare_env: None
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(llm_client, "get_llm_client", _no_client)
    stream = _stream()
    ctx = await stream._prepare()
    assert (ctx["describe"], ctx["llm"]) == (False, None)
    assert stream.result.note == "describe skipped: LOOM_LLM_PROVIDER=none"


@pytest.mark.parametrize("command", ["_describe", "_warm"])
async def test_the_llm_commands_refuse_a_server_with_no_llm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    from server.cli import code_maintenance

    async def no_connect(*_a: Any) -> None:
        raise AssertionError("refused before connecting")

    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(code_maintenance, "connect_code_plane", no_connect)
    assert await getattr(code_maintenance, command)(argparse.Namespace(file="unread.txt")) == 2
    assert "LOOM_LLM_PROVIDER=none runs no server-side LLM job" in capsys.readouterr().err


@pytest.mark.parametrize("saved", ["", "openai"], ids=["environment", "saved-llm"])
def test_period_digests_refuse_a_write_with_no_llm_in_force(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], saved: str
) -> None:
    # The refusal reads the configuration the connected command applies: an LLM saved in
    # Models & keys over the environment's `none` writes the digests.
    from server.cli import maintenance
    from server.memory.app import period_digest

    written: list[Any] = []

    async def run(cfg: Any, *, ch: Any, dry_run: bool) -> Any:
        written.append((cfg.namespace_filter, dry_run))
        return period_digest.PeriodDigestResult(periods_written=1)

    def connected(go: Any, *, orgs: Any) -> int:
        if saved:  # what `model_command` applies before the command runs
            monkeypatch.setattr(settings, "llm_provider", saved)
        return asyncio.run(go(object()))

    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(period_digest, "run_period_digest", run)
    monkeypatch.setattr(maintenance, "run_connected", connected)
    args = argparse.Namespace(
        dry_run=False,
        sessions=5,
        max_identities=10,
        max_periods=20,
        org="o",
        namespace="n",
        rewrite=False,
    )
    rc = maintenance._cmd_period_digest(args)
    if saved:
        assert (rc, written) == (0, [("n", False)])
    else:
        assert (rc, written) == (2, [])
        assert "LOOM_LLM_PROVIDER=none runs no server-side LLM job" in capsys.readouterr().err

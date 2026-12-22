"""The app's credential: a bot's login or a token file read again when it changes, and
never one the host holds. Which failures before an answer are retried."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import jwt
import loom
import pytest
from conftest import eventually
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fake_loom import FakeLoom
from loom.errors import AuthInvalid, BackendUnavailable, LoomError
from loom_chat_app.config import LoomConfig
from loom_chat_app.loom_client import Asker, AskRequest, Final, LoomClient, LoomFailure
from pydantic import AnyHttpUrl


def request(key: str) -> AskRequest:
    return AskRequest("When are deploys frozen?", (), key, "", Asker("app"), {})


async def answer(client: LoomClient, key: str) -> Final:
    [final] = [event async for event in client.answer(request(key))]
    return final


def loom_config(fake_loom: FakeLoom, **credential: Any) -> LoomConfig:
    return LoomConfig.model_validate(
        {"url": fake_loom.url, "org": "acme", "namespace": "handbook", **credential}
    )


def rotate(token_file: Path, bearer: str) -> None:
    """Replace the token file in one step, as a renewing process does."""
    fresh = token_file.with_suffix(".new")
    fresh.write_text(bearer + "\n")
    os.replace(fresh, token_file)


@pytest.fixture(autouse=True)
def host_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Credentials the host holds, which the app must never send."""
    monkeypatch.setenv("LOOM_API_KEY", "host-key")
    monkeypatch.setenv("LOOM_CLIENT_ID", "host-bot")


async def test_a_bot_key_signs_in_and_its_token_is_the_bearer(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    key_file = tmp_path / "bot.pem"
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    client = LoomClient(loom_config(fake_loom, client_id="chat-bot", key_file=str(key_file)))
    try:
        await answer(client, "turn-1")
    finally:
        await client.close()
    assert fake_loom.bearers == ["Bearer bot-token-1"]
    [form] = fake_loom.token_forms
    assert (form["grant_type"], form["client_id"]) == ("client_credentials", "chat-bot")
    claims = jwt.decode(
        form["client_assertion"],
        key.public_key(),
        algorithms=["ES256"],
        audience=f"{fake_loom.url}/oauth/token",
    )
    assert claims["sub"] == "chat-bot"


async def test_a_rewritten_token_file_is_the_next_question_s_bearer(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1\n")
    client = LoomClient(loom_config(fake_loom, token_file=str(token)))
    try:
        await answer(client, "turn-1")
        rotate(token, "token-2")
        await answer(client, "turn-2")
    finally:
        await client.close()
    assert fake_loom.bearers == ["Bearer token-1", "Bearer token-2"]


async def test_an_agent_a_new_token_replaced_closes_after_its_last_stream(
    fake_loom: FakeLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[loom.Agent] = []
    close = loom.Agent.close

    async def recorded(agent: loom.Agent, failed: bool = False) -> None:
        closed.append(agent)
        await close(agent, failed)

    monkeypatch.setattr(loom.Agent, "close", recorded)
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(loom_config(fake_loom, token_file=str(token)))
    fake_loom.gate.clear()
    fake_loom.key_gate("turn-2").set()
    first = asyncio.create_task(answer(client, "turn-1"))
    await eventually(lambda: "turn-1" in fake_loom.open_keys())
    rotate(token, "token-2")
    await answer(client, "turn-2")
    assert closed == []  # the first stream still reads on the replaced agent
    fake_loom.key_gate("turn-1").set()
    await first
    assert len(closed) == 1
    await client.close()
    assert len(closed) == 2 and closed[0] is not closed[1]
    assert fake_loom.bearers == ["Bearer token-1", "Bearer token-2"]


@pytest.mark.parametrize("unusable", [b"", b"\xff\xfe"], ids=["empty", "not-utf-8"])
async def test_an_unusable_or_missing_token_file_sends_no_other_credential(
    fake_loom: FakeLoom, tmp_path: Path, unusable: bytes
) -> None:
    token = tmp_path / "token"
    token.write_bytes(unusable)
    client = LoomClient(loom_config(fake_loom, token_file=str(token)))
    try:
        with pytest.raises(LoomFailure) as refused:
            await answer(client, "turn-1")
        assert (refused.value.code, refused.value.retryable) == ("NO_TOKEN", True)
        assert fake_loom.requests == []
        rotate(token, "token-1")
        await answer(client, "turn-1")
        token.write_bytes(unusable)  # mid-rotation: the token in hand is kept
        await answer(client, "turn-2")
        token.unlink()  # removed mid-rotation
        await answer(client, "turn-3")
    finally:
        await client.close()
    assert fake_loom.bearers == ["Bearer token-1"] * 3


async def test_an_agent_the_sdk_refuses_to_build_fails_as_a_loom_failure(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    cfg = loom_config(fake_loom, token_file=str(token))
    # An address the loader refuses, set past it: the SDK refuses it with an `input` error.
    url = AnyHttpUrl("https://bot:pw@loom.example.com")
    client = LoomClient(cfg.model_copy(update={"url": url}))
    try:
        for key in ("turn-1", "turn-2"):  # each question, not only the first
            with pytest.raises(LoomFailure) as refused:
                await answer(client, key)
            assert refused.value.retryable is False
            cause = refused.value.__cause__
            assert isinstance(cause, LoomError) and cause.category == "input"
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (LoomError("the stream ended before completion"), True),
        (BackendUnavailable("cannot reach the server"), True),
        (AuthInvalid("the bot's key was refused"), False),  # the app's own credential
    ],
)
def test_a_failure_before_any_answer_is_retried_unless_the_credential_was_refused(
    error: LoomError, retryable: bool
) -> None:
    assert error.status == 0
    assert LoomFailure.of(error, request("turn-1")).retryable is retryable

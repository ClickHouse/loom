"""The app's credential: a bot's login or a token file read again when it changes, and
never one the host holds. Which agent an answer runs on, and the session protection
capsules the client keeps. Which failures before an answer's end are retried."""

from __future__ import annotations

import asyncio
import math
import shutil
from pathlib import Path
from typing import Any

import httpx
import jwt
import loom
import pytest
from conftest import Clock, eventually, rotate
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fake_loom import FakeLoom
from loom.errors import AuthInvalid, LoomError, Overloaded, from_response
from loom.session_protection import SessionProtection
from loom.transport import check_header_value, unreachable_error
from loom_chat_app import loom_client
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import (
    OVERLOADED_WAIT_S,
    Asker,
    AskRequest,
    Final,
    LoomClient,
    LoomFailure,
    Requeue,
    classify,
)

QUESTION = "When are deploys frozen?"


def request(key: str, bearer: str | None = None) -> AskRequest:
    asker = Asker("person", "ada@example.com") if bearer else Asker("app")
    return AskRequest(QUESTION, (), key, "", asker, {}, bearer)


async def answer(client: LoomClient, key: str, bearer: str | None = None) -> Final:
    """The answer's last event, which is its `Final`, after the progress steps; under a
    person's delegated token when `bearer` names one."""
    *_, final = [event async for event in client.answer(request(key, bearer))]
    assert isinstance(final, Final)
    return final


def app_config(fake_loom: FakeLoom, tmp_path: Path, **credential: Any) -> ChatAppConfig:
    """A config on the fake Loom with `credential` as the app's own, its session
    protection capsule under `tmp_path`."""
    capsule = str(tmp_path / "session-protection")
    return ChatAppConfig.model_validate(
        {
            "loom": {
                "url": fake_loom.url,
                "org": "acme",
                "namespace": "handbook",
                "session_protection_dir": capsule,
                **credential,
            },
            "platform": {"adapter": "testing"},
            "identity": {"email_domains": ["example.com"]},
        }
    )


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
    client = LoomClient(
        app_config(fake_loom, tmp_path, client_id="chat-bot", key_file=str(key_file))
    )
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
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        await answer(client, "turn-1")
        rotate(token, "token-2")
        await answer(client, "turn-2")
    finally:
        await client.close()
    assert fake_loom.bearers == ["Bearer token-1", "Bearer token-2"]


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> list[loom.Agent]:
    """Each agent closed during the test, in order."""
    seen: list[loom.Agent] = []
    close = loom.Agent.close

    async def recorded(agent: loom.Agent, failed: bool = False) -> None:
        seen.append(agent)
        await close(agent, failed)

    monkeypatch.setattr(loom.Agent, "close", recorded)
    return seen


def declares(agent: loom.Agent) -> bool:
    return agent.transport.session_protection is not None


async def test_an_agent_a_new_token_replaced_closes_after_its_last_stream(
    fake_loom: FakeLoom, tmp_path: Path, closed: list[loom.Agent]
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    fake_loom.gate.clear()
    fake_loom.key_gate("turn-2").set()
    first = asyncio.create_task(answer(client, "turn-1"))
    await eventually(lambda: "turn-1" in fake_loom.open_keys())
    rotate(token, "token-2")
    await answer(client, "turn-2")
    # The app's own agent on token-1 is closed; its declaring agent on token-1 still
    # streams turn-1, and turn-2's on token-2 stays for the next answer.
    assert [declares(a) for a in closed] == [False]
    fake_loom.key_gate("turn-1").set()
    await first
    assert [declares(a) for a in closed] == [False, True]
    await client.close()
    assert len(set(closed)) == 4
    assert fake_loom.bearers == ["Bearer token-1", "Bearer token-2"]


async def test_answers_share_the_app_s_declaring_agent_and_one_under_a_token_has_its_own(
    fake_loom: FakeLoom, tmp_path: Path, closed: list[loom.Agent]
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        await answer(client, "turn-1")
        await answer(client, "turn-2")
        assert closed == []
        # Under a person's token: an agent for each request, closed when its stream
        # ends, fails or is cancelled.
        await answer(client, "turn-3", bearer="delegated-1")
        fake_loom.errors[QUESTION] = (500, {"code": "INTERNAL", "message": "failed"})
        with pytest.raises(LoomFailure):
            await answer(client, "turn-4", bearer="delegated-2")
        del fake_loom.errors[QUESTION]
        fake_loom.gate.clear()
        cancelled = asyncio.create_task(answer(client, "turn-5", bearer="delegated-3"))
        await eventually(lambda: "turn-5" in fake_loom.open_keys())
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        # Loom sees the cancelled answer's connection closed, which releases its key.
        await eventually(lambda: not fake_loom.open_keys())
        assert len(set(closed)) == 3 and all(declares(a) for a in closed)
    finally:
        await client.close()
    assert len(set(closed)) == 5
    assert fake_loom.bearers == ["Bearer token-1"] * 2 + [
        f"Bearer delegated-{n}" for n in (1, 2, 3)
    ]


def capsules(tmp_path: Path) -> set[str]:
    """The capsule directories in the test's session protection directory."""
    return {p.name for p in (tmp_path / "session-protection").iterdir() if p.is_dir()}


async def test_a_start_removes_the_capsules_earlier_starts_left_and_not_a_running_one_s(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    base = tmp_path / "session-protection"
    earlier = {SessionProtection.create(base=base).id for _ in range(2)}
    (base / "kept").mkdir(mode=0o700)  # not a capsule: left alone
    token = tmp_path / "token"
    token.write_text("token-1")
    cfg = app_config(fake_loom, tmp_path, token_file=str(token))
    first = LoomClient(cfg)
    try:
        [own] = capsules(tmp_path) - {"kept"}
        assert own not in earlier
        # A second replica on the same directory leaves the capsule the first one holds.
        second = LoomClient(cfg)
        try:
            assert len(capsules(tmp_path) - {"kept", own}) == 1
            await answer(first, "turn-1")
            await answer(second, "turn-2")
        finally:
            await second.close()
        assert capsules(tmp_path) == {"kept", own}
    finally:
        await first.close()
    assert capsules(tmp_path) == {"kept"}


async def test_a_capsule_removed_under_the_client_is_replaced_with_no_warning(
    fake_loom: FakeLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        [gone] = capsules(tmp_path)
        shutil.rmtree(tmp_path / "session-protection" / gone)
        await answer(client, "turn-1")
        [fresh] = capsules(tmp_path)
        assert fresh != gone
    finally:
        await client.close()
    assert "session_protection_not_removed" not in capsys.readouterr().err


async def test_a_spent_capsule_is_replaced_and_removed_after_the_last_answer_holding_it(
    fake_loom: FakeLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A state of "0\n": one mark spends it.
    monkeypatch.setattr(loom_client, "CAPSULE_STATE_MAX_BYTES", 4)
    fake_loom.mirrored = {QUESTION}
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        [first] = capsules(tmp_path)
        fake_loom.gate.clear()
        held = asyncio.create_task(answer(client, "turn-1"))
        await eventually(lambda: "turn-1" in fake_loom.open_keys())
        fake_loom.key_gate("turn-2").set()
        await answer(client, "turn-2")
        fake_loom.key_gate("turn-3").set()
        await answer(client, "turn-3")
        # Turn-1 holds the first capsule, which turn-3 found spent.
        [fresh] = capsules(tmp_path) - {first}
        assert capsules(tmp_path) == {first, fresh}
        fake_loom.key_gate("turn-1").set()
        await held  # its mark still lands in the first capsule
        assert capsules(tmp_path) == {fresh}
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("unusable", "refusals"),
    [(b"", 0), (b"\xff\xfe", 0), (b"token-1\ntoken-2\n", 2)],
    ids=["empty", "not-utf-8", "refused-by-the-sdk"],
)
async def test_an_unusable_or_missing_token_file_sends_no_other_credential(
    fake_loom: FakeLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    unusable: bytes,
    refusals: int,
) -> None:
    token = tmp_path / "token"
    token.write_bytes(unusable)
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        for key in ("turn-1", "turn-2"):  # every question until a usable token comes
            with pytest.raises(LoomFailure) as refused:
                await answer(client, key)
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
    # Logged once for each version of the file that holds a refused token.
    assert capsys.readouterr().err.count('"event": "token_refused"') == refusals


async def test_a_stream_cut_before_its_end_is_retried(fake_loom: FakeLoom, tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    fake_loom.cut.add(QUESTION)
    try:
        with pytest.raises(LoomFailure) as cut:
            await answer(client, "turn-1")
    finally:
        await client.close()
    assert (cut.value.status, cut.value.retryable) == (0, True)
    assert isinstance(cut.value.__cause__, LoomError)
    assert cut.value.__cause__.category == "dependency"


def not_sent() -> LoomError:
    """The SDK's refusal of a header value it will not send, before anything is sent."""
    try:
        check_header_value("/v1/assistant/chat/completions", " handbook", "namespace")
    except LoomError as e:
        return e
    raise AssertionError("the SDK took a value with a space at its start")


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (unreachable_error("https://loom.example.com", httpx.ConnectError("refused")), True),
        # Cut off: the SDK does not resend it, and the turn key makes a resend safe.
        (unreachable_error("https://loom.example.com", httpx.ReadError("reset")), True),
        (AuthInvalid("the bot's key was refused"), False),  # the app's own credential
        (not_sent(), False),  # a request the SDK will not send
    ],
    ids=["never-sent", "cut-off", "credential-refused", "not-sent"],
)
def test_a_status_0_failure_is_retried_only_when_no_answer_came_or_it_broke_off(
    error: LoomError, retryable: bool
) -> None:
    assert error.status == 0
    assert LoomFailure.of(error, "chat-0").retryable is retryable


@pytest.mark.parametrize(
    ("named", "wait"),
    [({}, OVERLOADED_WAIT_S), ({"retry_after_s": 7}, 7.0), ({"retry_after_s": 0}, 1.0)],
    ids=["none", "7s", "0s"],
)
def test_no_room_waits_loom_s_named_wait_at_least_a_second_else_five_seconds(
    named: dict[str, Any], wait: float
) -> None:
    # With no wait named the SDK still sets its one-second default on the error.
    busy = from_response({"detail": {"code": "OVERLOADED", "message": "busy", **named}}, 503)
    assert isinstance(busy, Overloaded)
    act = classify(LoomFailure.of(busy, "chat-0"), help_pointer="", lease_ttl_s=30, backoff_s=5)
    assert act == Requeue(wait, "overloaded")


@pytest.mark.parametrize(
    ("status", "code", "kept"),
    [(503, "OVERLOADED", True), (429, "RATE_LIMITED", True), (500, "INTERNAL_ERROR", False)],
)
async def test_a_refusal_for_want_of_room_is_kept_with_its_time(
    fake_loom: FakeLoom, tmp_path: Path, status: int, code: str, kept: bool
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    clock = Clock()
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)), monotonic=clock)
    fake_loom.errors[QUESTION] = (status, {"code": code, "message": "no room"})
    try:
        assert not client.no_room_within(math.inf)
        with pytest.raises(LoomFailure):
            await answer(client, "turn-1")
        clock.now += 300
        assert client.no_room_within(300) is kept
        clock.now += 1
        assert not client.no_room_within(300)
    finally:
        await client.close()


async def test_a_whoami_refused_for_want_of_room_is_kept_too(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)), monotonic=Clock())
    # A wait of 0: the SDK resends a rate-limited request after the wait Loom names.
    fake_loom.who_error = (429, {"code": "RATE_LIMITED", "message": "no room", "retry_after_s": 0})
    try:
        with pytest.raises(LoomFailure):
            await client.whoami(on_behalf_of="ada@example.com", request_id="r-1")
        assert client.no_room_within(0)
    finally:
        await client.close()


async def test_a_call_names_the_unmapped_person_only_when_it_acts_for_no_one(
    fake_loom: FakeLoom, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("token-1")
    client = LoomClient(app_config(fake_loom, tmp_path, token_file=str(token)))
    try:
        await client.call("knowledge.catalog", {}, request_id="r-1", unmapped_person="U1")
        await client.call("knowledge.catalog", {}, request_id="r-2", on_behalf_of="ada@example.com")
    finally:
        await client.close()
    sent = [headers for _, headers in fake_loom.catalog_asked]
    assert [(h["X-Loom-Unmapped-Person"], h["X-Loom-On-Behalf-Of"]) for h in sent] == [
        ("U1", ""),
        ("", "ada@example.com"),
    ]

"""Every answer request, and every read under a person's delegated token, declares
session protection; the app's own calls declare nothing. A capsule that cannot record a
mirrored item withholds the answer, the asker is told, and a fresh capsule serves the
answers after it; a response the SDK could not read, such as a proxy's page or a stream
torn inside a frame, is asked again."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import READY, T0, Backend, rotate
from fake_loom import FakeLoom
from loom.session_protection import SessionProtection, SessionProtectionUnavailable
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import DelegationState
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import Readiness
from loom_chat_app.store.base import Store

from core.turns import (
    CHAT,
    PERSON,
    PRIVATE_TITLE,
    QUESTION,
    answers_asked,
    both_passes,
    consented,
    in_channel,
    mention,
    put,
    turn,
)

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MAPPED = {"map": {"channel-1": "group:eng"}}
OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
REFUSED_ONCE = {
    "level": "error",
    "event": "session_protection_unavailable",
    "error": "SessionProtectionUnavailable",
}


def errors(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """The error records logged so far."""
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line[:1] == "{"]
    return [r for r in records if r["level"] == "error"]


def on(cfg: ChatAppConfig, client: LoomClient, store: Store, platform: MemoryPlatform) -> Runner:
    """A runner on `client`, with every readiness check passing and its clock at `T0`."""
    return Runner(
        cfg,
        store,
        platform,
        client,
        lambda: READY,
        holder="replica-a",
        clock=lambda: T0,
        monotonic=lambda: T0.timestamp(),
    )


async def test_every_answer_request_declares_session_protection(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    make_delegating: Callable[..., Runner],
) -> None:
    # A mapped channel's answer under its audience, then a direct message acting for its
    # asker, then one under the asker's own token.
    in_channel(platform, "private", "member-2")
    fake_loom.members["group:eng"] = {PERSON, "member-2@example.com"}
    channel = await mention(store, platform, make_runner(identity=OWNER, audience=MAPPED))
    assert (channel.state, channel.delivery) == ("posted", "thread")
    acting_for = await put(store, platform, "m2", conversation="dm-1")
    await both_passes(store, make_runner())
    await consented(store, platform, fake_loom)
    delegated = await put(store, platform, "m3", conversation="dm-1")
    await both_passes(store, make_delegating())
    assert [(await turn(store, t)).state for t in (acting_for, delegated)] == ["posted"] * 2
    assert [(s.protection, s.delegated) for s in answers_asked(fake_loom)] == [
        ("v1", False),
        ("v1", False),
        ("v1", True),
    ]
    assert fake_loom.options[0]["audience"] == "group:eng"


async def test_the_app_s_own_calls_declare_nothing(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_config: Callable[..., ChatAppConfig],
    loom_client: LoomClient,
    make_runner: Callable[..., Runner],
) -> None:
    await Readiness(make_config(), loom_client, store, platform).check_once()
    for key, word in (("m1", "status"), ("m2", "sources")):
        tid = await put(store, platform, key, text=word)
        await both_passes(store, make_runner())
        assert (await turn(store, tid)).outcome == "command"
    await loom_client.feedback(PERSON, "run-1", "up", note=None, request_id="feedback-1")
    paths = {s.path for s in fake_loom.sent}
    assert {
        "/v1/whoami",
        "/v1/knowledge.catalog",
        "/v1/knowledge.source.list",
        "/v1/assistant.feedback.submit",
    } <= paths
    assert CHAT not in paths
    assert {s.protection for s in fake_loom.sent} == {""}


LIST = "/v1/knowledge.source.list"


@pytest.mark.parametrize(
    ("state", "grant", "read"),
    [
        # Live consent: the listing reads under the asker's token, and declares.
        (DelegationState(True, ""), True, ("v1", True, "")),
        # No consent: acting for the asker on the app's credential, which declares nothing.
        (DelegationState(True, ""), False, ("", False, PERSON)),
        # Delegation not ready: the same.
        (DelegationState(False, "not_registered"), True, ("", False, PERSON)),
    ],
    ids=["consented", "no-consent", "not-ready"],
)
async def test_the_sources_command_declares_only_under_the_asker_s_token(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    state: DelegationState,
    grant: bool,
    read: tuple[str, bool, str],
) -> None:
    platform.people["member-1"] = member("member-1")
    if grant:
        await consented(store, platform, fake_loom)
    ready = dataclasses.replace(READY, delegation=state)
    tid = await put(store, platform, text="sources")
    await both_passes(store, make_delegating(state=ready))
    assert (await turn(store, tid)).outcome == "command"
    [listing] = [s for s in fake_loom.sent if s.path == LIST]
    assert (listing.protection, listing.delegated, listing.on_behalf_of) == read
    # The catalogue reads acting for the asker either way.
    [catalogue] = [s for s in fake_loom.sent if s.path == "/v1/knowledge.catalog"]
    assert (catalogue.protection, catalogue.on_behalf_of) == ("", PERSON)


async def test_an_answer_acting_for_its_asker_reads_no_item_only_their_token_may(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.per_item = {"title": PRIVATE_TITLE}
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).state == "posted"
    [asked] = answers_asked(fake_loom)
    assert (asked.protection, asked.delegated, asked.on_behalf_of) == ("v1", False, PERSON)
    [answer] = platform.posts
    assert "Deploy handbook" in answer.text and PRIVATE_TITLE not in answer.text


async def test_a_capsule_that_could_not_be_made_leaves_answers_undeclared_and_readiness_warns(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_config: Callable[..., ChatAppConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refused(*, base: object = None) -> SessionProtection:
        raise SessionProtectionUnavailable()

    monkeypatch.setattr(SessionProtection, "create", refused)
    platform.people["member-1"] = member("member-1")
    cfg = make_config()
    client = LoomClient(cfg)
    try:
        runner = on(cfg, client, store, platform)
        for key in ("m1", "m2"):
            tid = await put(store, platform, key, thread_key=key)
            await both_passes(store, runner)
            assert (await turn(store, tid)).state == "posted"
        state = await Readiness(cfg, client, store, platform).check_once()
    finally:
        await client.close()
    assert [s.protection for s in answers_asked(fake_loom)] == ["", ""]
    assert state.ready
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("session_protection_unavailable", str(cfg.loom.session_protection_dir))
    ]
    assert errors(capsys) == [REFUSED_ONCE]


async def test_a_capsule_that_cannot_record_a_mirrored_item_withholds_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = make_runner()
    # A state file others may read is one the capsule refuses to write, even as root.
    [state_file] = (tmp_path / "session-protection").glob("*/state")
    state_file.chmod(0o640)
    fake_loom.mirrored = {QUESTION}
    tid = await put(store, platform, "m1", thread_key="m1")
    await both_passes(store, runner)
    withheld = await turn(store, tid)
    assert (withheld.state, withheld.outcome, withheld.reason) == (
        "failed",
        "error",
        "session_protection_unavailable",
    )
    assert [p.payload.entry for p in platform.posts] == ["unavailable"]
    assert errors(capsys) == [REFUSED_ONCE]
    # The worker goes on, and a fresh capsule records the next mirrored answer.
    nxt = await put(store, platform, "m2", thread_key="m2")
    await both_passes(store, runner)
    assert (await turn(store, nxt)).state == "posted"
    assert len(answers_asked(fake_loom)) == 2
    [fresh] = (tmp_path / "session-protection").glob("*/state")
    assert fresh != state_file and fresh.read_bytes() == b"0\n1\n"


async def test_a_proxy_page_on_a_declared_answer_is_asked_again_until_the_turn_is_dead(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_loom.pages = [502, 502]
    runner = make_runner(max_attempts=2)
    tid = await put(store, platform)
    await both_passes(store, runner)
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason) == ("stored", "unreadable_response")
    await backend.make_due()
    await both_passes(store, runner)
    dead = await turn(store, tid)
    assert (dead.state, dead.reason) == ("dead", "max_attempts")
    assert platform.posts == [] and len(fake_loom.requests) == 2
    assert errors(capsys) == []


async def test_a_proxy_page_then_an_answer_posts_the_answer(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    fake_loom.pages = [502]
    runner = make_runner()
    tid = await put(store, platform)
    await both_passes(store, runner)
    # Only the progress message, which says the answer is on its way.
    assert (await turn(store, tid)).state == "stored"
    assert [p.payload.entry for p in platform.posts] == ["progress"]
    await backend.make_due()
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "posted"
    # The answer took the progress message's place.
    assert [p.payload.entry for p in platform.posts] == ["answer"]


async def test_a_stream_torn_inside_a_frame_is_asked_again(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_loom.torn = {QUESTION}
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason) == ("stored", "unreadable_response")
    assert [p.payload.entry for p in platform.posts] == ["progress"]
    assert errors(capsys) == []


async def test_a_rotated_token_file_reaches_the_next_answer_and_the_next_readiness_pass(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_config: Callable[..., ChatAppConfig],
    loom_client: LoomClient,
    make_runner: Callable[..., Runner],
    tmp_path: Path,
) -> None:
    check = Readiness(make_config(), loom_client, store, platform)
    await check.check_once()
    rotate(tmp_path / "token", "token-2")
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).state == "posted"
    seen = len(fake_loom.sent)
    await check.check_once()
    [asked] = answers_asked(fake_loom)
    assert (asked.authorization, asked.protection) == ("Bearer token-2", "v1")
    after = fake_loom.sent[seen:]
    assert after and {(s.authorization, s.protection) for s in after} == {("Bearer token-2", "")}


async def test_on_the_bot_s_key_an_answer_and_a_readiness_pass_share_one_sign_in(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    delegation_config: ChatAppConfig,
    delegating: LoomClient,
    make_delegating: Callable[..., Runner],
) -> None:
    tid = await put(store, platform)
    await both_passes(store, make_delegating(state=READY))
    assert (await turn(store, tid)).state == "posted"
    await Readiness(delegation_config, delegating, store, platform).check_once()
    signed_in = [f for f in fake_loom.token_forms if f["grant_type"] == "client_credentials"]
    assert len(signed_in) == 1
    [asked] = answers_asked(fake_loom)
    assert (asked.authorization, asked.protection) == ("Bearer bot-token-1", "v1")

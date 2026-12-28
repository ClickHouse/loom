"""In a person's direct conversation the answer reads as the asker once they consented,
or a group consent holds them, so it cites what only they may open; until then it reads
acting for them, and their consent link goes to them alone, at most once per interval. A
channel's answer never reads as one person."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta

import pytest
from conftest import T0, Backend, eventually
from fake_loom import INACTIVE_STEP, TOKEN_EXCHANGE, FakeLoom
from loom_chat_app import delegation, metrics, private_lines
from loom_chat_app.adapters.base import PlatformError, PlatformRateLimited, Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import Delegation, DelegationState, Token, grant_key
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import Readiness
from loom_chat_app.store.base import LeaseLost, Store, Turn

from core.turns import (
    PERSON,
    PRIVATE_TITLE,
    TTL,
    answers_asked,
    both_passes,
    consented,
    in_channel,
    mention,
    placed,
    put,
    turn,
)

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

CONSENT_PAGE = "https://loom.example.com/consent?request="
RENEWAL = "https://loom.example.com/consent?renew=1"
INTERVAL = timedelta(days=7)
# The asker's direct conversation with the app, where their private lines go.
ASKER_DM = Target.dm("member-1")


@pytest.fixture(autouse=True)
def asker(platform: MemoryPlatform) -> None:
    platform.people["member-1"] = member("member-1")


@pytest.fixture
def outcomes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each `loom.chat_app.delegation` outcome counted during the test."""
    seen: list[str] = []

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen.extend([attributes["outcome"]] * amount)

    monkeypatch.setattr(metrics, "DELEGATION", Recorder())
    return seen


def exchanges(fake_loom: FakeLoom) -> list[dict[str, str]]:
    return [f for f in fake_loom.token_forms if f.get("grant_type") == TOKEN_EXCHANGE]


def lines(platform: MemoryPlatform, entry: str) -> list[str]:
    return [p.text for p in platform.posts if p.payload.entry == entry]


async def test_an_asker_who_consented_is_answered_under_their_token_and_it_cites_their_item(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.per_item = {"title": PRIVATE_TITLE}
    tid = await put(store, platform)
    await both_passes(store, make_delegating())
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    [asked] = answers_asked(fake_loom)
    assert asked.delegated and asked.protection == "v1" and asked.on_behalf_of == ""
    [answer] = [p for p in platform.posts if p.payload.entry == "answer"]
    assert any(line.startswith(f"[1] {PRIVATE_TITLE}") for line in answer.text.split("\n"))
    assert outcomes == ["delegated"]
    assert fake_loom.consent_asked == [] and placed(platform) == [("answer", answer.target, "")]


async def test_an_asker_without_consent_reads_acting_for_and_gets_the_link_once_an_interval(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    fake_loom.per_item = {"title": PRIVATE_TITLE}
    first = await put(store, platform, "m1")
    await both_passes(store, make_delegating())
    assert (await turn(store, first)).state == "posted"
    [asked] = answers_asked(fake_loom)
    assert (asked.delegated, asked.protection, asked.on_behalf_of) == (False, "v1", PERSON)
    [answer] = [p for p in platform.posts if p.payload.entry == "answer"]
    assert PRIVATE_TITLE not in answer.text
    # The link goes to the asker alone as a normal message of their direct conversation,
    # after the answer, never as an ephemeral one.
    assert placed(platform)[-1] == ("consent_line", ASKER_DM, "")
    [line] = [p for p in platform.posts if p.payload.entry == "consent_line"]
    assert line.metadata["part"] == "consent"
    assert f"{CONSENT_PAGE}1" in line.text
    # It names the sources command, the way to a fresh link within the interval.
    assert 'send "sources" here for a new one' in line.text
    [body] = fake_loom.consent_asked
    assert body["platform_user_hint"] == PERSON and body["client_state"]

    # Within the interval no link is made, so none is sent.
    second = await put(store, platform, "m2")
    await both_passes(store, make_delegating())
    assert (await turn(store, second)).state == "posted"
    assert len(fake_loom.consent_asked) == 1 and len(lines(platform, "consent_line")) == 1
    assert outcomes == ["consent_needed", "consent_needed"]

    # Past it, one more link and one more line.
    later = T0 + INTERVAL + timedelta(minutes=1)
    third = await put(store, platform, "m3", posted_at=later)
    await both_passes(store, make_delegating(clock=lambda: later))
    assert (await turn(store, third)).state == "posted"
    assert len(fake_loom.consent_asked) == 2
    assert [f"{CONSENT_PAGE}2" in text for text in lines(platform, "consent_line")] == [
        False,
        True,
    ]


async def test_a_group_consent_set_after_the_line_reads_as_the_asker_at_their_next_question(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    first = await put(store, platform, "m1")
    await both_passes(store, make_delegating())
    assert (await turn(store, first)).state == "posted"
    assert len(lines(platform, "consent_line")) == 1
    # An org admin's group consent holds the asker from now on, within the interval.
    fake_loom.group_consent.add(PERSON)
    fake_loom.per_item = {"title": PRIVATE_TITLE}
    second = await put(store, platform, "m2")
    await both_passes(store, make_delegating())
    assert (await turn(store, second)).state == "posted"
    assert [s.delegated for s in answers_asked(fake_loom)] == [False, True]
    [_, answer] = [p for p in platform.posts if p.payload.entry == "answer"]
    assert PRIVATE_TITLE in answer.text
    assert outcomes == ["consent_needed", "delegated"]
    assert len(fake_loom.consent_asked) == 1 and len(lines(platform, "consent_line")) == 1


async def test_a_link_loom_signs_into_its_refusal_goes_out_once_an_interval(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    fake_loom.links_in_refusal = True
    for key in ("m1", "m2"):
        tid = await put(store, platform, key)
        await both_passes(store, make_delegating())
        assert (await turn(store, tid)).state == "posted"
    # Each refused exchange carried a link; the claim let the first alone go out.
    first, second = fake_loom.refusal_links
    [line] = lines(platform, "consent_line")
    assert first in line and second not in line
    assert fake_loom.consent_asked == [] and "delegation.consent_link" not in fake_loom.ops
    assert outcomes == ["consent_needed", "consent_needed"]


@pytest.mark.parametrize(
    ("refusal", "again"),
    [(PlatformRateLimited(1.0), True), (PlatformError("not_allowed", retryable=False), False)],
    ids=["for-now", "for-good"],
)
async def test_a_line_the_platform_refused_for_now_goes_at_the_next_offer(
    store: Store,
    platform: MemoryPlatform,
    make_delegating: Callable[..., Runner],
    refusal: PlatformError,
    again: bool,
) -> None:
    runner = make_delegating()
    await put(store, platform)
    leased = await store.pick_stored(runner.holder, TTL)
    assert leased is not None
    link = {"link": f"{CONSENT_PAGE}1", "sources_word": "sources"}

    async def offered() -> private_lines.Offered:
        return await private_lines.offer(runner, leased, "consent", "consent", "consent_line", link)

    platform.fail["post"] = [refusal]
    assert await offered() == "refused"
    # A refusal for good keeps the claim, so the next offer within the interval is held.
    assert await offered() == ("posted" if again else "held")
    assert len(lines(platform, "consent_line")) == int(again)


async def test_a_line_whose_lease_was_lost_before_its_post_goes_at_the_next_offer(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    make_delegating: Callable[..., Runner],
) -> None:
    a, b = make_delegating("replica-a"), make_delegating("replica-b")
    tid = await put(store, platform)
    leased = await store.pick_stored(a.holder, TTL)
    assert leased is not None
    await backend.lapse_leases()
    assert await store.fence(tid, b.holder, TTL)  # replica-b took the turn over
    link = {"link": f"{CONSENT_PAGE}1", "sources_word": "sources"}
    with pytest.raises(LeaseLost):
        await private_lines.offer(a, leased, "consent", "consent", "consent_line", link)
    assert lines(platform, "consent_line") == []
    offered = await private_lines.offer(b, leased, "consent", "consent", "consent_line", link)
    assert offered == "posted" and len(lines(platform, "consent_line")) == 1


async def test_a_bot_not_registered_for_delegation_reads_acting_for_and_sends_no_link(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    delegation_config: ChatAppConfig,
    delegating: LoomClient,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    fake_loom.registration["registered"] = False
    check = await Readiness(delegation_config, delegating, store, platform).check_once()
    assert check.ready and check.delegation == DelegationState(False, "not_registered")
    assert [(w.name, w.detail) for w in check.warnings] == [
        ("delegation_unregistered", "not_registered")
    ]
    tid = await put(store, platform)
    await both_passes(store, make_delegating(state=check))
    assert (await turn(store, tid)).state == "posted"
    [asked] = answers_asked(fake_loom)
    assert (asked.delegated, asked.on_behalf_of) == (False, PERSON)
    assert fake_loom.consent_asked == [] and exchanges(fake_loom) == []
    assert lines(platform, "consent_line") == [] and outcomes == ["not_ready"]


async def test_a_consent_that_ends_soon_sends_its_renewal_link_once_an_interval(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.renewal_link = RENEWAL
    for key in ("m1", "m2"):
        tid = await put(store, platform, key)
        await both_passes(store, make_delegating())
        assert (await turn(store, tid)).state == "posted"
    [line] = [p for p in platform.posts if p.payload.entry == "renewal_line"]
    assert (line.target, line.private_to, line.metadata["part"]) == (ASKER_DM, "", "renewal")
    assert RENEWAL in line.text
    assert all(s.delegated for s in answers_asked(fake_loom))


async def test_an_exchange_that_fails_reads_acting_for_with_no_line(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.exchange_error = (503, {"error": "temporarily_unavailable"})
    tid = await put(store, platform)
    await both_passes(store, make_delegating())
    assert (await turn(store, tid)).state == "posted"
    [asked] = answers_asked(fake_loom)
    assert (asked.delegated, asked.protection, asked.on_behalf_of) == (False, "v1", PERSON)
    assert outcomes == ["unavailable"]
    assert lines(platform, "consent_line") == [] and fake_loom.consent_asked == []


async def test_an_exchange_past_its_time_reads_acting_for(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await consented(store, platform, fake_loom)
    monkeypatch.setattr(delegation, "TOKEN_TIMEOUT_S", 0.1)
    fake_loom.exchange_delay_s = 1.0
    tid = await put(store, platform)
    await both_passes(store, make_delegating())
    assert (await turn(store, tid)).state == "posted"
    [asked] = answers_asked(fake_loom)
    assert (asked.delegated, asked.on_behalf_of) == (False, PERSON)
    assert outcomes == ["unavailable"] and lines(platform, "consent_line") == []


async def test_a_replica_keeps_its_bound_of_tokens_and_drops_the_least_recently_used(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    delegation_config: ChatAppConfig,
    delegating: LoomClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(delegation, "TOKENS_KEPT", 2)
    tokens = Delegation(delegation_config, store, delegating, clock=lambda: T0)
    asked: dict[int, tuple[Turn, str]] = {}
    for n in (1, 2, 3):
        requester, person = f"member-{n}", f"member-{n}@example.com"
        values = {grant_key(person): f"grant-{requester}"}
        await store.grant_put(platform.name, "workspace-1", requester, values, set(), T0)
        fake_loom.grants[f"grant-{requester}"] = person
        tid = await put(store, platform, f"m{n}", requester=requester, conversation=f"dm-{n}")
        asked[n] = (await turn(store, tid), person)

    async def token(n: int) -> None:
        assert isinstance(await tokens.token_for_turn(*asked[n]), Token)

    for n in (1, 2, 3, 3, 2):
        await token(n)
    assert len(exchanges(fake_loom)) == 3  # member-1's, the least recently used, went
    await token(1)
    assert len(exchanges(fake_loom)) == 4


async def test_a_refused_delegated_token_is_exchanged_once_more_and_the_answer_sent_again(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.refuse_delegated = 1
    tid = await put(store, platform)
    await both_passes(store, make_delegating())
    assert (await turn(store, tid)).state == "posted"
    first, resent = answers_asked(fake_loom)
    assert first.delegated and resent.delegated
    assert first.authorization != resent.authorization
    assert len(exchanges(fake_loom)) == 2


async def test_a_second_refusal_ends_the_turn_with_loom_s_step_and_never_reads_acting_for(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.refuse_delegated = 2
    tid = await put(store, platform)
    await both_passes(store, make_delegating())
    ended = await turn(store, tid)
    assert (ended.state, ended.outcome, ended.reason) == ("failed", "error", "delegation_inactive")
    assert [s.delegated for s in answers_asked(fake_loom)] == [True, True]
    [note] = platform.posts
    assert note.payload.entry == "loom_failure" and INACTIVE_STEP in note.text
    assert len(exchanges(fake_loom)) == 2


async def test_a_channel_answer_never_reads_as_its_asker(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    await consented(store, platform, fake_loom)
    in_channel(platform, "public", "member-2")
    platform.people["member-2"] = member("member-2")
    done = await mention(store, platform, make_delegating())
    assert done.state == "posted"
    [asked] = answers_asked(fake_loom)
    assert not asked.delegated and asked.protection == "v1"
    assert exchanges(fake_loom) == [] and fake_loom.consent_asked == []
    assert lines(platform, "consent_line") == [] and outcomes == []


async def test_a_deployment_with_delegation_off_counts_no_direct_message(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    outcomes: list[str],
) -> None:
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).state == "posted"
    assert outcomes == [] and exchanges(fake_loom) == []


async def test_two_replicas_answering_the_same_asker_at_once_send_the_consent_line_once(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    a, b = make_delegating("replica-a"), make_delegating("replica-b")
    # Two questions, each at the top of the conversation, so neither holds the other back.
    tids = [await put(store, platform, key, thread_key=key) for key in ("m1", "m2")]
    for _ in tids:
        admitting = await store.pick_stored(a.holder, TTL)
        assert admitting is not None
        await a.run_turn(admitting)
    first, second = await store.pick(a.holder, TTL), await store.pick(b.holder, TTL)
    assert first is not None and second is not None
    # Each answer waits after its text until both were asked, so each replica made its
    # consent link before either line was claimed.
    fake_loom.gate.clear()
    both = asyncio.gather(a.run_turn(first), b.run_turn(second))
    await eventually(lambda: len(fake_loom.requests) == 2)
    fake_loom.gate.set()
    await both
    assert [(await turn(store, tid)).state for tid in tids] == ["posted", "posted"]
    assert len(fake_loom.consent_asked) == 2
    assert len(lines(platform, "consent_line")) == 1

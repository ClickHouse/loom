"""Whom an answer is read for: the rules in order, the echo check, the withheld note, the
membership check of a mapped private conversation and the count of each group's full
members outside it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import loom
import pytest
from conftest import Backend, Clock
from fake_loom import FakeLoom
from loom_chat_app import audience, inventory
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    Person,
    PlatformError,
)
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.admission import ConversationFacts
from loom_chat_app.audience import GroupState, MemberResult, Resolution
from loom_chat_app.config import AudienceConfig, ChatAppConfig
from loom_chat_app.loom_client import AnswerResult, LoomClient
from loom_chat_app.store.base import Store

REF = ConversationRef("workspace-1", "channel-1")
OK = MemberResult(True, "ok")
OUTSIDE = MemberResult(False, "outside_member")
COMPLETE = {"group:staff": GroupState(0)}
MISSING = {"group:staff": GroupState(3)}
REFUSED = (
    403,
    {
        "code": "AUTH_INSUFFICIENT",
        "message": "may not check that group",
        "reason": "group_not_registered",
    },
)


@pytest.mark.parametrize(
    ("facts", "cfg", "member", "groups", "want"),
    [
        (ConversationFacts("direct"), {}, None, {}, (None, "thread", False, "direct")),
        (
            ConversationFacts("public", has_guests=True),
            {},
            None,
            {},
            (None, "asker", False, "guests"),
        ),
        (ConversationFacts("public"), {}, None, {}, ("everyone", "thread", False, "workspace")),
        (
            ConversationFacts("public"),
            {"workspace": "group:staff"},
            None,
            COMPLETE,
            ("group:staff", "thread", False, "workspace"),
        ),
        # A group missing full members is not used for a public conversation.
        (
            ConversationFacts("public"),
            {"workspace": "group:staff"},
            None,
            MISSING,
            ("everyone", "thread", False, "workspace"),
        ),
        (
            ConversationFacts("public"),
            {"workspace": "group:staff"},
            None,
            {},
            ("everyone", "thread", False, "workspace"),
        ),
        (
            ConversationFacts("public"),
            {"workspace": "group:staff", "public_while_incomplete": "keep"},
            None,
            MISSING,
            ("group:staff", "thread", False, "workspace"),
        ),
        # A public conversation the map lists falls back to the workspace's audience.
        (
            ConversationFacts("public"),
            {"map": {"channel-1": "group:eng"}},
            None,
            {},
            ("everyone", "thread", True, "workspace"),
        ),
        (
            ConversationFacts("private"),
            {"map": {"channel-1": "group:eng"}},
            OK,
            {},
            ("group:eng", "thread", False, "map"),
        ),
        (
            ConversationFacts("private"),
            {"map": {"channel-1": "group:eng"}},
            OUTSIDE,
            {},
            (None, "asker", True, "asker"),
        ),
        (
            ConversationFacts("private"),
            {"map": {"channel-1": "group:eng"}, "private": "group:staff"},
            None,
            COMPLETE,
            ("group:staff", "thread", True, "private"),
        ),
        (ConversationFacts("private"), {}, None, {}, (None, "asker", False, "asker")),
        (
            ConversationFacts("private"),
            {"private": "group:staff"},
            None,
            COMPLETE,
            ("group:staff", "thread", False, "private"),
        ),
        (
            ConversationFacts("private"),
            {"private": "group:staff"},
            None,
            MISSING,
            (None, "asker", False, "group_incomplete"),
        ),
        (
            ConversationFacts("private"),
            {"private": "everyone"},
            None,
            {},
            ("everyone", "thread", False, "private"),
        ),
        # A guest sends the answer to the asker alone, whatever the map says.
        (
            ConversationFacts("private", has_guests=True),
            {"map": {"channel-1": "group:eng"}},
            OK,
            COMPLETE,
            (None, "asker", False, "guests"),
        ),
    ],
)
def test_the_first_rule_that_holds_picks_the_audience_and_the_delivery(
    facts: ConversationFacts,
    cfg: dict[str, Any],
    member: MemberResult | None,
    groups: dict[str, GroupState],
    want: tuple[Any, ...],
) -> None:
    res = audience.resolve(
        facts, "channel-1", cfg=AudienceConfig(**cfg), member=member, groups=groups
    )
    assert (res.audience, res.delivery, res.fallback, res.rule) == want


def answer(**fields: Any) -> AnswerResult:
    return AnswerResult("Deploys freeze on Fridays.", "run-1", "ok", (), **fields)


@pytest.mark.parametrize(
    ("kind", "cfg", "reads"),
    [
        ("direct", {}, False),
        ("public", {}, True),
        ("private", {}, False),
        ("private", {"map": {"channel-1": "group:eng"}}, True),
        ("private", {"private": "group:staff"}, True),
    ],
)
def test_the_members_are_read_only_where_the_rules_need_them(
    kind: ConversationKind, cfg: dict[str, Any], reads: bool
) -> None:
    # A private conversation the map does not list goes to the asker alone under the
    # default `audience.private`, guests or not.
    assert audience.reads_members(kind, "channel-1", AudienceConfig(**cfg)) is reads


def test_the_echo_must_name_the_audience_and_no_namespace_outside_the_set(
    make_config: Callable[..., ChatAppConfig],
) -> None:
    loom = make_config().loom.model_copy(update={"namespaces": ["eng"]})
    group = Resolution("group:eng", "thread", False, "map")
    mine = Resolution(None, "asker", False, "asker")
    assert audience.echo_ok(answer(audience="group:eng"), group, loom)
    assert not audience.echo_ok(answer(audience="everyone"), group, loom)
    assert not audience.echo_ok(answer(), group, loom)
    assert audience.echo_ok(answer(namespaces_read=("handbook", "eng")), mine, loom)
    assert not audience.echo_ok(answer(namespaces_read=("handbook", "payroll")), mine, loom)
    # An answer that names nothing read its home namespace alone.
    assert audience.echo_ok(answer(), mine, loom)


@pytest.mark.parametrize(
    ("coverage", "due"),
    [
        (None, False),
        ({"withheld": {}}, False),
        ({"withheld": {"audience": 2}}, True),
        ({"withheld": {"label": 1}}, True),
        ({"withheld": {"trimmed": 4, "audience": 0}}, False),
        ({"withheld": {"audience": True}}, False),
        ({"legs": [{"leg": "knowledge", "state": "skipped", "reason": "audience"}]}, True),
        # A source fed by a namespace the audience cut reads partly searched.
        ({"legs": [{"leg": "knowledge", "state": "partial", "reason": "audience"}]}, True),
        ({"legs": [{"leg": "knowledge", "state": "skipped", "reason": "budget"}]}, False),
        ({"legs": [{"leg": "knowledge", "state": "partial", "reason": "timeout"}]}, False),
    ],
)
def test_the_withheld_note_is_due_when_the_audience_left_out_what_the_asker_may_read(
    coverage: dict[str, Any] | None, due: bool
) -> None:
    channel = Resolution("everyone", "thread", False, "workspace")
    assert audience.withheld_note_due(answer(coverage=coverage), channel) is due


def test_a_direct_conversation_never_gets_the_withheld_note() -> None:
    direct = Resolution(None, "thread", False, "direct")
    assert not audience.withheld_note_due(answer(coverage={"withheld": {"audience": 2}}), direct)


def test_the_withheld_note_says_what_the_sdk_tells_the_asker() -> None:
    (node,) = inventory.load()["withheld_for_audience"].template
    assert node == {"text": loom.WITHHELD_FOR_AUDIENCE}


@pytest.fixture
def private_channel(platform: MemoryPlatform) -> MemoryPlatform:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    platform.members_of["channel-1"] = ["ana", "bo", "app-bot", "gone"]
    platform.people.update(
        {
            "app-bot": member("app-bot", is_bot=True, email=""),
            "gone": member("gone", deactivated=True, email=""),
        }
    )
    return platform


def checker(
    platform: MemoryPlatform, loom_client: LoomClient, clock: Clock
) -> audience.MembershipCheck:
    cfg = AudienceConfig()
    directory = audience.Directory(platform, cfg, clock=clock)
    return audience.MembershipCheck(platform, directory, loom_client, cfg, clock=clock)


async def test_every_member_in_the_group_passes_and_is_kept_for_the_cache_time(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.members["group:eng"] = {"ana@example.com", "bo@example.com"}
    clock = Clock()
    check = checker(private_channel, loom_client, clock)
    assert await check.check(REF, "group:eng", request_id="chat-1") == OK
    # Bots and deactivated accounts are no readers of the answer.
    [asked] = fake_loom.members_asked
    assert (asked["group"], asked["persons"]) == (
        "group:eng",
        ["ana@example.com", "bo@example.com"],
    )
    assert await check.check(REF, "group:eng", request_id="chat-2") == OK
    assert len(fake_loom.members_asked) == 1
    clock.now += 600
    assert await check.check(REF, "group:eng", request_id="chat-3") == OK
    assert len(fake_loom.members_asked) == 2


async def test_a_member_outside_the_group_fails_the_check(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.members["group:eng"] = {"ana@example.com"}
    check = checker(private_channel, loom_client, Clock())
    assert await check.check(REF, "group:eng", request_id="chat-1") == OUTSIDE


async def test_a_member_without_a_verified_email_fails_before_any_loom_call(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    private_channel.people["bo"] = member("bo", email_verified=False)
    check = checker(private_channel, loom_client, Clock())
    result = await check.check(REF, "group:eng", request_id="chat-1")
    assert result == MemberResult(False, "unmapped_member")
    assert fake_loom.members_asked == []


async def test_a_guest_among_the_members_fails_before_any_loom_call(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    private_channel.people["bo"] = member("bo", is_guest=True)
    check = checker(private_channel, loom_client, Clock())
    result = await check.check(REF, "group:eng", request_id="chat-1")
    assert result == MemberResult(False, "guest_member")
    assert fake_loom.members_asked == []


async def test_a_conversation_now_public_is_named_so(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    private_channel.conversations["channel-1"] = ConversationInfo("public", external=False)
    check = checker(private_channel, loom_client, Clock())
    result = await check.check(REF, "group:eng", request_id="chat-1")
    assert result == MemberResult(False, "became_public")
    assert fake_loom.members_asked == []


async def test_a_failed_lookup_fails_the_check_and_is_never_kept(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.members["group:eng"] = {"ana@example.com", "bo@example.com"}
    fake_loom.members_error = REFUSED
    check = checker(private_channel, loom_client, Clock())
    failed = MemberResult(False, "lookup_failed")
    assert await check.check(REF, "group:eng", request_id="chat-1") == failed
    fake_loom.members_error = None
    private_channel.conversation_error = PlatformError("internal_error", retryable=True)
    unread = MemberResult(False, "platform_failed")
    assert await check.check(REF, "group:eng", request_id="chat-2") == unread
    private_channel.conversation_error = None
    assert await check.check(REF, "group:eng", request_id="chat-3") == OK


@pytest.mark.parametrize("listed", [[], ["app-bot", "gone"]], ids=["no_one", "no_reader"])
async def test_a_conversation_listed_with_no_reader_fails_the_check_and_is_never_kept(
    private_channel: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    listed: list[str],
) -> None:
    fake_loom.members["group:eng"] = {"ana@example.com", "bo@example.com"}
    members = private_channel.members_of["channel-1"]
    private_channel.members_of["channel-1"] = listed
    check = checker(private_channel, loom_client, Clock())
    # The asker is a member: a list with no reader is no answer, never a group all in.
    unread = MemberResult(False, "platform_failed")
    assert await check.check(REF, "group:eng", request_id="chat-1") == unread
    assert fake_loom.members_asked == []
    private_channel.members_of["channel-1"] = members
    assert await check.check(REF, "group:eng", request_id="chat-2") == OK


async def test_a_check_reads_the_members_afresh_so_a_joiner_counts_within_the_cache_time(
    private_channel: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.members["group:eng"] = {"ana@example.com", "bo@example.com"}
    clock = Clock()
    cfg = AudienceConfig()
    directory = audience.Directory(private_channel, cfg, clock=clock)
    check = audience.MembershipCheck(private_channel, directory, loom_client, cfg, clock=clock)
    # A turn read the members just before a check that failed, which is never kept.
    await directory.members(REF)
    fake_loom.members_error = REFUSED
    failed = MemberResult(False, "lookup_failed")
    assert await check.check(REF, "group:eng", request_id="chat-1") == failed
    fake_loom.members_error = None
    clock.now += 1
    private_channel.members_of["channel-1"].append("cy")
    # The next check, almost a cache time later, sees who joined: what it keeps is no
    # older than the cache time.
    clock.now += cfg.membership_cache_s - 10
    assert await check.check(REF, "group:eng", request_id="chat-2") == OUTSIDE


async def test_a_large_conversation_is_checked_in_bounded_lists(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    ids = [f"p{i}" for i in range(audience.MEMBERS_IN_CHUNK + 1)]
    platform.members_of["channel-1"] = ids
    platform.people = {i: member(i) for i in ids}
    fake_loom.members["group:eng"] = {f"{i}@example.com" for i in ids}
    check = checker(platform, loom_client, Clock())
    assert await check.check(REF, "group:eng", request_id="chat-1") == OK
    sizes = [len(asked["persons"]) for asked in fake_loom.members_asked]
    assert sizes == [audience.MEMBERS_IN_CHUNK, 1]


async def member_of(
    directory: audience.Directory, platform: MemoryPlatform, user_id: str
) -> Person:
    """The person, as the directory serves them as the one member of a conversation."""
    platform.members_of["channel-1"] = [user_id]
    [found] = await directory.members(REF, fresh=True)
    return found


async def test_the_directory_is_read_once_per_period_and_serves_its_people(
    platform: MemoryPlatform,
) -> None:
    platform.people = {"ana": member("ana"), "bo": member("bo")}
    clock = Clock()
    directory = audience.Directory(platform, AudienceConfig(), clock=clock)
    assert {p.user_id for p in await directory.everyone()} == {"ana", "bo"}
    await directory.everyone()
    assert (await member_of(directory, platform, "ana")).user_id == "ana"
    assert (platform.lookups["people"], platform.lookups["person"]) == (1, 0)
    clock.now += 3600
    await directory.everyone()
    assert platform.lookups["people"] == 2


async def test_a_failed_directory_read_is_tried_again_after_a_wait(
    platform: MemoryPlatform,
) -> None:
    platform.people = {"cy": member("cy")}
    platform.people_error = PlatformError("internal_error", retryable=True)
    clock = Clock()
    directory = audience.Directory(platform, AudienceConfig(), clock=clock)
    with pytest.raises(PlatformError):
        await directory.everyone()
    # A person is looked up alone while the directory holds none, its read not repeated.
    assert (await member_of(directory, platform, "ana")).user_id == "ana"
    assert (platform.lookups["people"], platform.lookups["person"]) == (1, 1)
    platform.people_error = None
    clock.now += audience.DIRECTORY_RETRY_S
    await member_of(directory, platform, "bo")
    await directory.everyone()
    assert platform.lookups["people"] == 2


async def test_a_directory_read_refused_for_a_fixable_reason_is_tried_again_after_a_wait(
    platform: MemoryPlatform,
) -> None:
    platform.people = {"ana": member("ana")}
    platform.people_error = PlatformError("missing_scope", retryable=False)
    clock = Clock()
    directory = audience.Directory(platform, AudienceConfig(), clock=clock)
    with pytest.raises(PlatformError):
        await directory.everyone()
    # Installing the app again fixes it: read again a minute later, not a period.
    platform.people_error = None
    clock.now += audience.DIRECTORY_RETRY_S
    await directory.everyone()
    assert platform.lookups["people"] == 2


async def test_a_stale_directory_serves_its_people_while_it_is_read_again(
    platform: MemoryPlatform,
) -> None:
    platform.people = {"ana": member("ana"), "bo": member("bo")}
    clock = Clock()
    cfg = AudienceConfig()
    directory = audience.Directory(platform, cfg, clock=clock)
    await directory.everyone()
    clock.now += cfg.group_check_s
    platform.people["ana"] = member("ana", is_guest=True)
    # Served as the last read found her, the next read started in the background.
    assert not (await member_of(directory, platform, "ana")).is_guest
    await asyncio.sleep(0)
    assert platform.lookups["people"] == 2
    assert (await member_of(directory, platform, "ana")).is_guest
    # Two periods past the last read that succeeded, a person is looked up alone.
    platform.people_error = PlatformError("internal_error", retryable=True)
    clock.now += 2 * cfg.group_check_s
    platform.people["bo"] = member("bo", deactivated=True)
    assert (await member_of(directory, platform, "bo")).deactivated
    assert platform.lookups["person"] == 1
    await asyncio.sleep(0)  # the read that fails, logged


async def test_members_the_directory_does_not_hold_are_looked_up_a_few_at_a_time(
    platform: MemoryPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.members_of["channel-1"] = [f"p{i}" for i in range(3 * audience.LOOKUPS_AT_ONCE)]
    at_once = peak = 0
    looked_up = platform.person

    async def person(user_id: str) -> Person:
        nonlocal at_once, peak
        at_once += 1
        peak = max(peak, at_once)
        await asyncio.sleep(0)
        at_once -= 1
        return await looked_up(user_id)

    monkeypatch.setattr(platform, "person", person)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    found = await directory.members(REF)
    assert [p.user_id for p in found] == platform.members_of["channel-1"]
    assert peak == audience.LOOKUPS_AT_ONCE


def many_members(platform: MemoryPlatform) -> list[str]:
    """More members of the conversation than one round of lookups, all in the directory."""
    ids = [f"p{i}" for i in range(3 * audience.LOOKUPS_AT_ONCE)]
    platform.people = {user_id: member(user_id) for user_id in ids}
    platform.members_of["channel-1"] = ids
    return ids


async def test_a_turn_with_many_members_waits_for_the_first_directory_read(
    platform: MemoryPlatform,
) -> None:
    ids = many_members(platform)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    assert [p.user_id for p in await directory.members(REF)] == ids
    assert (platform.lookups["people"], platform.lookups["person"]) == (1, 0)


async def test_a_directory_read_that_lands_between_lookups_serves_the_rest(
    platform: MemoryPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = many_members(platform)
    gate, landed = asyncio.Event(), asyncio.Event()
    listed, looked_up = platform.everyone, platform.person

    async def slow_read() -> list[Person]:
        await gate.wait()
        landed.set()
        return await listed()

    async def person(user_id: str) -> Person:
        gate.set()
        await landed.wait()
        return await looked_up(user_id)

    monkeypatch.setattr(platform, "everyone", slow_read)
    monkeypatch.setattr(platform, "person", person)
    # The read does not land within the wait, so the turn starts its lookups.
    monkeypatch.setattr(audience, "DIRECTORY_WAIT_S", 0.01)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    assert [p.user_id for p in await directory.members(REF)] == ids
    assert platform.lookups["person"] == audience.LOOKUPS_AT_ONCE


async def test_a_turn_may_look_up_only_a_few_members_alone_while_no_directory_serves(
    platform: MemoryPlatform,
) -> None:
    platform.people_error = PlatformError("too_many_people", retryable=False)
    ids = [f"p{i}" for i in range(audience.LOOKUPS_WITHOUT_DIRECTORY + 1)]
    platform.members_of["channel-1"] = ids
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    with pytest.raises(PlatformError) as failed:
        await directory.members(REF)
    assert failed.value.code == audience.DIRECTORY_UNREAD
    assert platform.lookups["person"] == 0
    # As many as it may look up alone are.
    platform.members_of["channel-1"] = ids[1:]
    assert [p.user_id for p in await directory.members(REF, fresh=True)] == ids[1:]
    assert platform.lookups["person"] == audience.LOOKUPS_WITHOUT_DIRECTORY


async def test_a_directory_the_platform_cannot_give_is_read_again_a_period_later(
    platform: MemoryPlatform,
) -> None:
    platform.people_error = PlatformError("too_many_people", retryable=False)
    clock = Clock()
    cfg = AudienceConfig()
    directory = audience.Directory(platform, cfg, clock=clock)
    with pytest.raises(PlatformError):
        await directory.everyone()
    # Past the retry wait, a count still gets the failure, with no read of the directory.
    clock.now += audience.DIRECTORY_RETRY_S
    with pytest.raises(PlatformError):
        await directory.everyone()
    assert platform.lookups["people"] == 1
    clock.now += cfg.group_check_s
    with pytest.raises(PlatformError):
        await directory.everyone()
    assert platform.lookups["people"] == 2


async def test_a_closed_directory_cancels_its_read_in_flight(
    platform: MemoryPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = asyncio.Event()

    async def hanging() -> list[Person]:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return []

    monkeypatch.setattr(platform, "everyone", hanging)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    directory.refresh()
    await asyncio.sleep(0)
    await directory.close()
    assert stopped.is_set()


pytest_backend = pytest.mark.parametrize("backend", ["embedded"], indirect=True)
GROUP = "group:staff"
LEASE = f"group_check_lease:{GROUP}"
RESULT = f"group_check:{GROUP}"


def group_check(
    platform: MemoryPlatform,
    loom_client: LoomClient,
    store: Store,
    holder: str = "replica-a",
    *,
    directory: audience.Directory | None = None,
    slept: list[float] | None = None,
    clock: Callable[[], float] = time.time,
    paced: Callable[[float], Awaitable[None]] | None = None,
) -> audience.GroupCheck:
    """A count of `group:staff`, whose pacing waits are recorded in `slept`, not waited,
    or taken by `paced`, and whose counts age on `clock`."""
    cfg = AudienceConfig(workspace="group:staff")
    waits = [] if slept is None else slept

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    directory = directory or audience.Directory(platform, cfg)
    return audience.GroupCheck(
        cfg, store, directory, loom_client, holder=holder, sleep=paced or sleep, clock=clock
    )


@pytest_backend
async def test_the_group_count_finds_each_full_member_outside_it(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    people = [member(f"p{i}") for i in range(12)]
    platform.people = {p.user_id: p for p in people}
    platform.people |= {
        "guest": member("guest", is_guest=True),
        "bot": member("bot", is_bot=True),
        "gone": member("gone", deactivated=True),
        "stranger": member("stranger", external=True),
        "unverified": member("unverified", email_verified=False),
    }
    fake_loom.members["group:staff"] = {f"p{i}@example.com" for i in range(12)} - {
        "p3@example.com",
        "p8@example.com",
    }
    check = group_check(platform, loom_client, store)
    assert await check.states() == {"group:staff": audience.UNCHECKED}
    await check.run(GROUP, request_id="chat-1")
    # Two outside the group, and one with no verified email counted as outside.
    assert await check.states() == {"group:staff": GroupState(3)}
    stored = json.loads(await store.meta_get(RESULT) or "{}")
    assert (stored["outside"], stored["capped"]) == (3, False)


@pytest_backend
async def test_the_group_count_stops_at_its_cap(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    people = [member(f"p{i}") for i in range(audience.OUTSIDE_CAP + 10)]
    platform.people = {p.user_id: p for p in people}
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    [state] = (await check.states()).values()
    assert (state.outside, state.capped, state.count) == (
        audience.OUTSIDE_CAP,
        True,
        f"{audience.OUTSIDE_CAP} or more",
    )


@pytest_backend
async def test_the_count_asks_about_a_second_half_only_when_the_first_holds_someone(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people = {f"p{i}": member(f"p{i}") for i in range(4)}
    fake_loom.members["group:staff"] = {"p0@example.com", "p1@example.com", "p2@example.com"}
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    # The first half holds no one outside, so the second does: it is split with no call,
    # and the person it leaves alone is asked about before being counted.
    asked = [body["persons"] for body in fake_loom.members_asked]
    emails = [f"p{i}@example.com" for i in range(4)]
    assert asked == [emails, emails[:2], emails[2:3], emails[3:]]
    assert await check.states() == {"group:staff": GroupState(1)}


@pytest_backend
async def test_a_person_who_joined_while_the_count_narrowed_to_them_is_not_counted(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.people = {f"p{i}": member(f"p{i}") for i in range(4)}
    fake_loom.members["group:staff"] = {"p0@example.com", "p1@example.com", "p2@example.com"}
    members_in = loom_client.members_in

    async def joined(group: str, persons: list[str], *, request_id: str) -> bool:
        held = await members_in(group, persons, request_id=request_id)
        fake_loom.members["group:staff"].add("p3@example.com")  # after the first call
        return held

    monkeypatch.setattr(loom_client, "members_in", joined)
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    assert len(fake_loom.members_asked) == 4
    assert await check.states() == {"group:staff": GroupState(0)}


@pytest_backend
async def test_a_directory_that_lists_no_one_fails_the_count(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    # The asker is a person of the workspace: never an empty directory taken for a
    # complete group.
    assert await check.states() == {"group:staff": failed(audience.NO_PEOPLE)}
    assert fake_loom.members_asked == []


@pytest_backend
async def test_one_replica_counts_each_group_per_period(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    await group_check(platform, loom_client, store, "replica-a").run(GROUP, request_id="chat-1")
    await group_check(platform, loom_client, store, "replica-b").run(GROUP, request_id="chat-2")
    assert len(fake_loom.members_asked) == 1


@pytest_backend
async def test_the_count_paces_its_calls_past_a_burst_and_holds_its_lease(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    backend: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.people = {f"p{i}": member(f"p{i}") for i in range(4)}
    slept: list[float] = []
    check = group_check(platform, loom_client, store, slept=slept)
    renew = store.meta_renew

    async def renewing(key: str, holder: str) -> bool:
        renewed = await renew(key, holder)
        # Each paced call renews the lease, so however long the count runs, no other
        # replica starts one.
        backend.clock.advance(3000)
        assert not await store.meta_lease(LEASE, "replica-b", 3600)
        return renewed

    monkeypatch.setattr(audience, "BURST", 2)
    monkeypatch.setattr(store, "meta_renew", renewing)
    await check.run(GROUP, request_id="chat-1")
    # Four outside: their list, its halves, then each person alone.
    assert len(fake_loom.members_asked) == 7
    assert slept == [audience.PACE_S] * 5
    assert await check.states() == {"group:staff": GroupState(4)}


@pytest_backend
@pytest.mark.parametrize(
    ("held_for", "calls"),
    [(0, 0), (1, 1)],
    ids=["while_the_directory_is_read", "between_paced_calls"],
)
async def test_a_count_whose_lease_another_replica_took_stores_nothing(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    held_for: int,
    calls: int,
) -> None:
    platform.people = {"ana": member("ana"), "bo": member("bo")}
    check = group_check(platform, loom_client, store)
    renewals = 0

    async def taken(key: str, holder: str) -> bool:
        nonlocal renewals
        renewals += 1
        return renewals <= held_for

    monkeypatch.setattr(audience, "BURST", 1)
    monkeypatch.setattr(store, "meta_renew", taken)
    await check.run(GROUP, request_id="chat-1")
    assert len(fake_loom.members_asked) == calls
    assert await check.states() == {"group:staff": audience.UNCHECKED}


async def test_a_read_in_flight_that_fails_fails_whoever_waits_for_it(
    platform: MemoryPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def unreadable() -> list[Person]:
        platform.lookups["people"] += 1
        await gate.wait()
        raise PlatformError("ratelimited", retryable=True)

    monkeypatch.setattr(platform, "everyone", unreadable)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    # A turn starts the read in the background; the count then waits for that read.
    await directory.members(REF)
    waiting = asyncio.create_task(directory.everyone())
    await asyncio.sleep(0)
    gate.set()
    with pytest.raises(PlatformError):
        await waiting
    assert platform.lookups["people"] == 1


@pytest_backend
async def test_a_count_after_a_failed_read_a_turn_started_stores_the_failure_not_a_count(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people_error = PlatformError("ratelimited", retryable=True)
    directory = audience.Directory(platform, AudienceConfig(), clock=Clock())
    platform.members_of["channel-1"] = ["ana"]
    await directory.members(REF)  # a turn's, which starts the read
    check = group_check(platform, loom_client, store, directory=directory)
    await check.run(GROUP, request_id="chat-1")
    # Never an empty directory taken for a complete group; the lease dropped, so the
    # next pass of any replica counts again.
    assert await check.states() == {"group:staff": failed("ratelimited")}
    assert fake_loom.members_asked == []
    assert await store.meta_lease(LEASE, "replica-b", 3600)


@pytest_backend
async def test_a_failed_count_drops_its_lease_for_the_next_pass(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members_error = REFUSED
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    # Stored as failed, with Loom's reason, so every replica warns of it.
    assert await check.states() == {"group:staff": failed("group_not_registered")}
    fake_loom.members_error = None
    fake_loom.members["group:staff"] = {"ana@example.com"}
    await group_check(platform, loom_client, store, "replica-b").run(GROUP, request_id="chat-2")
    assert await check.states() == {"group:staff": GroupState(0)}


@pytest_backend
async def test_a_failed_count_leaves_the_last_count_standing_for_two_periods(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    backend: Backend,
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    clock = Clock()
    check = group_check(platform, loom_client, store, clock=clock)
    await check.run(GROUP, request_id="chat-1")
    backend.clock.advance(3600)  # the period's lease ends
    clock.now += 3600
    fake_loom.members_error = REFUSED
    await check.run(GROUP, request_id="chat-2")
    assert len(fake_loom.members_asked) == 2
    # The latest failure stands beside the count, so readiness warns of it.
    standing = GroupState(0, failed="group_not_registered")
    assert await check.states() == {"group:staff": standing}
    # Every later count fails too: two periods after the last count, the group falls back.
    clock.now += 3599
    await check.run(GROUP, request_id="chat-3")
    assert await check.states() == {"group:staff": standing}
    clock.now += 1
    await check.run(GROUP, request_id="chat-4")
    assert len(fake_loom.members_asked) == 4
    assert await check.states() == {"group:staff": failed("group_not_registered")}


@pytest_backend
async def test_a_count_two_periods_old_with_none_since_is_overdue(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    backend: Backend,
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    clock = Clock()
    check = group_check(platform, loom_client, store, clock=clock)
    await check.run(GROUP, request_id="chat-1")
    backend.clock.advance(3601)  # the period's lease ends, and no count takes it
    clock.now += 2 * 3600 - 1
    assert await check.states() == {"group:staff": GroupState(0)}
    clock.now += 1
    assert await check.states() == {"group:staff": failed(audience.OVERDUE)}


@pytest_backend
async def test_a_count_running_past_two_periods_keeps_the_last_count_in_use(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    loom_client: LoomClient,
    store: Store,
    backend: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.people = {"ana": member("ana"), "bo": member("bo")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    clock = Clock()
    check = group_check(platform, loom_client, store, clock=clock)
    await check.run(GROUP, request_id="chat-1")
    backend.clock.advance(3601)
    clock.now += 2 * 3600
    assert await check.states() == {"group:staff": failed(audience.OVERDUE)}
    seen: list[dict[str, GroupState]] = []

    async def paced(seconds: float) -> None:
        # The next count, run long after the last: its lease is held and renewed.
        seen.append(await check.states())

    monkeypatch.setattr(audience, "BURST", 1)
    running = group_check(platform, loom_client, store, "replica-b", clock=clock, paced=paced)
    await running.run(GROUP, request_id="chat-2")
    assert seen == [{"group:staff": GroupState(1)}] * 2


@pytest_backend
@pytest.mark.parametrize(("code", "kept"), [("too_many_people", True), ("missing_scope", False)])
async def test_only_a_directory_past_the_adapter_s_bound_keeps_the_count_s_lease(
    platform: MemoryPlatform, loom_client: LoomClient, store: Store, code: str, kept: bool
) -> None:
    platform.people_error = PlatformError(code, retryable=False)
    check = group_check(platform, loom_client, store)
    await check.run(GROUP, request_id="chat-1")
    assert await check.states() == {"group:staff": failed(code)}
    # Past the bound, no replica reads the whole directory again before the period ends;
    # a missing scope, fixed by installing the app again, is counted at the next pass.
    assert await store.meta_lease(LEASE, "replica-b", 3600) is not kept
    assert platform.lookups["people"] == 1


@pytest_backend
async def test_a_failed_count_leaves_a_lease_another_replica_took(
    platform: MemoryPlatform,
    loom_client: LoomClient,
    store: Store,
    backend: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted = json.dumps({"outside": 0, "capped": False, "checked_at": "2026-05-04T09:00:00"})

    async def slow_read() -> list[Person]:
        # The directory's read outlasts the period: another replica takes the lease and
        # stores its count before the read fails.
        backend.clock.advance(3600)
        assert await store.meta_lease(LEASE, "replica-b", 3600)
        await store.meta_put(RESULT, counted)
        raise PlatformError("ratelimited", retryable=True)

    monkeypatch.setattr(platform, "everyone", slow_read)
    await group_check(platform, loom_client, store).run(GROUP, request_id="chat-1")
    # Neither its lease nor its count is touched.
    assert await store.meta_get(LEASE) == "replica-b"
    assert await store.meta_get(RESULT) == counted


def failed(why: str) -> GroupState:
    return dataclasses.replace(audience.UNCHECKED, failed=why)


MAP = {"map": {"channel-1": "group:eng", "channel-2": "group:eng", "channel-3": "group:eng"}}


def map_check(
    platform: MemoryPlatform,
    store: Store,
    cfg: dict[str, Any] = MAP,
    holder: str = "replica-a",
    *,
    slept: list[float] | None = None,
    clock: Callable[[], float] = time.time,
) -> audience.MapCheck:
    waits = [] if slept is None else slept

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    return audience.MapCheck(
        AudienceConfig(**cfg), store, platform, holder=holder, sleep=sleep, clock=clock
    )


@pytest_backend
async def test_the_map_s_read_paces_its_lookups_past_a_burst_and_holds_its_lease(
    platform: MemoryPlatform,
    store: Store,
    backend: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    slept: list[float] = []
    check = map_check(platform, store, slept=slept)
    renew = store.meta_renew

    async def renewing(key: str, holder: str) -> bool:
        renewed = await renew(key, holder)
        backend.clock.advance(3000)
        assert not await store.meta_lease("map_check_lease", "replica-b", 3600)
        return renewed

    monkeypatch.setattr(audience, "BURST", 1)
    monkeypatch.setattr(store, "meta_renew", renewing)
    await check.run()
    assert slept == [audience.PACE_S] * 2
    assert await check.public() == ["channel-2"]


@pytest_backend
async def test_a_map_read_whose_lease_another_replica_took_stores_nothing(
    platform: MemoryPlatform, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)

    async def taken(key: str, holder: str) -> bool:
        return False

    monkeypatch.setattr(audience, "BURST", 1)
    monkeypatch.setattr(store, "meta_renew", taken)
    check = map_check(platform, store)
    await check.run()
    assert platform.lookups["conversation"] == 1
    assert await check.public() == []


@pytest_backend
async def test_a_replica_reads_and_stores_only_the_conversations_its_own_map_lists(
    platform: MemoryPlatform, store: Store, backend: Backend
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    first = map_check(platform, store)
    await first.run()
    # A replica whose map dropped the entry, as during a config rollout, takes the next
    # period: it never names the entry public, and leaves it as the first found it.
    backend.clock.advance(3601)
    other = map_check(platform, store, {"map": {"channel-2": "group:eng"}}, "replica-b")
    await other.run()
    assert platform.lookups["conversation"] == len(MAP["map"]) + 1
    assert await other.public() == []
    assert await first.public() == ["channel-1"]


@pytest_backend
async def test_an_entry_no_read_listed_for_two_periods_no_longer_counts(
    platform: MemoryPlatform, store: Store, backend: Backend
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    clock = Clock()
    await map_check(platform, store, clock=clock).run()
    # The entry leaves every config and the conversation is made private; a replica of
    # that config reads the rest of the map the next period.
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    rest = map_check(platform, store, {"map": {"channel-2": "group:eng"}}, "replica-b", clock=clock)
    backend.clock.advance(3601)
    clock.now += 3601
    await rest.run()
    # Listed again two periods after a read last listed it, the entry is not named public,
    # though a read holds the lease, and the next read drops it.
    clock.now += 3600
    again = map_check(
        platform, store, {"map": {"channel-1": "group:eng"}}, "replica-c", clock=clock
    )
    assert await again.public() == []
    backend.clock.advance(3601)
    await rest.run()
    assert json.loads(await store.meta_get("map_check") or "{}")["public"] == {}


@pytest_backend
async def test_an_entry_the_latest_read_listed_counts_while_the_next_read_runs(
    platform: MemoryPlatform, store: Store, backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    clock = Clock()
    check = map_check(platform, store, clock=clock)
    await check.run()
    reading = asyncio.Event()

    async def endless(ref: ConversationRef) -> ConversationInfo:
        reading.set()
        await asyncio.Event().wait()
        raise AssertionError("the map's read never ends")

    monkeypatch.setattr(platform, "conversation", endless)
    backend.clock.advance(3601)
    clock.now += 3601
    running = asyncio.create_task(check.run())
    try:
        await reading.wait()
        # Two periods after the latest read ended, the next one still runs, as a long map
        # read may: the entry counts until it ends.
        clock.now += 3600
        assert await check.public() == ["channel-1"]
        backend.clock.advance(3601)  # the lease ends, with no read running
        assert await check.public() == []
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

"""Whom an answer is read for: the rules in order, the echo check, the withheld note, the
membership check of a mapped private conversation and the count of each group's full
members outside it."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app import audience
from loom_chat_app.adapters.base import ConversationInfo, ConversationRef, PlatformError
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
REFUSED = (403, {"code": "AUTH_INSUFFICIENT", "message": "may not check that group"})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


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
        ({"legs": [{"leg": "knowledge", "state": "skipped", "reason": "budget"}]}, False),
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
    assert await check.check(REF, "group:eng", request_id="chat-2") == failed
    private_channel.conversation_error = None
    assert await check.check(REF, "group:eng", request_id="chat-3") == OK


async def test_a_large_conversation_is_checked_in_bounded_lists(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    ids = [f"p{i}" for i in range(audience.MEMBERS_IN_CHUNK + 1)]
    platform.members_of["channel-1"] = ids
    fake_loom.members["group:eng"] = {f"{i}@example.com" for i in ids}
    check = checker(platform, loom_client, Clock())
    assert await check.check(REF, "group:eng", request_id="chat-1") == OK
    sizes = [len(asked["persons"]) for asked in fake_loom.members_asked]
    assert sizes == [audience.MEMBERS_IN_CHUNK, 1]


async def test_the_directory_is_read_once_per_period_and_serves_its_people(
    platform: MemoryPlatform,
) -> None:
    platform.people = {"ana": member("ana"), "bo": member("bo")}
    clock = Clock()
    directory = audience.Directory(platform, AudienceConfig(), clock=clock)
    assert {p.user_id for p in await directory.everyone()} == {"ana", "bo"}
    await directory.everyone()
    assert (await directory.person("ana")).user_id == "ana"
    assert (platform.lookups["people"], platform.lookups["person"]) == (1, 0)
    clock.now += 3600
    await directory.everyone()
    assert platform.lookups["people"] == 2


async def test_a_failed_directory_read_is_tried_again_after_a_wait(
    platform: MemoryPlatform,
) -> None:
    platform.people_error = PlatformError("internal_error", retryable=True)
    clock = Clock()
    directory = audience.Directory(platform, AudienceConfig(), clock=clock)
    with pytest.raises(PlatformError):
        await directory.everyone()
    # A person is looked up alone while the directory holds none, its read not repeated.
    assert (await directory.person("ana")).user_id == "ana"
    assert (platform.lookups["people"], platform.lookups["person"]) == (1, 1)
    platform.people_error = None
    clock.now += audience.DIRECTORY_RETRY_S
    await directory.person("bo")
    await directory.everyone()
    assert platform.lookups["people"] == 2


pytest_backend = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


def group_check(
    platform: MemoryPlatform, loom_client: LoomClient, store: Store, holder: str = "replica-a"
) -> audience.GroupCheck:
    cfg = AudienceConfig(workspace="group:staff")
    directory = audience.Directory(platform, cfg)
    return audience.GroupCheck(cfg, store, directory, loom_client, holder=holder)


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
    await check.run(request_id="chat-1")
    # Two outside the group, and one with no verified email counted as outside.
    assert await check.states() == {"group:staff": GroupState(3)}
    stored = json.loads(await store.meta_get("group_check:group:staff") or "{}")
    assert (stored["outside"], stored["capped"]) == (3, False)


@pytest_backend
async def test_the_group_count_stops_at_its_cap(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    people = [member(f"p{i}") for i in range(audience.OUTSIDE_CAP + 10)]
    platform.people = {p.user_id: p for p in people}
    check = group_check(platform, loom_client, store)
    await check.run(request_id="chat-1")
    [state] = (await check.states()).values()
    assert (state.outside, state.capped, state.count) == (
        audience.OUTSIDE_CAP,
        True,
        f"{audience.OUTSIDE_CAP} or more",
    )


@pytest_backend
async def test_one_replica_counts_each_group_per_period(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    await group_check(platform, loom_client, store, "replica-a").run(request_id="chat-1")
    await group_check(platform, loom_client, store, "replica-b").run(request_id="chat-2")
    assert len(fake_loom.members_asked) == 1


@pytest_backend
async def test_a_failed_count_drops_its_lease_for_the_next_pass(
    platform: MemoryPlatform, fake_loom: FakeLoom, loom_client: LoomClient, store: Store
) -> None:
    platform.people = {"ana": member("ana")}
    fake_loom.members_error = REFUSED
    check = group_check(platform, loom_client, store)
    await check.run(request_id="chat-1")
    assert await check.states() == {"group:staff": audience.UNCHECKED}
    fake_loom.members_error = None
    fake_loom.members["group:staff"] = {"ana@example.com"}
    await group_check(platform, loom_client, store, "replica-b").run(request_id="chat-2")
    assert await check.states() == {"group:staff": GroupState(0)}

"""A bot reading mirrored copies on its own token reads a copy whose list names a
principal a namespace administrator mapped one of the bot's labels to, on the copy's
source, and nothing else, and so does the assistant's answer to a question asked on that
token; a mapped user Loom knows as a person admits nothing, and one whose lookup failed
admits nothing and marks the answer the server's, whatever private work the read runs in;
a delegated or acting-for token, and a person's, reads no bot row, and only a bot whose
row declares a label reads the registry's options. The registry, the mirrors, the copies,
the memberships, the bot rows, the directory and the clock are fakes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, machines, namespace_labels, reader_identity
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import (
    BotReader,
    PersonCheck,
    ReaderIdentity,
    bot_name,
    bot_reader,
)
from server.core import request_work
from server.core.diagnostics import private_work
from server.knowledge.app import (
    connected_accounts,
    source_listing,
    source_profile,
    source_publication,
)
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import sources as source_store
from server.observability import degradations
from server.operations.base import Role

SID = "11111111-1111-4111-8111-111111111111"
OTHER_SID = "22222222-2222-4222-8222-222222222222"
MIRROR = "acl-" + "1" * 24
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _bot_auth(**changes: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": "sa:triage",
        "org": "acme",
        "namespaces": ("docs",),
        "roles": (Role.VIEWER,),
        "is_service_account": True,
    }
    return AuthInfo(**{**fields, **changes})


def _options(mapping: dict[str, list[str]]) -> str:
    return json.dumps({"reads_as": mapping}) if mapping else "{}"


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.auth = _bot_auth()
        self.bot_rows: list[str] = []
        self.bot_down = False
        self.labels = ["support"]
        # The source's stored mapping, by source id.
        self.mappings: dict[str, dict[str, list[str]]] = {
            SID: {"support": ["user:ann@example.com", "group:eng"]},
            OTHER_SID: {},
        }
        self.lists: dict[str, AccessList] = {
            SID: AccessList(emails=("ann@example.com",)),
            OTHER_SID: AccessList(emails=("ann@example.com",)),
        }
        self.groups: list[dict[str, Any]] = []
        self.groups_down = False
        # The addresses the directory knows as a person's, and each set of addresses asked.
        self.persons: set[str] = set()
        self.persons_asked: list[list[str]] = []
        self.sources_asked: list[dict[str, Any]] = []
        self.reader = AsyncMock(
            return_value=ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
        )
        monkeypatch.setattr(app, "current_auth", lambda: self.auth)
        monkeypatch.setattr(app.settings, "auth_required", True)
        monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", 3600)
        monkeypatch.setattr(app, "now", lambda: NOW)
        monkeypatch.setattr(app, "check_authorized", AsyncMock())
        monkeypatch.setattr(app, "resolve_reader", self.reader)
        monkeypatch.setattr(app, "canonical_subject", AsyncMock(return_value="ann@example.com"))
        monkeypatch.setattr(app.pg, "enabled", lambda: False)
        monkeypatch.setattr(app.store, "active_sources", self.active_sources)
        monkeypatch.setattr(
            app.mirrors_repo, "mirrors_of", AsyncMock(return_value={MIRROR: "docs"})
        )
        monkeypatch.setattr(app.store, "listings", self.listings)
        monkeypatch.setattr(app.store, "metadata", self.metadata)
        monkeypatch.setattr(app.store, "group_members", self.group_members)
        monkeypatch.setattr(app.store, "heads", AsyncMock(return_value={}))
        monkeypatch.setattr(machines, "get", self.bot_row)
        monkeypatch.setattr(app, "persons_among", self.persons_among)

    async def persons_among(self, org: str, addresses: Any) -> frozenset[str]:
        asked = sorted(set(addresses))
        self.persons_asked.append(asked)
        return frozenset(a for a in asked if a in self.persons)

    async def bot_row(self, name: str, **_: Any) -> dict[str, Any] | None:
        self.bot_rows.append(name)
        if self.bot_down:
            raise ConnectionError("store down")
        if name != "triage":
            return None
        return {"name": "triage", "org": "acme", "reads_as": list(self.labels)}

    async def active_sources(self, org: str, namespaces: list[str], **kw: Any) -> list[Any]:
        self.sources_asked.append(kw)
        return [
            {
                "namespace": "docs",
                "source_id": sid,
                **({"options_json": _options(m)} if kw.get("mappings") else {}),
            }
            for sid, m in self.mappings.items()
        ]

    async def listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [{"namespace": MIRROR, "source_id": sid, "started_at": NOW} for _, sid in pairs]

    async def metadata(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "org": "acme",
                "namespace": MIRROR,
                "source_uri": uri,
                "tags": ["source-id:" + uri.rpartition("#")[2]],
                "version": 10,
                "revision": 0,
                "superseded_at": None,
                "access_json": to_json(self.lists[uri.rpartition("#")[2]]),
            }
            for _, uri in pairs
        ]

    async def group_members(
        self, org: str, wanted: list[tuple[str, str, str]], emails: frozenset[str]
    ) -> list[dict[str, Any]]:
        if self.groups_down:
            raise ConnectionError("store down")
        return [g for g in self.groups if (g["namespace"], g["source_id"], g["group"]) in wanted]

    def group(self, name: str, *, deleted: bool = False, age: timedelta = timedelta()) -> None:
        """A membership row of the group, which lists none of the bot's addresses."""
        self.groups.append(
            {
                "namespace": MIRROR,
                "source_id": SID,
                "group": name,
                "members": ["lee@example.com"],
                "deleted": deleted,
                "read_at": NOW - age,
            }
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    token = request_work._current.set(None)
    request_work.begin()
    yield _World(monkeypatch)
    request_work._current.reset(token)


def candidate(sid: str = SID) -> dict[str, Any]:
    uri = "gdrive:file#" + sid
    return {"namespace": MIRROR, "source_uri": uri, "doc_version": 10, "revision": 0}


async def _admitted(*candidates: dict[str, Any]) -> list[str]:
    plan = await app.prepare("acme", ["docs"])
    return [a.candidate["source_uri"] for a in await plan.check(list(candidates), chunks=True)]


async def test_a_bot_reads_a_copy_whose_list_names_the_email_its_label_maps_to(world):
    assert await _admitted(candidate()) == [candidate()["source_uri"]]
    # Another source's copy names the same email, and that source maps nothing.
    assert await _admitted(candidate(OTHER_SID)) == []
    world.lists[SID] = AccessList(emails=("bob@example.com",))
    assert await _admitted(candidate()) == []
    # The registry was read with the options only because the caller is a bot.
    assert all(kw.get("mappings") for kw in world.sources_asked)


@pytest.mark.parametrize(
    ("labels", "mapped", "admitted"),
    [
        (["support"], {"support": ["user:ann@example.com"]}, True),
        (["billing", "support"], {"support": ["user:ann@example.com"]}, True),
        (["billing"], {"support": ["user:ann@example.com"]}, False),
        ([], {"support": ["user:ann@example.com"]}, False),
        (["support"], {}, False),
    ],
)
async def test_only_a_label_the_bot_declares_and_the_source_maps_admits(
    world, labels, mapped, admitted
):
    world.labels, world.mappings[SID] = labels, mapped
    assert bool(await _admitted(candidate())) is admitted


async def test_a_bot_is_never_admitted_as_the_owner_or_a_domain_of_a_list(world):
    world.lists[SID] = AccessList(owner="ann@example.com", domains=("example.com",))
    assert await _admitted(candidate()) == []
    world.lists[SID] = AccessList(anyone=True)
    assert await _admitted(candidate()) == [candidate()["source_uri"]]


@pytest.mark.parametrize(
    ("row", "admitted"),
    [
        ({}, True),
        ({"deleted": True}, False),
        ({"age": timedelta(seconds=3601)}, False),
        (None, False),
    ],
)
async def test_a_mapped_group_admits_while_a_current_row_says_it_exists(world, row, admitted):
    """Its members do not matter: the mapping says the bot reads as the group."""
    world.lists[SID] = AccessList(groups=("eng",))
    if row is not None:
        world.group("eng", **row)
    assert bool(await _admitted(candidate())) is admitted


async def test_an_unread_membership_admits_no_copy_and_fails_the_check(world):
    world.lists[SID] = AccessList(groups=("eng",))
    world.group("eng")
    world.groups_down = True
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.failed


async def test_a_group_the_source_does_not_map_admits_no_bot(world):
    world.lists[SID] = AccessList(groups=("ops",))
    world.group("ops")
    assert await _admitted(candidate()) == []


async def test_labels_are_read_from_the_bots_row_and_a_save_here_is_read_at_once(world):
    assert await _admitted(candidate())
    assert await _admitted(candidate())
    assert world.bot_rows == ["triage"]  # kept within the memo
    world.labels = ["billing"]
    authz.forget_ended("bot", "triage")
    assert await _admitted(candidate()) == []
    assert world.bot_rows == ["triage", "triage"]


async def test_an_unread_bot_row_reads_no_copy_and_says_the_mirror_is_unread(world):
    world.bot_down = True
    degradations.begin()
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.unread and degradations.current() == ["knowledge: mirror_unread"]


@pytest.mark.parametrize(
    "changes",
    [
        {"creator": "ann@example.com", "parents": ("t1",)},
        # A token the bot made from its own, and a claim whose token names another creator.
        {"creator": "sa:triage", "parents": ("t1",)},
        {"creator": "ann@example.com", "parents": ("t1",), "reads_as_bot": True},
        {"impersonated_by": "sa:host"},
        {"act": "sa:host"},
        {"read_user_id": "ann@example.com"},
        {"agent_principal": "agent:scout"},
        {"subject": "sa:triage:scout"},
        {"is_service_account": False, "subject": "ann@example.com", "session_id": "s1"},
    ],
)
async def test_any_other_token_reads_no_bot_row_and_no_mapping(world, changes):
    world.auth = _bot_auth(**changes)
    assert bot_name(world.auth) == ""
    assert await bot_reader(world.auth, "acme") is None
    await app.prepare("acme", ["docs"])
    assert world.bot_rows == []
    assert not any(kw.get("mappings") for kw in world.sources_asked)


@pytest.mark.parametrize(
    ("subject", "labels"),
    [("sa:agent-1a2b3c", ["support"]), ("sa:triage", [])],
)
async def test_a_service_account_with_no_labelled_bot_maps_nothing_and_reads_no_options(
    world, subject, labels
):
    """A self-signup agent's or a CLI-minted service token is a bot's on the token alone:
    one memoised row read says no bot holds the name, or that its bot declares no label,
    and the registry is then read without its options."""
    world.auth, world.labels = _bot_auth(subject=subject), labels
    name = subject.removeprefix("sa:")
    assert bot_name(world.auth) == name
    plan = await app.prepare("acme", ["docs"])
    assert plan.bot is None and plan.mappings == {}
    assert await plan.check([candidate()], chunks=True) == []
    await app.prepare("acme", ["docs"])
    assert world.bot_rows == [name]
    assert world.sources_asked and not any(kw.get("mappings") for kw in world.sources_asked)


async def test_no_bot_reads_through_a_mapping_where_sign_in_is_not_required(world, monkeypatch):
    monkeypatch.setattr(app.settings, "auth_required", False)
    assert bot_name(world.auth) == ""
    assert await bot_reader(world.auth, "acme") is None
    assert world.bot_rows == []


async def test_a_bot_reader_names_its_subject_and_the_labels_of_its_row(world):
    assert bot_name(world.auth) == "triage"
    assert await bot_reader(world.auth, "acme") == BotReader("sa:triage", ("support",))
    assert await bot_reader(world.auth, "other") is None  # no bot of that org


CONSENT = "c" * 32
# The bot's delegation token for lee, as the consent exchange mints it.
DELEGATION: dict[str, Any] = {
    "subject": "lee",
    "is_service_account": False,
    "creator": "lee",
    "reads_as_creator": True,
    "act": "sa:triage",
    "delegation_id": CONSENT,
    "parents": (CONSENT,),
    "parent_subjects": ("sa:triage",),
    "parent_iats": (0,),
    "ceiling_bound": True,
}


@pytest.mark.parametrize(
    ("caller", "as_bot"),
    [
        ({}, True),
        (DELEGATION, False),
        ({"subject": "lee", "impersonated_by": "sa:triage"}, False),
        (
            {
                "creator": "sa:triage",
                "parents": ("t0",),
                "parent_subjects": ("sa:triage",),
                "parent_iats": (0,),
            },
            False,
        ),
        ({"is_service_account": False, "subject": "lee", "session_id": "s1"}, False),
    ],
    ids=["own_token", "delegation", "acting_for", "made_from_own", "person"],
)
async def test_an_answer_reads_through_the_mapping_only_for_the_bots_own_token(
    world, monkeypatch, caller, as_bot
):
    """Fails when the assistant's answer to a bot asking on its own token reads no copy
    that token reads through its source's mapping, or when the answer of any other caller
    reads through one: an answer reads as the token it was asked on."""
    from server.assistant.app import runtime
    from server.auth.delegation import Delegated
    from server.auth.jwt import verify_token
    from server.auth.session_protection import request_declaration

    async def delegate(auth: AuthInfo, **_: Any) -> Delegated:
        return Delegated(
            org="acme",
            namespaces=["docs"],
            roles=["viewer"],
            ns_roles=None,
            write_namespaces=None,
            read_scope="",
            read_user_id="",
            ttl_seconds=60,
            parents=[*auth.parents, auth.token_id],
            parent_subjects=[*auth.parent_subjects, auth.subject],
            parent_iats=[*auth.parent_iats, 0],
            creator=auth.creator or auth.subject,
            is_service_account=auth.is_service_account,
            ceiling_bound=auth.ceiling_bound,
            act=auth.act,
            delegation_id=auth.delegation_id,
        )

    monkeypatch.setattr(runtime, "delegate", delegate)
    caller_auth = _bot_auth(token_id="t1", **caller)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        token, _ = await runtime.answer_token(
            caller_auth, "acme", ("docs",), ["docs"], mirrored=True, jti=runtime.answer_jti()
        )
    world.auth = verify_token(token)
    assert world.auth.reads_as_bot is as_bot
    assert bot_name(world.auth) == ("triage" if as_bot else "")
    if as_bot:
        assert await _admitted(candidate(), candidate(OTHER_SID)) == ["gdrive:file#" + SID]
    else:
        plan = await app.prepare("acme", ["docs"])
        assert plan.bot is None and world.bot_rows == []


async def test_discovery_keys_follow_the_reader(world):
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_keys() == ["anyone", "group", "email_unicode", "e:ann@example.com"]
    world.mappings[SID] = {"support": ["group:eng"]}
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_keys() == ["anyone", "group"]
    world.labels = ["billing"]
    authz.forget_ended("bot", "triage")
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_keys() == ["anyone"]
    world.auth = _bot_auth(is_service_account=False, subject="lee", session_id="s1")
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_keys() == [
        "anyone",
        "owner",
        "group",
        "email_unicode",
        "e:lee@example.com",
    ]


async def _fresh_admits(world: _World, access: AccessList, *, bot: str = "triage") -> bool:
    """The fresh re-read's check of the copy's list as its upstream reads it now."""
    return await app.current_access_admits(
        "acme",
        MIRROR,
        SID,
        access,
        reader="",
        bound_s=3600,
        bot=bot,
        reads_as={k: tuple(v) for k, v in world.mappings[SID].items()},
    )


async def test_a_fresh_reread_admits_the_bot_as_its_read_plan_does(world):
    """Fails when a bot's fresh re-read of a copy its mapping admits answers no access, or
    admits one its mapping does not: the fetch and the fresh answer disagree."""
    assert await _fresh_admits(world, AccessList(emails=("ann@example.com",)))
    assert not await _fresh_admits(world, AccessList(emails=("bob@example.com",)))
    assert not await _fresh_admits(world, AccessList(owner="ann@example.com"))
    groups = AccessList(groups=("eng",))
    assert not await _fresh_admits(world, groups)  # no row says the group exists
    world.group("eng")
    assert await _fresh_admits(world, groups)
    world.groups_down = True
    assert not await _fresh_admits(world, groups)
    # No bot, or a bot whose labels the source maps to nobody, passes only `anyone`.
    assert not await _fresh_admits(world, AccessList(emails=("ann@example.com",)), bot="")
    world.labels = ["billing"]
    authz.forget_ended("bot", "triage")
    assert not await _fresh_admits(world, AccessList(emails=("ann@example.com",)))
    assert await _fresh_admits(world, AccessList(anyone=True))


async def test_a_mapped_user_loom_knows_as_a_person_admits_nothing(world):
    """Fails when a mapping that came to name a person, whose own delegation is the one way
    a bot reads as them, still admits the bot through their list entries."""
    world.mappings[SID] = {"support": ["user:ann@example.com", "user:desk@example.com"]}
    world.lists[SID] = AccessList(emails=("ann@example.com",))
    assert await _admitted(candidate()) == [candidate()["source_uri"]]
    world.persons.add("ann@example.com")
    assert await _admitted(candidate()) == []
    # The other user the label maps to still admits, and the plan asked once per prepare.
    world.lists[SID] = AccessList(emails=("desk@example.com",))
    assert await _admitted(candidate()) == [candidate()["source_uri"]]
    assert world.persons_asked[-1] == ["ann@example.com", "desk@example.com"]
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_keys() == ["anyone", "email_unicode", "e:desk@example.com"]
    # A mapping left with no principal but the person maps nothing at all.
    world.mappings[SID] = {"support": ["user:ann@example.com"]}
    plan = await app.prepare("acme", ["docs"])
    assert plan.mappings == {} and plan.discovery_keys() == ["anyone"]
    # The fresh re-read drops the person the same way, and looks up every mapped user
    # whatever the list names, as the plan does.
    world.mappings[SID] = {"support": ["user:ann@example.com", "user:desk@example.com"]}
    assert not await _fresh_admits(world, AccessList(emails=("ann@example.com", "lee@example.com")))
    assert world.persons_asked[-1] == ["ann@example.com", "desk@example.com"]
    assert not await _fresh_admits(world, AccessList(emails=("lee@example.com",)))
    assert world.persons_asked[-1] == ["ann@example.com", "desk@example.com"]


def _directory(world: _World, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The addresses whose person lookup fails, which the plan reads through the real
    `persons_among`: it takes such an address for a person, so the mapping admits nothing
    through it, and marks the request's answer the server's."""
    unread: set[str] = set()

    async def check_persons(org: str, addresses: Any) -> PersonCheck:
        asked = frozenset(addresses)
        return PersonCheck(persons=asked & world.persons, unread=asked & unread)

    monkeypatch.setattr(reader_identity, "check_persons", check_persons)
    monkeypatch.setattr(app, "persons_among", reader_identity.persons_among)
    return unread


@pytest.mark.parametrize("enclosed", [False, True], ids=["alone", "in_private_work"])
@pytest.mark.parametrize("read", ["prepare", "check", "admits", "check_left_out", "fresh"])
async def test_a_mapped_user_whose_lookup_failed_admits_nothing_and_marks_the_answer(
    world, monkeypatch, read, enclosed
):
    """Fails when the private work a plan's read runs in, or the private work a listing
    runs that read in, drops the mark of a mapped user's person lookup that failed: the
    read leaves out the copies the mapping admits through them, so its answer is the
    server's (`reader_identity.persons_among`)."""
    unread = _directory(world, monkeypatch)
    world.mappings[SID] = {"support": ["user:ann@example.com"]}
    bag = request_work.current()
    plan = await app.prepare("acme", ["docs"])
    assert plan.mappings and bag is not None and not bag.answered_unverified
    unread.add("ann@example.com")
    with private_work() if enclosed else nullcontext():
        if read == "prepare":
            got: Any = (await app.prepare("acme", ["docs"])).mappings
        elif read == "check":
            got = await plan.check([candidate()], chunks=True)
        elif read == "admits":
            got = await plan.admits([(MIRROR, SID, to_json(world.lists[SID]))])
        elif read == "check_left_out":
            plan.left_out_sources = dict(plan.sources)
            got = await plan.check_left_out([candidate()], chunks=True)
        else:
            got = await _fresh_admits(world, world.lists[SID])
    assert not got and bag.answered_unverified


async def test_a_fresh_reread_looks_up_the_whole_mapping_whatever_the_list_names(
    world, monkeypatch
):
    """A fresh re-read of a copy looks up every user the bot's mapping names, as a plan
    does, so whether a failed lookup marks the answer follows the mapping alone. Fails
    when it looks up only the mapped users the copy's list names: a list naming none of
    the unread ones, which the bot may not be admitted to, would leave the answer
    unmarked."""
    unread = _directory(world, monkeypatch)
    world.mappings[SID] = {"support": ["user:ann@example.com", "user:desk@example.com"]}
    unread.add("ann@example.com")
    bag = request_work.current()
    assert bag is not None
    assert await _fresh_admits(world, AccessList(emails=("desk@example.com",)))
    assert bag.answered_unverified


async def test_a_connected_source_whose_index_could_not_be_verified_marks_the_answer(
    world, monkeypatch
):
    """`prepare` binds a connected source's copies only while its index is valid for the
    caller, whose grant there `connected_accounts.validate_indexed` checks
    (`row_in_scope`). Fails when the private work the plan is prepared in drops the mark
    of that check when the grant could not be read: the plan binds none of the source's
    copies, so the answer is the server's."""
    connected = "33333333-3333-4333-8333-333333333333"
    registered = world.active_sources

    async def active_sources(org: str, namespaces: list[str], **kw: Any) -> list[Any]:
        row = {"namespace": "docs", "source_id": connected, "name": "inbox"}
        return [*await registered(org, namespaces, **kw), {**row, "credential_mode": "connected"}]

    source = KnowledgeSource("acme", "docs", "inbox", "gdrive", connected)
    monkeypatch.setattr(app.store, "active_sources", active_sources)
    monkeypatch.setattr(source_store, "latest_source", AsyncMock(return_value=source))
    monkeypatch.setattr(connected_accounts, "current_auth", lambda: world.auth)
    monkeypatch.setattr(authz, "row_reach", AsyncMock(return_value=None))  # grant unread
    bag = request_work.current()
    assert bag is not None
    plan = await app.prepare("acme", ["docs"])
    assert (MIRROR, SID) in plan.sources and (MIRROR, connected) not in plan.sources
    assert bag.answered_unverified


async def test_a_gate_check_that_could_not_verify_marks_a_plan_prepared_in_private_work(
    world, monkeypatch
):
    """`prepare` asks the gate of each namespace first, whose label step marks the answer
    when the caller's reach of a namespace the label names could not be read
    (`namespace_labels._held`). Fails when the private work a caller prepares the plan in,
    as a links read's scope does under a search whose plan binds a mirror, drops that
    mark: the plan reads no mirror."""
    state = namespace_labels._state_of([{"namespace": "docs", "default_label": ["legal"]}])
    monkeypatch.setattr(namespace_labels, "_state", AsyncMock(return_value=state))
    monkeypatch.setattr(namespace_labels, "_caller_reads", AsyncMock(return_value=None))

    async def gate(auth: AuthInfo, role: Role, org: str, namespace: str) -> None:
        await namespace_labels.filter_reach(auth, org, namespace, role)

    monkeypatch.setattr(app, "check_authorized", gate)
    bag = request_work.current()
    assert bag is not None
    with private_work():
        plan = await app.prepare("acme", ["docs"])
    assert plan.unread and bag.answered_unverified


async def test_a_mirrored_preview_whose_mapped_user_went_unread_marks_the_answer(
    world, monkeypatch
):
    """A dry run of a mirrored source samples the copies its caller's listing of the
    source selects (`source_profile._listed`), and runs that selection and its checks as
    private work. Fails when that private work drops the mark of a mapped user's person
    lookup that failed once the plan was bound: the bot's sample leaves out the copy its
    mapping admits through them, so the answer is the server's."""
    unread = _directory(world, monkeypatch)
    world.mappings[SID] = {"support": ["user:ann@example.com"]}
    prepare = app.prepare

    async def prepared(org: str, namespaces: list[str], **kw: Any) -> app.ReadPlan:
        plan = await prepare(org, namespaces, **kw)
        unread.add("ann@example.com")  # the directory fails once the plan is bound
        return plan

    @asynccontextmanager
    async def candidates(*_: Any) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        async def stream() -> AsyncIterator[dict[str, Any]]:
            yield {**candidate(), "public_namespace": "docs", "public_uri": "gdrive:file"}

        yield stream()

    monkeypatch.setattr(app, "prepare", prepared)
    monkeypatch.setattr(source_listing.store, "list_candidates", candidates)
    monkeypatch.setattr(source_publication, "retain", lambda proof: None)
    src = KnowledgeSource(
        "acme", "docs", "drive", "gdrive", SID, access=MIRRORED_ACCESS, mirror=MIRROR
    )
    bag = request_work.current()
    assert bag is not None
    assert await source_profile._listed(src, MIRROR) == {}
    assert bag.answered_unverified


def test_the_live_reach_names_the_bot_of_its_own_token_alone(world):
    from server.live.app import broker

    assert broker.request_reach(world.auth).bot == "triage"
    assert broker.request_reach(_bot_auth(act="sa:host")).bot == ""

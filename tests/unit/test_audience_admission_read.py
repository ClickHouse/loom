"""A bot's read under a bound group audience: the request reads per-item copies only of
the sources whose bindings name the bot and that group, every binding holding (the group
within the bounds and the source's bound, each conversation's synced members within the
group unless host-enforced, each accountable person active), and a copy only when its
list admits every member, every accountable person and the person the bot acts for. The
receipt of an admitted copy records the member set's digest, the read entry names no
person, and a binding whose accountable person left waits in the worklist."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import audience_label, reach, reader_identity, scim
from server.auth.jwt import AuthInfo
from server.auth.reach import Audience, Reach
from server.auth.reader_identity import ReaderIdentity
from server.core import principals
from server.core.errors import BackendUnavailableError
from server.knowledge.app import audience_admission as app
from server.knowledge.app import item_check, slack_sources, source_access
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.app.source_access import AccessEvidence, Admitted, ReadPlan
from server.knowledge.domain import audience_admission as admission
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, named_only, to_json
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.slack import channel_entry, channel_prefix
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app import labels, read_receipts, run_reads
from server.memory.domain.read_receipts import DOCUMENT, Item, Noted
from server.settings import settings

ORG, NS = "acme", "team"
MIRROR = "acl-" + "2" * 24
SOURCE = "33333333-3333-4333-8333-333333333333"
CHAT = "44444444-4444-4444-8444-444444444444"
AT = datetime(2026, 6, 1, 12, tzinfo=UTC)
BOT = "desk-bot"
ANN, BO, CY, DEE = "ann@example.com", "bo@example.com", "cy@example.com", "dee@example.com"
ENG = Binding("group:eng", "C0ENG", False, ANN)
READ = app.AudienceRead(BOT, "group:eng", "")


def _source(*enrolments: Enrolment, access: str = domain.MIRRORED_ACCESS) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id=SOURCE,
        access=access,
        audience_admission=enrolments or (Enrolment(BOT, (ENG,)),),
    )


# ------------------------------------------------------------------ pure helpers


def test_a_bot_reads_through_the_bindings_that_name_it_and_the_group() -> None:
    ops = Binding("group:ops", "", True, ANN)
    held = (Enrolment(BOT, (ENG, ops)), Enrolment("other-bot", (ENG,)))
    assert admission.bound_for(held, BOT, "group:eng") == (ENG,)
    assert admission.bound_for(held, BOT, "group:sales") == ()
    assert admission.bound_for(held, "idle-bot", "group:eng") == ()
    assert admission.bound_for(held, "", "group:eng") == ()
    assert admission.bound_for(held, BOT, "everyone") == ()


@pytest.mark.parametrize(
    ("count", "code"),
    [(None, "audience_stale"), (1, "audience_too_small"), (51, "audience_too_large"), (12, None)],
)
def test_a_groups_size_is_judged_against_the_bounds(count: int | None, code: str | None) -> None:
    assert admission.group_size_code(count, 2, 50) == code


def test_the_member_digest_names_no_member_and_ignores_order_and_case() -> None:
    digest = admission.members_digest([BO, ANN])
    assert digest == admission.members_digest([ANN.upper(), BO, BO])
    assert len(digest) == admission.MEMBERS_DIGEST_CHARS and "@" not in digest
    assert digest != admission.members_digest([ANN])


# ------------------------------------------------------------------ the read


def _bound_reach(**kw: Any) -> Any:
    held = {
        "org": ORG,
        "bot": BOT,
        "audience": Audience("group", name="eng", sent="group:eng"),
    }
    return reach.bound(Reach(**(held | kw)), metered=False)


def test_only_a_bots_read_under_a_group_audience_binds() -> None:
    assert app.audience_read() is None
    with _bound_reach():
        assert app.audience_read() == READ
    with _bound_reach(mode="attribution", person="cy"):
        assert app.audience_read() == app.AudienceRead(BOT, "group:eng", "cy")
    with _bound_reach(bot=""):
        assert app.audience_read() is None
    with _bound_reach(audience=Audience("everyone", sent="everyone")):
        assert app.audience_read() is None
    with _bound_reach(audience=Audience("user", name="cy", sent="user:cy")):
        assert app.audience_read() is None


def test_a_row_binds_only_a_shared_or_assigned_source_that_names_the_bot() -> None:
    options = json.dumps({"audience_admission": admission.stored((Enrolment(BOT, (ENG,)),))})
    row = {"credential_mode": "shared", "worker_subject": "", "options_json": options}
    assert app.row_binds(row, READ)
    assert not app.row_binds(row, app.AudienceRead("other-bot", "group:eng", ""))
    assert not app.row_binds({**row, "options_json": "{}"}, READ)
    assert not app.row_binds({**row, "credential_mode": "connected"}, READ)
    assert app.row_binds({**row, "credential_mode": "worker", "worker_subject": "w"}, READ)
    assert not app.row_binds({**row, "credential_mode": "worker"}, READ)


@dataclasses.dataclass
class _Evidence:
    """What `bind` reads: the group as the source's evidence resolves it, the binding's
    conversation's members (None: not known), and the people who are inactive."""

    members: tuple[str, ...] | None = (BO, CY)
    count: int | None = 2
    read_at: datetime = AT - timedelta(minutes=5)
    conversation: tuple[frozenset[str], datetime] | None = (frozenset({BO, CY}), AT)
    inactive: frozenset[str] = frozenset()
    # The person each address resolves to, when not its own; None: no person.
    resolves: dict[str, str | None] = dataclasses.field(default_factory=dict)
    # Each conversation and each set of people read, in order.
    asked: list[Any] = dataclasses.field(default_factory=list)


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch) -> _Evidence:
    held = _Evidence()

    async def groups(src: Any, mirror: str, wanted: Any, most: int, bound_s: int) -> Any:
        until = held.read_at + timedelta(seconds=bound_s)
        return {g: app._Group(held.members, held.count, until) for g in wanted}

    async def conversation_members(src: Any, conversation: str) -> Any:
        assert conversation == "C0ENG"
        held.asked.append(conversation)
        return held.conversation

    async def active_people(org: str, handles: Any) -> dict[str, Any]:
        held.asked.append(sorted(handles))
        return {
            h: None if h in held.inactive else ReaderIdentity(h, frozenset({h}), frozenset())
            for h in handles
        }

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        people = {s: held.resolves.get(s, s) for s in subjects}
        return {s: p and ReaderIdentity(p, frozenset({s}), frozenset()) for s, p in people.items()}

    monkeypatch.setattr(app, "_groups", groups)
    monkeypatch.setattr(app, "conversation_members", conversation_members)
    monkeypatch.setattr(app, "active_people", active_people)
    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(source_access, "now", lambda: AT)
    return held


async def test_bindings_that_hold_name_every_member_and_accountable_person(
    evidence: _Evidence,
) -> None:
    bound = await app.bind(_source(), MIRROR, app.AudienceRead(BOT, "group:eng", "dee"))
    assert bound.code is None
    assert bound.people == (ANN, BO, CY, "dee")
    assert (bound.members, bound.accountable) == (frozenset({BO, CY}), frozenset({ANN}))
    assert bound.digest == admission.members_digest([BO, CY])
    assert bound.current(AT) and not bound.current(bound.until or AT)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"count": 51, "members": None}, "audience_too_large"),
        ({"count": 1, "members": (BO,)}, "audience_too_small"),
        ({"count": None, "members": None}, "audience_stale"),
        ({"conversation": None}, "conversation_unverified"),
        ({"conversation": (frozenset({BO, DEE}), AT)}, "conversation_member_outside_group"),
        ({"inactive": frozenset({ANN})}, "accountable_person_inactive"),
    ],
)
async def test_a_binding_that_fails_admits_nothing_with_its_code(
    evidence: _Evidence, change: dict[str, Any], code: str
) -> None:
    for name, value in change.items():
        setattr(evidence, name, value)
    bound = await app.bind(_source(), MIRROR, READ)
    assert bound.code == code and bound.people == () and not bound.current(AT)


async def test_a_conversation_member_is_in_the_group_by_the_person_an_address_names(
    evidence: _Evidence,
) -> None:
    """Fails when a conversation member whose chat address is another address of a group
    member is read as outside the group, which every copy's check admits as that member;
    or when an address that names someone else, or no one, is read as inside it."""
    alias = "b.o@example.com"
    evidence.conversation = (frozenset({alias, CY}), AT)
    evidence.resolves = {alias: BO}
    assert (await app.bind(_source(), MIRROR, READ)).code is None
    evidence.resolves = {alias: DEE}
    assert (await app.bind(_source(), MIRROR, READ)).code == "conversation_member_outside_group"
    evidence.resolves = {alias: None}
    assert (await app.bind(_source(), MIRROR, READ)).code == "conversation_member_outside_group"


async def test_a_bot_or_group_no_binding_names_is_unbound(evidence: _Evidence) -> None:
    other = app.AudienceRead("other-bot", "group:eng", "")
    assert (await app.bind(_source(), MIRROR, other)).code == "audience_unbound"
    sales = app.AudienceRead(BOT, "group:sales", "")
    assert (await app.bind(_source(), MIRROR, sales)).code == "audience_unbound"


async def test_a_host_enforced_binding_reads_no_conversation(evidence: _Evidence) -> None:
    evidence.conversation = None
    hosted = Binding("group:eng", "", True, ANN)
    bound = await app.bind(_source(Enrolment(BOT, (hosted,))), MIRROR, READ)
    assert bound.code is None and bound.people == (ANN, BO, CY)


async def test_every_binding_of_the_bot_and_group_must_hold(evidence: _Evidence) -> None:
    """Fails when a binding that holds admits for the group while another binding of the
    same bot and group fails: the request names no conversation to choose by."""
    other = Binding("group:eng", "C0ENG", False, DEE)
    evidence.inactive = frozenset({DEE})
    bound = await app.bind(_source(Enrolment(BOT, (ENG, other))), MIRROR, READ)
    assert bound.code == "accountable_person_inactive"


async def test_a_requests_sources_read_a_shared_conversation_and_person_once(
    evidence: _Evidence,
) -> None:
    """Fails when each source a request binds reads again the conversation and the
    accountable person an earlier source of the same collection read."""
    reads = app.BindReads()
    for _ in range(2):
        assert (await app.bind(_source(), MIRROR, READ, reads)).code is None
    assert evidence.asked == ["C0ENG", [ANN]]
    evidence.inactive = frozenset({ANN})
    # A request of its own reads them again.
    assert (await app.bind(_source(), MIRROR, READ)).code == "accountable_person_inactive"


async def test_an_erased_accountable_person_is_no_one_and_is_never_looked_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the word a user erasure writes in an accountable person's place is
    looked up in the directory, or reads as an active person: a binding that names it
    admits nothing."""
    asked: list[list[str]] = []

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        asked.append(list(subjects))
        return {s: ReaderIdentity(s, frozenset({s}), frozenset()) for s in subjects}

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(scim, "any_deactivated", AsyncMock(return_value=False))
    people = await app.active_people(ORG, [admission.ERASED, ANN])
    assert people[admission.ERASED] is None and people[ANN] is not None
    assert asked == [[ANN]]


async def test_an_observed_bound_reads_only_its_peoples_presenter_rows(
    evidence: _Evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an observed source's bound reads every presenter row of the source, or
    counts a person whose listing is not fresh as presenting."""
    asked: list[list[str]] = []
    fresh, old = AT - timedelta(minutes=1), AT - timedelta(days=30)

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        return {s: ReaderIdentity(s, frozenset({s}), frozenset()) for s in subjects}

    async def people_rows(org: str, source_id: str, persons: Any) -> list[Any]:
        asked.append(sorted(persons))
        ended = {ANN: fresh, BO: fresh, CY: old}
        return [
            dataclasses.replace(
                app.presenter_store.presenter_row(
                    ORG,
                    NS,
                    source_id,
                    p,
                    connection_id="c",
                    consented_at=AT,
                    notice_version=1,
                    version=1,
                ),
                complete_pass="pass-1",
                last_complete_listing_at=at,
            )
            for p, at in ended.items()
            if p in persons
        ]

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(app.presenter_store, "people_rows", people_rows)
    bound = await app.bind(_source(access=domain.OBSERVED_ACCESS), MIRROR, READ)
    assert asked == [[ANN, BO, CY]]
    assert bound.code is None and bound.presenting == frozenset({ANN, BO})


# ------------------------------------------------------------------ the conversation


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A chat source of the collection that mirrors private channels, holding C0ENG with
    its members read a minute ago, and the lists its copies of C0ENG hold."""
    read_at = (AT - timedelta(minutes=1)).isoformat()
    held: dict[str, Any] = {
        "entry": channel_entry(acl_state="ok")
        | {"members_read_at": read_at, "members_identified_at": read_at},
        "lists": [to_json(AccessList(emails=(BO, CY)))],
        "mode": "shared",
    }
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="team-chat",
        kind="slack",
        source_id=CHAT,
        access=domain.MIRRORED_ACCESS,
        kind_options={"private_channels": {"access": "members"}},
        config={"team_id": "T1"},
    )

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        return [src]

    async def state_of(chat_src: Any) -> dict[str, str]:
        return {"detail": json.dumps({"channels": {"C0ENG": held["entry"]}})}

    async def conversation_lists(org: str, mirror: str, source_id: str, prefix: str) -> Any:
        assert (mirror, source_id) == (MIRROR, CHAT) and "C0ENG" in prefix
        return held["lists"]

    monkeypatch.setattr(app.source_store, "list_sources", list_sources)
    monkeypatch.setattr(slack_sources, "state_of", state_of)
    monkeypatch.setattr(slack_sources, "entries_of", lambda detail: detail.get("channels", {}))
    monkeypatch.setattr(app, "live_mirror", AsyncMock(return_value=MIRROR))
    monkeypatch.setattr(app.access_store, "conversation_lists", conversation_lists)
    monkeypatch.setattr(source_access, "now", lambda: AT)
    monkeypatch.setattr(domain, "slack_mirrored", lambda s: True)
    monkeypatch.setattr(domain, "private_slack", lambda s: True)
    return held


async def test_a_conversations_members_are_its_copies_listed_addresses(
    chat: dict[str, Any],
) -> None:
    chat["lists"].append(to_json(AccessList(emails=(BO, CY.upper(), DEE))))
    found = await app.conversation_members(_source(), "C0ENG")
    assert found is not None and found[0] == frozenset({BO, CY, DEE})


@pytest.mark.parametrize(
    "change",
    [
        {"entry": {"acl_state": "unread"}},
        {"entry": {"members_read_at": (AT - timedelta(days=30)).isoformat()}},
        {"entry": {"status": "channel_public"}},
        # The last read left a member unidentified, whom no list names, or a copy's list
        # unwritten, which keeps an older read's members, or an older build's read said
        # nothing of it.
        {"entry": {"members_identified_at": ""}},
        {"entry": {"members_read_at": AT.isoformat()}},
        {"lists": []},
        # More lists, or more rows, than one read takes.
        {"lists": None},
        {"lists": [to_json(AccessList(emails=(BO,), domains=("example.com",)))]},
        {"lists": [to_json(AccessList(anyone=True))]},
    ],
)
async def test_a_conversation_whose_members_are_not_known_reads_as_none(
    chat: dict[str, Any], change: dict[str, Any]
) -> None:
    if "entry" in change:
        chat["entry"] = chat["entry"] | change["entry"]
    if "lists" in change:
        chat["lists"] = change["lists"]
    assert await app.conversation_members(_source(), "C0ENG") is None


async def test_a_process_reads_a_conversations_copies_once_a_members_read(
    chat: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every answer reads the conversation's copies again while its entry names
    the same members read, or when a later members read, or one past the bound, is
    answered from the lists read under an earlier one."""
    reads: list[str] = []
    conversation_lists = app.access_store.conversation_lists

    async def counted(org: str, mirror: str, source_id: str, prefix: str) -> Any:
        reads.append(prefix)
        return await conversation_lists(org, mirror, source_id, prefix)

    monkeypatch.setattr(app.access_store, "conversation_lists", counted)
    for _ in range(3):
        found = await app.conversation_members(_source(), "C0ENG")
        assert found is not None and found[0] == frozenset({BO, CY})
    assert len(reads) == 1
    # The next read finds a guest, its list on every copy before it is stamped.
    chat["lists"] = [to_json(AccessList(emails=(BO, CY, DEE)))]
    read_at = AT.isoformat()
    chat["entry"] = chat["entry"] | {"members_read_at": read_at, "members_identified_at": read_at}
    found = await app.conversation_members(_source(), "C0ENG")
    assert found is not None and found[0] == frozenset({BO, CY, DEE}) and len(reads) == 2
    # Past the bound the read is not taken at all.
    stale = settings.knowledge_source_acl_stale_seconds
    monkeypatch.setattr(source_access, "now", lambda: AT + timedelta(seconds=stale + 1))
    assert await app.conversation_members(_source(), "C0ENG") is None
    assert len(reads) == 2


async def test_under_the_postgres_authority_a_conversations_lists_are_its_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the conversation's lists are read from ClickHouse under the Postgres
    authority, whose rows lag the committed lists until they are published, or when a
    key range past its bound or lists past theirs read as known. The statement runs on
    Postgres in tests/integration/test_conversation_lists_pg.py."""
    asked: list[tuple[Any, ...]] = []
    answer: list[dict[str, Any]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_heads" in sql
        asked.append(args)
        return answer

    store = app.access_store
    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    monkeypatch.setattr(store.pg, "fetch", fetch)
    prefix = channel_prefix("T1", "C0ENG")
    held = to_json(AccessList(emails=(BO, CY)))
    answer[:] = [{"n": 3, "access_json": held}]
    assert await store.conversation_lists(ORG, MIRROR, CHAT, prefix) == [held]
    # The conversation's key range: its prefix up to the prefix with its last character
    # raised by one.
    assert asked[0][:5] == (ORG, MIRROR, prefix, prefix[:-1] + "0", CHAT)
    answer[:] = [{"n": 1, "access_json": None}]
    assert await store.conversation_lists(ORG, MIRROR, CHAT, prefix) == []
    answer[:] = [{"n": store.CONVERSATION_ROWS_MAX + 1, "access_json": held}]
    assert await store.conversation_lists(ORG, MIRROR, CHAT, prefix) is None
    answer[:] = [{"n": 3, "access_json": to_json(AccessList(emails=(e,)))} for e in (BO, CY, DEE)]
    assert await store.conversation_lists(ORG, MIRROR, CHAT, prefix) is None


# ------------------------------------------------------------------ the copies


def _plan(bound: app.Bound) -> ReadPlan:
    plan = ReadPlan(ORG)
    plan.admission = {(MIRROR, SOURCE): bound}
    plan.sources = {(MIRROR, SOURCE): NS}
    return plan


def _evidence(access: AccessList) -> AccessEvidence:
    return AccessEvidence(MIRROR, SOURCE, access, "", (), frozenset())


@pytest.fixture
def lists(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[AccessList], tuple[str, ...]]]:
    """Each check of a hit set, and its answer: a list admits the people it names by
    email."""
    asked: list[tuple[list[AccessList], tuple[str, ...]]] = []

    async def lists_admitting(org: str, key: Any, held: Any, people: Any, **_: Any) -> Any:
        asked.append((list(held), tuple(people)))
        return [frozenset(p for p in people if p in a.emails or a.anyone) for a in held]

    monkeypatch.setattr(item_check, "lists_admitting", lists_admitting)
    return asked


# Presenter set ids, as `observed.presenter_set_id` names them.
SET_ALL, SET_TWO = "a" * 32, "b" * 32
BOUND = app.Bound(
    (ANN, BO, CY),
    frozenset({BO, CY}),
    frozenset({ANN}),
    admission.members_digest([BO, CY]),
    AT + timedelta(minutes=30),
)


async def test_a_copy_is_admitted_only_when_its_list_admits_everyone_the_bindings_name(
    lists: list[Any],
) -> None:
    plan = _plan(BOUND)
    every = AccessList(emails=(ANN, BO, CY))
    no_member = AccessList(emails=(ANN, BO))
    no_accountable = AccessList(emails=(BO, CY))
    found = [_evidence(a) for a in (every, no_member, no_accountable, every)]
    plan.audience_lists.update(await app.admit(plan, found))
    # One check for the hit set, each distinct list and its named entries once.
    assert len(lists) == 1 and lists[0][1] == (ANN, BO, CY)
    assert [plan._admits(e, at=AT) for e in found[:3]] == [True, False, False]
    # No copy is admitted with no time, as a count of a stale copy would ask, nor once the
    # bindings' evidence leaves the bound.
    assert not plan._admits(found[0], at=None)
    assert not plan._admits(found[0], at=AT + timedelta(hours=1))
    # A list judged once is not asked again.
    plan.audience_lists.update(await app.admit(plan, found[:1]))
    assert len(lists) == 1


async def test_the_asker_must_be_admitted_too(lists: list[Any]) -> None:
    plan = _plan(dataclasses.replace(BOUND, people=(ANN, BO, CY, DEE)))
    copy = _evidence(AccessList(emails=(ANN, BO, CY)))
    plan.audience_lists.update(await app.admit(plan, [copy]))
    assert not plan._admits(copy, at=AT)


async def test_a_listed_but_unnamed_copy_is_read_by_address_and_not_shown(
    lists: list[Any],
) -> None:
    plan = _plan(BOUND)
    # A source whose writer classes its lists: one open to anyone was shared by link.
    plan.classified = frozenset({(MIRROR, SOURCE)})
    anyone = _evidence(AccessList(anyone=True))
    plan.audience_lists.update(await app.admit(plan, [anyone]))
    assert plan._admits(anyone, at=AT)
    assert plan.audience_lists[(MIRROR, SOURCE, named_only(anyone.access))] is False
    assert not plan._discoverable(anyone, at=AT)


async def test_no_list_of_a_source_whose_bindings_fail_is_judged(lists: list[Any]) -> None:
    plan = _plan(app.Bound(code="audience_too_large"))
    copy = _evidence(AccessList(emails=(ANN, BO, CY)))
    assert await app.admit(plan, [copy]) == {}
    assert lists == [] and not plan._admits(copy, at=AT)


async def test_unreadable_evidence_fails_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(item_check, "lists_admitting", AsyncMock(return_value=None))
    with pytest.raises(BackendUnavailableError):
        await app.admit(_plan(BOUND), [_evidence(AccessList(emails=(ANN,)))])


async def test_an_observed_copy_needs_every_person_presenting_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a member who does not present, or whom the copy's presenter set does
    not name, lets the copy through."""
    named = {SET_ALL: {ANN, BO, CY}, SET_TWO: {BO, CY}}

    async def sets_holding(org: str, mirror: str, ids: Any, spellings: Any) -> Any:
        return {i: named[i] & set(spellings) for i in ids}

    monkeypatch.setattr(app.presenter_store, "sets_holding", sets_holding)
    spellings = {p: (p,) for p in (ANN, BO, CY)}
    plan = _plan(
        dataclasses.replace(BOUND, spellings=spellings, presenting=frozenset({ANN, BO, CY}))
    )
    plan.observed = {(MIRROR, SOURCE): source_access.ObservedSource(NS, "wiki", "notion")}
    every, two = (
        _evidence(AccessList(presenters=SET_ALL)),
        _evidence(AccessList(presenters=SET_TWO)),
    )
    plan.audience_lists.update(await app.admit(plan, [every, two]))
    assert [plan._admits(every, at=AT), plan._admits(two, at=AT)] == [True, False]
    absent = _plan(dataclasses.replace(BOUND, spellings=spellings, presenting=frozenset({BO, CY})))
    absent.observed = plan.observed
    absent.audience_lists.update(await app.admit(absent, [every]))
    assert not absent._admits(every, at=AT)


# ------------------------------------------------------------------ what is recorded


def test_an_admitted_copys_receipt_records_the_member_digest() -> None:
    copy = Item(DOCUMENT, MIRROR, "doc#" + SOURCE, 3)
    other = Item(DOCUMENT, NS, "handbook.md", 1)
    noted = Noted(3, "")
    served = read_receipts._with_admission(
        [(copy, noted), (other, noted)], {(MIRROR, "doc#" + SOURCE): BOUND.digest}
    )
    assert [item.op_digest for item, _ in served] == [BOUND.digest, ""]
    assert read_receipts._with_admission([(copy, noted)], {}) == [(copy, noted)]


async def test_an_admitted_copy_is_noted_for_an_answers_check(
    lists: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check notes the copies whose lists admit everyone, and an item of the reply
    counts only once it is served from one: not the copy a list refuses, not an admitted
    copy the reply leaves out, and none of a plan that binds no audience."""

    def copy(uri: str, *emails: str) -> Admitted:
        row = {
            "namespace": MIRROR,
            "source_uri": f"{uri}#{SOURCE}",
            "tags": [f"source-id:{SOURCE}"],
        }
        return Admitted(NS, candidate=row, document=row, access=AccessList(emails=emails))

    every, refused, unserved = (
        copy("a", ANN, BO, CY),
        copy("b", ANN, BO),
        copy("c", ANN, BO, CY),
    )
    monkeypatch.setattr(ReadPlan, "_refresh_scope", AsyncMock())
    monkeypatch.setattr(ReadPlan, "_items", AsyncMock(return_value=[every, refused, unserved]))
    monkeypatch.setattr(source_access, "now", lambda: AT)

    def served() -> None:
        for uri in ("a", "b"):
            audience_label.note_labelled_item((MIRROR, f"{uri}#{SOURCE}"), NS, uri)

    plan = _plan(BOUND)
    plan.listing_starts = {(MIRROR, SOURCE): AT}
    with audience_label.watch_admitted_items() as admitted:
        assert await plan._check([], chunks=False) == [every, unserved]
        assert admitted == set()
        served()
    assert admitted == {(NS, "a")}
    with audience_label.watch_admitted_items() as own:
        ReadPlan(ORG)._note_admitted([every])
        served()
    assert own == set()


def test_a_bots_read_under_a_group_audience_names_no_reading_person() -> None:
    """Fails when an item entry of a bot's read under a group audience names the person
    the bot acts for, whose own read it is not; or when that changes whom the request
    reads as anywhere else: the person still holds their kept lines and their writes'
    own scope under any audience."""
    auth = AuthInfo(
        subject="sa:desk-bot",
        org=ORG,
        namespaces=(NS,),
        roles=(),
        session_id="",
        is_service_account=True,
    )
    with _bound_reach(mode="delegated", person="cy"):
        assert run_reads.item_reader(auth) == ""
        assert run_reads.person_read_as(auth) == "cy"
        assert labels._held_by(auth, "cy")
    with _bound_reach(mode="attribution", person="cy"):
        assert run_reads.item_reader(auth) == run_reads.person_read_as(auth) == ""
    person = Audience("user", name="dee", sent="user:dee")
    with _bound_reach(mode="delegated", person="cy", audience=person):
        assert run_reads.item_reader(auth) == "cy"
        assert labels._held_by(auth, "cy")


# ------------------------------------------------------------------ the worklist

# The most characters a principal id takes (`principals.ID_PATTERN`), a group's among them.
ID_CHARS = 128


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> tuple[list[list[str]], list[list[str]]]:
    """Every address is a person of the org and ANN is deactivated: the subjects of each
    read of the people, and the addresses of each deactivation check."""
    resolved: list[list[str]] = []
    checked: list[list[str]] = []

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        resolved.append(sorted(subjects))
        return {s: ReaderIdentity(s, frozenset({s}), frozenset()) for s in subjects}

    async def any_deactivated(emails: list[str], *, org: str) -> bool:
        checked.append(emails)
        return ANN in emails

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(scim, "any_deactivated", any_deactivated)
    return resolved, checked


async def test_a_binding_whose_accountable_person_left_waits_for_a_new_one(
    monkeypatch: pytest.MonkeyPatch, people: tuple[list[list[str]], list[list[str]]]
) -> None:
    """Fails when a binding whose accountable person left is not listed for each source
    that holds it, or when a person two sources name is read once a source."""
    ops = Binding("group:ops", "", True, BO)
    src = dataclasses.replace(_source(Enrolment(BOT, (ENG, ops))), created_at=AT, updated_at=AT)
    other = dataclasses.replace(src, name="plans", source_id="5" * 8 + SOURCE[8:])
    monkeypatch.setattr(
        knowledge_worklist.sources_store, "list_sources", AsyncMock(return_value=[src, other])
    )
    resolved, checked = people
    total, capped, entries = await knowledge_worklist.accountable_people_needed(
        ORG,
        NS,
        10,
        None,  # type: ignore[arg-type]
    )
    assert (total, capped) == (2, False)
    # One check of every address, then one a person to tell who was deactivated.
    assert resolved == [[ANN, BO]] and checked == [[ANN, BO], [ANN], [BO]]
    assert [(e.target_kind, e.target_key, e.ref, e.label, e.state) for e in entries] == [
        ("binding", name, BOT, "group:eng", "accountable_person_inactive")
        for name in ("design-decks", "plans")
    ]
    # The entry never names the person.
    assert ANN not in repr([dataclasses.asdict(e) for e in entries])


@pytest.mark.usefixtures("people")
@pytest.mark.parametrize(
    "chars",
    [knowledge_worklist.LABEL_CHARS + 1, ID_CHARS],
    ids=["past the cut of other labels", "the longest id"],
)
async def test_two_bindings_whose_groups_start_alike_are_two_entries_each_named_whole(
    monkeypatch: pytest.MonkeyPatch, chars: int
) -> None:
    """Fails when an entry's label is its group cut short, anywhere up to the longest group
    an audience names: the label is the one field of the entry that names the group, so
    two bindings of a bot on a source whose groups start alike read as one binding listed
    twice."""
    ids = ["e" * (chars - 1) + last for last in "ab"]
    # Each is an id a group takes, and no id is longer than the longest row's.
    assert all(principals.is_principal_id(i) for i in ids)
    assert not principals.is_principal_id("e" * (ID_CHARS + 1))
    groups = [f"group:{i}" for i in ids]
    src = dataclasses.replace(
        _source(Enrolment(BOT, tuple(Binding(group, "", True, ANN) for group in groups))),
        created_at=AT,
        updated_at=AT,
    )
    monkeypatch.setattr(
        knowledge_worklist.sources_store, "list_sources", AsyncMock(return_value=[src])
    )
    total, _, entries = await knowledge_worklist.accountable_people_needed(
        ORG,
        NS,
        10,
        None,  # type: ignore[arg-type]
    )
    assert total == 2
    assert [(e.target_key, e.ref, e.label) for e in entries] == [
        ("design-decks", BOT, group) for group in groups
    ]


@pytest.mark.usefixtures("people")
async def test_two_bindings_of_a_bot_under_one_group_are_one_entry_counted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the kind lists or counts a bot's group twice on a source: an entry is a
    source, a bot and a group, however many of the group's bindings wait."""
    second = Binding(ENG.group, "C0PLANS", False, ANN)
    src = dataclasses.replace(_source(Enrolment(BOT, (ENG, second))), created_at=AT, updated_at=AT)
    monkeypatch.setattr(
        knowledge_worklist.sources_store, "list_sources", AsyncMock(return_value=[src])
    )
    total, _, entries = await knowledge_worklist.accountable_people_needed(
        ORG,
        NS,
        10,
        None,  # type: ignore[arg-type]
    )
    assert total == 1
    assert [(e.target_key, e.ref, e.label) for e in entries] == [("design-decks", BOT, ENG.group)]


# ------------------------------------------------------------------ the plan


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`prepare` for a bot's token over a namespace with a source that binds the bot to
    group:eng and one that does not, every read but the plan's own decisions stubbed."""
    options = json.dumps({"audience_admission": admission.stored((Enrolment(BOT, (ENG,)),))})
    other = "55555555-5555-4555-8555-555555555555"
    rows = [
        {
            "namespace": NS,
            "name": "design-decks",
            "source_id": SOURCE,
            "credential_mode": "shared",
            "worker_subject": "",
            "access": domain.MIRRORED_ACCESS,
            "options_json": options,
        },
        {
            "namespace": NS,
            "name": "plans",
            "source_id": other,
            "credential_mode": "shared",
            "worker_subject": "",
            "access": domain.MIRRORED_ACCESS,
            "options_json": "{}",
        },
    ]
    held: dict[str, Any] = {"prepared": [], "code": None, "asked": []}

    async def active_sources(org: str, namespaces: Any, **kw: Any) -> list[dict[str, Any]]:
        held["asked"].append(kw)
        return [dict(r) for r in rows]

    async def fake_prepare(plan: ReadPlan, sources: Any, subject: str) -> None:
        held["prepared"].append(([s["source_id"] for s in sources], subject))
        plan.sources = {(MIRROR, s["source_id"]): NS for s in sources}

    async def latest_source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return _source()

    async def bind(src: Any, mirror: str, read: Any, reads: Any) -> app.Bound:
        assert read == READ and isinstance(reads, app.BindReads)
        # The bindings read their accountable people's identities, active or not.
        reads.people[ANN] = ReaderIdentity(ANN, frozenset({ANN}), frozenset({"example.com"}))
        return BOUND if held["code"] is None else app.Bound(code=held["code"])

    bot = AuthInfo(
        subject="sa:desk-bot",
        org=ORG,
        namespaces=(NS,),
        roles=(),
        session_id="",
        is_service_account=True,
    )
    monkeypatch.setattr(source_access, "current_auth", lambda: bot)
    monkeypatch.setattr(source_access, "_reads_mirrors", lambda auth, ns: True)
    monkeypatch.setattr(source_access, "check_authorized", AsyncMock())
    monkeypatch.setattr(source_access.store, "active_sources", active_sources)
    monkeypatch.setattr(source_access.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_access, "_prepare", fake_prepare)
    monkeypatch.setattr(app.source_store, "latest_source", latest_source)
    monkeypatch.setattr(app, "bind", bind)
    return held


async def test_a_bots_plan_under_a_group_audience_reads_only_the_sources_that_bind_it(
    prepared: dict[str, Any],
) -> None:
    with _bound_reach():
        plan = await source_access.prepare(ORG, [NS], keeps_stale=True, counts_left_out=True)
    # Only the bound source is mapped, read as no reader, with its options read.
    assert prepared["prepared"] == [([SOURCE], "")]
    assert prepared["asked"][0]["mappings"] is True
    assert plan.admission == {(MIRROR, SOURCE): BOUND}
    assert plan.sources == {(MIRROR, SOURCE): NS} and plan.bot is None
    # A withheld copy is never counted for the audience.
    assert not plan.keeps_stale and not plan.counts_left_out
    # Search and listing find the copies by the accountable person's keys: every copy the
    # plan admits admits them, and one that names people by email alone is not dropped as
    # open to no one.
    assert plan.audience_identities.keys() == {ANN}
    keys = plan.discovery_keys()
    assert {"anyone", "owner", "group", "e:" + ANN, "d:example.com"} <= set(keys)


async def test_a_source_whose_bindings_fail_joins_no_plan(prepared: dict[str, Any]) -> None:
    prepared["code"] = "conversation_unverified"
    with _bound_reach():
        plan = await source_access.prepare(ORG, [NS])
    assert plan.sources == {}
    assert plan.admission == {(MIRROR, SOURCE): app.Bound(code="conversation_unverified")}
    assert plan.audience_identities == {} and plan.discovery_keys() == ["anyone"]


async def test_a_person_or_an_unbound_bot_under_a_group_audience_reads_no_copy(
    prepared: dict[str, Any],
) -> None:
    with _bound_reach(bot=""):
        plan = await source_access.prepare(ORG, [NS])
    assert plan.sources == {} and plan.admission is None and prepared["asked"] == []
    with _bound_reach(audience=Audience("group", name="sales", sent="group:sales")):
        plan = await source_access.prepare(ORG, [NS])
    assert plan.sources == {} and prepared["prepared"] == []

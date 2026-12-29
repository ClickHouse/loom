"""`audience_admission` on `knowledge.source.update` over the in-memory registry: a
namespace admin enrols bots on a source read per item and binds each to group audiences,
each naming a private conversation a chat source of the collection holds (or
`host_enforced`) and an active accountable person; an added binding is stored only with
its dry run's `preview_sha256`, and only once every live process keeps the key, while a
removal needs neither; the dry run counts what each binding admits on a marked request,
as private work, and names each bot's write cost."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pydantic
import pytest

from server.auth import authz, machines, reader_identity, scim
from server.auth.authz import Role
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import diagnostics, request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_audience_admission import (
    KnowledgeSourceAudienceBinding,
    KnowledgeSourceAudienceEnrolment,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.api.ops_sources import _update_person_fields
from server.knowledge.app import audience_admission as admission_app
from server.knowledge.app import slack_sources, source_access
from server.knowledge.app import sources as app
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.audience_admission import (
    AUDIENCE_ADMISSION_MIGRATION,
    ERASED,
    Binding,
    Enrolment,
)
from server.knowledge.domain.slack import channel_entry
from server.knowledge.store import sources as source_store
from server.settings import settings
from server.transport.mcp_op import _PERSON_FIELD_INSTEAD
from tests.unit import test_assigned_source as assigned
from tests.unit.principals import acting_as
from tests.unit.test_assigned_source import _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_discoverability import KEY, _added, _assigned_update, _not_admin, _refused
from tests.unit.test_knowledge_sources import NS, ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

MIRROR = "acl-" + "0" * 24
AT = datetime(2026, 6, 1, 12, tzinfo=UTC)
ANN, BO, CY = "ann@example.com", "bo@example.com", "cy@example.com"
CHAT_KEY = (ORG, NS, "team-chat")
BOT = "desk-bot"


def _reason(e: LoomServerError) -> str:
    return str(e.to_detail().get("reason") or e.extra.get("reason"))


def _binding(**kw: Any) -> KnowledgeSourceAudienceBinding:
    body: dict[str, Any] = {"group": "group:eng", "conversation": "C0ENG", "accountable": ANN}
    return KnowledgeSourceAudienceBinding(**(body | kw))


def _sent(*bindings: KnowledgeSourceAudienceBinding, bot: str = BOT) -> list[Any]:
    return [KnowledgeSourceAudienceEnrolment(bot=bot, bindings=list(bindings or [_binding()]))]


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _admit(*bindings: KnowledgeSourceAudienceBinding, **kw: Any) -> KnowledgeSourceUpdateInput:
    return _update(audience_admission=_sent(*bindings), **kw)


def _run(call: KnowledgeSourceUpdateInput) -> Any:
    """The update on a request whose answer may carry the mirror's mark."""
    with request_work.bind(request_work.RequestWork()):
        return asyncio.run(app.handle_knowledge_source_update(call))


def _refusal(call: KnowledgeSourceUpdateInput) -> LoomServerError:
    with request_work.bind(request_work.RequestWork()):
        return _refused(app.handle_knowledge_source_update(call))


@dataclasses.dataclass
class _World:
    """The registry, and what each seam the binding checks read answers."""

    store: _Store
    fleet: dict[str, Any]
    bots: dict[str, dict[str, Any]]
    people: dict[str, ReaderIdentity]
    deactivated: set[str]
    entries: dict[str, dict[str, dict[str, str]]]
    # The group rows and the lists of copies the dry run reads; each read is recorded with
    # whether it runs as private work.
    groups: list[dict[str, Any]]
    lists: list[dict[str, Any]] | None
    read: list[tuple[str, bool]]


def _person(subject: str, *emails: str) -> ReaderIdentity:
    return ReaderIdentity(subject, frozenset(emails or (subject,)), frozenset())


@pytest.fixture
def world(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _World:
    """A mirrored source shared by the collection, a chat source of the collection that
    reads private channels and holds conversation C0ENG with its members read, an active
    bot of the org, three people, a group of the source's evidence with two of them, and
    copies whose lists admit them as each list says."""
    fleet: dict[str, Any] = {"ready": True, "asked": []}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        fleet["asked"].append(migration)
        return bool(fleet["ready"]) or migration != AUDIENCE_ADMISSION_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    fake.rows[KEY] = dataclasses.replace(_added(fake), access=domain.MIRRORED_ACCESS)
    fake.rows[CHAT_KEY] = dataclasses.replace(
        fake.rows[KEY],
        name="team-chat",
        source_id="chat-1",
        kind="slack",
        access=domain.NAMESPACE_ACCESS,
        kind_options={"private_channels": {"access": "members"}},
    )
    w = _World(
        store=fake,
        fleet=fleet,
        bots={BOT: {"org": ORG, "isolates_contexts": False}},
        people={p: _person(p) for p in (ANN, BO, CY)},
        deactivated=set(),
        entries={"team-chat": {"C0ENG": channel_entry(acl_state="ok")}},
        groups=[
            {
                "namespace": MIRROR,
                "source_id": fake.rows[KEY].source_id,
                "group": "eng",
                "read_at": AT - timedelta(minutes=5),
                "deleted": 0,
                "n": 2,
                "members": [BO, CY],
            }
        ],
        lists=[
            {"list_json": to_json(AccessList(emails=(ANN, BO, CY))), "n": 4},
            {"list_json": to_json(AccessList(emails=(BO, CY))), "n": 3},
            {"list_json": to_json(AccessList(emails=(ANN,))), "n": 2},
        ],
        read=[],
    )

    async def bot_row(name: str) -> Any:
        return w.bots.get(name)

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        return {s: w.people.get(s.strip().lower()) for s in subjects}

    async def any_deactivated(emails: list[str], *, org: str) -> bool:
        return bool(w.deactivated.intersection(emails))

    async def channel_entries(src: Any) -> dict[str, dict[str, str]]:
        return dict(w.entries.get(src.name, {}))

    async def group_member_lists(org: str, groups: Any, *, most: int) -> list[dict[str, Any]]:
        w.read.append(("groups", diagnostics.codes_only()))
        return list(w.groups)

    async def distinct_lists(org: str, mirror: str, source_id: str, *, most: int) -> Any:
        w.read.append((mirror, diagnostics.codes_only()))
        return w.lists

    monkeypatch.setattr(authz, "bot_row", bot_row)
    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(scim, "any_deactivated", any_deactivated)
    monkeypatch.setattr(admission_app, "source_store", fake)
    monkeypatch.setattr(slack_sources, "channel_entries", channel_entries)
    monkeypatch.setattr(admission_app, "live_mirror", AsyncMock(return_value=MIRROR))
    monkeypatch.setattr(admission_app.access_store, "group_member_lists", group_member_lists)
    monkeypatch.setattr(admission_app.access_store, "distinct_lists", distinct_lists)
    monkeypatch.setattr(source_access, "now", lambda: AT)
    return w


ENG = Binding("group:eng", "C0ENG", False, ANN)


def test_a_binding_is_stored_only_with_its_dry_runs_hash(world: _World) -> None:
    preview = _run(_admit(dry_run=True)).audience_admission
    assert world.store.rows[KEY].audience_admission == ()
    assert _reason(_refusal(_admit())) == "preview_required"
    assert _reason(_refusal(_admit(preview_sha256="0" * 64))) == "preview_changed"
    out = _run(_admit(preview_sha256=preview.preview_sha256)).audience_admission
    assert world.store.rows[KEY].audience_admission == (Enrolment(BOT, (ENG,)),)
    assert [e.model_dump() for e in out.enrolments] == [{"bot": BOT, "bindings": [ENG.stored()]}]
    assert out.bindings == [] and out.preview_sha256 == ""
    assert AUDIENCE_ADMISSION_MIGRATION in world.fleet["asked"]
    # The same enrolments again write nothing, and a removal needs no preview.
    written = world.store.rows[KEY]
    _run(_admit())
    assert world.store.rows[KEY] is written
    _run(_update(audience_admission=[]))
    assert world.store.rows[KEY].audience_admission == ()


def test_the_dry_run_counts_what_each_binding_admits_as_private_work(world: _World) -> None:
    """Fails when the dry run counts a copy whose list does not admit every member and the
    accountable person, or reads the copies' lists as public work, which logs and traces
    them."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        found = asyncio.run(app.handle_knowledge_source_update(_admit(dry_run=True)))
    shown = found.audience_admission
    assert bag.mirror_marked and world.read == [("groups", True), (MIRROR, True)]
    (binding,) = shown.bindings
    assert binding.conversation_state == "private" and binding.members == 2
    assert binding.members_within_bounds
    # 9 copies; the members both read 7, and the accountable person 6, all three 4.
    assert (binding.items, binding.items_members, binding.items_accountable) == (9, 7, 6)
    assert binding.items_admitted == 4
    assert binding.warnings == ["accountable_reads_fewer"]
    (bot,) = shown.bots
    assert bot.bot == BOT and not bot.isolates_contexts and bot.remedy
    assert f"within {settings.labels_token_run_window_s} seconds" in bot.write_cost
    assert (shown.min_members, shown.max_members) == (2, 50)


def test_a_group_outside_the_bounds_admits_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_audience_admission_min_members", 3)
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert not binding.members_within_bounds and binding.items_admitted == 0
    assert "group_too_small" in binding.warnings
    world.groups[0]["read_at"] = AT - timedelta(
        seconds=settings.knowledge_source_acl_stale_seconds + 1
    )
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.members is None and binding.items_admitted == 0
    assert "group_unresolved" in binding.warnings


def test_an_observed_source_counts_the_fresh_presenters_its_sets_name(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an observed copy is counted for a person its presenter set names whose
    own listing is stale, whom a read does not admit."""
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], access=domain.OBSERVED_ACCESS
    )
    every, two = observed.presenter_set_id([ANN, BO, CY]), observed.presenter_set_id([BO, CY])
    world.lists = [
        {"list_json": to_json(AccessList(presenters=every)), "n": 4},
        {"list_json": to_json(AccessList(presenters=two)), "n": 3},
    ]
    sets = {every: {ANN, BO, CY}, two: {BO, CY}}
    listed = AT - timedelta(minutes=1)

    def presenter(person: str, at: datetime) -> SimpleNamespace:
        state = observed.PresenterState.PRESENTING
        return SimpleNamespace(
            person=person, state=state, complete_pass="p1", last_complete_listing_at=at
        )

    async def people_rows(org: str, source_id: str, persons: Any) -> list[Any]:
        # Only the rows of the people asked about are read.
        stale = AT - timedelta(seconds=settings.knowledge_source_acl_stale_seconds + 1)
        rows = [presenter(ANN, listed), presenter(BO, listed), presenter(CY, stale)]
        rows.append(presenter("outsider@example.com", listed))
        return [r for r in rows if r.person in persons]

    async def sets_holding(org: str, mirror: str, ids: Any, spellings: Any) -> Any:
        return {i: sets[i] & set(spellings) for i in ids}

    monkeypatch.setattr(admission_app.presenter_store, "people_rows", people_rows)
    monkeypatch.setattr(admission_app.presenter_store, "sets_holding", sets_holding)
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert (binding.items, binding.items_members, binding.items_accountable) == (7, 0, 4)
    assert binding.items_admitted == 0
    assert (binding.members_presenting, binding.accountable_presenting) == (1, True)
    assert binding.warnings == ["members_not_presenting"]


def test_lists_past_the_most_counted_count_no_copy(world: _World) -> None:
    world.lists = None
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.items is None and binding.items_admitted is None
    assert "items_uncounted" in binding.warnings


def test_a_dry_run_on_a_request_that_cannot_be_marked_reads_no_copy(world: _World) -> None:
    e = _refused(app.handle_knowledge_source_update(_admit(dry_run=True)))
    assert e.status_code == 503 and world.read == []


@pytest.mark.parametrize(
    ("binding", "reason"),
    [
        (_binding(conversation=""), "binding_incomplete"),
        (_binding(host_enforced=True), "binding_conflict"),
        (_binding(group="user:ann@example.com"), "binding_not_group"),
        (_binding(accountable="dee@example.com"), "binding_incomplete"),
        (_binding(conversation="C0OPEN"), "conversation_not_private"),
        (_binding(conversation="C0ELSE"), "conversation_unverified"),
    ],
)
def test_an_added_binding_is_checked(
    world: _World, binding: KnowledgeSourceAudienceBinding, reason: str
) -> None:
    world.entries["team-chat"]["C0OPEN"] = channel_entry(status="channel_public")
    for call in (_admit(binding, dry_run=True), _admit(binding, preview_sha256="0" * 64)):
        e = _refusal(call)
        assert (e.status_code, _reason(e)) == (422, reason)
    assert world.store.rows[KEY].audience_admission == ()


def test_a_bot_of_another_org_or_none_is_unknown(world: _World) -> None:
    world.bots["other-bot"] = {"org": "globex", "isolates_contexts": False}
    for bot in ("other-bot", "no-bot"):
        call = _update(audience_admission=_sent(bot=bot), dry_run=True)
        assert _reason(_refusal(call)) == "bot_unknown"


def test_the_accountable_person_is_active_and_stored_by_handle(world: _World) -> None:
    world.people[ANN] = _person("ann", ANN)
    world.deactivated.add(ANN)
    assert _reason(_refusal(_admit(dry_run=True))) == "binding_incomplete"
    world.deactivated.clear()
    shown = _run(_admit(_binding(accountable="Ann@Example.com"), dry_run=True))
    (enrolment,) = shown.audience_admission.enrolments
    assert enrolment.bindings[0].accountable == "ann"
    # A caller who is no person names one.
    e = _refusal(_admit(_binding(accountable=None), dry_run=True))
    assert _reason(e) == "binding_incomplete" and "the caller is no person" in str(e)


def test_the_accountable_people_resolve_in_one_read_and_are_checked_together(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each accountable person costs reads of their own, which the confirm
    runs under the sources lease: the people resolve in one batch and their addresses are
    checked in one read, and only when one is deactivated are they looked for person by
    person, to name them."""
    asked: list[list[str]] = []
    checked: list[list[str]] = []

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        asked.append(list(subjects))
        return {s: world.people.get(s) for s in subjects}

    async def any_deactivated(emails: list[str], *, org: str) -> bool:
        checked.append(emails)
        return bool(world.deactivated.intersection(emails))

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(reader_identity, "resolve_reader", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(scim, "any_deactivated", any_deactivated)
    teams = [_binding(group=f"group:t{i}", accountable=p) for i, p in enumerate((CY, ANN, BO))]
    _run(_admit(*teams, dry_run=True))
    assert asked[0] == [ANN, BO, CY] and checked == [[ANN, BO, CY]]
    asked.clear(), checked.clear()
    world.deactivated.add(BO)
    e = _refusal(_admit(*teams, dry_run=True))
    assert _reason(e) == "binding_incomplete" and BO in str(e) and ANN not in str(e)
    assert asked == [[ANN, BO, CY]] and checked == [[ANN, BO, CY], [ANN], [BO], [CY]]


def test_an_operator_in_another_org_is_no_accountable_person_there(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operator in another org who names no accountable person is bound as
    the member of the org who shares its handle: there it is `platform:<subject>`, which
    names no person of the org (`reader_identity.reader_in`)."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    src, sent = world.store.rows[KEY], _sent(_binding(accountable=None))
    member = AuthInfo(
        subject=ANN,
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
        session_id="sid",
        first_party=True,
    )
    with acting_as(member):
        resolved = asyncio.run(admission_app.resolve(src, sent, preview=False))
    assert resolved.enrolments[0].bindings[0].accountable == ANN
    operator = dataclasses.replace(member, org="ops", roles=(Role.PLATFORM_ADMIN,))
    with acting_as(operator), pytest.raises(LoomServerError) as refused:
        asyncio.run(admission_app.resolve(src, sent, preview=False))
    assert _reason(refused.value) == "binding_incomplete"
    assert f"platform:{ANN}" in str(refused.value)


def test_an_unknown_key_of_a_binding_is_refused_by_name() -> None:
    """Fails when a misspelt key of a binding or an enrolment is dropped: a binding sent
    with `acountable` would name the caller as its accountable person."""
    binding = {"group": "group:eng", "conversation": "C0ENG", "acountable": ANN}
    with pytest.raises(pydantic.ValidationError, match="acountable"):
        _update(audience_admission=[{"bot": BOT, "bindings": [binding]}])
    enrolment = {"bot": BOT, "bindings": [_binding().model_dump()], "bindngs": []}
    with pytest.raises(pydantic.ValidationError, match="bindngs"):
        _update(audience_admission=[enrolment])


def test_a_held_binding_is_kept_without_its_checks(world: _World) -> None:
    """Fails when a binding the source holds is checked again, so the removal of another
    is refused once its person leaves or its conversation turns public."""
    held = (Enrolment(BOT, (ENG, dataclasses.replace(ENG, group="group:ops"))),)
    world.store.rows[KEY] = dataclasses.replace(world.store.rows[KEY], audience_admission=held)
    world.deactivated.add(ANN)
    world.entries["team-chat"]["C0ENG"] = channel_entry(status="channel_public")
    world.bots.clear()
    _run(_admit())
    assert world.store.rows[KEY].audience_admission == (Enrolment(BOT, (ENG,)),)


def test_a_binding_removed_since_the_source_was_read_is_checked_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm judges which bindings the source holds by the row read
    before the lease: a binding another admin removed meanwhile, once its person left,
    would be stored again unchecked, under a hash that still matches."""
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], audience_admission=(Enrolment(BOT, (ENG,)),)
    )
    preview = _run(_admit(dry_run=True)).audience_admission
    world.deactivated.add(ANN)

    async def removed_meanwhile(src: domain.KnowledgeSource, op: str) -> Any:
        world.store.rows[KEY] = dataclasses.replace(src, audience_admission=())
        return world.store.rows[KEY]

    monkeypatch.setattr(app, "fresh_under_lease", removed_meanwhile)
    e = _refusal(_admit(preview_sha256=preview.preview_sha256))
    assert (e.status_code, _reason(e)) == (422, "binding_incomplete")
    assert world.store.rows[KEY].audience_admission == ()


def test_an_empty_list_clears_a_stored_value_that_does_not_read(world: _World) -> None:
    """Fails when `[]` leaves a stored value that does not read in place: it reads as no
    enrolment, so a comparison alone writes nothing, and its bytes, which may name
    accountable people, stay until the source is retired."""
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], audience_admission_unread=True
    )
    _run(_update(audience_admission=[]))
    cleared = world.store.rows[KEY]
    assert not cleared.audience_admission_unread
    assert '"audience_admission"' not in source_store._raw_columns(cleared)["options_json"]
    # Read as holding nothing, `[]` writes nothing more.
    _run(_update(audience_admission=[]))
    assert world.store.rows[KEY] is cleared


def test_a_dry_run_of_no_binding_reads_nothing(world: _World) -> None:
    shown = _run(_update(audience_admission=[], dry_run=True)).audience_admission
    assert (shown.enrolments, shown.bindings, shown.bots) == ([], [], [])
    assert world.read == [] and world.fleet["asked"] == []


def test_a_host_enforced_binding_names_no_conversation(world: _World) -> None:
    host = _binding(conversation="", host_enforced=True)
    preview = _run(_admit(host, dry_run=True)).audience_admission
    (binding,) = preview.bindings
    assert binding.host_enforced and binding.conversation_state == ""
    _run(_admit(host, preview_sha256=preview.preview_sha256))
    stored = Binding("group:eng", "", True, ANN)
    assert world.store.rows[KEY].audience_admission == (Enrolment(BOT, (stored,)),)


def test_it_is_set_alone_by_a_namespace_admin_on_a_source_read_per_item(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside = _admit(dry_run=True, paused=True)
    assert _reason(_refusal(beside)) == "audience_admission_alone"
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], access=domain.NAMESPACE_ACCESS
    )
    e = _refusal(_admit(dry_run=True))
    assert (e.status_code, _reason(e)) == (422, "audience_admission_source")
    # Clearing them needs no source read per item.
    _run(_update(audience_admission=[]))
    _not_admin(monkeypatch)
    assert _refusal(_admit(dry_run=True)).status_code == 403


def test_a_worker_registration_not_assigned_is_refused(world: _World) -> None:
    world.store.rows[KEY] = dataclasses.replace(world.store.rows[KEY], credential_mode="worker")
    e = _refusal(_admit(dry_run=True))
    assert e.to_detail()["code"] == "SOURCE_WORKER_OWNED"


def test_an_added_binding_waits_for_every_process_and_a_removal_does_not(world: _World) -> None:
    """Fails when a build that drops the key could rewrite a row that holds a binding added
    while it serves, or when a removal, which that build's rewrite only narrows further,
    waits for it."""
    world.fleet["ready"] = False
    for call in (_admit(dry_run=True), _admit(preview_sha256="0" * 64)):
        e = _refusal(call)
        assert (e.status_code, e.to_detail()["code"]) == (503, "OVERLOADED")
        assert e.extra["reason"] == "rollout_incomplete" and e.extra["retry_after_s"] == 30
    ops = dataclasses.replace(ENG, group="group:ops")
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], audience_admission=(Enrolment(BOT, (ENG, ops)),)
    )
    world.fleet["asked"].clear()
    _run(_admit(dry_run=True))
    _run(_admit())
    assert world.store.rows[KEY].audience_admission == (Enrolment(BOT, (ENG,)),)
    _run(_update(audience_admission=[]))
    assert world.store.rows[KEY].audience_admission == ()
    assert world.fleet["asked"] == []


def test_a_bot_holds_the_most_bindings_across_every_entry_that_names_it(world: _World) -> None:
    """Fails when a bot named in several entries holds more bindings than one entry may
    send."""

    def entry(first: int) -> KnowledgeSourceAudienceEnrolment:
        bindings = [
            _binding(group=f"group:team-{i:02d}", conversation="", host_enforced=True)
            for i in range(first, first + 30)
        ]
        return KnowledgeSourceAudienceEnrolment(bot=BOT, bindings=bindings)

    # Refused before any read: no bot is looked up.
    bots, world.bots = world.bots, {}
    e = _refusal(_update(audience_admission=[entry(0), entry(30)], dry_run=True))
    assert e.status_code == 422 and "at most 50 bindings" in str(e)
    assert _reason(e) == "too_many_bindings"
    world.bots = bots
    # The same bindings sent twice are one each.
    shown = _run(_update(audience_admission=[entry(0), entry(0)], dry_run=True))
    assert len(shown.audience_admission.bindings) == 30


def test_a_conversation_whose_members_do_not_read_warns_and_the_confirm_reads_only_added_ones(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run of a conversation whose member list did not read gives no
    reason it admits nothing, or when the confirm reads the state of a conversation only a
    held binding names, which no confirm refuses."""
    world.entries["team-chat"]["C0ENG"] = channel_entry(acl_state="members_over_limit")
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.conversation_state == "members_over_limit"
    assert "conversation_unreadable" in binding.warnings
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], audience_admission=(Enrolment(BOT, (ENG,)),)
    )
    read: list[str] = []

    async def channel_entries(src: Any) -> dict[str, dict[str, str]]:
        read.append(src.name)
        return dict(world.entries.get(src.name, {}))

    monkeypatch.setattr(slack_sources, "channel_entries", channel_entries)
    _run(_admit())
    assert read == []
    _run(_admit(dry_run=True))
    assert read == ["team-chat"]


def test_a_conversation_two_private_sources_hold_takes_the_state_of_the_one_that_read_it(
    world: _World,
) -> None:
    """Fails when a private chat source that has not read the conversation yet hides the
    member list another one read: the dry run then says the conversation is not read."""
    world.store.rows[ORG, NS, "a-chat"] = dataclasses.replace(
        world.store.rows[CHAT_KEY], name="a-chat", source_id="chat-0"
    )
    world.entries["a-chat"] = {"C0ENG": channel_entry()}
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.conversation_state == "private"
    assert "conversation_not_read_yet" not in binding.warnings
    # Neither has read its members: not read yet.
    world.entries["team-chat"]["C0ENG"] = channel_entry()
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.conversation_state == "not_read_yet"
    assert "conversation_not_read_yet" in binding.warnings


def test_a_binding_whose_accountable_person_was_erased_admits_nothing(world: _World) -> None:
    """Fails when the word a user erasure writes in a person's place passes as a person:
    a held binding naming it admits no copy and says why, and no binding is added with
    it."""
    gone = dataclasses.replace(ENG, accountable=ERASED)
    world.store.rows[KEY] = dataclasses.replace(
        world.store.rows[KEY], audience_admission=(Enrolment(BOT, (gone,)),)
    )
    (binding,) = _run(
        _update(audience_admission=_sent(_binding(accountable=ERASED)), dry_run=True)
    ).audience_admission.bindings
    assert binding.accountable == ERASED and "accountable_erased" in binding.warnings
    assert (binding.items_accountable, binding.items_admitted) == (0, 0)
    world.store.rows[KEY] = dataclasses.replace(world.store.rows[KEY], audience_admission=())
    e = _refusal(_admit(_binding(accountable=ERASED), dry_run=True))
    assert (e.status_code, _reason(e)) == (422, "binding_incomplete")


def test_a_dry_run_past_the_judgements_it_makes_counts_no_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the CPU a dry run spends judging lists for people grows without a bound:
    past it the binding counts no copy, as past the most lists."""
    monkeypatch.setattr(admission_app, "JUDGED_MAX", 3 * 5)
    (binding,) = _run(_admit(dry_run=True)).audience_admission.bindings
    assert binding.items is None and binding.items_admitted is None
    assert "items_uncounted" in binding.warnings


_INSPECT = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")


def _signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """The call carries a principal on a deployment that requires sign-in."""
    monkeypatch.setattr(settings, "auth_required", True)
    auth = AuthInfo(
        subject="ann@example.com",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    monkeypatch.setattr(app, "current_auth", lambda: auth)


def _enrolled_and_signed_in(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_signed_in`, and the source holds one binding."""
    held = (Enrolment(BOT, (ENG,)),)
    world.store.rows[KEY] = dataclasses.replace(world.store.rows[KEY], audience_admission=held)
    _signed_in(monkeypatch)


def test_inspect_shows_the_enrolments_to_a_namespace_admin_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enrolled_and_signed_in(world, monkeypatch)
    with request_work.bind(request_work.RequestWork()):
        seen = asyncio.run(app.handle_knowledge_source_inspect(_INSPECT))
    assert [e.model_dump() for e in seen.audience_admission or []] == [
        {"bot": BOT, "bindings": [ENG.stored()]}
    ]

    async def reader(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        return role != Role.ADMIN

    monkeypatch.setattr(authz, "row_in_scope", reader)
    with request_work.bind(request_work.RequestWork()):
        seen = asyncio.run(app.handle_knowledge_source_inspect(_INSPECT))
    assert seen.audience_admission is None


@pytest.mark.parametrize("missing", ["sign-in", "principal", "request"])
def test_inspect_shows_no_enrolment_where_no_admin_is_known(
    world: _World, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Fails when inspect names an accountable person with sign-in off or to a call that
    carries no principal, where the grant check passes any role, or on a request that
    cannot be marked."""
    _enrolled_and_signed_in(world, monkeypatch)
    if missing == "sign-in":
        monkeypatch.setattr(settings, "auth_required", False)
    elif missing == "principal":
        monkeypatch.setattr(app, "current_auth", lambda: None)
    with request_work.bind(None if missing == "request" else request_work.RequestWork()):
        seen = asyncio.run(app.handle_knowledge_source_inspect(_INSPECT))
    assert seen.audience_admission is None


@pytest.mark.parametrize(
    "changes",
    [
        {"access": domain.NAMESPACE_ACCESS},
        {"credential_mode": "connected"},
        {"credential_mode": "worker"},
    ],
)
def test_inspect_offers_no_enrolment_on_a_source_that_takes_none(
    world: _World, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    """Fails when an admin is shown Answer in team channels on a source whose every check
    is refused: one read collection-wide, through its owner or by a source worker's own
    registration."""
    _signed_in(monkeypatch)
    with request_work.bind(request_work.RequestWork()):
        seen = asyncio.run(app.handle_knowledge_source_inspect(_INSPECT))
        assert seen.audience_admission == []  # the same caller, on a source that takes one
        world.store.rows[KEY] = dataclasses.replace(world.store.rows[KEY], **changes)
        assert not admission_app.admits(world.store.rows[KEY])
        seen = asyncio.run(app.handle_knowledge_source_inspect(_INSPECT))
    assert seen.audience_admission is None


def test_the_audit_row_counts_the_bindings_and_names_no_person(world: _World) -> None:
    out = _run(_admit(dry_run=True))
    subject = app.source_update_audit_subject(_admit(dry_run=True), out.model_dump())
    audited = subject["audience_admission"]
    assert (audited["bots"], audited["bindings"], audited["host_enforced"]) == (1, 1, 0)
    assert len(audited["sha256"]) == 64 and subject["dry_run"] is True
    assert ANN not in repr(subject) and BOT not in repr(subject)


def test_mcp_refuses_it_as_a_persons_act() -> None:
    assert _update_person_fields(_admit()) == ("audience_admission",)
    assert "--audience-admission" in _PERSON_FIELD_INSTEAD["audience_admission"]


def test_on_an_assigned_source_it_is_kept_in_its_history_options(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an assigned source's enrolments are written to a native row's options,
    which its registration does not read."""
    registry.rows["notes"] = dataclasses.replace(assigned._row(), access=domain.MIRRORED_ACCESS)

    async def bot_row(name: str) -> Any:
        return {"org": assigned.ORG, "isolates_contexts": True}

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        return {s: _person(s) for s in subjects}

    monkeypatch.setattr(authz, "bot_row", bot_row)
    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(scim, "any_deactivated", AsyncMock(return_value=False))
    host = [
        KnowledgeSourceAudienceEnrolment(
            bot=BOT, bindings=[_binding(conversation="", host_enforced=True)]
        )
    ]
    stored = (Enrolment(BOT, (Binding("group:eng", "", True, ANN),)),)
    digest = admission_app.preview_hash(registry.rows["notes"], stored)
    _assigned_update(registry, monkeypatch, audience_admission=host, preview_sha256=digest)
    row = registry.rows["notes"]
    assert row.audience_admission == stored and row.worker_history is not None
    assert '"audience_admission"' in row.worker_history.options_json
    assert [r.audience_admission for r in registry.written] == [stored]

"""`knowledge.access.explain` for an observed copy and for a bot's read under a group
audience: the person's own presenter row says why an observed copy is not read, an item
only the person's own listing holds and they did not opt in to is named so, and with
`audience` each binding condition and each person a copy's list leaves out has its code,
never naming whom. Over the fake stores of `test_access_explain_op`."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth.reader_identity import ReaderIdentity
from server.core.errors import ValidationError
from server.knowledge.api.models_access_explain import (
    KnowledgeAccessExplainInput,
    KnowledgeAccessExplainOutput,
)
from server.knowledge.app import access_explain as ae
from server.knowledge.app import audience_admission
from server.knowledge.domain import access_explain as codes
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.observed import FirstListingState, PresenterState
from server.knowledge.domain.sources import KnowledgeSource, mirror_uri
from server.knowledge.store import presenters as presenter_store
from server.operations.base import Role
from tests.unit.test_access_explain_op import (
    ITEM,
    MIRROR,
    NOW,
    NS,
    ORG,
    SHARED,
    World,
    _source,
)
from tests.unit.test_access_explain_op import world as world  # the fixture

OBSERVED = "66666666-6666-4666-8666-666666666666"
SET_ID = "c" * 32
BOT = "desk-bot"


# ------------------------------------------------------------------ pure codes


@pytest.mark.parametrize(
    ("state", "first", "complete", "fresh", "code"),
    [
        (None, "", False, False, "not_presenting"),
        (PresenterState.STOPPED, FirstListingState.COMPLETE, True, False, "not_presenting"),
        (
            PresenterState.PRESENTING,
            FirstListingState.IN_PROGRESS,
            False,
            False,
            "listing_in_progress",
        ),
        (
            PresenterState.WAITING,
            FirstListingState.IN_PROGRESS,
            False,
            False,
            "listing_in_progress",
        ),
        (PresenterState.PRESENTING, FirstListingState.FAILED, False, False, "listing_stale"),
        (PresenterState.PRESENTING, FirstListingState.COMPLETE, True, False, "listing_stale"),
        (PresenterState.PRESENTING, FirstListingState.COMPLETE, True, True, None),
    ],
)
def test_a_presenter_row_says_why_it_admits_nothing(
    state: str | None, first: str, complete: bool, fresh: bool, code: str | None
) -> None:
    assert codes.presenter_code(state, first, complete, fresh) == code


def test_admission_codes_name_what_fails_and_never_whom() -> None:
    assert codes.admission_codes(
        "audience_unbound", members_admitted=True, accountable_admitted=True
    ) == (
        False,
        ["audience_unbound"],
    )
    assert codes.admission_codes(None, members_admitted=False, accountable_admitted=False) == (
        False,
        ["audience_member_not_listed", "accountable_person_not_listed"],
    )
    assert codes.admission_codes(None, members_admitted=True, accountable_admitted=True) == (
        True,
        [],
    )
    # Every code is one the dashboard words, in the order it lists them.
    assert codes.ACCESS_CODES.index("list_stale") < codes.ACCESS_CODES.index("not_presenting")
    assert codes.ACCESS_CODES[-1] == "accountable_person_not_listed"


# ------------------------------------------------------------------ observed copies


def _row(**kw: Any) -> presenter_store.PresenterRow:
    row = presenter_store.presenter_row(
        ORG,
        NS,
        OBSERVED,
        "ana",
        connection_id="conn-1",
        consented_at=NOW - timedelta(days=2),
        notice_version=1,
        version=1,
    )
    return dataclasses.replace(row, **kw)


FRESH = {
    "first_listing_state": FirstListingState.COMPLETE,
    "complete_pass": "pass-1",
    "last_complete_listing_at": NOW - timedelta(minutes=5),
}


@pytest.fixture
def observed(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An observed source beside the shared one, the person's own presenter row on it, the
    sets that name them, and the presenters whose current listing holds the item."""
    world.sources.append(_source(OBSERVED, access=domain.OBSERVED_ACCESS))
    held: dict[str, Any] = {
        "row": None,
        "named": set(),
        "holders": [],
        "rows": [],
        "rows_read": 0,
    }

    async def own_rows(org: str, ids: Any, persons: Any) -> dict[str, Any]:
        row = held["row"]
        return {OBSERVED: row} if row is not None and row.person in persons else {}

    async def sets_naming(org: str, mirrors: Any, ids: Any, spellings: Any) -> set[Any]:
        return {(MIRROR, i) for i in ids if i in held["named"]}

    async def source_rows(org: str, source_id: str) -> list[Any]:
        held["rows_read"] += 1
        return list(held["rows"])

    async def listing_holders(org: str, source_id: str, address: str) -> list[str]:
        # A presenter's current listing is the complete pass of their presenting row.
        assert address == ITEM
        current = {
            r.person
            for r in held["rows"]
            if r.state == PresenterState.PRESENTING and r.complete_pass
        }
        return [p for p in held["holders"] if p in current]

    async def latest_source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return KnowledgeSource(
            org=ORG, namespace=NS, name=name, kind="notion", source_id=OBSERVED, access="observed"
        )

    monkeypatch.setattr(presenter_store, "own_rows", own_rows)
    monkeypatch.setattr(presenter_store, "sets_naming", sets_naming)
    monkeypatch.setattr(presenter_store, "source_rows", source_rows)
    monkeypatch.setattr(presenter_store, "listing_holders", listing_holders)
    monkeypatch.setattr(ae.source_store, "latest_source", latest_source)
    monkeypatch.setattr(ae.mirror_readiness, "serving_now", lambda: True)
    return held


async def _explain(principal: str, audience: str = "") -> KnowledgeAccessExplainOutput:
    return await ae.handle_knowledge_access_explain(
        KnowledgeAccessExplainInput(
            org=ORG, namespace=NS, item=ITEM, principal=principal, audience=audience
        )
    )


@pytest.mark.parametrize(
    ("row", "code"),
    [
        (None, "not_presenting"),
        ({}, "listing_in_progress"),
        ({**FRESH, "last_complete_listing_at": NOW - timedelta(days=3)}, "listing_stale"),
        ({**FRESH, "state": PresenterState.STOPPED}, "not_presenting"),
        (FRESH, "not_listed"),
    ],
)
async def test_an_observed_copy_is_judged_by_the_persons_own_listing(
    world: World, observed: dict[str, Any], row: dict[str, Any] | None, code: str
) -> None:
    world.doc(MIRROR, mirror_uri(ITEM, OBSERVED), AccessList(presenters=SET_ID))
    observed["row"] = None if row is None else _row(**row)
    assert await _explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", code]
    )


async def test_a_presenter_the_copys_set_names_reads_it(
    world: World, observed: dict[str, Any]
) -> None:
    world.doc(MIRROR, mirror_uri(ITEM, OBSERVED), AccessList(presenters=SET_ID))
    observed["row"], observed["named"] = _row(**FRESH), {SET_ID}
    assert await _explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )


async def test_an_item_held_back_for_its_one_presenter_is_named_so(
    world: World, observed: dict[str, Any]
) -> None:
    """Fails when an item no copy stores because only the person's own listing holds it,
    and they did not opt in, answers as a missing item, or is named so for someone else."""
    ana = _row(**FRESH)
    observed["rows"], observed["holders"] = [ana], ["ana"]
    assert await _explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "single_presenter_not_opted_in"]
    )
    assert await _explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )
    # Opted in, or listed by a second presenter, it is stored, not held back.
    observed["rows"] = [dataclasses.replace(ana, single_presenter_opt_in=True)]
    assert (await _explain("ana@example.com")).codes == ["item_not_found"]
    bo = dataclasses.replace(ana, person="bo")
    observed["rows"], observed["holders"] = [ana, bo], ["ana", "bo"]
    assert (await _explain("ana@example.com")).codes == ["item_not_found"]


async def test_no_presenter_row_is_read_for_a_principal_that_is_no_person(
    world: World, observed: dict[str, Any]
) -> None:
    """Fails when explaining an item no copy stores, for a bot, an agent or a group, reads
    the source's presenter rows and listings, which hold an item back only for a person."""
    observed["rows"], observed["holders"] = [_row(**FRESH)], ["ana"]
    assert await _explain("sa:desk-bot") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )
    assert observed["rows_read"] == 0
    assert (await _explain("ana@example.com")).codes[-1] == "single_presenter_not_opted_in"
    assert observed["rows_read"] == 1


# ------------------------------------------------------------------ a bot's audience


ENG = Binding("group:eng", "C0ENG", False, "ann@example.com")
BOUND = audience_admission.Bound(
    ("ann@example.com", "bo@example.com", "cy@example.com"),
    frozenset({"bo@example.com", "cy@example.com"}),
    frozenset({"ann@example.com"}),
    "d" * 32,
    NOW + timedelta(minutes=30),
)


@pytest.fixture
def bound(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The shared source enrolling the bot for group:eng, its bindings as `bind` answers
    them, the people each list admits, and whether a grant gives the group the
    namespace."""
    world.grants["sa:desk-bot"] = Role.VIEWER
    held: dict[str, Any] = {
        "bound": BOUND,
        "admitted": set(BOUND.people),
        "asked": [],
        "reaches": True,
        "identities": [],
    }

    async def latest_source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return KnowledgeSource(
            org=ORG,
            namespace=NS,
            name=name,
            kind="gdrive",
            source_id=SHARED,
            access=domain.MIRRORED_ACCESS,
            audience_admission=(Enrolment(BOT, (ENG,)),),
        )

    async def bind(src: Any, mirror: str, read: Any, reads: Any) -> audience_admission.Bound:
        held["asked"].append(read)
        bound: audience_admission.Bound = held["bound"]
        reads.people.update(
            {p: ReaderIdentity(p, frozenset({p}), frozenset()) for p in bound.accountable}
        )
        return bound

    async def people_admitted(org: str, key: Any, lists: Any, b: Any, **kw: Any) -> Any:
        held["identities"].append(dict(kw["identities"]))
        return [frozenset(held["admitted"]) for _ in lists]

    async def audience_reads(org: str, namespaces: Any, audience: Any) -> frozenset[str]:
        assert audience.wire() == "group:eng"
        return frozenset(namespaces) if held["reaches"] else frozenset()

    monkeypatch.setattr(ae.reach, "audience_reads", audience_reads)
    monkeypatch.setattr(ae.source_store, "latest_source", latest_source)
    monkeypatch.setattr(audience_admission, "bind", bind)
    monkeypatch.setattr(audience_admission, "people_admitted", people_admitted)
    return held


async def test_a_bots_read_under_the_audience_is_explained_without_naming_anyone(
    world: World, bound: dict[str, Any]
) -> None:
    world.copy(SHARED, AccessList(emails=("ann@example.com", "bo@example.com")))
    out = await _explain("sa:desk-bot", "group:eng")
    assert out == KnowledgeAccessExplainOutput(reads=True, codes=["namespace_grant"])
    assert bound["asked"] == [audience_admission.AudienceRead(BOT, "group:eng", "")]
    # The list check starts from the accountable people `bind` resolved.
    ann = ReaderIdentity("ann@example.com", frozenset({"ann@example.com"}), frozenset())
    assert bound["identities"] == [{"ann@example.com": ann}]

    bound["admitted"] = {"ann@example.com", "bo@example.com"}
    out = await _explain("sa:desk-bot", "group:eng")
    assert out.codes == ["namespace_grant", "audience_member_not_listed"] and not out.reads
    assert "cy@" not in out.model_dump_json()

    bound["admitted"] = {"bo@example.com", "cy@example.com"}
    out = await _explain("sa:desk-bot", "group:eng")
    assert out.codes == ["namespace_grant", "accountable_person_not_listed"]


async def test_a_group_with_no_grant_on_the_namespace_reads_nothing(
    world: World, bound: dict[str, Any]
) -> None:
    """Fails when explain says the bot reads an item under a group no grant gives the
    namespace, which a read under that group is cut from whatever the bot's own grant."""
    world.copy(SHARED, AccessList(emails=("ann@example.com", "bo@example.com")))
    bound["reaches"] = False
    assert await _explain("sa:desk-bot", "group:eng") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "audience_no_namespace_grant"]
    )


@pytest.mark.parametrize(
    "code",
    [
        "audience_unbound",
        "audience_too_large",
        "audience_too_small",
        "audience_stale",
        "conversation_unverified",
        "conversation_member_outside_group",
        "accountable_person_inactive",
    ],
)
async def test_a_binding_that_fails_is_named_by_its_code(
    world: World, bound: dict[str, Any], code: str
) -> None:
    world.copy(SHARED, AccessList(emails=("ann@example.com",)))
    bound["bound"] = audience_admission.Bound(code=code)  # type: ignore[arg-type]
    assert await _explain("sa:desk-bot", "group:eng") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", code]
    )


async def test_bindings_past_their_bound_are_stale(world: World, bound: dict[str, Any]) -> None:
    world.copy(SHARED, AccessList(emails=("ann@example.com",)))
    bound["bound"] = dataclasses.replace(BOUND, until=NOW - timedelta(seconds=1))
    out = await _explain("sa:desk-bot", "group:eng")
    assert out.codes == ["namespace_grant", "audience_stale"] and not out.reads


async def test_an_audience_names_a_group_and_a_bot(world: World) -> None:
    world.copy(SHARED, AccessList(emails=("ann@example.com",)))
    with pytest.raises(ValidationError) as refused:
        await _explain("sa:desk-bot", "everyone")
    assert refused.value.extra.get("reason") == "audience_not_group"
    with pytest.raises(ValidationError) as refused:
        await _explain("ana@example.com", "group:eng")
    assert refused.value.extra.get("reason") == "principal_not_bot"
    with pytest.raises(InputError):
        KnowledgeAccessExplainInput(
            org=ORG, namespace=NS, item=ITEM, principal="sa:x", audience="g" * 300
        )
    # The audience is stripped as the other fields are, and blank asks of a person.
    stripped = KnowledgeAccessExplainInput(
        org=ORG, namespace=NS, item=ITEM, principal="sa:x", audience=" group:eng "
    )
    blank = KnowledgeAccessExplainInput(
        org=ORG, namespace=NS, item=ITEM, principal="sa:x", audience="  "
    )
    assert (stripped.audience, blank.audience) == ("group:eng", "")

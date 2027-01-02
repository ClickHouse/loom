"""The reads of a collection that fold in its per-item decisions, which live in the
collection's mirror (`server.memory.app.decision_mirror`): how a key or an id finds one,
how a recency list takes them (`_per_item_mode`, `_per_item_leg`, `_list_page`) and the
sealed cursor it pages them with, how `memory.get` and `memory.history` read one in the
mirror once the collection holds none at the key and audit it under the collection, and
how `memory.timeline` merges them, the same for a caller admitted to none as for a
collection without them. No answer names the mirror, and each serves a decision's quote
and check flags only when said in the item it governs from."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import per_item_scope
from server.core.per_item_scope import CensusClass, RequestFacts, resolve
from server.memory.app import decision_mirror
from server.memory.domain.lineage import citation_prefix
from server.memory.domain.record_identity import KEY_HEX
from tests.unit.principals import acting_as, principal

ORG, COLLECTION = "acme", "eng"
MIRROR = "acl-0123456789abcdef01234567"
KEY = "decision:" + "a" * KEY_HEX + "~" + "b" * 16
# The item a decision governs from, as its mirror stores it and as the collection serves it.
ITEM_SERVED = "chat://acme/general/1700000000.000100"
ITEM = ITEM_SERVED + "#source-1"
# The item as a read of where words were said names it.
ITEM_AT = (MIRROR, ITEM)
AT = datetime(2026, 12, 1, 9)
# A dashboard session reads per-item content unclamped, so it counts nothing; an SDK caller
# that sends `include_per_item: true` is clamped by the bulk limit, so it counts.
DASHBOARD = resolve(
    CensusClass.BULK,
    True,
    RequestFacts(op="memory.list", transport="http", caller_kind="dashboard"),
)
SDK_TRUE = resolve(CensusClass.BULK, True, RequestFacts(op="memory.list", transport="http"))
DEFAULT = resolve(CensusClass.BULK, None, RequestFacts(op="memory.list", transport="http"))
# A read plan whose reads all answered.
READ = {"failed": False, "unread": False}
# The person a mirror cursor is issued to.
MEMBER = principal(org=ORG, subject="x", service_account=False)


@pytest.fixture(autouse=True)
def unbound() -> Iterator[None]:
    per_item_scope.bind(per_item_scope.UNBOUND)
    yield
    per_item_scope.bind(per_item_scope.UNBOUND)


def _mirror_of(monkeypatch: pytest.MonkeyPatch, mirror: str = MIRROR) -> list[str]:
    """`item_mirror` answers `mirror` for the collection; the collections it was asked."""
    asked: list[str] = []

    async def item_mirror(org: str, collection: str) -> str:
        asked.append(collection)
        return mirror

    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    return asked


def _admitting(
    monkeypatch: pytest.MonkeyPatch,
    admitted: set[str],
    *,
    binds: bool = True,
    marks: bool = False,
) -> list[tuple[Any, ...]]:
    """The caller is admitted to the per-item decisions at `admitted`, by key (`admit`) or
    in a leg (`read_leg`), under a read plan that binds a source unless `binds` is false;
    each check's collection, mirror, keys and whether it counted. With `marks` only the
    copies' lists are faked (`_open_keys`), so the check runs as served and marks the
    request once it admits a decision; its count flag is then not known (None)."""
    calls: list[tuple[Any, ...]] = []

    async def plan(org: str, collection: str, *, counting: bool) -> object:
        return SimpleNamespace(sources={("s1", MIRROR): COLLECTION} if binds else {}, **READ)

    async def records(org: str, mirror: str, keys: list[str]) -> dict[str, dict[str, str]]:
        return {k: {"scope": "C0456", "origin_item": f"item-{k}"} for k in keys}

    async def checked(
        plan: object, collection: str, mirror: str, items: Any, *, counting: bool
    ) -> set[str]:
        calls.append((collection, mirror, list(items), counting))
        return {k for k in items if k in admitted}

    async def opened(plan: object, collection: str, mirror: str, items: Any) -> set[str]:
        calls.append((collection, mirror, list(items), None))
        return {k for k in items if k in admitted}

    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_records", records)
    if marks:
        monkeypatch.setattr(decision_mirror, "_open_keys", opened)
    else:
        monkeypatch.setattr(decision_mirror, "_admitted", checked)
    return calls


# --- a key and an id ----------------------------------------------------------------------


async def test_a_key_of_no_per_item_decision_asks_for_no_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key with no list origin's digest costs a registry read."""
    asked = _mirror_of(monkeypatch)
    per_item_scope.bind(DASHBOARD)
    assert await decision_mirror.by_key(ORG, COLLECTION, "decision:" + "a" * KEY_HEX) is None
    assert await decision_mirror.by_key(ORG, COLLECTION, "notes/x") is None
    assert asked == []


@pytest.mark.parametrize("scope", [DEFAULT, per_item_scope.UNBOUND])
async def test_a_scope_that_serves_no_per_item_content_asks_for_no_mirror(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope
) -> None:
    """Fails when a request whose scope serves no per-item content finds a per-item
    decision's mirror by key, or costs a registry read or an admission check for it."""
    asked = _mirror_of(monkeypatch)
    calls = _admitting(monkeypatch, {KEY})
    per_item_scope.bind(scope)
    assert await decision_mirror.by_key(ORG, COLLECTION, KEY) is None
    assert (asked, calls) == ([], [])


@pytest.mark.parametrize(
    ("mirror", "admitted", "want"),
    [("", {KEY}, None), (MIRROR, set(), None), (MIRROR, {KEY}, (MIRROR, f"item-{KEY}"))],
)
async def test_a_key_finds_its_mirror_only_once_the_items_list_admits_the_caller(
    monkeypatch: pytest.MonkeyPatch,
    mirror: str,
    admitted: set[str],
    want: tuple[str, str] | None,
) -> None:
    """Fails when a collection with no mirror, or a decision the item's list refuses, finds
    the mirror, or an admitted one does not name the item it governs from."""
    _mirror_of(monkeypatch, mirror)
    calls = _admitting(monkeypatch, admitted)
    per_item_scope.bind(DASHBOARD)
    assert await decision_mirror.by_key(ORG, COLLECTION, KEY) == want
    assert calls == ([(COLLECTION, MIRROR, [KEY], False)] if mirror else [])


@pytest.mark.parametrize(
    ("home", "live", "reach", "deleted", "want"),
    [
        # A mirror whose registry row names no collection is its own home.
        (MIRROR, MIRROR, True, False, None),
        # The collection now reads another mirror through its items.
        (COLLECTION, "acl-ffffffffffffffffffffffff", True, False, None),
        (COLLECTION, MIRROR, False, False, None),
        # An unverified grant refuses.
        (COLLECTION, MIRROR, None, False, None),
        # A soft-deleted collection holds no id, so its grant is never asked.
        (COLLECTION, MIRROR, True, True, None),
        (COLLECTION, MIRROR, True, False, (COLLECTION, MIRROR)),
    ],
)
async def test_an_id_finds_its_collection_only_through_the_live_mirror_and_the_callers_reach(
    monkeypatch: pytest.MonkeyPatch,
    home: str,
    live: str,
    reach: bool | None,
    deleted: bool,
    want: tuple[str, str] | None,
) -> None:
    """Fails when an id held in a mirror resolves for a mirror that is not its collection's
    live one, for a soft-deleted collection, or for a caller that cannot read the
    collection: each answers as an id no namespace holds, as any other id held there
    does. An ordinary namespace holding the id is never taken for a mirror. Or when a read
    made because a mirror holds the id is counted in the request's statements, which an
    id no namespace holds reads none of."""
    import server.auth.authz as authz
    import server.memory.store as memory_repo
    from server.core.diagnostics import codes_only
    from server.knowledge.app import mirrors
    from server.memory.app import id_namespace

    reached: list[tuple[str, str, Any]] = []
    private: list[bool] = []

    async def namespaces_of_id(org: str, memory_id: str, **_: Any) -> list[str]:
        return ["other", MIRROR]

    async def home_of(org: str, mirror: str) -> str:
        assert mirror == MIRROR
        private.append(codes_only())
        return home

    async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
        reached.append((org, namespace, role))
        private.append(codes_only())
        return reach

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset({COLLECTION} if deleted else ())

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(mirrors, "home_of", home_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    _mirror_of(monkeypatch, live)
    assert (
        await decision_mirror.collection_of_id(ORG, "00000000-0000-0000-0000-00000000000a") == want
    )
    asked = live == MIRROR != home and not deleted
    assert [n for _, n, _ in reached] == ([COLLECTION] if asked else [])
    assert private and all(private)


async def test_an_ids_holders_are_read_once_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `collection_of_id` reads the holders of an id again after the request's
    `namespace_for_id` read them and reached none."""
    import server.auth.authz as authz
    import server.memory.store as memory_repo
    from server.core import request_work
    from server.knowledge.app import mirrors
    from server.memory.app import id_namespace

    memory_id = "00000000-0000-0000-0000-00000000000a"
    reads: list[str] = []

    async def namespaces_of_id(org: str, mid: str, *, strong: bool, **_: Any) -> list[str]:
        reads.append(mid)
        return [MIRROR]

    async def home_of(org: str, mirror: str) -> str:
        return COLLECTION

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace == COLLECTION

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(mirrors, "home_of", home_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    _mirror_of(monkeypatch)
    with request_work.bind(request_work.RequestWork()):
        assert await id_namespace.namespace_for_id(ORG, memory_id, strong=False) is None
        assert await decision_mirror.collection_of_id(ORG, memory_id) == (COLLECTION, MIRROR)
    assert reads == [memory_id]


async def test_a_collection_whose_directory_went_unread_marks_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`collection_of_id` runs as private work, and the check of the collection drops a
    namespace when the soft-deleted ones could not be read (`id_namespace._live_holders`),
    marking the answer. Fails when that private work drops the mark: the id answers as
    one no namespace holds, so the answer is the server's."""
    import server.auth.authz as authz
    import server.memory.store as memory_repo
    from server.core import request_work
    from server.core.errors import BackendUnavailableError
    from server.knowledge.app import mirrors
    from server.memory.app import id_namespace

    memory_id = "00000000-0000-0000-0000-00000000000a"
    directory: list[bool] = []

    async def namespaces_of_id(org: str, mid: str, **_: Any) -> list[str]:
        return [MIRROR]

    async def home_of(org: str, mirror: str) -> str:
        return COLLECTION

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace == COLLECTION

    async def soft_deleted(org: str) -> frozenset[str]:
        if directory:  # read by the request's lookup, then unreadable
            raise BackendUnavailableError("unreadable", operation="kind_map")
        directory.append(True)
        return frozenset()

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(mirrors, "home_of", home_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    _mirror_of(monkeypatch)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        assert await id_namespace.namespace_for_id(ORG, memory_id, strong=False) is None
        assert not bag.answered_unverified
        assert await decision_mirror.collection_of_id(ORG, memory_id) is None
    assert bag.answered_unverified


async def test_a_mirrors_collection_is_read_once_a_request_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `collection_of` reads the registry again for a mirror the request
    already resolved, as the review rights, the trust fields and a read by id each ask
    for it, or counts its read in the request's statements."""
    from server.core import request_work
    from server.core.diagnostics import codes_only
    from server.knowledge.app import mirrors

    reads: list[bool] = []

    async def home_of(org: str, mirror: str) -> str:
        reads.append(codes_only())
        return COLLECTION

    monkeypatch.setattr(mirrors, "home_of", home_of)
    with request_work.bind(request_work.RequestWork()):
        for _ in range(3):
            assert await decision_mirror.collection_of(ORG, MIRROR) == COLLECTION
    assert reads == [True]


async def test_a_row_read_by_id_in_a_mirror_is_served_only_as_an_admitted_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row of the mirror that is no decision is served by id, or a decision
    is served without the check of its item's list."""
    from server.memory.app import handlers

    calls = _admitting(monkeypatch, {KEY})
    note = SimpleNamespace(memory_type="semantic", memory_key=KEY)
    assert await handlers._per_item_admitted(ORG, COLLECTION, MIRROR, note) == ""
    assert calls == []
    decision = SimpleNamespace(memory_type="decision", memory_key=KEY)
    assert await handlers._per_item_admitted(ORG, COLLECTION, MIRROR, decision) == f"item-{KEY}"
    refused = SimpleNamespace(memory_type="decision", memory_key=KEY + "0")
    assert await handlers._per_item_admitted(ORG, COLLECTION, MIRROR, refused) == ""


@dataclass
class _Checked:
    """What `_checked_plan`'s stubs saw: each read's name, whether it ran as private work
    and whether its scope checks rows alone (`PerItemScope.checks_rows`); each plan
    prepared; and the plan each check of the copies' lists was handed."""

    reads: list[tuple[str, bool, bool]] = field(default_factory=list)
    plans: list[Any] = field(default_factory=list)
    checked: list[Any] = field(default_factory=list)


def _checked_plan(
    monkeypatch: pytest.MonkeyPatch, *, unread: bool = False, fails: int = 0
) -> _Checked:
    """The real `_plan` over a stubbed registry: a plan that binds a source of the
    collection (its read failed when `unread`), a decision at KEY governing from ITEM, and
    a check that admits every copy, whose read fails at its `fails`th call (none at 0).
    The check runs its own reads as private work (`source_documents.admitted_copies`), so
    what it is handed is the plan alone."""
    from server.core.diagnostics import codes_only

    seen = _Checked()

    def note(name: str) -> None:
        seen.reads.append((name, codes_only(), per_item_scope.current().checks_rows))

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        note("plan")
        seen.plans.append(
            SimpleNamespace(sources={("s1", MIRROR): COLLECTION}, failed=False, unread=unread)
        )
        return seen.plans[-1]

    async def active_decision_records(org: str, mirror: str, keys: list[str], **_: Any) -> Any:
        note("records")
        body = json.dumps({"scope": "C0456", "origin_item": ITEM})
        return [SimpleNamespace(memory_key=k, record_json=body) for k in keys]

    async def admitted_copies(plan: Any, collection: str, copies: Any) -> list[Any]:
        seen.checked.append(plan)
        plan.failed = len(seen.checked) == fails
        return [SimpleNamespace(document={"namespace": m, "source_uri": u}) for m, u in copies]

    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(decision_mirror, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    return seen


@pytest.mark.parametrize("counting", [True, False])
async def test_a_per_item_plan_is_prepared_for_a_check_at_once(
    monkeypatch: pytest.MonkeyPatch, counting: bool
) -> None:
    """Fails when a per-item plan is prepared for a later read: its first check, which
    follows the reads of the decisions to check, would read the scope's sources, mirrors
    and listings again, moments after the plan read them."""
    asked: list[dict[str, Any]] = []

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        asked.append(kw)
        return SimpleNamespace(sources={}, **READ)

    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_access, "serves_copies", lambda names: True)
    per_item_scope.bind(DASHBOARD)
    assert await decision_mirror._plan(ORG, COLLECTION, counting=counting) is not None
    assert asked == [{"read_at_once": True}]


@pytest.mark.parametrize("scope", [DEFAULT, DASHBOARD], ids=["serves none", "serves them"])
async def test_a_count_of_admitted_decisions_marks_nothing_and_notes_no_item(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope
) -> None:
    """Through the real `_plan`. Fails when a report's checks of the per-item copies and
    decisions a caller is admitted to, under one `counting_plan`, mark the request as one
    that read a mirror, note a governing item as served, which would attribute the
    caller's later writes to it, prepare or read outside private work, check only under a
    scope that serves per-item content, or prepare the plan again for the second check."""
    from server.core import request_work

    seen = _checked_plan(monkeypatch)
    per_item_scope.bind(scope)
    with request_work.bind(request_work.RequestWork()), request_work.collect_served():
        plan = await decision_mirror.counting_plan(ORG, COLLECTION)
        copies = await decision_mirror.counted_copies(plan, COLLECTION, [ITEM_AT])
        assert copies == decision_mirror.CountedCopies(frozenset({ITEM_AT}))
        held = await decision_mirror.counted_records(plan, ORG, COLLECTION, MIRROR, [KEY])
        assert ([r.memory_key for r in held.admitted], held.unconfirmed) == ([KEY], frozenset())
        assert not request_work.mirror_marked()
        assert request_work.served_items() == []
    assert seen.reads == [("plan", True, True), ("records", True, False)]
    # Both checks are handed the one plan the report prepared.
    assert seen.checked == [seen.plans[0], seen.plans[0]]


@pytest.mark.parametrize("where", ["plan", "copy check", "decision check"])
async def test_a_failed_plan_fails_a_count_and_admits_none_to_a_read_that_serves(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a check that counts reads a plan whose read failed, when it was
    prepared or during a check, as one that admits nothing, which a report would store as
    a refusal, or when a read that serves the decisions answers anything but none for it,
    as every mirror read fails closed."""
    from server.core.errors import BackendUnavailableError

    _checked_plan(
        monkeypatch,
        unread=where == "plan",
        fails={"copy check": 1, "decision check": 2}.get(where, 0),
    )
    per_item_scope.bind(DASHBOARD)
    with pytest.raises(BackendUnavailableError):
        plan = await decision_mirror.counting_plan(ORG, COLLECTION)
        await decision_mirror.counted_copies(plan, COLLECTION, [ITEM_AT])
        await decision_mirror.counted_records(plan, ORG, COLLECTION, MIRROR, [KEY])
    if where == "plan":
        assert await decision_mirror.admitted_items(ORG, COLLECTION, MIRROR, [KEY]) == {}


# A source id as a mirrored copy's address and tags carry it, and an item of that source.
SOURCE_ID = "00000000-0000-4000-8000-0000000000aa"
ITEM_OF_SOURCE = f"{ITEM_SERVED}#{SOURCE_ID}"


def _recheck_plan(monkeypatch: pytest.MonkeyPatch, *, past_age: bool) -> Any:
    """A real read plan of one source whose copies a recheck must confirm past 10 minutes,
    its listing read 20 minutes ago when `past_age`, else 1: every copy's list admits the
    caller, no source is asked, as under an audience, so a copy past its age gets no live
    answer, and every decision of the mirror governs from ITEM_OF_SOURCE."""
    from server.knowledge.app import permission_recheck, source_access

    at = datetime(2026, 12, 1, 9, tzinfo=UTC)
    listed = at - (timedelta(minutes=20) if past_age else timedelta(minutes=1))
    plan = source_access.ReadPlan(
        ORG,
        sources={(MIRROR, SOURCE_ID): COLLECTION},
        listing_starts={(MIRROR, SOURCE_ID): listed},
        recheck_ages={(MIRROR, SOURCE_ID): source_access.RecheckAge(600, "slack")},
    )

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        return plan

    async def active_decision_records(org: str, mirror: str, keys: list[str], **_: Any) -> Any:
        body = json.dumps({"scope": "C0456", "origin_item": ITEM_OF_SOURCE})
        return [SimpleNamespace(memory_key=k, record_json=body) for k in keys]

    async def admitted_copies(p: Any, collection: str, copies: Any) -> list[Any]:
        # Every copy's list admits the caller; the live recheck is the plan's own.
        tags = [f"source-id:{SOURCE_ID}"]
        return await p.confirm(
            [
                source_access.Admitted(
                    collection,
                    {"namespace": m, "source_uri": u},
                    {"namespace": m, "source_uri": u, "tags": tags},
                )
                for m, u in copies
            ]
        )

    monkeypatch.setattr(source_access, "now", lambda: at)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(permission_recheck, "asks", lambda auth: False)
    monkeypatch.setattr(decision_mirror, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    return plan


@pytest.mark.parametrize("check", ["copy check", "decision check"])
@pytest.mark.parametrize("past_age", [True, False])
async def test_a_copy_past_its_recheck_age_no_source_answers_for_is_named_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, check: str, past_age: bool
) -> None:
    """Through the real `ReadPlan.confirm`. Fails when a report's check reads a copy the
    caller's list admits, past its source's recheck age and with no live answer from the
    source (withheld as `recheck_unavailable`), as admitted, or as one the list refuses with
    no word of it, or refuses the whole count; whether it is a per-item item's copy or the
    copy of the item a per-item decision governs from. Such a copy is left out and named
    unconfirmed, so the report can say so in `caller_unchecked`. Within the age the same
    copy counts."""
    plan = _recheck_plan(monkeypatch, past_age=past_age)
    per_item_scope.bind(DASHBOARD)
    assert await decision_mirror.counting_plan(ORG, COLLECTION) is plan

    copy = (MIRROR, ITEM_OF_SOURCE)
    if check == "copy check":
        copies = await decision_mirror.counted_copies(plan, COLLECTION, [copy])
        held = {copy}
        assert (copies.admitted, copies.unconfirmed) == (
            (set(), held) if past_age else (held, set())
        )
    else:
        records = await decision_mirror.counted_records(plan, ORG, COLLECTION, MIRROR, [KEY])
        admitted = [r.memory_key for r in records.admitted]
        assert (admitted, records.unconfirmed) == (([], {KEY}) if past_age else ([KEY], set()))


@pytest.mark.parametrize(("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count")])
@pytest.mark.parametrize("past_age", [True, False])
async def test_a_list_that_counts_names_no_count_when_its_check_could_not_confirm_a_copy(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str, past_age: bool
) -> None:
    """Through the real `ReadPlan.confirm`. Fails when a list that counts the per-item
    decisions it leaves out states a count, 0 here, though its check withheld the copy of
    the item they govern from as `recheck_unavailable` (past its source's recheck age,
    with no live answer from the source): those decisions are neither admitted nor
    refused, so the entry names no count (`left_out: null`), as after a failed read. Within
    the age the same decisions are counted, and the list serves none of them either way."""
    from server.memory.app.query import _Leg, _per_item_leg

    _recheck_plan(monkeypatch, past_age=past_age)
    _mirror_of(monkeypatch)
    _mirror_rows(monkeypatch, _decisions(6))
    per_item_scope.bind(scope)
    leg = await _per_item_leg(_list(limit=5), mode, {}, 0)  # type: ignore[arg-type]
    assert leg == _Leg(folds=False)
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == (None if past_age else 3)


async def test_no_counting_plan_admits_nothing_and_reads_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count under no plan, as for a caller whose plan binds no source, checks
    a copy, reads a record of the mirror, or admits anything."""
    seen = _checked_plan(monkeypatch)
    nothing = decision_mirror.CountedCopies()
    assert await decision_mirror.counted_copies(None, COLLECTION, [ITEM_AT]) == nothing
    none = await decision_mirror.counted_records(None, ORG, COLLECTION, MIRROR, [KEY])
    assert none == decision_mirror.CountedRecords()
    assert (seen.reads, seen.checked) == ([], [])


@pytest.mark.parametrize("past", [False, True])
async def test_a_refused_decisions_row_by_id_is_read_as_private_work(
    monkeypatch: pytest.MonkeyPatch, past: bool
) -> None:
    """Fails when memory.get_by_id of a per-item decision the caller is refused, at present
    or at a past time, answers otherwise than as an id nobody holds, or counts its read of
    the row or key in the mirror in the request's statements (`Server-Timing`), which an
    id nobody holds never reads."""
    import server.memory.store as memory_repo
    from server.core.diagnostics import codes_only
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace, past_time

    memory_id = "00000000-0000-0000-0000-00000000000a"
    private: list[bool] = []

    async def namespace_for_id(org: str, mid: str, **_: Any) -> None:
        return None

    async def nowhere(org: str, mid: str) -> None:
        return None

    async def collection_of_id(org: str, mid: str) -> tuple[str, str]:
        return COLLECTION, MIRROR

    async def get_by_id(mid: str, *, namespace: str, **_: Any) -> Any:
        private.append(codes_only() and namespace == MIRROR)
        return SimpleNamespace(memory_type="decision", memory_key=KEY)

    async def key_of_id(org: str, namespace: str, mid: str, *, live: bool) -> Any:
        private.append(codes_only() and namespace == MIRROR)
        return ("decision-mining", "-", "-", KEY)

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", nowhere)
    monkeypatch.setattr(decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(past_time, "key_of_id", key_of_id)
    calls = _admitting(monkeypatch, set())
    when = {"as_of": datetime(2026, 11, 1)} if past else {}
    asked = MemoryGetByIdInput(org=ORG, memory_id=memory_id, **when)
    out = await handlers.handle_memory_get_by_id(asked, to_reader=True)
    assert out.found is False and out.namespace in (None, "")
    assert private == [True] and [c[2] for c in calls] == [[KEY]]


async def test_a_per_item_decision_by_id_quoted_in_another_item_serves_none_of_its_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.get_by_id of an admitted per-item decision whose outcome quote and
    proposed revision were said in another item of its lineage serves the quote, its check
    flags or the revision's source, quotes or text; when it is served under the mirror or
    with a label view, which would name it, or reads that view at all."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.api.models_trust import (
        CheckFlagOut,
        ProposedRevisionOut,
        QuoteOut,
        RevisionChange,
        RevisionSource,
    )
    from server.memory.app import handlers, id_namespace, labels
    from server.memory.app.decision_trust import RowTrust, TrustFields
    from tests.unit.test_memory_get_if_version import _row

    elsewhere = (MIRROR, ITEM_SERVED + "#source-2")
    row = _row().model_copy(
        update={"memory_type": "decision", "namespace": MIRROR, "memory_key": KEY}
    )

    async def namespace_for_id(org: str, mid: str, **_: Any) -> None:
        return None

    async def collection_of_id(org: str, mid: str) -> tuple[str, str]:
        return COLLECTION, MIRROR

    async def get_by_id(mid: str, *, namespace: str, **_: Any) -> Any:
        return row if namespace == MIRROR else None

    async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
        return ITEM

    async def row_trust(*_: Any, **__: Any) -> RowTrust:
        flag = CheckFlagOut(
            category="term", text="Friday", field="outcome", char_start=0, char_end=6
        )
        revision = ProposedRevisionOut(
            proposed_revision_id="p1",
            base_record_id="r1",
            source=RevisionSource(title="Standup", origin="chat", link="https://chat.example.com"),
            quotes=[QuoteOut(text="Monday then.", speaker="Ana")],
            changes=[RevisionChange(field="outcome", current="Friday", proposed="Monday")],
        )
        fields = TrustFields(
            origin="chat",
            quote=QuoteOut(text="We ship on Friday."),
            quote_source=elsewhere,
            check_flags=[flag],
            proposed_revision=revision,
            revision_source=elsewhere,
        )
        return RowTrust(fields)

    async def unviewed(*_: Any, **__: Any) -> Any:
        raise AssertionError("a per-item decision's label view names the mirror")

    async def no_states(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(decision_mirror, "admitted_item", admitted_item)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(handlers, "row_trust", row_trust)
    monkeypatch.setattr(handlers, "read_states", no_states)
    monkeypatch.setattr(labels, "view_of", unviewed)
    asked = MemoryGetByIdInput(org=ORG, memory_id=row.memory_id)
    out = await handlers.handle_memory_get_by_id(asked, to_reader=True)
    assert out.found and (out.namespace, out.access, out.label) == (COLLECTION, "per_item", None)
    assert out.quote is None and out.check_flags == []
    revision = out.proposed_revision
    assert revision is not None and revision.source == RevisionSource(origin="chat")
    assert [(q.text, q.speaker) for q in revision.quotes] == [("", "")]
    assert [(c.current, c.proposed) for c in revision.changes] == [("", "")]
    assert MIRROR not in out.model_dump_json()


# --- a recency list -----------------------------------------------------------------------


def _list(**fields: Any) -> Any:
    from server.memory.api.models_crud import MemoryListInput

    return MemoryListInput(org=ORG, namespace=COLLECTION, agent="*", **fields)


@pytest.mark.parametrize(
    ("scope", "fields", "want"),
    [
        (DASHBOARD, {"mirror_cursor": ""}, "fold"),
        (DASHBOARD, {}, "ask"),
        (SDK_TRUE, {"mirror_cursor": "next"}, "fold"),
        (SDK_TRUE, {}, "ask"),
        (DEFAULT, {}, "count"),
        (DEFAULT, {"mirror_cursor": ""}, "count"),
        (per_item_scope.UNBOUND, {}, None),
        (DASHBOARD, {"memory_type": "decision", "mirror_cursor": ""}, "fold"),
        (DASHBOARD, {"memory_type": "semantic", "mirror_cursor": ""}, None),
        (DASHBOARD, {"deleted_only": True, "mirror_cursor": ""}, None),
        (DASHBOARD, {"kept_only": True, "mirror_cursor": ""}, None),
        (DASHBOARD, {"include_tombstoned": True, "mirror_cursor": ""}, None),
        (DEFAULT, {"deleted_only": True}, None),
    ],
)
def test_how_a_list_takes_its_per_item_decisions(
    scope: per_item_scope.PerItemScope, fields: dict[str, Any], want: str | None
) -> None:
    """Fails when a list folds them in without `mirror_cursor`, a list of the present that
    counts does not count them, or a list of another kind or type takes them at all."""
    from server.memory.app.query import _per_item_mode

    per_item_scope.bind(scope)
    assert _per_item_mode(_list(**fields)) == want


def _decisions(n: int, *, start: datetime = AT) -> list[Any]:
    """`n` mirror rows newest first, a minute apart, every other one a decision."""
    return [
        SimpleNamespace(
            namespace=MIRROR,
            memory_id=f"m-{i}",
            memory_key=KEY[:-2] + f"{i:02d}" if i % 2 == 0 else f"notes/{i}",
            memory_type="decision" if i % 2 == 0 else "semantic",
            created_at=start - timedelta(minutes=i),
        )
        for i in range(n)
    ]


def _mirror_rows(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> list[dict[str, Any]]:
    """The mirror holds `rows`; each read's namespace, limit, offset, the one type it
    reads, which it reads alone, and whether it read the rows' keys alone
    (`located_only`)."""
    import server.memory.store as memory_repo

    reads: list[dict[str, Any]] = []

    async def list_by_namespace(
        identity: Any,
        *,
        limit: int,
        offset: int,
        memory_type: str | None = None,
        located_only: bool = False,
        **_: Any,
    ) -> list[Any]:
        reads.append(
            {
                "namespace": identity.namespace,
                "limit": limit,
                "offset": offset,
                "type": memory_type,
                "keys": located_only,
            }
        )
        typed = [r for r in rows if memory_type in (None, r.memory_type)]
        return typed[offset : offset + limit]

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    return reads


async def test_a_list_of_no_mode_reads_no_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.query import _per_item_leg

    asked = _mirror_of(monkeypatch)
    reads = _mirror_rows(monkeypatch, _decisions(4))
    assert await _per_item_leg(_list(), None, {}, 0) is None
    assert (asked, reads) == ([], [])


@pytest.mark.parametrize("mode", ["fold", "ask", "count"])
async def test_a_collection_with_no_mirror_reads_none_and_a_count_still_answers_its_entry(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when a list of a collection with no mirror read through its items reads a
    mirror, a list that folds answers no leg there, whose cursor would be missing, or a
    list that counts answers no entry there: either would tell a collection with per-item
    decisions apart from one without."""
    from server.memory.app.query import _Leg, _per_item_leg

    _mirror_of(monkeypatch, "")
    reads = _mirror_rows(monkeypatch, _decisions(4))
    per_item_scope.bind(SDK_TRUE if mode != "count" else DEFAULT)
    leg = await _per_item_leg(_list(), mode, {}, 3)  # type: ignore[arg-type]
    assert leg == (_Leg(True, start=3) if mode == "fold" else None)
    assert reads == []
    entry = per_item_scope.applied_entry()
    # A list that folds serves them, so it counts none as left out.
    assert entry is None if mode == "fold" else entry is not None and entry.left_out == 0


async def test_a_dashboard_list_without_a_mirror_cursor_reads_none_of_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list that folds none in and counts nothing reads the mirror's rows."""
    from server.memory.app.query import _Leg, _per_item_leg

    _mirror_of(monkeypatch)
    reads = _mirror_rows(monkeypatch, _decisions(4))
    per_item_scope.bind(DASHBOARD)
    assert await _per_item_leg(_list(), "ask", {}, 0) == _Leg(folds=False)
    assert reads == []
    assert per_item_scope.applied_entry() is None


@pytest.mark.parametrize(("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count")])
async def test_a_list_that_counts_counts_the_admitted_decisions_of_one_bounded_read(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when a list that counts folds the decisions in, reads past its bound or a row
    of no decision, or counts a decision its caller is not admitted to."""
    from server.memory.app.query import _Leg, _per_item_leg

    rows = _decisions(30)
    decisions = [r for r in rows if r.memory_type == "decision"]
    admitted = {r.memory_key for r in decisions[:3]}
    _mirror_of(monkeypatch)
    calls = _admitting(monkeypatch, admitted)
    reads = _mirror_rows(monkeypatch, rows)
    per_item_scope.bind(scope)
    assert await _per_item_leg(_list(limit=5), mode, {}, 0) == _Leg(folds=False)  # type: ignore[arg-type]
    # Decisions alone, their keys alone, every one up to the cap whatever the limit, and
    # one more to tell a full read.
    fetched = decision_mirror.MIRROR_FETCH_MAX + 1
    assert reads == [
        {"namespace": MIRROR, "limit": fetched, "offset": 0, "type": "decision", "keys": True}
    ]
    [(collection, mirror, keys, counting)] = calls
    assert (collection, mirror, counting) == (COLLECTION, MIRROR, True)
    assert keys == [r.memory_key for r in decisions]
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == len(admitted) == 3


@pytest.mark.parametrize(("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count")])
async def test_a_list_that_counts_counts_an_admitted_decision_behind_refused_ones(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when the decisions a caller is refused change the count in `applied` of a list
    that counts: refused decisions that took the places of a read sized by `limit` would
    leave an admitted one behind them uncounted, so by varying `limit` a caller admitted
    to it could count the refused decisions that match ahead of it."""
    from server.memory.app.query import _per_item_leg

    rows = _decisions(60)
    behind = [r for r in rows if r.memory_type == "decision"][20]
    counts = []
    for held in (rows, [behind]):
        _mirror_of(monkeypatch)
        _admitting(monkeypatch, {behind.memory_key})
        _mirror_rows(monkeypatch, held)
        per_item_scope.bind(scope)
        await _per_item_leg(_list(limit=5), mode, {}, 0)  # type: ignore[arg-type]
        entry = per_item_scope.applied_entry()
        counts.append(entry.left_out if entry is not None else None)
    assert counts == [1, 1]


@pytest.mark.parametrize(("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count")])
async def test_a_list_that_counts_notes_no_decision_as_served(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when a list that counts its per-item decisions marks the request as a read of
    a mirror or notes a governing item as served (`request_work.served_items`): it serves
    none of them, and the reader's later writes in its run would reach only the people
    those items' lists admit."""
    from server.core import request_work
    from server.memory.app.query import _per_item_leg

    rows = _decisions(20)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {r.memory_key for r in rows}, marks=True)
    _mirror_rows(monkeypatch, rows)
    per_item_scope.bind(scope)
    with request_work.bind(request_work.RequestWork()), request_work.collect_served():
        await _per_item_leg(_list(limit=5), mode, {}, 0)  # type: ignore[arg-type]
        assert not request_work.mirror_marked()
        assert request_work.served_items() == []
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 10


@pytest.mark.parametrize(("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count")])
async def test_a_list_that_counts_reads_to_the_cap_and_counts_no_decision_past_it(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when a list that counts reads other than `MIRROR_FETCH_MAX` decisions and one
    more, checks a decision past them, or counts an admitted one past them."""
    from server.memory.app.query import _per_item_leg

    monkeypatch.setattr(decision_mirror, "MIRROR_FETCH_MAX", 8)
    rows = _decisions(40)
    decisions = [r for r in rows if r.memory_type == "decision"]
    _mirror_of(monkeypatch)
    calls = _admitting(monkeypatch, {decisions[5].memory_key, decisions[10].memory_key})
    reads = _mirror_rows(monkeypatch, rows)
    per_item_scope.bind(scope)
    await _per_item_leg(_list(limit=2), mode, {}, 0)  # type: ignore[arg-type]
    assert [r["limit"] for r in reads] == [9]
    assert [keys for _, _, keys, _ in calls] == [[r.memory_key for r in decisions[:8]]]
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 1


@pytest.mark.parametrize(
    "where", ["item_mirror", "prepare", "list_by_namespace", "admitted_copies"]
)
@pytest.mark.parametrize(
    ("scope", "mode"), [(SDK_TRUE, "ask"), (DEFAULT, "count"), (DASHBOARD, "fold")]
)
async def test_a_failed_read_of_the_mirror_fails_only_a_list_that_folds(
    monkeypatch: pytest.MonkeyPatch, where: str, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when a list that folds none in fails on its read of the mirror, which it never
    serves, or answers a count it did not take, an exact 0 included; or when a list that
    folds them in serves a page without them. A read plan answers a failed read as the
    plan does: `unread` once its registry or evidence read failed (`prepare`), `failed`
    once its check of the copies did (`admitted_copies`)."""
    import server.memory.store as memory_repo
    from server.core.errors import BackendUnavailableError
    from server.memory.app.query import _per_item_leg

    rows = _decisions(6)
    _mirror_of(monkeypatch)
    _mirror_rows(monkeypatch, rows)

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        bound = {("s1", MIRROR): COLLECTION}
        return SimpleNamespace(sources=bound, failed=False, unread=where == "prepare")

    async def records(org: str, mirror: str, keys: list[str]) -> dict[str, dict[str, str]]:
        return {k: {"scope": "C0456", "origin_item": f"item-{k}"} for k in keys}

    async def admitted_copies(plan: Any, collection: str, copies: Any) -> list[Any]:
        plan.failed = where == "admitted_copies"
        return []

    async def unread(*_: object, **__: object) -> Any:
        raise BackendUnavailableError("the store did not answer")

    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    if where in ("item_mirror", "list_by_namespace"):
        owner = memory_repo if where == "list_by_namespace" else decision_mirror
        monkeypatch.setattr(owner, where, unread)
    per_item_scope.bind(scope)
    if mode == "fold":
        with pytest.raises(BackendUnavailableError):
            await _per_item_leg(_list(limit=5, mirror_cursor=""), "fold", {}, 0)
        return
    assert await _per_item_leg(_list(limit=5), mode, {}, 0) is None  # type: ignore[arg-type]
    # The answer's entry names no count, since a partial one would read as exact.
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


@pytest.mark.parametrize(("held", "full"), [(30, True), (7, False)])
async def test_a_list_that_folds_reads_from_its_position_and_says_when_the_read_was_full(
    monkeypatch: pytest.MonkeyPatch, held: int, full: bool
) -> None:
    from server.memory.app.query import _per_item_leg

    decisions = [r for r in _decisions(held) if r.memory_type == "decision"]
    _mirror_of(monkeypatch)
    calls = _admitting(monkeypatch, {decisions[2].memory_key})
    reads = _mirror_rows(monkeypatch, _decisions(held))
    per_item_scope.bind(DASHBOARD)
    leg = await _per_item_leg(_list(limit=5, mirror_cursor=""), "fold", {}, 2)
    assert reads == [
        {"namespace": MIRROR, "limit": 11, "offset": 2, "type": "decision", "keys": False}
    ]
    assert leg is not None and leg.folds and leg.mirror.full is full and leg.start == 2
    assert list(leg.mirror.rows) == decisions[2:12]
    assert leg.mirror.admitted == {decisions[2].memory_key}
    assert calls[0][3] is False
    assert per_item_scope.applied_entry() is None


@pytest.mark.parametrize(("scope", "mode"), [(DASHBOARD, "fold"), (DEFAULT, "count")])
async def test_a_caller_whose_plan_binds_no_source_reads_none_of_the_mirror(
    monkeypatch: pytest.MonkeyPatch, scope: per_item_scope.PerItemScope, mode: str
) -> None:
    """Fails when a caller whose read plan binds no source of the collection reads the
    mirror, whose full read would cut the page by rows it can never be admitted to, or
    counts a decision; or when a list that folds loses its position."""
    from server.memory.app.query import _Leg, _per_item_leg

    _mirror_of(monkeypatch)
    calls = _admitting(monkeypatch, {r.memory_key for r in _decisions(30)}, binds=False)
    reads = _mirror_rows(monkeypatch, _decisions(30))
    per_item_scope.bind(scope)
    leg = await _per_item_leg(_list(limit=5, mirror_cursor=""), mode, {}, 4)  # type: ignore[arg-type]
    assert (reads, calls) == ([], [])
    if mode == "fold":
        assert leg == _Leg(True, start=4)
        return
    entry = per_item_scope.applied_entry()
    assert leg == _Leg(folds=False) and entry is not None and entry.left_out == 0


async def test_a_page_folds_only_a_leg_that_folds() -> None:
    """Fails when a list that folded none in serves a mirror row, or one that folded them
    in serves a row its caller is not admitted to, or loses the mirror's position."""
    from server.memory.app.decision_mirror import Leg
    from server.memory.app.query import _Leg, _list_page, _mirror_position

    own = [
        SimpleNamespace(
            namespace=COLLECTION,
            memory_id=f"c-{i}",
            memory_key=f"notes/c{i}",
            memory_type="semantic",
            created_at=AT - timedelta(minutes=2 * i + 1),
        )  # fmt: skip
        for i in range(4)
    ]
    leg_rows = _decisions(4)
    for leg in (None, _Leg(folds=False)):
        page = await _list_page(_list(limit=3), own, leg)
        assert (page.rows, page.truncated, page.rows_read) == (own[:3], True, 3)
        assert (page.per_item, page.mirror_cursor) == (frozenset(), None)
    admitted = frozenset({leg_rows[0].memory_key})
    asked = _list(limit=3, mirror_cursor="")
    page = await _list_page(asked, own, _Leg(True, Leg(leg_rows, False, admitted), start=5))
    # Newest first: the admitted decision, then the collection's rows; the mirror's rows
    # between them were read and refused.
    assert [r.memory_id for r in page.rows] == ["m-0", "c-0", "c-1"]
    assert page.per_item == frozenset({(MIRROR, "m-0")}) and page.truncated
    assert page.rows_read == 2
    assert page.mirror_cursor is not None
    assert _mirror_position(asked.model_copy(update={"mirror_cursor": page.mirror_cursor})) == 8


async def test_a_page_names_a_per_item_decision_by_its_store_and_id() -> None:
    """Fails when a page holding a collection row and the mirror copy of the same decision,
    as a widening leaves them until its purge, marks the collection row per-item: it would
    lose its label view and say only the item's list reads it."""
    from server.memory.app.decision_mirror import Leg
    from server.memory.app.query import _Leg, _list_page, _row_ref

    (copy,) = _decisions(1)
    moved = SimpleNamespace(**{**vars(copy), "namespace": COLLECTION})
    leg = _Leg(True, Leg([copy], False, frozenset({copy.memory_key})), start=0)
    page = await _list_page(_list(limit=3, mirror_cursor=""), [moved], leg)
    assert page.rows == [moved, copy]
    assert page.per_item == frozenset({(MIRROR, copy.memory_id)}) == {_row_ref(copy)}


@pytest.mark.parametrize(
    ("rows", "admitted", "cap", "reads", "served", "truncated", "position"),
    [
        # Four decisions, then three times as many again each time, at least 64, until the
        # page no longer reaches past the read: two admitted fill it and a third follows.
        (600, (100, 150, 200), 1_000, [(0, 5), (4, 65), (68, 205)], 2, True, 151),
        # One admitted leaves the page short of its limit: read on until the decisions end,
        # the page served as without the refused ones.
        (600, (100,), 1_000, [(0, 5), (4, 65), (68, 205), (272, 729)], 1, False, 300),
        # None admitted: read on until the decisions end, the page served as without them.
        (80, (), 1_000, [(0, 5), (4, 65)], 0, False, 40),
        # Three reads on reach the cap from the smallest leg.
        (2_200, (), 1_000, [(0, 5), (4, 65), (68, 205), (272, 729)], 0, False, 1_000),
        # Never past the cap: a decision behind more refused ones comes on no page here.
        (80, (30,), 8, [(0, 5), (4, 5)], 0, False, 8),
    ],
)
async def test_a_page_reads_the_mirror_on_while_it_reaches_past_the_read(
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
    admitted: tuple[int, ...],
    cap: int,
    reads: list[tuple[int, int]],
    served: int,
    truncated: bool,
    position: int,
) -> None:
    """Fails when a page that reaches past a full read of the mirror, or that would say no
    more follow short of it, is served without reading on, so refused decisions in the
    read cut the page or leave a decision its caller is admitted to past them on no page;
    when it reads on once the page no longer reaches past the read, past the decisions'
    end or past `MIRROR_FETCH_MAX`, or takes more than three reads on to reach it; or
    when its position skips a decision read or counts one more."""
    from server.memory.app.query import _list_page, _mirror_position, _per_item_leg

    mirror = _decisions(rows)
    decisions = [r for r in mirror if r.memory_type == "decision"]
    monkeypatch.setattr(decision_mirror, "MIRROR_FETCH_MAX", cap)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {decisions[i].memory_key for i in admitted})
    read = _mirror_rows(monkeypatch, mirror)
    per_item_scope.bind(DASHBOARD)
    asked = _list(limit=2, mirror_cursor="")
    page = await _list_page(asked, [], await _per_item_leg(asked, "fold", {}, 0))
    assert [(r["offset"], r["limit"]) for r in read] == reads
    want = [decisions[i].memory_id for i in admitted][:served]
    assert [r.memory_id for r in page.rows] == want and page.truncated is truncated
    assert page.mirror_cursor is not None
    cursor = asked.model_copy(update={"mirror_cursor": page.mirror_cursor})
    assert _mirror_position(cursor) == position


def test_a_mirror_cursor_reads_back_only_for_its_caller_and_filters() -> None:
    """Fails when a list's mirror cursor shows its position, in its text or its length, or
    reads back for another caller (an operator of another org that shares a member's name
    included) or under other filters, where the position would tell how many decisions
    those filters matched, refused ones included; or when a page of another size or offset
    cannot read it back."""
    import base64

    from server.core.errors import ValidationError
    from server.memory.app import query

    asked = _list(prefix="decision:", mirror_cursor="")
    with acting_as(MEMBER):
        near, far = query._mirror_cursor(asked, 3), query._mirror_cursor(asked, 987_654)
        assert len(near) == len(far)
        assert "000000000003" not in base64.urlsafe_b64decode(near).decode()
        paged = asked.model_copy(update={"mirror_cursor": near, "limit": 7, "offset": 40})
        assert query._mirror_position(paged) == 3
        for other in ({"prefix": "notes/"}, {"contains": "acme"}, {"namespace": "ops"}):
            with pytest.raises(ValidationError):
                query._mirror_position(asked.model_copy(update={"mirror_cursor": near, **other}))
        with pytest.raises(ValidationError):
            query._mirror_position(asked.model_copy(update={"mirror_cursor": "not-a-cursor"}))
    with acting_as(principal(org=ORG, subject="r", service_account=False)):
        with pytest.raises(ValidationError):
            query._mirror_position(paged)
        shared = asked.model_copy(update={"mirror_cursor": query._mirror_cursor(asked, 3)})
    # In another org an operator is `platform:<subject>`, never the member sharing its name.
    operator = principal("platform_admin", org="ops", subject="r", service_account=False)
    with acting_as(operator), pytest.raises(ValidationError):
        query._mirror_position(shared)


def test_a_mirror_cursor_reads_back_across_a_build_that_adds_a_defaulted_field() -> None:
    """Fails when a field a later build adds to the list's input with a default changes
    what a mirror cursor is bound to: a pager whose pages land on the two builds of a
    rolling upgrade would be refused `bad_cursor` and start over. A value other than the
    default still chooses rows, so it is still bound."""
    from server.core.errors import ValidationError
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    class NextBuild(MemoryListInput):
        newer_filter: str = ""

    asked = _list(prefix="decision:", mirror_cursor="")
    sent = asked.model_dump(exclude_unset=True)
    with acting_as(MEMBER):
        older = query._mirror_cursor(asked, 3)
        assert query._mirror_position(NextBuild(**sent | {"mirror_cursor": older})) == 3
        newer = query._mirror_cursor(NextBuild(**sent), 5)
        assert query._mirror_position(asked.model_copy(update={"mirror_cursor": newer})) == 5
        with pytest.raises(ValidationError):
            query._mirror_position(
                NextBuild(**sent | {"mirror_cursor": older, "newer_filter": "acme"})
            )


async def test_a_dashboard_list_without_a_mirror_cursor_names_the_field_in_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list that asked for per-item content and folded none in answers as if
    the collection held none, or names the field where the collection has no mirror."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory import store as memory_repo
    from server.memory.app import query

    async def scope(org: str, targets: list[str]) -> LabelScope:
        return LabelScope(targets=(COLLECTION,))

    async def namespace_version(org: str, ns: str, **_: Any) -> int:
        return 7

    async def no_rows(identity: Any, **_: Any) -> list[Any]:
        assert identity.namespace == COLLECTION
        return []

    async def count_by_namespace(identity: Any, **_: Any) -> int:
        return 0

    query.reset_list_counts_cache()
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", no_rows)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    per_item_scope.bind(DASHBOARD)
    _mirror_of(monkeypatch)
    out = await query._handle_memory_list(_list(), None)
    assert query._not_folded() in out.applied
    assert MIRROR not in out.model_dump_json()
    _mirror_of(monkeypatch, "")
    out = await query._handle_memory_list(_list(), None)
    assert query._not_folded() not in out.applied


def _flagged(model: Any) -> None:
    """Set a check flag on `model`, as a decision's trust read does."""
    from server.memory.api.models_trust import CheckFlagOut

    model.check_flags = [
        CheckFlagOut(category="term", text="Friday", field="outcome", char_start=0, char_end=6)
    ]


def _decision_row(namespace: str, key: str) -> Any:
    from server.memory import store as memory_repo

    return memory_repo.MemoryRow(
        memory_id=f"m-{namespace}",
        org=ORG,
        namespace=namespace,
        agent="loom-decisions",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="decision",
        value="Ship on Friday",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=AT,
        expires_at=None,
    )


def _folding_list(monkeypatch: pytest.MonkeyPatch, *, own: bool = True) -> None:
    """A dashboard list of the collection folds in the decision at KEY from its mirror: the
    collection holds a decision of its own unless `own` is false, its rows read no trust
    flag, instruction or protection mark, and its counts are read afresh."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory import store as memory_repo
    from server.memory.app import query

    held = {
        COLLECTION: [_decision_row(COLLECTION, "decision:own")] if own else [],
        MIRROR: [_decision_row(MIRROR, KEY)],
    }

    async def scope(org: str, targets: list[str]) -> LabelScope:
        return LabelScope(targets=(COLLECTION,))

    async def namespace_version(org: str, ns: str, **_: Any) -> int:
        return 7

    async def list_by_namespace(identity: Any, *, limit: int, **_: Any) -> list[Any]:
        return held[identity.namespace][:limit]

    async def count_by_namespace(identity: Any, **_: Any) -> int:
        return len(held[identity.namespace])

    async def no_op(*_: Any, **__: Any) -> None:
        return None

    async def no_refs(*_: Any) -> dict[str, Any]:
        return {}

    query.reset_list_counts_cache()
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    monkeypatch.setattr(query, "apply_page_trust", no_op)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    monkeypatch.setattr(query, "mark_protected", no_op)
    _mirror_of(monkeypatch)
    per_item_scope.bind(DASHBOARD)


async def test_a_folded_page_serves_a_per_item_decision_with_no_check_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.list serves a per-item decision it folds in with check flags,
    which carry its words and its recording's times and might be said in another item,
    since a list reads no quoted document; or takes them from a collection row."""
    from server.memory.app import query

    async def trust(org: str, pairs: Any, **_: Any) -> None:
        for entry, _row in pairs:
            _flagged(entry)

    _folding_list(monkeypatch)
    monkeypatch.setattr(query, "apply_page_trust", trust)
    _admitting(monkeypatch, {KEY})
    out = await query._handle_memory_list(_list(mirror_cursor=""), None)
    served = {e.memory_key: (e.access, len(e.check_flags)) for e in out.entries}
    assert served == {"decision:own": ("", 1), KEY: ("per_item", 0)}


@pytest.mark.parametrize(("own", "filed"), [(True, [["decision:own"]]), (False, [])])
async def test_a_marked_list_files_exposure_rows_without_the_decisions_it_folds_in(
    monkeypatch: pytest.MonkeyPatch, own: bool, filed: list[list[str]]
) -> None:
    """Fails when memory.list, marked as a read of a mirror once its check admits the
    per-item decision it folds in, names that decision in an exposure row, or files no
    row for the collection's own decision served beside it; a marked list that served
    nothing else files no row at all."""
    from server.core import request_work
    from server.memory.app import exposure_ledger, query
    from server.settings import settings

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    monkeypatch.setattr(exposure_ledger.EXPOSURES, "enqueue", written.extend)
    _admitting(monkeypatch, {KEY}, marks=True)
    _folding_list(monkeypatch, own=own)
    with request_work.bind(request_work.RequestWork()):
        out = await query.handle_memory_list(_list(mirror_cursor=""))
        assert request_work.mirror_marked()
    served = {(e.memory_key, e.access) for e in out.entries}
    assert served == {(KEY, "per_item")} | ({("decision:own", "")} if own else set())
    assert [row["returned_keys"] for row in written] == filed


# --- a key read in the mirror -------------------------------------------------------------


async def test_a_per_item_get_reads_in_the_mirror_and_audits_under_the_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.get of a per-item decision is audited under the mirror, keeps its
    label view or cites a section of its item in the mirror, either of which would name the
    mirror, or reads a key `by_key` finds no mirror for."""
    from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput
    from server.memory.api.models_declassify import LabelView
    from server.memory.app import handlers

    read: list[str] = []
    answered: list[tuple[str, str]] = []
    found: list[tuple[str, str] | None] = [None]

    async def by_key(org: str, collection: str, memory_key: str) -> tuple[str, str] | None:
        return found[0]

    async def read_row(input: Any, fallback_at_once: bool) -> tuple[Any, Any]:
        read.append(input.namespace)
        return "identity", SimpleNamespace(memory_key=KEY)

    async def row_get(
        input: Any, identity: Any, row: Any, *, audited_in: str = "", governed_by: str = ""
    ) -> Any:
        answered.append((input.namespace, audited_in, governed_by))
        return MemoryGetOutput(
            found=True,
            label=LabelView(namespaces=[MIRROR]),
            source_resource_id=citation_prefix(MIRROR, ITEM) + "Rollout",
        )

    monkeypatch.setattr(decision_mirror, "by_key", by_key)
    monkeypatch.setattr(handlers, "_read_row", read_row)
    monkeypatch.setattr(handlers, "_row_get", row_get)
    asked = MemoryGetInput(org=ORG, namespace=COLLECTION, memory_key=KEY)
    assert await handlers._per_item_get(asked, False) is None
    assert read == []
    found[0] = (MIRROR, ITEM)
    out = await handlers._per_item_get(asked, False)
    assert out is not None and (out.access, out.label) == ("per_item", None)
    assert out.source_resource_id == citation_prefix(COLLECTION, ITEM_SERVED) + "Rollout"
    assert (read, answered) == ([MIRROR], [(MIRROR, COLLECTION, ITEM)])
    assert MIRROR not in out.model_dump_json()


@pytest.mark.parametrize("op", ["memory.get", "memory.list"])
async def test_a_served_per_item_decision_is_recorded_in_no_exposure_row(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when memory.get or memory.list records a per-item decision it serves in the
    collection's exposure ledger, whose counts `memory.exposure_summary` gives the
    collection's admins, whom the decision's item list may leave out; or when it stops
    recording the collection's own rows."""
    from server.memory.api.models_crud import (
        MemoryGetInput,
        MemoryGetOutput,
        MemoryListInput,
        MemoryListOutput,
        _MemoryListEntry,
    )
    from server.memory.app import exposure_ledger, handlers, query

    exposed: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(
        exposure_ledger,
        "record_exposure",
        lambda **row: exposed.append((row["operation"], row["namespace"], row["keys"])),
    )

    async def get(input: Any, **_: Any) -> MemoryGetOutput:
        per_item = input.memory_key == KEY
        return MemoryGetOutput(found=True, access=decision_mirror.PER_ITEM if per_item else "")

    def entry(key: str, access: str) -> _MemoryListEntry:
        return _MemoryListEntry(
            memory_key=key, access=access, memory_type="decision", confidence=1.0, version=1,
            created_at=AT,
        )  # fmt: skip

    async def listed(input: Any, decision_filter: Any, *, code_states: bool) -> MemoryListOutput:
        entries = [entry("decision:own", ""), entry(KEY, decision_mirror.PER_ITEM)]
        return MemoryListOutput(entries=entries, truncated=False)

    monkeypatch.setattr(handlers, "_handle_memory_get", get)
    monkeypatch.setattr(query, "_handle_memory_list", listed)
    monkeypatch.setattr(query, "_cap_viewer_list_limit", lambda i: i)
    if op == "memory.get":
        for key in (KEY, "decision:own"):
            await handlers.handle_memory_get(
                MemoryGetInput(org=ORG, namespace=COLLECTION, memory_key=key)
            )
    else:
        await query.handle_memory_list(MemoryListInput(org=ORG, namespace=COLLECTION, agent="a"))
    assert exposed == [(op, COLLECTION, ["decision:own"])]


# Record times a minute apart, as epoch nanoseconds, oldest first.
_STAMPS = [int(AT.replace(tzinfo=UTC).timestamp()) * 10**9 + i * 60 * 10**9 for i in range(3)]


@dataclass
class _Histories:
    """The namespaces `list_history` read, in order; the namespace each decision's
    versions were read in with the item they are named by; the namespace each page's
    sensitive reads were audited under with the item they name; the keys `admitted_item` was
    asked for."""

    read: list[str] = field(default_factory=list)
    decided: list[tuple[str, str]] = field(default_factory=list)
    audited: list[tuple[str, str]] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)


def _histories(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[str, list[int]],
    item: str = ITEM,
    *,
    hidden: bool = False,
    mirror: str = MIRROR,
) -> _Histories:
    """memory.history over the versions `held` names in each namespace, newest first,
    each version's text the store that holds it. The guard may hide the collection's
    revisions. Admission to the mirror copy answers `item`."""
    import server.memory.store as memory_repo
    from server.core import pg
    from server.memory.app import curation, decision_history
    from server.memory.app.past_time import HistoryGuard
    from server.memory.app.search import pg_validation
    from server.memory.store.history import HistoryVersion

    seen = _Histories()

    async def list_history(
        identity: Any,
        memory_key: str,
        *,
        limit: int,
        after_ns: int | None = None,
        through_ns: int | None = None,
        below: int | None = None,
        **_: Any,
    ) -> list[HistoryVersion]:
        seen.read.append(identity.namespace)
        stamps = sorted(held.get(identity.namespace, ()), reverse=True)
        kept = [
            v
            for v in stamps
            if (after_ns is None or v > after_ns)
            and (through_ns is None or v <= through_ns)
            and (below is None or v < below)
        ]
        return [
            HistoryVersion.from_row(
                {
                    "memory_id": "6f1f0a52-6f5b-4f0c-9d5e-0d4b8f1f2a10",
                    "version": v,
                    "value": "collection" if identity.namespace == COLLECTION else "mirror",
                    "agent": "a",
                    "confidence": 1.0,
                    "source_trace": "",
                    "source_class": "",
                    "namespace": identity.namespace,
                    "created_at": AT,
                }
            )
            for v in kept[:limit]
        ]

    async def versions(org: str, namespace: str, *_: Any, item: str = "") -> Any:
        seen.decided.append((namespace, item))
        return decision_history.NO_HISTORY

    async def guard(org: str, namespace: str, memory_key: str, *_: Any) -> HistoryGuard:
        key = (namespace, ("a", "-", "-", memory_key))
        withheld = {key} if hidden and namespace == COLLECTION else set()
        return HistoryGuard(memory_key, frozenset(withheld), {}, frozenset())

    async def audit(
        input: Any, rows: Any, guard: Any, decided: Any, namespace: str, governed_by: str = ""
    ) -> None:
        seen.audited.append((namespace, governed_by))

    async def ready() -> bool:
        return True

    async def one(org: str, collection: str) -> str:
        return mirror

    async def admitted_item(org: str, collection: str, mirror: str, memory_key: str) -> str:
        seen.asked.append(memory_key)
        return item

    async def unfenced(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_validation, "admit", unfenced)
    monkeypatch.setattr(memory_repo, "list_history", list_history)
    monkeypatch.setattr(decision_history, "versions", versions)
    monkeypatch.setattr(curation, "history_guard", guard)
    monkeypatch.setattr(curation, "_audit_high_history", audit)
    per_item_scope.bind(DASHBOARD)
    monkeypatch.setattr(decision_mirror.decision_gates, "per_item_ready", ready)
    monkeypatch.setattr(decision_mirror.mirrors, "single_live_mirror", one)
    monkeypatch.setattr(decision_mirror, "admitted_item", admitted_item)
    return seen


def _history_input(**fields: Any) -> Any:
    from server.memory.api.models_temporal import MemoryHistoryInput

    asked = {"org": ORG, "namespace": COLLECTION, "agent": "a", "memory_key": KEY}
    return MemoryHistoryInput(**(asked | fields))


@pytest.mark.parametrize("period", [{}, {"since": AT + timedelta(hours=1)}])
async def test_a_per_item_history_of_a_key_the_collection_holds_never_reads_the_mirror(
    monkeypatch: pytest.MonkeyPatch, period: dict[str, Any]
) -> None:
    """Fails when memory.history serves a kept decision a widening moved into the
    collection from its mirror copy on a page or in a period that lists none of the
    collection's revisions, so one key's history would mix the two stores; or asks the
    mirror for it at all, whose admission marks the answer `mirrored` and notes the item
    as served though nothing of the mirror is."""
    from server.memory.app import curation

    seen = _histories(monkeypatch, {COLLECTION: _STAMPS[:2], MIRROR: _STAMPS})
    out = await curation.handle_memory_history(_history_input(**period))
    assert out.access == "" and MIRROR not in seen.read and seen.asked == []
    assert [r.value for r in out.rows] == ([] if period else ["collection"] * 2)


@pytest.mark.parametrize("mirror", ["", MIRROR])
async def test_a_hidden_history_and_a_missing_one_withhold_the_same_store_parts(
    monkeypatch: pytest.MonkeyPatch, mirror: str
) -> None:
    """Fails when database counts distinguish a decision moved into the collection
    whose revisions the history guard hides from a key nobody holds, or the hidden
    key admits the caller to its copy in the mirror."""
    from server.core import request_work
    from server.memory.app import curation

    for revisions in ([], _STAMPS):
        seen = _histories(
            monkeypatch,
            {COLLECTION: revisions, MIRROR: _STAMPS},
            item="",
            hidden=True,
            mirror=mirror,
        )
        with request_work.bind(request_work.RequestWork()):
            out = await curation.handle_memory_history(_history_input())
            assert out.rows == [] and out.access == ""
            assert request_work.store_parts_withheld() == bool(mirror)
            assert not request_work.mirror_marked()
        assert MIRROR not in seen.read
        assert seen.asked == ([KEY] if mirror and not revisions else [])


async def test_a_per_item_history_pages_in_the_mirror_under_the_call_as_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.history of a per-item key the collection holds none of does not
    read the mirror, issues a cursor the collection's read refuses on the next page, audits
    under the mirror or without the item it governs from, names the decision's sources by
    any but that item, or reads the mirror for a decision `admitted_item` refuses; or reads the
    collection again, or asks the mirror, for the key of a decision of the whole
    collection."""
    from server.memory.app import curation

    seen = _histories(monkeypatch, {MIRROR: _STAMPS})
    first = await curation.handle_memory_history(_history_input(limit=1))
    assert first.access == "per_item" and first.next_cursor is not None
    assert [r.version for r in first.rows] == [_STAMPS[2]]
    assert seen.decided == [(COLLECTION, ""), (MIRROR, ITEM)]
    assert seen.audited == [(COLLECTION, ""), (COLLECTION, ITEM)]
    second = await curation.handle_memory_history(_history_input(limit=1, cursor=first.next_cursor))
    assert second.access == "per_item" and [r.version for r in second.rows] == [_STAMPS[1]]
    assert MIRROR not in first.model_dump_json() + second.model_dump_json()
    seen = _histories(monkeypatch, {MIRROR: _STAMPS}, item="")
    refused = await curation.handle_memory_history(_history_input(limit=1))
    assert (refused.access, refused.rows, seen.read) == ("", [], [COLLECTION, COLLECTION])
    assert seen.asked == [KEY]
    seen = _histories(monkeypatch, {MIRROR: _STAMPS})
    whole = await curation.handle_memory_history(_history_input(memory_key=KEY.split("~")[0]))
    assert (whole.access, whole.rows, seen.read, seen.asked) == ("", [], [COLLECTION], [])


@pytest.mark.parametrize(
    ("quoted", "kept"),
    [
        ((MIRROR, ITEM), True),
        # Said in another item of its lineage, which its check never admitted.
        ((MIRROR, ITEM_SERVED + "#source-2"), False),
        # Where the quote's document was not read.
        (None, False),
    ],
)
def test_a_per_item_decision_read_alone_keeps_its_words_only_when_said_in_its_item(
    quoted: tuple[str, str] | None, kept: bool
) -> None:
    """Fails when memory.get or memory.get_by_id of a per-item decision serves its outcome
    quote, or the check flags that carry its words and its recording's times, said
    anywhere but the item it governs from, as a search hit of it never does; or serves a
    proposed revision stated anywhere else with its source's title or link, its quotes'
    words, speaker or link, or the text it proposes. Each is judged by where it was said
    alone."""
    from server.memory.api.models_crud import MemoryGetByIdOutput, MemoryGetOutput
    from server.memory.api.models_trust import (
        CheckFlagOut,
        ProposedRevisionOut,
        QuoteOut,
        RevisionChange,
        RevisionSource,
    )
    from server.memory.app import handlers
    from server.memory.app.decision_trust import RowTrust, TrustFields

    flag = CheckFlagOut(category="term", text="Friday", field="outcome", char_start=0, char_end=6)
    said = QuoteOut(
        text="Monday then.", speaker="Ana", permalink="https://chat.example.com/2", said_at=AT
    )
    revision = ProposedRevisionOut(
        proposed_revision_id="p1",
        base_record_id="r1",
        source=RevisionSource(title="Standup", origin="chat", link="https://chat.example.com/2"),
        quotes=[said],
        changes=[RevisionChange(field="outcome", current="Friday", proposed="Monday")],
    )
    withheld = revision.model_copy(
        update={
            "source": RevisionSource(origin="chat"),
            "quotes": [QuoteOut(text="", said_at=AT)],
            "changes": [RevisionChange(field="outcome")],
        }
    )
    for out in (MemoryGetOutput(found=True), MemoryGetByIdOutput(found=True)):
        out.quote, out.check_flags = QuoteOut(text="We ship on Friday."), [flag]
        out.proposed_revision = revision
        trust = RowTrust(TrustFields(origin="chat", quote_source=quoted, revision_source=ITEM_AT))
        handlers._item_words(out, trust, MIRROR, ITEM)
        assert (out.quote is not None, bool(out.check_flags)) == (kept, kept), type(out)
        assert out.proposed_revision == revision
        out.quote, out.check_flags = QuoteOut(text="We ship on Friday."), [flag]
        trust = RowTrust(TrustFields(origin="chat", quote_source=ITEM_AT, revision_source=quoted))
        handlers._item_words(out, trust, MIRROR, ITEM)
        assert out.quote is not None and out.check_flags == [flag]
        assert out.proposed_revision == (revision if kept else withheld), type(out)


# --- a timeline ---------------------------------------------------------------------------


def _event(namespace: str, i: int, *, decision: bool = False, total: int = 0) -> dict[str, Any]:
    return {
        "memory_key": (KEY[:-2] + f"{i:02d}") if decision else f"notes/{namespace[:3]}{i}",
        "memory_type": "decision" if decision else "semantic",
        "content_excerpt": f"event {i}",
        "created_at": AT,
        "event_at": AT - timedelta(minutes=i),
        "version": i,
        "namespace": namespace,
        "source_class": "",
        "total_matching": total,
    }


def _timeline(
    monkeypatch: pytest.MonkeyPatch, own: list[dict[str, Any]], mirrored: list[dict[str, Any]]
) -> list[tuple[str, int, bool, str]]:
    """The collection's events `own` and its mirror's `mirrored`; each read's namespace,
    limit, whether it asked for the total and the one type it reads, which it reads
    alone."""
    from server.memory.app import curation

    reads: list[tuple[str, int, bool, str]] = []

    async def fetch_timeline(
        *, namespace: str, top_k: int, memory_type: str = "", total: bool = True, **_: Any
    ) -> list[dict[str, Any]]:
        reads.append((namespace, top_k, total, memory_type))
        held = own if namespace == COLLECTION else mirrored
        return [e for e in held if memory_type in ("", e["memory_type"])][:top_k]

    async def no_trust(*_: Any) -> None:
        return None

    monkeypatch.setattr(curation, "fetch_timeline", fetch_timeline)
    monkeypatch.setattr(curation, "apply_head_trust", no_trust)
    return reads


def _timeline_input(top_k: int, **fields: Any) -> Any:
    from server.memory.api.models_temporal import MemoryTimelineInput

    return MemoryTimelineInput(
        org=ORG, namespace=COLLECTION, agent="a", tags=["ops"], top_k=top_k, **fields
    )


async def _timeline_answer(top_k: int, **fields: Any) -> Any:
    """The timeline's answer inside a request, where a per-item decision it serves can be
    marked: outside one it serves none."""
    from server.core import request_work
    from server.memory.app import curation

    with request_work.bind(request_work.RequestWork()):
        return await curation.handle_memory_timeline(_timeline_input(top_k, **fields))


async def test_a_timeline_merges_the_admitted_decisions_under_the_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a per-item decision the caller is not admitted to is served, an admitted
    one is shown under the mirror or out of order, or `total_matching` leaves it out."""

    own = [_event(COLLECTION, i, total=3) for i in (0, 3, 6)]
    mirrored = [_event(MIRROR, i, decision=True) for i in (1, 4)]
    reads = _timeline(monkeypatch, own, mirrored)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {mirrored[0]["memory_key"]})
    per_item_scope.bind(DASHBOARD)
    out = await _timeline_answer(10)
    # The mirror's read asks for no total, whose window would hold every matching event,
    # and reads decisions alone.
    # It reads every matching decision up to the cap, whatever `top_k`, and one more.
    fetched = decision_mirror.MIRROR_FETCH_MAX + 1
    assert sorted(reads) == [(MIRROR, fetched, False, "decision"), (COLLECTION, 10, True, "")]
    assert [e.content_excerpt for e in out.events] == ["event 0", "event 1", "event 3", "event 6"]
    per_item = [e for e in out.events if e.access]
    assert [(e.namespace, e.access) for e in per_item] == [(COLLECTION, "per_item")]
    assert {e.namespace for e in out.events} == {COLLECTION}
    assert out.total_matching == 4
    assert MIRROR not in out.model_dump_json()


async def test_a_timeline_serves_a_per_item_decision_with_no_check_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.timeline serves a per-item decision with the check flags its head
    trust read set, which carry its words and its recording's times and might be said in
    another item, since a timeline reads no quoted document; or takes them from a
    collection event."""
    from server.memory.app import curation

    own = [_event(COLLECTION, 0, total=1) | {"memory_type": "decision"}]
    mirrored = [_event(MIRROR, 1, decision=True)]
    _timeline(monkeypatch, own, mirrored)

    async def trust(org: str, pairs: Any) -> None:
        for event, _row in pairs:
            _flagged(event)

    monkeypatch.setattr(curation, "apply_head_trust", trust)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {mirrored[0]["memory_key"]})
    per_item_scope.bind(DASHBOARD)
    out = await _timeline_answer(10)
    assert [(e.access, len(e.check_flags)) for e in out.events] == [("", 1), ("per_item", 0)]


@pytest.mark.parametrize(
    ("order", "own", "mirrored"),
    [
        ("desc", (0, 10, 20, 30), (1, 3, 5, 7, 9)),
        ("asc", (40, 30, 20, 10), (39, 37, 35, 33, 31)),
    ],
)
@pytest.mark.parametrize("binds", [True, False])
async def test_a_timeline_answers_a_caller_admitted_to_none_as_without_them(
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    own: tuple[int, ...],
    mirrored: tuple[int, ...],
    binds: bool,
) -> None:
    """Fails when per-item decisions change the timeline of a caller admitted to none of
    them: a read of the mirror that came back full of them must not cut the collection's
    events, or the caller could learn through the timeline's filters how many decisions
    it cannot read match them. A caller whose read plan binds no source reads none of the
    mirror."""

    def asked(events: list[dict[str, Any]]) -> list[tuple[str, int, bool, str]]:
        reads = _timeline(monkeypatch, [_event(COLLECTION, i, total=4) for i in own], events)
        _mirror_of(monkeypatch)
        _admitting(monkeypatch, set(), binds=binds)
        return reads

    per_item_scope.bind(DASHBOARD)
    answers = []
    for events in ([_event(MIRROR, i, decision=True) for i in mirrored], []):
        reads = asked(events)
        out = await _timeline_answer(2, order=order)
        answers.append(([e.content_excerpt for e in out.events], out.total_matching))
        assert {r[0] for r in reads} == ({COLLECTION, MIRROR} if binds else {COLLECTION})
    assert answers[0] == answers[1] == ([f"event {own[0]}", f"event {own[1]}"], 4)


@pytest.mark.parametrize(
    ("order", "own", "mirrored", "admitted"),
    [
        ("desc", (0, 30, 60), tuple(range(1, 26)), 20),
        ("asc", (70, 30, 10), tuple(range(59, 34, -1)), 40),
    ],
)
async def test_a_timeline_serves_and_counts_an_admitted_decision_behind_refused_ones(
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    own: tuple[int, ...],
    mirrored: tuple[int, ...],
    admitted: int,
) -> None:
    """Fails when the decisions a caller is refused change which admitted decision its
    timeline serves or `total_matching`: refused decisions that took the places of a read
    sized by `top_k` would leave an admitted one behind them out of both, so by varying
    `top_k` a caller admitted to it could count the refused decisions that match ahead of
    it."""

    per_item_scope.bind(DASHBOARD)
    answers = []
    for events in (mirrored, (admitted,)):
        _timeline(
            monkeypatch,
            [_event(COLLECTION, i, total=len(own)) for i in own],
            [_event(MIRROR, i, decision=True) for i in events],
        )
        _mirror_of(monkeypatch)
        _admitting(monkeypatch, {_event(MIRROR, admitted, decision=True)["memory_key"]})
        out = await _timeline_answer(2, order=order)
        answers.append(([e.content_excerpt for e in out.events], out.total_matching))
    assert answers[0] == answers[1] == ([f"event {own[0]}", f"event {admitted}"], 4)


@pytest.mark.parametrize(
    ("top_k", "served"), [(3, ["event 0", "event 1", "event 2"]), (1, ["event 0"])]
)
async def test_a_timeline_notes_as_served_only_the_per_item_decisions_it_serves(
    monkeypatch: pytest.MonkeyPatch, top_k: int, served: list[str]
) -> None:
    """Fails when memory.timeline notes as served (`request_work.served_items`) a per-item
    decision its cut to `top_k` left out, or marks the request as a read of a mirror when
    it serves none: the reader's later writes in its run would reach only the people every
    such item's list admits, though it never saw them. `total_matching` counts them all."""
    from server.core import request_work
    from server.core.label_scope import ItemRef
    from server.memory.app import curation

    own = [_event(COLLECTION, i, total=3) for i in (0, 2, 50)]
    mirrored = [_event(MIRROR, i, decision=True) for i in (1, 3, 5, 7)]
    _timeline(monkeypatch, own, mirrored)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {e["memory_key"] for e in mirrored}, marks=True)
    per_item_scope.bind(DASHBOARD)
    with request_work.bind(request_work.RequestWork()), request_work.collect_served():
        out = await curation.handle_memory_timeline(_timeline_input(top_k))
        items, marked = request_work.served_items(), request_work.mirror_marked()
    assert [e.content_excerpt for e in out.events] == served and out.total_matching == 7
    first = mirrored[0]["memory_key"]
    assert items == ([ItemRef(MIRROR, f"item-{first}")] if top_k == 3 else [])
    assert marked == (top_k == 3)


async def test_a_timeline_reads_to_the_cap_and_serves_or_counts_no_decision_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a timeline reads other than `MIRROR_FETCH_MAX` decisions and one more,
    or serves or counts in `total_matching` an admitted decision past them."""
    monkeypatch.setattr(decision_mirror, "MIRROR_FETCH_MAX", 4)
    own = [_event(COLLECTION, i, total=3) for i in (10, 30, 60)]
    mirrored = [_event(MIRROR, i, decision=True) for i in range(1, 11)]
    reads = _timeline(monkeypatch, own, mirrored)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {mirrored[3]["memory_key"], mirrored[6]["memory_key"]})
    per_item_scope.bind(DASHBOARD)
    out = await _timeline_answer(1)
    assert sorted(reads) == [(MIRROR, 5, False, "decision"), (COLLECTION, 1, True, "")]
    assert ([e.content_excerpt for e in out.events], out.total_matching) == (["event 4"], 4)


async def test_a_timeline_whose_per_item_read_fails_serves_the_collections_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the collection's per-item decisions fails its timeline
    for every caller, or serves the collection's events without naming the decisions it
    dropped in `degraded`."""
    from server.core.errors import BackendUnavailableError
    from server.observability import degradations

    own = [_event(COLLECTION, i, total=2) for i in (0, 1)]
    _timeline(monkeypatch, own, [_event(MIRROR, 2, decision=True)])
    _mirror_of(monkeypatch)
    noted: list[tuple[str, str]] = []

    async def unread(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("the access check did not answer")

    monkeypatch.setattr(decision_mirror, "read_leg", unread)
    monkeypatch.setattr(degradations, "partial", lambda op, effect, e: noted.append((op, effect)))
    per_item_scope.bind(DASHBOARD)
    out = await _timeline_answer(10)
    assert ([e.content_excerpt for e in out.events], out.total_matching) == (
        ["event 0", "event 1"],
        2,
    )
    assert noted == [("memory.timeline", decision_mirror.DROPPED)]


async def test_a_timeline_of_a_collection_with_no_mirror_reads_its_own_events_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    own = [_event(COLLECTION, i, total=2) for i in (0, 1)]
    reads = _timeline(monkeypatch, own, [])
    _mirror_of(monkeypatch, "")
    per_item_scope.bind(DASHBOARD)
    out = await _timeline_answer(10)
    assert reads == [(COLLECTION, 10, True, "")] and out.total_matching == 2
    per_item_scope.bind(DEFAULT)
    reads.clear()
    _mirror_of(monkeypatch)
    out = await _timeline_answer(10)
    assert reads == [(COLLECTION, 10, True, "")] and len(out.events) == 2


# --- a link end ---------------------------------------------------------------------------


async def test_a_per_item_decision_end_is_shown_at_its_collections_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a link end of a per-item decision, or of one of its versions, is shown at
    the mirror's address, resolves for a decision its item's list refuses, or resolves in
    a mirror that is not the collection's live one; or when the end of a refused decision
    alone reads past its check."""
    from server.knowledge.domain.addresses import decision_address
    from server.memory.app import decision_ends
    from server.memory.app.decision_ends import DecisionEnd

    refused_key = KEY[:-2] + "99"
    stored, version = decision_address(MIRROR, KEY), decision_address(MIRROR, KEY, "r1")
    refused = decision_address(MIRROR, refused_key)
    read: list[set[str]] = []

    async def of_namespace(org: str, namespace: str, refs: Any) -> dict[str, DecisionEnd]:
        assert namespace == MIRROR
        read.append({r.memory_key for r in refs.values()})
        return {a: DecisionEnd(MIRROR, "Use the column store", "derived") for a in refs}

    monkeypatch.setattr(decision_ends, "_of_namespace", of_namespace)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    _mirror_of(monkeypatch)
    _admitting(monkeypatch, {KEY})
    homes = {MIRROR: COLLECTION}
    got = await decision_ends.resolve(ORG, [COLLECTION], [stored, version, refused], mirrors=homes)
    assert got[refused] is None and read == [{KEY}]
    assert got[stored] == DecisionEnd(
        MIRROR,
        "Use the column store",
        "derived",
        shown=COLLECTION,
        shown_address=decision_address(COLLECTION, KEY),
        access="per_item",
        item=f"item-{KEY}",
    )
    end = got[version]
    assert end is not None and end.shown_address == decision_address(COLLECTION, KEY, "r1")
    read.clear()
    got = await decision_ends.resolve(ORG, [COLLECTION], [refused], mirrors=homes)
    assert got == {refused: None} and read == []
    _mirror_of(monkeypatch, "acl-ffffffffffffffffffffffff")
    got = await decision_ends.resolve(ORG, [COLLECTION], [stored], mirrors=homes)
    assert got == {stored: None}


async def test_a_per_item_decision_end_carries_its_governing_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the real `admit`. Fails when a link end of a per-item decision the caller is
    admitted to, which a links answer serves under the collection's name alone
    (`item_links_read._decision_end`), does not carry the item it governs from: the
    answer that serves or counts its link notes that item as read
    (`item_links_read.ServedRow.item`), or a write drawn from the answer would reach people
    that item's list does not admit. A refused one resolves nothing."""
    from server.core import request_work
    from server.knowledge.app import source_documents
    from server.knowledge.domain.addresses import decision_address
    from server.memory.app import decision_ends
    from server.memory.app.decision_ends import DecisionEnd

    async def of_namespace(org: str, namespace: str, refs: Any) -> dict[str, DecisionEnd]:
        return {a: DecisionEnd(MIRROR, "Use the column store", "derived") for a in refs}

    monkeypatch.setattr(decision_ends, "_of_namespace", of_namespace)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    _mirror_of(monkeypatch)
    seen = _checked_plan(monkeypatch)
    per_item_scope.bind(DASHBOARD)
    stored = decision_address(MIRROR, KEY)
    homes = {MIRROR: COLLECTION}
    with request_work.bind(request_work.RequestWork()):
        got = await decision_ends.resolve(ORG, [COLLECTION], [stored], mirrors=homes)
    end = got[stored]
    assert end is not None and end.access == decision_mirror.PER_ITEM
    assert end.item == ITEM

    async def refused(plan: Any, collection: str, copies: Any) -> list[Any]:
        seen.checked.append(plan)
        return []

    monkeypatch.setattr(source_documents, "admitted_copies", refused)
    with request_work.bind(request_work.RequestWork()):
        got = await decision_ends.resolve(ORG, [COLLECTION], [stored], mirrors=homes)
    assert got == {stored: None}


# --- the collection's mirror --------------------------------------------------------------


async def test_a_collections_mirror_is_kept_until_this_process_registers_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every list of a collection asks for its mirror, and most collections have none.
    Fails when a second ask reads the registry again, or a mirror this process registers
    is not found by the next ask."""
    from server.knowledge.app import mirrors

    reads: list[list[str]] = []
    held: dict[str, str] = {}

    async def mirrors_of(org: str, names: list[str], *, live_only: bool = False) -> dict[str, str]:
        reads.append(list(names))
        return dict(held)

    async def in_use(org: str, name: str) -> bool:
        return False

    async def add_mirror(org: str, namespace: str, mirror: str) -> None:
        held[mirror] = namespace

    monkeypatch.setattr(mirrors, "mirrors_of", mirrors_of)
    monkeypatch.setattr(mirrors, "directory", lambda: SimpleNamespace(in_use=in_use))
    monkeypatch.setattr(mirrors, "add_mirror", add_mirror)
    monkeypatch.setattr(mirrors, "new_mirror_name", lambda: MIRROR)
    assert await mirrors.single_live_mirror(ORG, COLLECTION) == ""
    assert await mirrors.single_live_mirror(ORG, COLLECTION) == ""
    assert reads == [[COLLECTION]]
    assert await mirrors._register_mirror(ORG, COLLECTION) == MIRROR
    assert await mirrors.single_live_mirror(ORG, COLLECTION) == MIRROR
    assert reads == [[COLLECTION], [COLLECTION]]


# --- the audit row of a sensitive read ----------------------------------------------------


def _item_labels() -> list[dict[str, Any]]:
    """The labels the audit row of a sensitive read of a per-item decision carries: the
    entry of the item of the mirror its reader's list check admitted, by the keyed hash of
    its address (`decision_mirror.item_hmac`), which `audit.list` checks each of its readers
    against through the decision."""
    return [
        {
            "namespace": f"{COLLECTION}~derived",
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": [],
            "items": [{"mirror": MIRROR, "address_hmac": decision_mirror.item_hmac(MIRROR, ITEM)}],
        }
    ]


class _Audited(Exception):
    """Raised by a stand-in audit writer once it has what a case asks."""


async def test_a_per_item_decisions_sensitive_read_by_key_names_its_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.get of a `high` per-item decision files its audit row under the
    collection without the item it was read through, which leaves the row to every viewer
    of the collection, or when the read of an ordinary row names an item."""
    from server.core import audit_label
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers, per_item_marks
    from server.observability import audit
    from tests.unit.test_memory_get_if_version import _row

    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        assert event_type == "memory.sensitive_read"
        emitted.append(row)
        raise _Audited

    async def served(*_: Any) -> bool:
        return True

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(per_item_marks, "served", served)
    decision = _row(sensitivity="high").model_copy(
        update={"memory_type": "decision", "namespace": MIRROR, "memory_key": KEY}
    )
    in_mirror = MemoryGetInput(org=ORG, namespace=MIRROR, memory_key=KEY)
    with pytest.raises(_Audited):
        await handlers._row_get(
            in_mirror, "identity", decision, audited_in=COLLECTION, governed_by=ITEM
        )
    assert emitted[-1]["namespace"] == COLLECTION
    assert emitted[-1]["subject"][audit_label.FIELD] == _item_labels()
    assert ITEM_SERVED not in json.dumps(emitted[-1]["subject"])
    plain = _row(sensitivity="high").model_copy(update={"namespace": COLLECTION})
    with pytest.raises(_Audited):
        await handlers._row_get(
            MemoryGetInput(org=ORG, namespace=COLLECTION, memory_key="plan"), "identity", plain
        )
    assert emitted[-1]["namespace"] == COLLECTION
    assert emitted[-1]["subject"][audit_label.FIELD] == []


async def test_a_per_item_decisions_sensitive_read_by_id_names_its_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.get_by_id of an admitted `high` per-item decision files its audit
    row under the collection without the item its check admitted."""
    import server.memory.store as memory_repo
    from server.core import audit_label
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace
    from server.observability import audit
    from tests.unit.test_memory_get_if_version import _row

    row = _row(sensitivity="high").model_copy(
        update={"memory_type": "decision", "namespace": MIRROR, "memory_key": KEY}
    )
    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, **fields: Any) -> str:
        assert event_type == "memory.sensitive_read"
        emitted.append(fields)
        raise _Audited

    async def namespace_for_id(org: str, mid: str, **_: Any) -> None:
        return None

    async def collection_of_id(org: str, mid: str) -> tuple[str, str]:
        return COLLECTION, MIRROR

    async def get_by_id(mid: str, *, namespace: str, **_: Any) -> Any:
        return row if namespace == MIRROR else None

    async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
        return ITEM

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(decision_mirror, "admitted_item", admitted_item)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    with pytest.raises(_Audited):
        await handlers.handle_memory_get_by_id(
            MemoryGetByIdInput(org=ORG, memory_id=row.memory_id), to_reader=True
        )
    (audited,) = emitted
    assert audited["namespace"] == COLLECTION
    assert audited["subject"][audit_label.FIELD] == _item_labels()
    assert ITEM_SERVED not in json.dumps(audited["subject"])


async def test_a_per_item_history_names_the_item_on_each_sensitive_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.history of a `high` per-item decision audits a served version, or
    a decision version whose statement it serves, under the collection without the item
    it was read through, or names an item on the audit row of an ordinary key's
    history."""
    import server.memory.store as memory_repo
    from server.core import audit_label
    from server.memory.app import curation, decision_history
    from server.memory.app.past_time import HistoryGuard
    from server.memory.store.history import HistoryVersion
    from server.observability import audit

    emitted: list[dict[str, Any]] = []

    async def emit_many(event_type: str, **fields: Any) -> None:
        assert event_type == "memory.sensitive_read"
        emitted.append(fields)

    async def no_more(*_: Any, **__: Any) -> set[str]:
        return set()

    memory_id = "6f1f0a52-6f5b-4f0c-9d5e-0d4b8f1f2a10"

    def version(namespace: str) -> HistoryVersion:
        return HistoryVersion.from_row(
            {
                "memory_id": memory_id,
                "version": _STAMPS[0],
                "value": "Ship on Friday.",
                "agent": "a",
                "confidence": 1.0,
                "source_trace": "",
                "source_class": "",
                "namespace": namespace,
                "created_at": AT,
                "sensitivity": "high",
            }
        )

    monkeypatch.setattr(audit, "emit_many", emit_many)
    monkeypatch.setattr(memory_repo, "high_memory_ids", no_more)
    guard = HistoryGuard(KEY, frozenset(), {}, frozenset())
    # A decision version whose statement no memory version holds is audited by its id.
    decided = decision_history.DecisionHistory(memory_id, (), (("v0", ()),))
    await curation._audit_high_history(
        _history_input(namespace=MIRROR),
        [version(MIRROR)],
        guard,
        decided,
        COLLECTION,
        governed_by=ITEM,
    )
    await curation._audit_high_history(
        _history_input(), [version(COLLECTION)], guard, decision_history.NO_HISTORY, COLLECTION
    )
    per_item, ordinary = emitted
    assert (per_item["namespace"], ordinary["namespace"]) == (COLLECTION, COLLECTION)
    assert [(s.get("version"), s.get("version_id")) for s in per_item["subjects"]] == [
        (_STAMPS[0], None),
        (None, "v0"),
    ]
    assert [s[audit_label.FIELD] for s in per_item["subjects"]] == [_item_labels()] * 2
    assert ITEM_SERVED not in json.dumps(per_item["subjects"])
    assert [s[audit_label.FIELD] for s in ordinary["subjects"]] == [[]]


@pytest.mark.parametrize("past", [False, True])
async def test_a_label_condition_that_could_not_verify_marks_a_per_item_decision_read_by_id(
    monkeypatch: pytest.MonkeyPatch, past: bool
) -> None:
    """Fails when memory.get_by_id of a per-item decision, at present or at a past time,
    drops the mark of the label condition its read of the row or key in the mirror builds
    when that rests on a gate read that could not verify (`namespace_labels._scope`): the
    read runs as private work until the item's list admits the caller, the id answers as
    one no namespace holds either way, and the request counted as answered."""
    import server.memory.store as memory_repo
    from server.core import request_work
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace, past_time
    from tests.unit._unverified_label import unverified_label_condition

    unverified = unverified_label_condition(monkeypatch)

    async def namespace_for_id(org: str, mid: str, **_: Any) -> None:
        return None

    async def nowhere(org: str, mid: str) -> None:
        return None

    async def collection_of_id(org: str, mid: str) -> tuple[str, str]:
        return COLLECTION, MIRROR

    async def get_by_id(mid: str, *, namespace: str, **_: Any) -> Any:
        await unverified()
        return SimpleNamespace(memory_type="decision", memory_key=KEY)

    async def key_of_id(org: str, namespace: str, mid: str, *, live: bool) -> Any:
        await unverified()
        return ("decision-mining", "-", "-", KEY)

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", nowhere)
    monkeypatch.setattr(decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(past_time, "key_of_id", key_of_id)
    _admitting(monkeypatch, set())
    when = {"as_of": datetime(2026, 11, 1)} if past else {}
    asked = MemoryGetByIdInput(org=ORG, memory_id="00000000-0000-0000-0000-00000000000a", **when)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        out = await handlers.handle_memory_get_by_id(asked, to_reader=True)
    assert out.found is False and bag.answered_unverified

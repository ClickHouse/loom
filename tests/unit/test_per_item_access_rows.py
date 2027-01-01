"""The access rows a call by the id of a per-item decision leaves under its collection.

Such a call reaches the collection only through the decision (`decision_mirror.
collection_of_id`), which only a reader the current list of the item it governs from admits
may read. So its `namespace.restricted_access` row there, and the `namespace.platform_access`
row of each platform grant that admitted one of its checks there, carry the decision's key
and the entry of that item once the list admits the caller, as its `memory.sensitive_read`
row does: `audit.list` serves them only to a reader the decision's own check admits. A call
refused or failed before then leaves them under an entry no reader is served, as does a
repeat answered from a stored answer that served a mirrored item. The rows of any other call
by a row's id are as they were.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
from server.auth.jwt import AuthInfo
from server.core import audit_label, per_item_scope, request_work
from server.core.errors import BackendUnavailableError, NotFoundError
from server.core.past_time import Instants
from server.core.per_item_scope import Items, PerItemScope, RequestFacts, Rows
from server.memory.api.models_crud import MemoryGetByIdInput
from server.memory.app import decision_mirror, decision_review
from server.observability.audit import audit_row
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.test_audit_label import (
    COLLECTION,
    DECISION_ID,
    DECISION_KEY,
    ITEM,
    MIRROR,
    ORG,
    READS_EVERY_SET,
    _decisions,
    _entry,
    _scope,
)
from tests.unit.test_memory_get_if_version import _row

AUTH = AuthInfo(
    subject="sa:member",
    org=ORG,
    namespaces=(COLLECTION,),
    roles=(Role.VIEWER,),
    is_service_account=True,
    token_id="jti-1",
)
REVIEW = OPERATIONS_BY_NAME["decision.review"]
READ = OPERATIONS_BY_NAME["memory.get_by_id"]
# The decision's head in the mirror.
HEAD = _row().model_copy(
    update={
        "org": ORG,
        "namespace": MIRROR,
        "memory_id": DECISION_ID,
        "memory_key": DECISION_KEY,
        "memory_type": "decision",
    }
)
# The entry, as stored, of a row that turns on a decision it cannot name, which no reader's
# label scope admits.
UNREAD = json.loads(json.dumps(audit_label.unread_entry(COLLECTION)))
# The subject every restricted-access row of the caller's token holds.
ACCESS = {"op": "decision.review", "transport": "http", "token_id": "jti-1", "roles": ["viewer"]}
# The subject of every platform-access row of the caller's token.
PLATFORM = {"op": "decision.review", "transport": "http", "token_id": "jti-1"}
# The caller's own read, which serves the per-item copies the lists of their items admit it to.
ADMITS_ITEMS = PerItemScope(Items.ADMITTED, Rows.ADMITTED)


@pytest.fixture(autouse=True)
def restricted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The collection is restricted, and each access row is waited for."""
    from server.settings import settings

    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({COLLECTION}))
    yield
    nc.reset()


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[str, str]]]:
    """The access rows written, by event type: each one's namespace and subject, as the
    audit log stores them (`audit_row`)."""
    from server.observability import audit

    rows: dict[str, list[tuple[str, str]]] = {}

    async def emit(event_type: str, *, org: str, namespace: str, actor: str, subject: Any) -> str:
        row = audit_row(event_type, org, namespace, actor, subject)
        rows.setdefault(event_type, []).append((namespace, str(row["subject"])))
        return str(row["row_hash"])

    monkeypatch.setattr(audit, "emit", emit)
    return rows


class _Judged(Exception):
    """Raised by a stand-in for a step a handler takes once it has admitted its caller."""


@contextmanager
def _call() -> Iterator[None]:
    """One call's request: its own bag, under the caller's own read."""
    with request_work.bind(request_work.RequestWork()), per_item_scope.bound(ADMITS_ITEMS):
        yield


def _reached(
    monkeypatch: pytest.MonkeyPatch, *, admitted: bool, platform: bool = False, fails: bool = False
) -> None:
    """The id is held in the collection's live mirror alone, the caller reads the collection
    (through a platform grant with `platform`), and the list of the item the decision
    governs from admits the caller when `admitted`; with `fails` a review's read of the
    head fails. The item's check runs as `decision_mirror.admitted_item` runs it, its read
    plan's viewer check of the collection (`source_access.prepare`) noting the platform
    grant's admission as `authz.check_authorized` does."""
    import server.auth.authz as authz
    from server.knowledge.app import source_access
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.app import id_namespace

    async def read_holders(org: str, memory_id: str) -> list[str]:
        return [MIRROR]

    async def collection_of(org: str, mirror: str) -> str:
        return COLLECTION

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset()

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        if platform:
            request_work.note_platform_access(org, namespace)
        return namespace == COLLECTION

    async def namespace_for_id(org: str, memory_id: str, *args: Any, **kw: Any) -> None:
        return None

    async def live_head_by_id(org: str, namespace: str, memory_id: str, **kw: Any) -> Any:
        if fails:
            raise BackendUnavailableError("the head did not read")
        return HEAD if namespace == MIRROR else None

    async def records(org: str, mirror: str, keys: Any) -> dict[str, dict[str, Any]]:
        assert (mirror, list(keys)) == (MIRROR, [DECISION_KEY])
        return {DECISION_KEY: {"scope": "item", "origin_item": ITEM}}

    async def prepare(org: str, namespaces: Any, *args: Any, **kw: Any) -> ReadPlan:
        for namespace in namespaces:
            if platform:
                request_work.note_platform_access(org, namespace)
        return ReadPlan(org=org, sources={(MIRROR, "source"): COLLECTION})

    async def checked(plan: Any, collection: str, mirror: str, items: Any, **kw: Any) -> set[str]:
        assert (collection, mirror, dict(items)) == (COLLECTION, MIRROR, {DECISION_KEY: ITEM})
        return set(items) if admitted else set()

    monkeypatch.setattr(id_namespace, "read_holders", read_holders)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(decision_mirror, "collection_of", collection_of)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(decision_mirror, "_admitted", checked)
    monkeypatch.setattr(source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(decision_review, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(decision_review, "live_head_by_id", live_head_by_id)


async def _written(op: Operation) -> None:
    """The access rows the transport writes once the handler answered or failed
    (`gates._row_admitted`, `gates._platform_admitted`)."""
    from server.transport import gates

    await gates._row_admitted(op, AUTH, None, transport="http")
    await gates._platform_admitted(op, AUTH, transport="http")


async def _review_rows(expect: type[Exception] | None = None) -> None:
    """A review's lookup of the decision by its id, then the access rows it leaves."""
    with _call():
        if expect is None:
            await decision_review._reviewed_row(ORG, DECISION_ID)
        else:
            with pytest.raises(expect):
                await decision_review._reviewed_row(ORG, DECISION_ID)
        await _written(REVIEW)


async def _read_rows(
    monkeypatch: pytest.MonkeyPatch, *, marks_serve: bool = True, head: Any = HEAD
) -> bool:
    """`memory.get_by_id` of the decision, its head read as `head`, then the access rows it
    leaves: whether the handler went on to judge the read against the history rules, where
    a stand-in stops it. `marks_serve`: the request's marks let the row be served
    (`per_item_marks`)."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers, id_namespace, per_item_marks

    async def namespace_for_id(org: str, memory_id: str, **kw: Any) -> None:
        return None

    async def get_by_id(memory_id: str, *, namespace: str, **kw: Any) -> Any:
        return head if namespace == MIRROR else None

    async def served(org: str, namespace: str, rows: Any) -> bool:
        return marks_serve

    async def gate_row(op_name: str) -> None:
        raise _Judged

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(per_item_marks, "served", served)
    monkeypatch.setattr(handlers, "gate_row", gate_row)
    judged = False
    with _call():
        try:
            out = await handlers.handle_memory_get_by_id(
                MemoryGetByIdInput(org=ORG, memory_id=DECISION_ID), to_reader=True
            )
            assert not out.found
        except _Judged:
            judged = True
        await _written(READ)
    return judged


async def _read_at_rows(monkeypatch: pytest.MonkeyPatch, *, dropped: bool = False) -> None:
    """`memory.get_by_id` of the decision with a time field, then the access rows it leaves:
    its read of the key's versions is stopped by a stand-in, or with `dropped` answers that
    the history drops the row."""
    from server.memory.app import handlers, id_namespace, past_time

    async def none_of(org: str, memory_id: str, **kw: Any) -> None:
        return None

    async def key_of_id(org: str, namespace: str, memory_id: str, *, live: bool) -> Any:
        assert (namespace, live) == (MIRROR, True)
        return ("agent", "-", "-", DECISION_KEY)

    async def read_keys(*args: Any, **kw: Any) -> Any:
        if not dropped:
            raise _Judged
        return SimpleNamespace(answers={DECISION_KEY: SimpleNamespace(dropped=True, row=None)})

    monkeypatch.setattr(id_namespace, "namespace_for_id", none_of)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", none_of)
    monkeypatch.setattr(past_time, "key_of_id", key_of_id)
    monkeypatch.setattr(past_time, "read_keys", read_keys)
    read = MemoryGetByIdInput(org=ORG, memory_id=DECISION_ID)
    with _call():
        if dropped:
            assert not (await handlers._memory_get_by_id_at(read, Instants("record", 1))).found
        else:
            with pytest.raises(_Judged):
                await handlers._memory_get_by_id_at(read, Instants("record", 1))
        await _written(READ)


async def _moved_review_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A review's lookup of the decision by its id, whose head is gone by the time its
    reads are made under the lease (`decision_review._head_reads`), then the access rows
    it leaves."""

    async def review_reads(row: Any, collection: str) -> Any:
        return SimpleNamespace(head=None)

    monkeypatch.setattr(decision_review, "_review_reads", review_reads)
    with _call():
        row, collection = await decision_review._reviewed_row(ORG, DECISION_ID)
        with pytest.raises(NotFoundError):
            await decision_review._head_reads(DECISION_ID, row, collection)
        await _written(REVIEW)


async def _served(monkeypatch: pytest.MonkeyPatch, subject: str, governs: dict[str, str]) -> bool:
    """Whether `audit.list` serves a viewer of the collection the row of `subject`, where the
    decision's own check admits the viewer to the decisions of `governs` and to none other."""
    _scope(monkeypatch, READS_EVERY_SET)
    _decisions(monkeypatch, governs)
    facts = RequestFacts(op="audit.list", transport="http")
    with (
        request_work.bind(request_work.RequestWork()),
        per_item_scope.bound(per_item_scope.resolve(None, None, facts)),
    ):
        (shown,) = await audit_label.served(ORG, [subject])
    return shown


async def _judged_by_item(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    """The row of `subject` names the decision and its item: a viewer the item's list
    leaves out is not served it, one the decision's own check admits is."""
    assert json.loads(subject)["memory_key"] == DECISION_KEY
    assert json.loads(subject)[audit_label.FIELD] == [_entry(ITEM)]
    assert ITEM not in subject
    assert not await _served(monkeypatch, subject, {})
    assert await _served(monkeypatch, subject, {DECISION_KEY: ITEM})


async def _unread(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    """The row of `subject` is served to no reader, one the item's list admits included."""
    assert json.loads(subject)[audit_label.FIELD] == [UNREAD]
    assert "memory_key" not in json.loads(subject)
    assert not await _served(monkeypatch, subject, {DECISION_KEY: ITEM})


async def test_the_access_row_of_a_per_item_review_is_listed_only_to_readers_its_item_admits(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review of a per-item decision by its id leaves the collection's
    `namespace.restricted_access` row without the decision's key and the entry of its item:
    every viewer of the collection, one the item's list leaves out among them, would list
    that someone reviewed a decision there, who and when. A viewer the decision's own check
    admits is served the row, with no entry."""
    _reached(monkeypatch, admitted=True)
    await _review_rows()
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == {
        **ACCESS,
        "memory_key": DECISION_KEY,
        audit_label.FIELD: [_entry(ITEM)],
    }
    await _judged_by_item(monkeypatch, subject)
    assert json.loads(audit_label.without_labels(subject)) == {**ACCESS, "memory_key": DECISION_KEY}


async def test_the_access_rows_of_a_per_item_read_by_id_name_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when `memory.get_by_id` of a per-item decision the item's list admits leaves
    the collection's restricted-access row, or the platform grant's row there, without the
    decision's key and the entry of its item."""
    _reached(monkeypatch, admitted=True, platform=True)
    assert await _read_rows(monkeypatch)
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    await _judged_by_item(monkeypatch, subject)
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    await _judged_by_item(monkeypatch, subject)


async def test_the_platform_access_row_of_a_per_item_review_is_judged_by_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when the `namespace.platform_access` row a platform grant's admissions to the
    collection leave, the collection's viewer check and the item check's read plan alike,
    carries no entry of the item of the decision reviewed."""
    _reached(monkeypatch, admitted=True, platform=True)
    await _review_rows()
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == {
        **PLATFORM,
        "memory_key": DECISION_KEY,
        audit_label.FIELD: [_entry(ITEM)],
    }
    await _judged_by_item(monkeypatch, subject)


@pytest.mark.parametrize("op", ["decision.review", "memory.get_by_id"])
async def test_a_call_the_item_list_refuses_leaves_its_platform_row_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]], op: str
) -> None:
    """Fails when a call by the id of a per-item decision the item's list refuses, made
    through a platform grant, leaves the collection's platform-access row to any reader:
    its checks found the collection only through a decision its readers may not read, and
    the call answers as for an id no namespace holds, so it leaves no restricted-access
    row there."""
    _reached(monkeypatch, admitted=False, platform=True)
    if op == "decision.review":
        await _review_rows(NotFoundError)
    else:
        assert not await _read_rows(monkeypatch)
    assert "namespace.restricted_access" not in stored
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    assert json.loads(subject)["op"] == op
    await _unread(monkeypatch, subject)


@pytest.mark.parametrize("path", ["marks", "lapsed", "dropped", "moved"])
async def test_a_call_answered_as_not_found_after_its_list_admits_keeps_the_item_entry(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]], path: str
) -> None:
    """Fails when a call by the id of a per-item decision the item's list admits, then
    answered as for an id no namespace holds, leaves the platform grant's row under the
    collection without the item's entry: a read whose request's marks refuse the row, a
    read of a row past its retention, a read with a time field whose history drops the
    row, and a review whose head is gone under its lease. Such a call leaves no
    restricted-access row."""
    _reached(monkeypatch, admitted=True, platform=True)
    if path == "marks":
        assert not await _read_rows(monkeypatch, marks_serve=False)
    elif path == "lapsed":
        update = {"sensitivity": "high", "expires_at": datetime(2000, 1, 1)}
        assert not await _read_rows(monkeypatch, head=HEAD.model_copy(update=update))
    elif path == "dropped":
        await _read_at_rows(monkeypatch, dropped=True)
    else:
        await _moved_review_rows(monkeypatch)
    assert "namespace.restricted_access" not in stored
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    await _judged_by_item(monkeypatch, subject)


async def test_the_access_rows_of_a_per_item_read_by_id_at_another_time_name_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when `memory.get_by_id` with a time field, of a per-item decision the item's
    list admits, leaves the collection's access rows under the entry of a call its list
    has not admitted: then no reader, one the item's list admits included, is served the
    access."""
    _reached(monkeypatch, admitted=True, platform=True)
    await _read_at_rows(monkeypatch)
    for event in ("namespace.restricted_access", "namespace.platform_access"):
        ((namespace, subject),) = stored[event]
        assert namespace == COLLECTION
        await _judged_by_item(monkeypatch, subject)


async def test_a_per_item_review_that_fails_before_its_list_admits_the_caller_lists_no_access(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review by the id of a per-item decision that fails once the collection
    was found, before the item's list admits the caller, leaves the collection's
    restricted-access row, or the platform grant's row there, to any reader, or leaves no
    platform row: the collection was reached only through a decision its readers may not
    read, no item is known to judge them by, and the log still holds that the grant was
    used."""
    _reached(monkeypatch, admitted=True, platform=True, fails=True)
    await _review_rows(BackendUnavailableError)
    for event in ("namespace.restricted_access", "namespace.platform_access"):
        ((namespace, subject),) = stored[event]
        assert namespace == COLLECTION
        await _unread(monkeypatch, subject)


async def test_a_repeat_of_a_stored_answer_that_served_an_item_lists_its_access_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review repeated under its idempotency key, answered from the stored
    answer of a call that served a mirrored item, leaves the collection's restricted-access
    row, or the platform grant's row there, to its readers: the stored answer keeps no
    decision key to judge an item entry by. A stored answer that served none leaves the
    rows as before."""
    import server.auth.authz as authz
    from server.core.idempotency import CacheHit
    from server.core.label_scope import ItemRef
    from server.transport import gates
    from server.transport.gates import Target

    async def row_in_scope(org: str, namespace: str, role: Any, *, files_row: bool) -> bool:
        assert files_row
        request_work.note_platform_access(org, namespace)
        request_work.note_row_namespace(org, namespace)
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    target = Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    for items in ((ItemRef(MIRROR, ITEM),), ()):
        hit = CacheHit(200, {}, {}, row_namespace=COLLECTION, served_items=items)
        with request_work.bind(request_work.RequestWork()):
            assert await gates._stored_answer_admitted(REVIEW, AUTH, target, hit, transport="op")
            await gates._platform_admitted(REVIEW, AUTH, transport="op")
    rows: dict[str, dict[str, Any]] = {
        "namespace.restricted_access": ACCESS,
        "namespace.platform_access": PLATFORM,
    }
    for event, subject in rows.items():
        (_, first), (_, second) = stored[event]
        await _unread(monkeypatch, first)
        assert json.loads(second) == {**subject, "transport": "op"}


@pytest.mark.parametrize("refused", [False, True])
async def test_a_repeat_whose_checks_are_asked_again_lists_their_collection_access_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]], refused: bool
) -> None:
    """Fails when the platform grant's row that a repeat's checks of the first call's
    handler leave under the collection (`gates._handler_checks_held`) carries no entry,
    where the stored answer served a mirrored item: whether the checks all hold or a later
    one refuses, so the stored answer is not served. The row of another namespace those
    checks admit is as before."""
    import server.auth.authz as authz
    from server.core.idempotency import CacheHit
    from server.core.label_scope import ItemRef
    from server.transport import gates
    from server.transport.gates import Target

    async def row_in_scope(org: str, namespace: str, role: Any, *, files_row: bool = False) -> bool:
        if refused and namespace == "other":
            return False
        request_work.note_platform_access(org, namespace)
        if files_row:
            request_work.note_row_namespace(org, namespace)
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    target = Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    checks = {COLLECTION: "VIEWER", "other": "VIEWER"}
    items = (ItemRef(MIRROR, ITEM),)
    hit = CacheHit(200, {}, {}, row_namespace=COLLECTION, handler_checks=checks, served_items=items)
    with request_work.bind(request_work.RequestWork()):
        served = await gates._stored_answer_admitted(REVIEW, AUTH, target, hit, transport="op")
        assert served is not refused
        await gates._platform_admitted(REVIEW, AUTH, transport="op")
    platform = dict(stored["namespace.platform_access"])
    assert sorted(platform) == ([COLLECTION] if refused else [COLLECTION, "other"])
    await _unread(monkeypatch, platform[COLLECTION])
    if not refused:
        assert json.loads(platform["other"]) == {**PLATFORM, "transport": "op"}


async def test_the_access_rows_of_another_call_by_id_are_unchanged(
    stored: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails when the restricted-access or platform-access row of a call by the id of a row
    the collection holds itself carries anything new: it names the op, the transport and
    the token, and every viewer of the collection is served it."""
    with request_work.bind(request_work.RequestWork()):
        request_work.note_platform_access(ORG, COLLECTION)
        request_work.note_row_namespace(ORG, COLLECTION)
        await _written(REVIEW)
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == ACCESS
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == PLATFORM


def test_the_entry_of_a_namespace_stays_with_it() -> None:
    """Fails when the entry kept for the collection a per-item decision was reached through
    rides the rows of another namespace, or is lost once the call answers that the row is
    not there, when the rows a check left there are still written."""
    fields = {"memory_key": DECISION_KEY, audit_label.FIELD: [_entry(ITEM)]}
    request_work.note_access_item(ORG, COLLECTION, fields)
    assert request_work.access_item(ORG, COLLECTION) == {}
    with request_work.bind(request_work.RequestWork()):
        request_work.note_access_item(ORG, COLLECTION, fields)
        request_work.note_row_namespace(ORG, "other")
        assert request_work.access_item(ORG, "other") == {}
        assert request_work.access_item("other-org", COLLECTION) == {}
        request_work.drop_row_namespace()
        assert request_work.access_item(ORG, COLLECTION) == fields

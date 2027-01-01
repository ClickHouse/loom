"""The access rows a call by the id of a per-item decision leaves under its collection.

Such a call reaches the collection only through the decision (`decision_mirror.
collection_of_id`), which only a reader the current list of the item it governs from admits
may read. So its `namespace.restricted_access` row there, and the `namespace.platform_access`
row of a platform grant that admitted it, carry the decision's key and the entry of that
item, as its `memory.sensitive_read` row does: `audit.list` serves them only to a reader the
decision's own check admits. A call that fails before the list admits its caller leaves them
to no reader, as does a repeat answered from a stored answer that served a mirrored item.
The row of any other call by a row's id is as it was.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
from server.auth.jwt import AuthInfo
from server.core import audit_label, per_item_scope, request_work
from server.core.errors import BackendUnavailableError, NotFoundError
from server.core.per_item_scope import RequestFacts
from server.memory.app import decision_mirror, decision_review
from server.observability.audit import audit_row
from server.operations.base import Role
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


def _reached(
    monkeypatch: pytest.MonkeyPatch, *, admitted: bool, platform: bool = False, fails: bool = False
) -> None:
    """The id is held in the collection's live mirror alone, the caller reads the collection
    (through a platform grant with `platform`), and the list of the item the decision
    governs from admits the caller when `admitted`; with `fails` the read of its head
    fails."""
    import server.auth.authz as authz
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

    async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
        assert (collection, mirror, key) == (COLLECTION, MIRROR, DECISION_KEY)
        return ITEM if admitted else ""

    async def admitted_keys(org: str, collection: str, mirror: str, keys: Any) -> set[str]:
        return set(keys) if admitted else set()

    monkeypatch.setattr(id_namespace, "read_holders", read_holders)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(decision_mirror, "collection_of", collection_of)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "admitted_item", admitted_item)
    monkeypatch.setattr(decision_mirror, "admitted_keys", admitted_keys)
    monkeypatch.setattr(decision_review, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(decision_review, "live_head_by_id", live_head_by_id)


async def _review_rows(expect: type[Exception] | None = None) -> None:
    """A review's lookup of the decision by its id, then the access rows the transport
    writes once its handler answered or failed (`gates._row_admitted`,
    `gates._platform_admitted`)."""
    from server.transport import gates

    with request_work.bind(request_work.RequestWork()):
        if expect is None:
            await decision_review._reviewed_row(ORG, DECISION_ID)
        else:
            with pytest.raises(expect):
                await decision_review._reviewed_row(ORG, DECISION_ID)
        await gates._row_admitted(REVIEW, AUTH, None, transport="http")
        await gates._platform_admitted(REVIEW, AUTH, transport="http")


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


async def test_the_access_row_of_a_per_item_review_is_listed_only_to_readers_its_item_admits(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review of a per-item decision by its id leaves the collection's
    `namespace.restricted_access` row without the decision's key and the entry of its item:
    every viewer of the collection, one the item's list leaves out among them, would list
    that someone reviewed a decision there, who and when. A viewer the decision's own check
    admits is served the row, with no entry. A review the list refuses leaves no row."""
    _reached(monkeypatch, admitted=True)
    await _review_rows()
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == {
        **ACCESS,
        "memory_key": DECISION_KEY,
        audit_label.FIELD: [_entry(ITEM)],
    }
    assert ITEM not in subject
    assert not await _served(monkeypatch, subject, {})
    assert await _served(monkeypatch, subject, {DECISION_KEY: ITEM})
    assert json.loads(audit_label.without_labels(subject)) == {**ACCESS, "memory_key": DECISION_KEY}
    stored.clear()
    _reached(monkeypatch, admitted=False)
    await _review_rows(NotFoundError)
    assert stored == {}


class _Judged(Exception):
    """Raised by a stand-in for the history rules once a handler has admitted its caller."""


async def test_the_access_row_of_a_per_item_read_by_id_names_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when `memory.get_by_id` of a per-item decision the item's list admits leaves
    the collection's restricted-access row without the decision's key and the entry of its
    item, whether the call is then served or fails."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace, per_item_marks
    from server.transport import gates

    _reached(monkeypatch, admitted=True)

    async def namespace_for_id(org: str, memory_id: str, **kw: Any) -> None:
        return None

    async def get_by_id(memory_id: str, *, namespace: str, **kw: Any) -> Any:
        return HEAD if namespace == MIRROR else None

    async def served(org: str, namespace: str, rows: Any) -> bool:
        return True

    async def gate_row(op_name: str) -> None:
        raise _Judged

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(per_item_marks, "served", served)
    monkeypatch.setattr(handlers, "gate_row", gate_row)
    read = OPERATIONS_BY_NAME["memory.get_by_id"]
    with request_work.bind(request_work.RequestWork()):
        with pytest.raises(_Judged):
            await handlers.handle_memory_get_by_id(
                MemoryGetByIdInput(org=ORG, memory_id=DECISION_ID), to_reader=True
            )
        await gates._row_admitted(read, AUTH, None, transport="http")
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject)["memory_key"] == DECISION_KEY
    assert json.loads(subject)[audit_label.FIELD] == [_entry(ITEM)]
    assert not await _served(monkeypatch, subject, {})
    assert await _served(monkeypatch, subject, {DECISION_KEY: ITEM})


async def test_a_per_item_review_that_fails_before_its_list_admits_the_caller_lists_no_access(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review by the id of a per-item decision that fails once the collection
    was found, before the item's list admits the caller, leaves the collection's
    restricted-access row to any reader: the collection was reached only through a
    decision its readers may not read, and no item is known to judge them by."""
    _reached(monkeypatch, admitted=True, fails=True)
    await _review_rows(BackendUnavailableError)
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject)[audit_label.FIELD] == [UNREAD]
    assert not await _served(monkeypatch, subject, {DECISION_KEY: ITEM})


async def test_the_platform_access_row_of_a_per_item_review_is_judged_by_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when the `namespace.platform_access` row a platform grant's admission to the
    collection leaves carries no entry of the item of the decision reviewed, or is left for
    a review the item's list refuses: either lists to every viewer of the collection that
    an operator's call found a per-item decision there."""
    _reached(monkeypatch, admitted=True, platform=True)
    await _review_rows()
    ((namespace, subject),) = stored["namespace.platform_access"]
    assert namespace == COLLECTION
    assert json.loads(subject)[audit_label.FIELD] == [_entry(ITEM)]
    assert not await _served(monkeypatch, subject, {})
    assert await _served(monkeypatch, subject, {DECISION_KEY: ITEM})
    stored.clear()
    _reached(monkeypatch, admitted=False, platform=True)
    await _review_rows(NotFoundError)
    assert stored == {}


async def test_a_repeat_of_a_stored_answer_that_served_an_item_lists_its_access_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review repeated under its idempotency key, answered from the stored
    answer of a call that served a mirrored item, leaves the collection's restricted-access
    row to its readers: the stored answer keeps no decision key to judge an item entry by.
    A stored answer that served none leaves the row as before."""
    import server.auth.authz as authz
    from server.core.idempotency import CacheHit
    from server.core.request_work import ItemRef
    from server.transport import gates
    from server.transport.gates import Target

    async def row_in_scope(org: str, namespace: str, role: Any, *, files_row: bool) -> bool:
        assert files_row
        request_work.note_row_namespace(org, namespace)
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    target = Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    for items in ((ItemRef(MIRROR, ITEM),), ()):
        hit = CacheHit(200, {}, {}, row_namespace=COLLECTION, served_items=items)
        with request_work.bind(request_work.RequestWork()):
            assert await gates._stored_answer_admitted(REVIEW, AUTH, target, hit, transport="op")
    (_, first), (_, second) = stored["namespace.restricted_access"]
    assert json.loads(first)[audit_label.FIELD] == [UNREAD]
    assert not await _served(monkeypatch, first, {DECISION_KEY: ITEM})
    assert json.loads(second) == {**ACCESS, "transport": "op"}


async def test_the_access_row_of_another_call_by_id_is_unchanged(
    stored: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails when the restricted-access row of a call by the id of a row the collection
    holds itself carries anything new: it names the op, the transport and the token, and
    every viewer of the collection is served it."""
    from server.transport import gates

    with request_work.bind(request_work.RequestWork()):
        request_work.note_row_namespace(ORG, COLLECTION)
        await gates._row_admitted(REVIEW, AUTH, None, transport="http")
    ((namespace, subject),) = stored["namespace.restricted_access"]
    assert namespace == COLLECTION
    assert json.loads(subject) == ACCESS
    assert audit_label.FIELD not in subject


def test_a_note_of_another_namespace_drops_the_item_of_the_one_before() -> None:
    """Fails when the entry kept for the collection a per-item decision was reached through
    rides the access row of another namespace a later check noted, or outlives the answer
    that the row is not there."""
    fields = {"memory_key": DECISION_KEY, audit_label.FIELD: [_entry(ITEM)]}
    with request_work.bind(request_work.RequestWork()):
        request_work.note_row_item(fields)
        assert request_work.row_item() is None
        request_work.note_row_namespace(ORG, COLLECTION)
        request_work.note_row_item(fields)
        request_work.note_row_namespace(ORG, COLLECTION)
        assert request_work.row_item() == fields
        request_work.note_row_namespace(ORG, "other")
        assert request_work.row_item() is None
        request_work.note_row_namespace(ORG, COLLECTION)
        request_work.note_row_item(fields)
        request_work.drop_row_namespace()
        assert request_work.row_item() is None

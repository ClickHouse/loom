"""A mined decision's scope and key (`server.memory.domain.decision_scope`), the key a
decision takes beside another scope of its collection (`decision_scope_keys.recorded_key`),
who reads a per-item decision (`decision_mirror`) and the item that governs it once its own
leaves every read (`decision_governing.next_item`).

A defect these fail on: two list origins stating one decision merged under one key, a
per-item decision's key read as no decision key, a collection key that names two rows
once a widening moved a per-item decision into the collection, a collection key that
depends on what a mirror holds, a second live decision of one statement and scope once
the other store's decision at its key is gone, a per-item decision served to a caller its
item's list does not admit, and an orphaned decision read by anyone.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import per_item_scope, request_work
from server.core.errors import OverloadedError
from server.core.label_scope import ItemRef
from server.core.per_item_scope import Items, Rows
from server.knowledge.app import source_access
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.access_list import AccessList, from_json, to_json
from server.knowledge.domain.assigned_source import assigned_prefix
from server.memory.app import decision_governing, decision_mirror, decision_scope_keys
from server.memory.domain import decision_scope as scope
from server.memory.domain.decision_schema import is_decision_key
from server.memory.domain.lineage import CASCADE_ACTOR, LineageEdge, citation_prefix
from server.operations.base import Role
from server.settings import settings

COLLECTION = "eng"
MIRROR = "acl-0123456789abcdef01234567"
ITEM = "slack://T0123/C0456/1700000000.000100#source-1"
OTHER = "slack://T0123/C0456/1700000500.000100#source-1"


def test_a_per_item_key_adds_its_list_origin_to_the_decision_key() -> None:
    """Fails when two list origins stating one decision share a key, or when a per-item
    key is no decision key every read of one accepts."""
    base = scope.decision_key("Hiring", "Contractors")
    first = scope.item_key("Hiring", "Contractors", "C0456")
    second = scope.item_key("Hiring", "Contractors", "C0789")
    assert first.startswith(f"{base}~") and second.startswith(f"{base}~")
    assert first != second
    assert first == scope.item_key("hiring", " contractors ", "C0456")
    assert all(is_decision_key(k) for k in (base, first, second))
    assert not is_decision_key(f"{base}~C0456")


def test_a_disambiguated_key_names_its_scope() -> None:
    """Fails when a collection decision and a per-item one of a key held by the other
    store take the same disambiguated key, or one no read accepts."""
    key = scope.decision_key("Hiring", "Contractors")
    wide = scope.scope_of(COLLECTION)
    item = scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
    assert scope.disambiguated(key, wide) != scope.disambiguated(key, item)
    assert scope.disambiguated(key, wide) == scope.disambiguated(key, scope.scope_of(COLLECTION))
    assert is_decision_key(scope.disambiguated(key, wide))
    held = scope.item_key("Hiring", "Contractors", "C0456")
    assert is_decision_key(scope.disambiguated(held, item))


def test_a_collection_document_s_scope_is_its_namespace() -> None:
    wide = scope.scope_of(COLLECTION)
    assert (wide.namespace, wide.store, wide.value, wide.per_item) == (
        COLLECTION,
        COLLECTION,
        "",
        False,
    )
    assert wide.key("Hiring", "Contractors") == scope.decision_key("Hiring", "Contractors")


def test_a_per_item_document_s_scope_is_its_list_origin_else_its_own_address() -> None:
    """Fails when an item whose stored list names an origin is not scoped by it, or one
    whose list names none merges with any other item."""
    stored = to_json(AccessList(emails=("ann@example.com",), origin="C0456"))
    by_origin = scope.item_scope(COLLECTION, MIRROR, from_json(stored).origin, ITEM)
    assert (by_origin.namespace, by_origin.store, by_origin.value) == (COLLECTION, MIRROR, "C0456")
    assert by_origin.per_item
    assert by_origin.key("Hiring", "Contractors") == scope.item_key(
        "Hiring", "Contractors", "C0456"
    )
    own = to_json(AccessList(emails=("ann@example.com",)))
    by_address = scope.item_scope(COLLECTION, MIRROR, from_json(own).origin, ITEM)
    assert by_address.value == ITEM


def test_a_key_under_a_list_origin_is_derived_for_any_text() -> None:
    """Fails when a key under a list origin raises for an origin that holds half of a
    surrogate pair, as a stored list can; gives it the key of another origin (the origin
    without the half, with `?` or the replacement character in its place, or with the
    other half); or changes the key of any other origin, which the decisions stored
    under it keep."""
    key = scope.decision_key("Hiring", "Contractors")
    stored = to_json(AccessList(emails=("ann@example.com",), origin="linear://acme/team/a\ud800b"))
    half = from_json(stored).origin
    assert half == "linear://acme/team/a\ud800b"
    item = scope.item_scope(COLLECTION, MIRROR, half, ITEM)
    own = item.key("Hiring", "Contractors")
    assert own == scope.under_origin(key, half) and is_decision_key(own)
    others = [f"linear://acme/team/a{c}b" for c in ("", "?", "\ufffd", "\udc00")]
    assert own not in {scope.under_origin(key, other) for other in others}
    assert is_decision_key(scope.after_key(key, half))
    assert is_decision_key(scope.disambiguated(key, item))
    plain = scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
    assert (
        plain.key("Hiring", "Contractors") == f"{key}~{hashlib.sha256(b'C0456').hexdigest()[:16]}"
    )
    named = hashlib.sha256(f"{COLLECTION}\nC0456".encode()).hexdigest()[:8]
    assert scope.disambiguated(key, plain) == f"{key}~s{named}"


def test_a_stored_record_names_its_scope() -> None:
    assert scope.scope_value({"scope": "C0456"}) == "C0456"
    assert scope.scope_value({"scope": None}) == scope.scope_value({}) == ""


# ---- the key a new decision takes ---------------------------------------------------------


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The scope gate, every mirror the collection has had and the keys each store
    holds."""
    world: dict[str, Any] = {
        "ready": True,
        "mirrors": [MIRROR],
        "held": set(),
        "reads": [],
        "batches": [],
    }

    async def ready() -> bool:
        return bool(world["ready"])

    async def every_mirror(org: str, namespace: str) -> list[str]:
        assert namespace == COLLECTION
        world["registry"] = world.get("registry", 0) + 1
        return list(world["mirrors"])

    async def active_record(org: str, namespace: str, schema: str, key: str, **_: Any) -> Any:
        world["reads"].append((namespace, key))
        return object() if (namespace, key) in world["held"] else None

    async def scoped_record_rows(
        org: str, refs: Any, *, for_write: bool = False
    ) -> list[dict[str, Any]]:
        # Whatever the request may read, as `active_record` reads a key.
        assert for_write
        world["batches"].append({(ns, key) for ns, _schema, key in refs})
        return [{"memory_key": key} for ns, _schema, key in refs if (ns, key) in world["held"]]

    monkeypatch.setattr(decision_scope_keys.decision_gates, "scope_ready", ready)
    monkeypatch.setattr(decision_scope_keys.mirrors, "every_mirror", every_mirror)
    monkeypatch.setattr(decision_scope_keys, "active_record", active_record)
    monkeypatch.setattr(decision_scope_keys, "scoped_record_rows", scoped_record_rows)
    return world


def _free(key: str, at: scope.Scope) -> str:
    """The key `recorded_key` answers for a new decision: none stands under it."""
    found, record = _recorded(key, at)
    assert record is None
    return found


def _recorded(key: str, at: scope.Scope) -> tuple[str, Any]:
    return asyncio.run(decision_scope_keys.recorded_key("acme", key, at))


def test_a_new_collection_decision_keeps_its_key_whatever_a_mirror_holds(
    stores: dict[str, Any],
) -> None:
    """Fails when the key of a new decision of the whole collection depends on what a
    mirror holds: `decision.record` answers the key, so a writer the mirror's item lists
    refuse would learn that the mirror holds a decision of the same category and
    scenario. Only the collection's own disambiguated key is read, where an earlier build
    recorded a decision while a mirror held the plain key; no mirror key is read."""
    key = scope.decision_key("Hiring", "Contractors")
    wide = scope.scope_of(COLLECTION)
    stores["held"].add((MIRROR, key))
    assert _free(key, wide) == key
    assert stores["reads"] == [(COLLECTION, scope.disambiguated(key, wide))]
    assert stores["batches"] == []


def test_a_new_per_item_decision_keeps_its_key_unless_the_collection_holds_it(
    stores: dict[str, Any],
) -> None:
    item = scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
    key = item.key("Hiring", "Contractors")
    assert _free(key, item) == key
    stores["held"].add((COLLECTION, key))
    assert _free(key, item) == scope.disambiguated(key, item)


@pytest.mark.parametrize("per_item", [False, True])
def test_a_decision_at_its_disambiguated_key_is_revised_there_once_the_key_is_free(
    stores: dict[str, Any], per_item: bool
) -> None:
    """Fails when a decision recorded at its disambiguated key gets a second live decision
    at the plain key, or when that decision's record is not the one a record revises: a
    per-item one recorded there while the collection held its key, once the collection's
    decision is retired or moved, and one of the whole collection an earlier build
    recorded there while a mirror held the plain key."""
    at = (
        scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
        if per_item
        else scope.scope_of(COLLECTION)
    )
    key = at.key("Hiring", "Contractors")
    moved = scope.disambiguated(key, at)
    if per_item:
        stores["held"].add((COLLECTION, key))
        assert _free(key, at) == moved
    stores["held"] = {(at.store, moved)}
    found, record = _recorded(key, at)
    assert found == moved and record is not None


def test_no_key_is_read_before_the_gate_or_in_a_collection_that_never_had_a_mirror(
    stores: dict[str, Any],
) -> None:
    """Fails when a key or the mirror registry is read before every live server reads a
    scoped key, or a key is read for a decision of a collection that never had a mirror,
    which no build recorded at a disambiguated key. A mirror since written `deleted`
    still counts (`every_mirror`): a decision recorded beside it may stand at its
    disambiguated key. A per-item decision reads no registry."""
    item = scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
    wide = scope.scope_of(COLLECTION)
    key = item.key("Hiring", "Contractors")
    stores["held"].add((COLLECTION, key))
    stores["ready"] = False
    assert _free(key, item) == key and _free(key, wide) == key
    assert stores["reads"] == [] and "registry" not in stores
    stores["ready"], stores["mirrors"] = True, []
    assert _free(key, wide) == key
    assert stores["reads"] == [] and stores["registry"] == 1
    assert asyncio.run(decision_scope_keys.may_be_disambiguated("acme", item))
    assert stores["registry"] == 1


@pytest.mark.parametrize("per_item", [False, True])
def test_a_decision_standing_at_its_disambiguated_key_is_found_only_while_its_key_is_free(
    stores: dict[str, Any], per_item: bool
) -> None:
    """Fails when the extractor misses a decision of its scope at the disambiguated key
    while the plain key holds none (it would record over it blind), finds it while the
    plain key holds one (a record revises that one), reads the keys in more than one
    statement or in another store, or reads any key before the gate or for no key."""
    at = (
        scope.item_scope(COLLECTION, MIRROR, "C0456", ITEM)
        if per_item
        else scope.scope_of(COLLECTION)
    )
    key, other = at.key("Hiring", "Contractors"), at.key("Hiring", "Interns")
    moved = scope.disambiguated(key, at)

    def revised(keys: list[str]) -> set[str]:
        return asyncio.run(decision_scope_keys.revised_keys("acme", keys, at))

    assert revised([key, other]) == set()
    both = {key, other, moved, scope.disambiguated(other, at)}
    assert stores["batches"] == [{(at.store, k) for k in both}]
    stores["held"] = {(at.store, moved)}
    assert revised([key, other]) == {moved}
    stores["held"].add((at.store, key))
    assert revised([key, other]) == set()
    assert len(stores["batches"]) == 3 and stores["reads"] == []
    stores["batches"] = []
    assert revised([]) == set() and stores["batches"] == []
    stores["ready"] = False
    assert revised([key, other]) == set() and stores["batches"] == []


# ---- who reads a per-item decision --------------------------------------------------------


def test_the_governing_item_is_a_per_item_record_s_origin_item() -> None:
    assert decision_mirror.governing_item({"scope": "C0456", "origin_item": ITEM}) == ITEM
    # An orphaned decision and one of the whole namespace are read through no item.
    assert decision_mirror.governing_item({"scope": "C0456", "origin_item": ""}) == ""
    assert decision_mirror.governing_item({"origin_item": ITEM}) == ""


def test_a_citation_names_the_collection_and_only_the_governing_item() -> None:
    """Fails when a served citation names the mirror, or cites a document the caller was
    not checked for."""
    cited = f"{citation_prefix(MIRROR, ITEM)}Storage"
    served = decision_mirror.served_citation(cited, MIRROR, COLLECTION, ITEM)
    assert served == f"{citation_prefix(COLLECTION, ITEM.rpartition('#')[0])}Storage"
    assert MIRROR not in served
    other = f"{citation_prefix(MIRROR, OTHER)}Storage"
    assert decision_mirror.served_citation(other, MIRROR, COLLECTION, ITEM) == ""
    assert decision_mirror.served_citation(cited, MIRROR, COLLECTION, "") == ""


KEYS = [f"decision:{c * 16}~{'1' * 16}" for c in "abcdefgh"]


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The mirror's active records (key -> governing item), the collection's per-item read
    plan: whether it serves copies, the copies the caller's list admits and whether its
    read fails, as the real reads answer."""
    world: dict[str, Any] = {
        "items": {KEYS[0]: ITEM, KEYS[1]: OTHER, KEYS[2]: ""},
        "holds": True,
        "marked": True,
        "open": {ITEM},
        "failed": False,
        "asked": [],
        "read": [],
        "prepared": 0,
    }

    async def records(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        assert namespace == MIRROR
        world["read"].append(keys)
        return [
            SimpleNamespace(
                memory_key=k,
                record_json=json.dumps({"scope": "C0456", "origin_item": world["items"][k]}),
            )
            for k in keys
            if k in world["items"]
        ]

    async def holds(org: str, namespace: str, **_: Any) -> bool:
        assert namespace == MIRROR
        return bool(world["holds"])

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        world["prepared"] += 1
        return SimpleNamespace(marked=world["marked"], failed=False, unread=False)

    async def admitted_copies(p: Any, namespace: str, copies: list[tuple[str, str]]) -> list[Any]:
        world["asked"].append((namespace, copies))
        if world["failed"]:
            p.failed = True
            return []
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": uri})
            for m, uri in copies
            if uri in world["open"]
        ]

    monkeypatch.setattr(decision_mirror, "active_decision_records", records)
    monkeypatch.setattr(decision_mirror, "any_decision_record", holds)
    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    return world


def _admission() -> decision_mirror.Admission:
    return decision_mirror.Admission("acme", COLLECTION, MIRROR)


def test_a_per_item_decision_is_admitted_only_through_its_item_s_list(
    plan: dict[str, Any],
) -> None:
    """Fails when a decision is served though its governing item's list refuses the
    caller, or an orphaned one is served to anyone."""
    admission = _admission()
    assert asyncio.run(admission.admit(KEYS[:3])) == {KEYS[0]}
    assert plan["asked"] == [(COLLECTION, sorted([(MIRROR, ITEM), (MIRROR, OTHER)]))]
    assert admission.item(KEYS[0]) == ITEM and admission.item(KEYS[2]) == ""
    assert [r.memory_key for r in admission.records(KEYS)] == KEYS[:2]


@pytest.mark.parametrize("why", ["unmarked", "failed"])
def test_a_plan_that_serves_no_copy_or_fails_admits_none(plan: dict[str, Any], why: str) -> None:
    """Fails when a plan that serves no mirrored copy, as under an audience or a request of
    no per-item scope, or a failed read admits a decision."""
    plan["marked"] = why != "unmarked"
    plan["failed"] = why == "failed"
    assert asyncio.run(_admission().admit(KEYS[:3])) == set()


def test_a_service_token_s_read_opens_as_no_person_s(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a service token's read of a collection with an active per-item source is
    planned other than as any caller's: its plan must open, so the mirror is ranked for
    it, and be prepared for no person, so only a list open to anyone, or a bot's mappings,
    admits one of its decisions."""
    prepared: list[str] = []

    async def authorized(*_: Any) -> None:
        return None

    async def active(*_: Any, **__: Any) -> list[dict[str, str]]:
        return [{"namespace": COLLECTION, "source_id": "source-1"}]

    async def no_bot(*_: Any) -> None:
        return None

    async def bind(plan: Any, sources: Any, reader_subject: str) -> None:
        prepared.append(reader_subject)

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(source_access, "check_authorized", authorized)
    monkeypatch.setattr(source_access.store, "active_sources", active)
    monkeypatch.setattr(source_access, "bot_reader", no_bot)
    monkeypatch.setattr(source_access, "_prepare", bind)
    token = AuthInfo(
        subject="sa:ci",
        org="acme",
        namespaces=(COLLECTION,),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )

    async def opens() -> bool:
        current_auth_var.set(token)
        request_work.begin()
        per_item_scope.bind(per_item_scope.PerItemScope(Items.ADMITTED, Rows.ADMITTED))
        return await _admission().opens()

    assert asyncio.run(opens()) is True
    assert prepared == [""]


def test_a_read_prepares_its_plan_whatever_its_ranking_found(plan: dict[str, Any]) -> None:
    """Fails when only a read whose ranking found a per-item decision prepares the plan,
    which marks the answer: the mark would tell a caller no list admits that one matched."""
    assert asyncio.run(_admission().admit([])) == set()
    assert asyncio.run(_admission().admit([KEYS[2], KEYS[3]])) == set()
    assert plan["asked"] == [] and plan["prepared"] == 2


def test_a_read_judges_each_key_once_and_a_later_failure_admits_none(
    plan: dict[str, Any],
) -> None:
    """Fails when a key is read or checked twice in one read, when the plan is prepared
    per check, or when a failed later check leaves an earlier admission served."""
    plan["items"] |= {KEYS[3]: OTHER}

    async def rounds() -> tuple[set[str], set[str]]:
        admission = _admission()
        first = await admission.admit(KEYS[:2])
        plan["failed"] = True
        return first, await admission.admit(KEYS[:4])

    assert asyncio.run(rounds()) == ({KEYS[0]}, set())
    assert plan["read"] == [KEYS[:2], KEYS[2:4]] and plan["prepared"] == 1


def _ranked(keys: list[str], calls: list[int]) -> Any:
    async def rank(pool: int) -> list[Any]:
        calls.append(pool)
        return [SimpleNamespace(memory_key=k) for k in keys[:pool]]

    return rank


def test_decisions_the_caller_may_not_read_never_crowd_out_an_admitted_one(
    plan: dict[str, Any],
) -> None:
    """Fails when the read's limit is applied before admission: the one admitted decision
    ranks below more refused ones than the read keeps."""
    plan["items"] = {k: OTHER for k in KEYS[:6]} | {KEYS[6]: ITEM}
    calls: list[int] = []
    hits = asyncio.run(decision_mirror.first_admitted(_admission(), _ranked(KEYS, calls), 1))
    assert [h.memory_key for h in hits] == [KEYS[6]]
    assert calls == [1, 4, 16]


@pytest.mark.parametrize("why", ["unmarked", "failed"])
def test_a_read_that_admits_none_stops_reading_the_mirror(plan: dict[str, Any], why: str) -> None:
    """Fails when a read whose plan serves no copy reads the mirror's ranking or records,
    or one whose check failed widens the ranking."""
    plan["marked"] = why != "unmarked"
    plan["failed"] = why == "failed"
    calls: list[int] = []
    hits = asyncio.run(decision_mirror.first_admitted(_admission(), _ranked(KEYS, calls), 1))
    assert hits == []
    assert calls == ([] if why == "unmarked" else [1])
    assert plan["read"] == ([] if why == "unmarked" else [KEYS[:1]])


def test_a_mirror_holding_no_decision_is_never_ranked_once_its_plan_is_prepared(
    plan: dict[str, Any],
) -> None:
    """Fails when a mirror no decision was mined into is ranked, or when its probe runs
    before the plan, whose `mirrored` mark would then tell a caller whether it holds one."""
    plan["holds"] = False
    calls: list[int] = []
    hits = asyncio.run(decision_mirror.first_admitted(_admission(), _ranked(KEYS, calls), 1))
    assert hits == [] and calls == [] and plan["read"] == []
    assert plan["prepared"] == 1


def test_the_mirror_probe_reads_the_authority_s_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the probe of whether a mirror holds a decision reads ClickHouse under the
    Postgres authority or Postgres under ClickHouse's, or reads another scope or schema.
    Its ClickHouse statement is checked in the analyzer corpus."""
    from server.core import pg
    from server.memory.store import pg_records
    from server.memory.store import records as records_store

    sent: list[tuple[str, Any]] = []

    class Client:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(("clickhouse", sorted(params.values())))
            return []

    async def any_head(org: str, namespace: str, schema_name: str) -> bool:
        sent.append(("postgres", [org, namespace, schema_name]))
        return True

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_records, "any_head", any_head)
    assert not asyncio.run(records_store.any_decision_record("acme", MIRROR, ch=Client()))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert asyncio.run(records_store.any_decision_record("acme", MIRROR, ch=Client()))
    assert sent == [
        ("clickhouse", sorted(["acme", MIRROR, "decision"])),
        ("postgres", ["acme", MIRROR, "decision"]),
    ]


def test_the_ranking_is_not_widened_past_its_end_or_the_bound(
    plan: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    plan["items"] = {k: OTHER for k in KEYS}
    calls: list[int] = []
    asyncio.run(decision_mirror.first_admitted(_admission(), _ranked(KEYS[:3], calls), 2))
    assert calls == [2, 8]  # the second ranking came back short of its pool
    monkeypatch.setattr(decision_mirror, "POOL_MAX", 5)
    calls.clear()
    asyncio.run(decision_mirror.first_admitted(_admission(), _ranked(KEYS, calls), 2))
    assert calls == [2, 5]


@pytest.fixture
def check_plan(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The collection's per-item read plan as `admit` checks under it, for a request that
    serves per-item content: whether it binds sources, the copies the caller's list admits,
    whether its registry or evidence read failed (`unread`) or its check of the copies did
    (`failed`), whether the request can be marked, and what the check saw and marked, and
    whether each plan was prepared as private work. `own_read`: the request is the caller's
    own read under no audience (`source_access.serves_copies`)."""
    from server.core.diagnostics import codes_only

    world: dict[str, Any] = {
        "sources": True,
        "open": {ITEM},
        "unread": False,
        "failed": False,
        "bound": True,
        "asked": [],
        "checks_rows": [],
        "marks": 0,
        "private": [],
        "own_read": True,
    }

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        world["checks_rows"].append(per_item_scope.current().checks_rows)
        world["private"].append(codes_only())
        bound = {("s1", "docs"): COLLECTION} if world["sources"] else {}
        return SimpleNamespace(sources=bound, failed=False, unread=world["unread"])

    async def admitted_copies(p: Any, namespace: str, copies: list[tuple[str, str]]) -> list[Any]:
        world["asked"].append((namespace, copies))
        p.failed = world["failed"]
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": uri})
            for m, uri in copies
            if uri in world["open"]
        ]

    def mark_mirrored() -> bool:
        world["marks"] += 1
        return bool(world["bound"])

    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(decision_mirror.request_work, "mark_mirrored", mark_mirrored)
    monkeypatch.setattr(
        decision_mirror.source_access, "serves_copies", lambda names: world["own_read"]
    )
    per_item_scope.bind(SERVES)
    yield world
    per_item_scope.bind(per_item_scope.UNBOUND)


# A request that serves every per-item item and row its check admits.
SERVES = per_item_scope.PerItemScope(per_item_scope.Items.ADMITTED, per_item_scope.Rows.ADMITTED)


def _admit(records: dict[str, dict[str, Any]]) -> set[str]:
    return asyncio.run(decision_mirror.admit("acme", COLLECTION, MIRROR, records))


RECORDS = {
    "decision:aaaaaaaaaaaaaaaa~1111111111111111": {"scope": "C0456", "origin_item": ITEM},
    "decision:bbbbbbbbbbbbbbbb~1111111111111111": {"scope": "C0456", "origin_item": OTHER},
    "decision:cccccccccccccccc~1111111111111111": {"scope": "C0456", "origin_item": ""},
}
REFUSED = {"decision:bbbbbbbbbbbbbbbb~1111111111111111": {"scope": "C0456", "origin_item": OTHER}}


def test_a_per_item_check_admits_a_decision_only_through_its_item_s_list(
    check_plan: dict[str, Any],
) -> None:
    """Fails when a decision is served though its governing item's list refuses the
    caller, or an orphaned one is served to anyone."""
    assert _admit(RECORDS) == {"decision:aaaaaaaaaaaaaaaa~1111111111111111"}
    assert check_plan["asked"] == [(COLLECTION, sorted([(MIRROR, ITEM), (MIRROR, OTHER)]))]


def test_the_request_is_marked_only_once_a_decision_is_admitted(check_plan: dict[str, Any]) -> None:
    """Fails when the check marks the request as one that read a mirror for a refused
    decision, which would tell it apart from a key nobody holds (the MCP answer's
    `mirrored` flag, the store parts of `Server-Timing`), or does not mark it for an
    admitted one."""
    assert _admit(REFUSED) == set()
    assert (check_plan["marks"], check_plan["checks_rows"]) == (0, [True])
    assert _admit(RECORDS) == {"decision:aaaaaaaaaaaaaaaa~1111111111111111"}
    assert check_plan["marks"] == 1


def test_each_decision_a_check_serves_is_noted_as_a_read_of_its_item(
    check_plan: dict[str, Any],
) -> None:
    """Fails when a decision a check admits for a read that serves it leaves the run's
    record without its governing item, so what the reader writes from it reaches readers
    that item's list does not admit, or when a refused decision is noted."""
    with request_work.collect_served() as served:
        assert _admit(REFUSED) == set()
        assert served.items == set()
        assert _admit(RECORDS) == {"decision:aaaaaaaaaaaaaaaa~1111111111111111"}
    assert served.items == {ItemRef(MIRROR, ITEM)}


def test_a_request_that_cannot_be_marked_is_admitted_none(check_plan: dict[str, Any]) -> None:
    """Fails when a decision is served where no answer can carry the mark: an unbound
    direct helper serves no mirror."""
    check_plan["bound"] = False
    assert _admit(RECORDS) == set()


@pytest.mark.parametrize("why", ["no_source", "unread", "failed", "serves_none", "audience"])
def test_a_per_item_check_under_a_plan_that_serves_no_copy_or_fails_admits_none(
    check_plan: dict[str, Any], why: str
) -> None:
    """Fails when a plan that binds no source, a request of no per-item scope, a read
    other than the caller's own under no audience (a bot's under a group audience, served
    copies through its bindings) or a failed read admits a decision."""
    check_plan["sources"] = why != "no_source"
    check_plan["unread"] = why == "unread"
    check_plan["failed"] = why == "failed"
    check_plan["own_read"] = why != "audience"
    if why == "serves_none":
        per_item_scope.bind(per_item_scope.UNBOUND)
    assert _admit(RECORDS) == set()
    assert check_plan["marks"] == 0
    assert check_plan["checks_rows"] == ([] if why in {"serves_none", "audience"} else [True])


def test_no_plan_is_read_for_no_per_item_record(check_plan: dict[str, Any]) -> None:
    assert _admit({"decision:dddddddddddddddd": {"origin_item": ITEM}}) == set()
    assert check_plan["asked"] == []


@pytest.mark.parametrize("why", ["binds", "no_source", "serves_none", "audience"])
def test_a_leg_reads_the_mirror_only_under_a_plan_that_binds_a_source(
    check_plan: dict[str, Any], monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when a listing's leg reads the mirror for a caller whose plan binds no source,
    a request of no per-item scope or one under an audience, which is admitted to none, so
    a full read would cut its page by rows it never sees; or when a leg reads past its
    bound, or checks a row of no decision or one past the leg."""
    check_plan["sources"] = why != "no_source"
    check_plan["own_read"] = why != "audience"
    if why == "serves_none":
        per_item_scope.bind(per_item_scope.UNBOUND)

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], **_: Any
    ) -> list[Any]:
        assert namespace == MIRROR
        return [SimpleNamespace(memory_key=k, record_json=json.dumps(RECORDS[k])) for k in keys]

    reads: list[int] = []
    # Three decisions, a row of no decision, then one past the leg of a listing of 2.
    rows = [*RECORDS, "", "decision:dddddddddddddddd~1111111111111111"]

    async def read(n: int) -> list[str]:
        reads.append(n)
        return rows[:n]

    monkeypatch.setattr(decision_mirror, "active_decision_records", active_decision_records)
    leg = asyncio.run(decision_mirror.read_leg("acme", COLLECTION, MIRROR, 2, read, str))
    if why != "binds":
        assert (leg, reads, check_plan["asked"]) == (decision_mirror.Leg(), [], [])
        return
    assert (reads, list(leg.rows), leg.full) == ([5], rows[:4], True)
    assert leg.admitted == {"decision:aaaaaaaaaaaaaaaa~1111111111111111"}
    assert check_plan["asked"] == [(COLLECTION, sorted([(MIRROR, ITEM), (MIRROR, OTHER)]))]


def test_every_read_a_per_item_check_makes_is_private_work(
    check_plan: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the plan, a leg's rows or the records a per-item check reads, by key or
    in a leg, is counted in the request's statements and bytes (`Server-Timing`) rather
    than run as private work: a caller refused every decision could tell from them whether
    decisions match its read, and an unknown key from a refused one."""
    from server.core.diagnostics import codes_only

    private: list[bool] = []

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], **_: Any
    ) -> list[Any]:
        private.append(codes_only())
        return [SimpleNamespace(memory_key=k, record_json=json.dumps(REFUSED[k])) for k in keys]

    async def read(n: int) -> list[str]:
        private.append(codes_only())
        return list(REFUSED)[:n]

    monkeypatch.setattr(decision_mirror, "active_decision_records", active_decision_records)
    keys = list(REFUSED)
    assert asyncio.run(decision_mirror.admitted_keys("acme", COLLECTION, MIRROR, keys)) == set()
    leg = asyncio.run(decision_mirror.read_leg("acme", COLLECTION, MIRROR, 2, read, str))
    assert leg.admitted == frozenset() and check_plan["marks"] == 0
    assert private == [True, True, True] and check_plan["private"] == [True, True]
    assert not codes_only()


@pytest.mark.parametrize("where", ["unread", "failed"])
def test_a_leg_under_a_plan_whose_read_failed_fails(
    check_plan: dict[str, Any], monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a listing's leg answers a plan whose read failed, before its check
    (`unread`, with no row read) or during it (`failed`), as one that admits nothing: a
    list that folds would serve its page without the decisions, and one that counts would
    state an exact count it never took."""
    from server.core.errors import BackendUnavailableError

    check_plan[where] = True

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], **_: Any
    ) -> list[Any]:
        return [SimpleNamespace(memory_key=k, record_json=json.dumps(RECORDS[k])) for k in keys]

    reads: list[int] = []

    async def read(n: int) -> list[str]:
        reads.append(n)
        return list(RECORDS)[:n]

    monkeypatch.setattr(decision_mirror, "active_decision_records", active_decision_records)
    for counting in (False, True):
        with pytest.raises(BackendUnavailableError):
            asyncio.run(
                decision_mirror.read_leg(
                    "acme", COLLECTION, MIRROR, 2, read, str, counting=counting
                )
            )
    assert reads == ([] if where == "unread" else [5, 5])
    assert check_plan["marks"] == 0


def test_a_principal_s_request_checks_each_item_once_and_a_failed_check_again(
    check_plan: dict[str, Any],
) -> None:
    """Fails when a later read of the same items by one principal of a request checks their
    lists again, when a failed check is kept, or when another principal bound in the
    request is answered from the first one's checks."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    first, both = dict(list(RECORDS.items())[:1]), dict(list(RECORDS.items())[:2])

    async def admits(subject: str, records: dict[str, dict[str, Any]]) -> set[str]:
        auth = AuthInfo(
            subject=subject,
            org="acme",
            namespaces=(COLLECTION,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
        set_current_auth(auth)
        return await decision_mirror.admit("acme", COLLECTION, MIRROR, records)

    async def run() -> list[set[str]]:
        check_plan["failed"] = True
        out = [await decision_mirror.admit("acme", COLLECTION, MIRROR, first)]
        check_plan["failed"] = False
        out.append(await decision_mirror.admit("acme", COLLECTION, MIRROR, first))
        out.append(await decision_mirror.admit("acme", COLLECTION, MIRROR, both))
        out.append(await decision_mirror.admit("acme", COLLECTION, MIRROR, both))
        out.append(await admits("bo@example.com", first))
        return out

    async def as_ana() -> list[set[str]]:
        await admits("ana@example.com", {})
        return await run()

    admitted = {"decision:aaaaaaaaaaaaaaaa~1111111111111111"}
    assert asyncio.run(as_ana()) == [set(), admitted, admitted, admitted, admitted]
    assert [copies for _, copies in check_plan["asked"]] == [
        [(MIRROR, ITEM)],
        [(MIRROR, ITEM)],
        [(MIRROR, OTHER)],
        [(MIRROR, ITEM)],
    ]


# ---- the item that governs once its own left ----------------------------------------------


def _edge(uri: str, *, said: int | None, state: str = "live", at: str = "C0456") -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=(MIRROR, "decision-mining", "-", "-", "decision:aaaaaaaaaaaaaaaa"),
        doc_namespace=MIRROR,
        source_uri=uri,
        memory_id="m",
        section="",
        doc_revision=1,
        origin="chat",
        item_type="thread",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause="",
        kept_by="",
        pass_id="p",
        said_at=None if said is None else datetime(2026, 12, said, tzinfo=UTC),
        scope=at,
    )


def test_the_newest_live_item_of_the_same_list_origin_governs() -> None:
    """Fails when an item of another list origin, a retired edge or a gone document
    governs, or an older item wins over a newer one."""
    third = "slack://T0123/C0456/1700000700.000100#source-1"
    edges = [
        _edge(ITEM, said=1),
        _edge(third, said=5),
        _edge(OTHER, said=9),
        _edge("slack://T0123/C0456/1700000900.000100#source-1", said=10, state="retired"),
        _edge("slack://T0123/C0789/1700000950.000100#source-1", said=12, at="C0789"),
    ]
    gone = {(MIRROR, ITEM)}
    assert decision_governing.next_item(edges, "C0456", lambda a: a not in gone) == OTHER
    assert decision_governing.next_item(edges, "C0456", lambda a: a[1] != OTHER) == third
    assert decision_governing.next_item([_edge(ITEM, said=1)], "C0456", lambda a: False) == ""
    # A said time beats none.
    assert (
        decision_governing.next_item(
            [_edge(ITEM, said=None), _edge(OTHER, said=1)], "C0456", lambda a: True
        )
        == OTHER
    )


def _held(key: str, item: str) -> Any:
    from server.memory.store import DecisionRecord

    record = {"category": "Hiring", "scenario": "Contractors", "scope": "C0456"}
    return DecisionRecord(
        memory_key=key,
        record_json=json.dumps(record | {"origin_item": item}),
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        proposed=False,
        record_id=f"rec-{key[-1]}",
        identity=("decision-mining", "-", "-"),
        version=7,
    )


@pytest.fixture
def handoff(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The mirror's active records, the review leases taken (a held one refuses) and the
    records rewritten."""
    world: dict[str, Any] = {
        "records": [
            _held("decision:a", ITEM),
            _held("decision:b", ITEM),
            _held("decision:c", OTHER),
        ],
        "busy": set(),
        "leased": [],
        "written": [],
        "audited": [],
    }

    async def active(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        assert namespace == MIRROR
        return [r for r in world["records"] if r.memory_key in keys]

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> Any:
        assert wait_s == 0
        if memory_id in world["busy"]:
            raise OverloadedError("busy", retry_after_s=1)
        world["leased"].append(memory_id)
        yield

    async def restamp(org: str, namespace: str, schema: str, key: str, changes: Any) -> int:
        [(record_id, change)] = changes.items()
        assert record_id == f"rec-{key[-1]}"
        world["written"].append((key, change.record_json["origin_item"], change.read_version))
        return 1

    async def emit_many(event: str, *, namespace: str, actor: str, subjects: Any, **_: Any) -> None:
        assert (event, namespace, actor) == ("decision.cascade", MIRROR, CASCADE_ACTOR)
        world["audited"].append(subjects)

    monkeypatch.setattr(decision_governing, "active_decision_records", active)
    monkeypatch.setattr(decision_governing.decision_review, "review_lease", lease)
    monkeypatch.setattr(decision_governing.record_writes, "restamp_records", restamp)
    monkeypatch.setattr(decision_governing.audit, "emit_many", emit_many)
    return world


EDGES = {
    "decision:a": [_edge(ITEM, said=1), _edge(OTHER, said=4)],
    "decision:b": [_edge(ITEM, said=1)],
    "decision:c": [_edge(OTHER, said=4)],
}
HEADS: dict[str, Any] = {
    "decision:a": SimpleNamespace(memory_id="row-a", tombstoned_at=None),
    "decision:b": SimpleNamespace(memory_id="row-b", tombstoned_at=datetime(2026, 12, 2)),
}


def _head(*, deleted: bool) -> HeadFacts:
    at = datetime(2026, 12, 3, tzinfo=UTC) if deleted else None
    return HeadFacts(3, deleted, at, "-", "d", 0, {}, ())


def _reassign(heads: dict[str, Any] = HEADS) -> int:
    # ITEM's head is deleted and OTHER's live; an item with no head is gone too.
    facts = {(MIRROR, ITEM): _head(deleted=True), (MIRROR, OTHER): _head(deleted=False)}
    return asyncio.run(
        decision_governing.reassign(
            "acme", MIRROR, list(EDGES), EDGES, heads, facts, pass_id="pass-1"
        )
    )


def _sha(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()


def test_a_gone_governing_item_is_handed_on_in_place_and_else_orphans(
    handoff: dict[str, Any],
) -> None:
    """Fails when a decision whose item left keeps it, is handed to an item of another
    list origin, is written as a new version or outside its review lease (a tombstoned
    row's included), when one whose item lives is rewritten, or when a handoff leaves no
    hash-only audit row naming both items, in one insert."""
    assert _reassign() == 2
    assert handoff["written"] == [("decision:a", OTHER, 7), ("decision:b", "", 7)]
    assert handoff["leased"] == ["row-a", "row-b"]
    common = {"from_address_sha256": _sha(ITEM), "pass_id": "pass-1"}
    assert handoff["audited"] == [
        [
            common
            | {
                "memory_key": "decision:a",
                "memory_id": "row-a",
                "record_id": "rec-a",
                "action": "handed_off",
                "to_address_sha256": _sha(OTHER),
            },
            common
            | {
                "memory_key": "decision:b",
                "memory_id": "row-b",
                "record_id": "rec-b",
                "action": "orphaned",
                "to_address_sha256": "",
            },
        ]
    ]
    assert ITEM not in json.dumps(handoff["audited"])


def test_a_held_review_lease_leaves_the_key_for_the_next_pass(handoff: dict[str, Any]) -> None:
    handoff["busy"].add("row-a")
    assert _reassign() == 1
    assert handoff["written"] == [("decision:b", "", 7)]
    assert [[s["memory_key"] for s in batch] for batch in handoff["audited"]] == [["decision:b"]]


def test_a_failed_handoff_still_audits_those_that_landed(
    handoff: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rewrite that raises leaves an earlier landed handoff unaudited."""

    async def restamp(org: str, namespace: str, schema: str, key: str, changes: Any) -> int:
        if key == "decision:b":
            raise RuntimeError("insert failed")
        return 1

    monkeypatch.setattr(decision_governing.record_writes, "restamp_records", restamp)
    with pytest.raises(RuntimeError):
        _reassign()
    assert [[s["memory_key"] for s in batch] for batch in handoff["audited"]] == [["decision:a"]]


def test_a_worker_s_gone_copy_is_handed_on_by_its_own_head(handoff: dict[str, Any]) -> None:
    """Fails when a mirrored worker assignment's copy, at an address the cascade reads live
    whatever its head, keeps governing once its head is deleted: the decision would be
    served to nobody while a live copy of its list origin admits readers."""
    sid = "0f1e2d3c-0000-4000-8000-00000000a001"
    gone, sibling = (f"{assigned_prefix(sid)}{n}#{sid}" for n in ("item-1", "item-2"))
    handoff["records"] = [_held("decision:a", gone)]
    facts = {(MIRROR, gone): _head(deleted=True), (MIRROR, sibling): _head(deleted=False)}
    edges = {"decision:a": [_edge(gone, said=1), _edge(sibling, said=4)]}
    moved = asyncio.run(
        decision_governing.reassign(
            "acme", MIRROR, ["decision:a"], edges, HEADS, facts, pass_id="pass-1"
        )
    )
    assert (moved, handoff["written"]) == (1, [("decision:a", sibling, 7)])

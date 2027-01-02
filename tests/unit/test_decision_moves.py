"""A mined decision moved between the two stores of their collection
(`server/memory/app/decision_moves.py`): which decisions a source's switch counts, retires
and moves, the order a move writes in under the decision's review lease (the target whole
before the source's purge, the memory id, key and stored versions kept), what refuses or
stops a move before the source is purged and how a copy it began is removed then, a
repeat that runs only the steps left, the budget a widening starts work in, and the copy
statements: each filtered in an inner query and checked against its count."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import control_state, rmt_carry
from server.core.errors import OverloadedError
from server.core.naming import shadow_of
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision, decision_lineage, decision_moves, decision_purge, records
from server.memory.domain.change_requests import AskLabel
from server.memory.domain.decision_lineage_links import ScopeLink, merged
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_VALUE
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import (
    AUTHOR_UNREAD,
    EXTRACTOR_AGENT,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
    RESTORED,
    SUPPORTING_STATES,
    LineageEdge,
)
from server.memory.domain.redaction_lineage import REDACTED_VALUE, RecordStamp, statement_hashes
from server.memory.store import decision_moves as move_store
from server.memory.store.redaction import Version
from server.observability import audit
from tests.unit._audit_served import served_with_and_without
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

ORG = "acme"
MIRROR = "acl-0123456789abcdef01234567"
COLLECTION = "docs"
SOURCE = "notes"
SOURCE_ID = "33333333-3333-4333-8333-333333333333"
# An earlier source of the same name, removed: its copies stay in the mirror under its id.
EARLIER_ID = "55555555-5555-4555-8555-555555555555"
# The source's documents in the mirror, as a widening reads them.
DOCS = decision_moves._docs(MIRROR, SOURCE, SOURCE_ID)
ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "44444444-4444-4444-8444-444444444444"
# The decision's key held another memory id before: its versions copy with the decision's.
EARLIER_INCARNATION = "66666666-6666-4666-8666-666666666666"
KEY = "decision:0123456789abcdef~0123456789abcdef"
# The decision's records: the head's and a superseded one.
_RID = "22222222-2222-4222-8222-222222222222"
_OLD = "33333333-3333-4333-8333-333333333333"
OTHER_KEY = "decision:fedcba9876543210~0123456789abcdef"
LINK = ScopeLink("restates", "decision:docs/decision:fedcba9876543210")
FOREVER = float("inf")
# The stamp a move draws before its copy, and the versions of a change request filed
# before it and of one filed after the copy.
STAMP, BEFORE, AFTER = 100, 10, 200
# The stamp a carry draws before its copy, which raises the key's once the carry lands.
RAISED = 300
# The versions of a request filed between the move's stamp and its copy of the change
# requests, and of one filed between a carry's stamp and its copy.
BETWEEN, DURING = 120, 350
# The copies the world fixture stands in for, for a test that runs one of them.
_COPY_RECORDS = records.copy_records
_RECORDS_HELD = records.records_held
_COPY_ROWS = move_store.copy_rows
_SUGGESTED_INPUTS = move_store.suggested_inputs


def _row(key: str = KEY, **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org=ORG,
        namespace=MIRROR,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=ID,
        version=42,
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha-now",
        value="Decided.",
        tags=["decision"],
        source_trace="",
        expire_reason="",
    )
    return SimpleNamespace(**(base | over))


# The record JSON of the decision's head and of an earlier version, and the content hash of
# the memory row written from each (`redaction_lineage.statement_hashes`), by which a
# redaction pairs a record with its version; the content hash of the key's first version.
_NOW_JSON = '{"outcome": "x", "scope": "ch-1", "origin_item": "page-1"}'
_EARLIER_JSON = '{"outcome": "w", "scope": "ch-1", "origin_item": "page-1"}'
NOW = min(statement_hashes(_NOW_JSON, SCHEMA_NAME))
EARLIER = min(statement_hashes(_EARLIER_JSON, SCHEMA_NAME))
FIRST = "f" * 64


def _document(model: str, version: int, sha: str = NOW, excerpt: str = "x") -> dict[str, Any]:
    """A search document of the key, under `model`, at `version` (that of the memory version
    it was embedded from, or one above it for a re-embedding), holding the text of content
    hash `sha`, its excerpt `excerpt`."""
    return {
        "scope": "private",
        "embedding_model": model,
        "version": version,
        "content_sha256": sha,
        "content_excerpt": excerpt,
    }


def _chunk(index: int, text: str, created: datetime, *, tombstoned: datetime | None = None) -> dict:
    """A chunk of the key's long value at `index` holding `text`, created at `created` and
    tombstoned at `tombstoned`, which keeps its creation time (`set_chunks`)."""
    return {
        "chunk_index": index,
        "content_sha256": text,
        "created_at": created,
        "tombstoned_at": tombstoned,
    }


def _proposal(
    proposal_id: str, version: int, state: str = "pending", base: str = ""
) -> dict[str, Any]:
    """A proposal of the key at `version`, built on the record `base`, whose record JSON
    names a list origin."""
    record = '{"scope": "ch-1", "outcome": "x"}'
    return {
        "proposal_id": proposal_id,
        "version": version,
        "state": state,
        "record_json": record,
        "base_record_id": base,
    }


def _landed(held: list[dict[str, Any]], rows: list[dict[str, Any]], *cols: str) -> list[dict]:
    """What a store holds once `rows` land over `held`: one row a key (`cols`), the newest."""
    out = {tuple(r[c] for c in cols): r for r in held}
    for r in rows:
        k = tuple(r[c] for c in cols)
        if k not in out or out[k].get("version", 0) <= r.get("version", 0):
            out[k] = r
    return list(out.values())


def _edge(row: Any, uri: str = f"page-1#{SOURCE_ID}", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org=ORG,
        key=decision_lineage.memory_key_of(row),
        doc_namespace=MIRROR,
        source_uri=uri,
        memory_id=row.memory_id,
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name=SOURCE,
        version=7,
    )
    return LineageEdge(**(base | over))


@dataclass
class _World:
    """What the stores hold and every write the move makes, in order (`log`): the source's
    head (`head`, re-read under the lease as `head_later` when set), the target's
    (`there`), the versions and memory ids each side holds, whether the target holds the
    copy's edges, the copies that write short (`short`), the purge calls before a key is
    confirmed, at the source and at the target (`undo_confirmed_after`), the keys whose
    head a purge finds moved on its first call (`moved_first`) and whether it finds every
    head moved on a later one (`moved_later`), the keys whose link set is not sent
    (`unsent`) and the scope links each decision's set holds, by its store and key
    (`links`), whether the target's blacklist refuses the decision, and, under Postgres,
    the versions only the journal holds; whether a write of edges `deleted` finds one
    rewritten since its read (`edges_rewritten`)."""

    log: list[tuple[Any, ...]] = field(default_factory=list)
    target_edges: bool = False
    # The memory id the target's live or kept edges of the key carry, the source's.
    edge_id: str = ID
    target_versions: list[int] = field(default_factory=list)
    # The versions ClickHouse holds of the source's key.
    source_versions: list[int] = field(default_factory=lambda: [40, 41, 42])
    head: Any = field(default_factory=_row)
    head_later: Any = None
    there: Any = None
    confirmed_after: int = 0  # purge calls before a key is confirmed
    purges: int = 0
    # Whether the fence of the source's purge stays busy: each call deletes and confirms
    # nothing.
    fence_busy: bool = False
    undo_confirmed_after: int = 0  # the same, of a copy's removal at the target
    undos: int = 0
    moved_first: set[str] = field(default_factory=set)
    moved_later: bool = False
    copy_fails: BaseException | None = None
    check_fails: BaseException | None = None
    # Another decision's live edge at the target key beside the decision's own.
    other_edge: bool = False
    short: list[str] = field(default_factory=list)
    edges_short: bool = False
    unsent: set[str] = field(default_factory=set)
    links: dict[tuple[str, str], list[ScopeLink]] = field(
        default_factory=lambda: {(MIRROR, KEY): [LINK]}
    )
    blacklisted: bool = False
    pg: bool = False
    edges_rewritten: bool = False
    journal_only: list[int] = field(default_factory=list)
    records_there: bool = False
    # Whether the source's key holds a record, in any version.
    source_records: bool = True
    # The state of the target's edge of the decision that names a record, as a placement
    # pins one; '' for none, as every edge of a decision never placed.
    pinned: str = "live"
    # What each write of the target names as its key.
    written: list[tuple[str, str]] = field(default_factory=list)
    # Memory ids the source's key held before its head's.
    earlier: set[str] = field(default_factory=set)
    # Each read of records or edges: what it read, the store and the keys.
    read: list[tuple[str, str, list[str]]] = field(default_factory=list)
    # The change requests each store holds of the decision, by name, each at its version;
    # those filed in a store once the move copied the edges, as an agent files one, taking
    # no lease, at `AFTER`; the stores where a redaction deleted every request then, which
    # takes no lease either; and the label each labelled one carries.
    asks: dict[str, dict[str, int]] = field(default_factory=lambda: {MIRROR: {}, COLLECTION: {}})
    filed_after_copy: dict[str, set[str]] = field(default_factory=dict)
    redacted_after_copy: set[str] = field(default_factory=set)
    labelled: dict[str, AskLabel] = field(default_factory=dict)
    # Asks filed at the source before the move drew its stamp whose inserts still run, each
    # at the version it drew: one lands once the move waits for it (inside the fence that
    # takes every stripe under ClickHouse alone, in the wait for the namespace's content
    # sends under Postgres), else only once the copy read the requests.
    in_flight: dict[str, int] = field(default_factory=dict)
    # Asks filed at the source between the move's stamp and its copy of the requests, as
    # the copy of the other reference rows runs, and between a carry's stamp and its copy,
    # each at its version.
    filed_before_copy: dict[str, int] = field(default_factory=dict)
    filed_during_carry: dict[str, int] = field(default_factory=dict)
    # The copies of change requests that fail before one lands (`_carry_asks`), the stores
    # every carry out of which fails, and the stores where a redaction deletes every
    # request once the next carry landed.
    carries_fail: int = 0
    carries_fail_out_of: set[str] = field(default_factory=set)
    redacted_after_carry: set[str] = field(default_factory=set)
    # The requests each redaction deleted, by store; the stores where a redaction stamped
    # a version of the key, under either name; and whether the read of a store's
    # redactions fails (`store.redacted_keys`).
    asks_redacted: dict[str, set[str]] = field(default_factory=dict)
    versions_redacted: set[str] = field(default_factory=set)
    redactions_unread: bool = False
    # The versions the fence draws, in order (`decision_purge.request_stamp`), then each 100
    # above the last from `RAISED` on: the move's stamp first, then each carry's.
    drawn: list[int] = field(default_factory=lambda: [STAMP])
    last_drawn: int = 0
    # The control state, which holds each move's stamp (`_keep_stamps`).
    control: _Control = field(default_factory=lambda: _Control())
    # The search documents, chunks and proposals each store holds of the key, as their
    # copies read them and write them.
    documents: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {MIRROR: [_document("m", 42)], COLLECTION: []}
    )
    chunks: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {MIRROR: [], COLLECTION: []}
    )
    proposals: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {MIRROR: [_proposal("p-1", 42)], COLLECTION: []}
    )
    # The versions of the key the collection holds, each with its content hash and whether
    # it deletes the key or a redaction scrubbed it; the source's records, as a redaction
    # pairs them with their versions, and the collection's, as a read of both its record
    # tables finds them, the version mirror's included; the values the collection's code
    # links hold a suggestion from; and the chunks of the source head's value. No move reads
    # the collection's records that way (`records.records_held` reads the stores a purge
    # deletes first): they are there so a move that went back to reading them, the version
    # mirror with them, fails the tests of a purge stopped partway.
    target_history: list[Version] = field(default_factory=list)
    source_stamps: list[RecordStamp] = field(default_factory=list)
    target_stamps: list[RecordStamp] = field(default_factory=list)
    suggested: set[str] = field(default_factory=set)
    value_chunks: frozenset[tuple[int, str]] = frozenset()
    # What each copy of the records was told to leave out, and each copy of the keyed rows
    # which values a copied code link keeps its suggestion from (None for every one).
    dropped: list[set[str]] = field(default_factory=list)
    links_kept_from: list[set[str] | None] = field(default_factory=list)
    # The newest row of the key under the mirror's derived shadow (None for none), and the
    # author of its content (None: not read).
    apart: Any = None
    apart_author: str | None = SYNC_WORKER_ACTOR
    # The state, cause and `kept_by` of the key's one edge under the mirror beside it.
    apart_edge: tuple[str, str, str] = ("live", "", "")
    # Another edge of that row, at another page, read before it (None for none).
    apart_before: tuple[str, str, str] | None = None
    # What each purge call asked of the rows under its keys' other name: its namespaces,
    # `both_names`, `held_there` and `kept_there`, each kept key's mark.
    asked: list[tuple[list[str], bool, dict[str, int], dict[str, str]]] = field(
        default_factory=list
    )
    # Each redaction of a kept row's history there, by the key and the row's version, and
    # whether a version it was to redact is still left.
    redacted: list[tuple[str, int]] = field(default_factory=list)
    redaction_left: bool = False
    # The keys of each purge call at the mirror.
    purged: list[list[str]] = field(default_factory=list)


class _Control:
    """The control state (`control_state.ControlStore`) in memory: its keys, whether a
    write fails, and how many reads fail before one answers."""

    def __init__(self) -> None:
        self.keys: dict[str, control_state.Versioned] = {}
        self.fails = False
        self.reads_fail = 0

    async def read(self, key: str) -> control_state.Versioned | None:
        if self.reads_fail:
            self.reads_fail -= 1
            raise OverloadedError("the control state is busy")
        return self.keys.get(key)

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None
    ) -> list[control_state.Versioned]:
        return [v for k, v in sorted(self.keys.items()) if k.startswith(prefix)][:limit]

    async def create(self, key: str, body: dict[str, Any]) -> int | bool:
        if self.fails:
            raise OverloadedError("the control state is busy")
        if key in self.keys:
            return False
        self.keys[key] = control_state.Versioned(key, 1, "g", "", body)
        return 1

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        held = self.keys.get(key)
        if self.fails or held is None or (held.rev, held.gen) != (rev, gen):
            return False
        self.keys[key] = control_state.Versioned(key, rev + 1, gen, "", body)
        return True

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        held = self.keys.get(key)
        if held is not None and (held.rev, held.gen) == (rev, gen):
            del self.keys[key]
        return key not in self.keys


@pytest.fixture(autouse=True)
def control(monkeypatch: pytest.MonkeyPatch) -> _Control:
    """The control state every move of a test reads and writes its stamps in."""
    held = _Control()
    monkeypatch.setattr(control_state, "control_state", lambda ch=None: held)
    return held


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, control: _Control) -> _World:
    w = _World(control=control)
    m = decision_moves
    reads: dict[str, int] = {}

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        w.log.append(("lease", memory_id))
        try:
            yield
        finally:
            w.log.append(("released", memory_id))

    async def heads(org: str, namespace: str, keys: Any, **_: Any) -> dict[str, Any]:
        if namespace == COLLECTION:
            return {k: w.there for k in keys if w.there is not None}
        reads[namespace] = reads.get(namespace, 0) + 1
        head = w.head_later if w.head_later is not None and reads[namespace] > 1 else w.head
        if head is None:
            return {}
        return {k: SimpleNamespace(**(vars(head) | {"memory_key": k})) for k in keys}

    async def copied_keys(org: str, keys: Any, **kw: Any) -> dict[str, set[str]]:
        assert (kw["from_namespace"], kw["to_namespace"]) == (MIRROR, COLLECTION)
        return {k: {w.edge_id} for k in keys} if w.target_edges else {}

    async def held_versions(org: str, namespace: str, key: str) -> list[Any]:
        return [SimpleNamespace(status="active", record_json='{"outcome": "x"}')]

    async def check_blacklist(org: str, namespace: str, payload: Any) -> None:
        w.log.append(("blacklist", namespace, dict(payload)))
        if w.blacklisted:
            raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

    async def audit_version(
        org: str, namespace: str, subject: dict[str, Any], *, row: Any = None
    ) -> None:
        w.log.append(("audit", namespace, subject["action"], subject["memory_id"]))

    async def scope_links(org: str, namespace: str, memory_key: str) -> list[ScopeLink]:
        return list(w.links.get((namespace, memory_key), []))

    async def check_copy(org: str, memory_key: str, **kw: Any) -> None:
        if w.check_fails is not None:
            raise w.check_fails

    async def copy_records(org: str, memory_key: str, **kw: Any) -> int:
        if w.copy_fails is not None:
            raise w.copy_fails
        w.log.append(("records", memory_key, kw["from_namespace"], kw["to_namespace"]))
        w.written.append(("records", kw["to_key"]))
        w.log.append(("set_keys", dict(kw["set_keys"])))
        w.dropped.append(set(kw.get("drop", ())))
        w.records_there = True
        return 2

    async def memory_versions(org: str, namespace: str, memory_key: str, **_: Any) -> list[int]:
        return list(w.source_versions if namespace == MIRROR else w.target_versions)

    async def fetch(org: str, namespace: str, pairs: list[tuple[str, int]], **_: Any) -> list:
        return [_row(k, version=v, source_trace=f"amend:{v}") for k, v in pairs]

    async def journal(key: Any, memory_ids: list[str]) -> list[Version]:
        assert key[1:] == (MIRROR, EXTRACTOR_AGENT, "-", "-", KEY) and ID in memory_ids
        return [Version(v, "sha") for v in [40, 41, 42, *w.journal_only]]

    def build(row: Any, **over: Any) -> dict[str, Any]:
        return {
            "memory_key": row.memory_key,
            "memory_id": row.memory_id,
            "version": row.version,
            "namespace": row.namespace,
        } | over

    async def insert_versions(rows: list[dict[str, Any]], **_: Any) -> int:
        for r in rows:
            w.log.append(("version", r["namespace"], r["memory_id"], r["version"]))
            w.written.append(("version", r["memory_key"]))
            w.log.append(("kept", r["source_trace"], r["expire_reason"]))
            w.target_versions.append(r["version"])
        return len(rows)

    def held_rows(kind: str) -> Any:
        """The read of what each store holds of `kind` (`_World.documents`, ...)."""

        async def read(org: str, namespace: str, memory_key: str, **_: Any) -> list[dict]:
            held = getattr(w, kind)[namespace]
            return [{**r, "namespace": namespace, "memory_key": memory_key} for r in held]

        return read

    async def insert_documents(rows: list[dict[str, Any]], **_: Any) -> list:
        w.log.append(("documents", rows[0]["namespace"]))
        w.written.extend(("documents", r["memory_key"]) for r in rows)
        w.documents[COLLECTION] = _landed(w.documents[COLLECTION], rows, "scope", "embedding_model")
        return rows

    async def insert_chunks(_client: Any, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.memory_chunks"
        w.log.append(("chunks", rows[0]["namespace"]))
        w.chunks[COLLECTION] = _landed(w.chunks[COLLECTION], rows, "chunk_index", "content_sha256")

    async def insert_proposals(rows: list[dict[str, Any]], **_: Any) -> None:
        w.log.extend(("proposal", r["namespace"], r["record_json"]) for r in rows)
        w.written.extend(("proposal", r["memory_key"]) for r in rows)
        w.proposals[COLLECTION] = _landed(w.proposals[COLLECTION], rows, "proposal_id")

    async def copy_rows(org: str, memory_key: str, ids: Any, **kw: Any) -> list[str]:
        w.log.append(("rows", sorted(ids), kw["to_namespace"]))
        w.written.append(("rows", kw["to_key"]))
        kept = kw.get("suggested")
        w.links_kept_from.append(None if kept is None else set(kept))
        w.asks[MIRROR] |= w.filed_before_copy
        w.filed_before_copy = {}
        return list(w.short)

    def land() -> None:
        w.asks[MIRROR] |= w.in_flight
        w.in_flight = {}

    def redact(namespace: str) -> None:
        """`memory.redact` in `namespace`: a version stamped, every request deleted."""
        w.versions_redacted.add(namespace)
        w.asks_redacted.setdefault(namespace, set()).update(w.asks[namespace])
        w.asks[namespace] = {}

    def next_version() -> int:
        w.last_drawn = w.drawn.pop(0) if w.drawn else max(RAISED, w.last_drawn + 100)
        return w.last_drawn

    async def copy_edges(org: str, memory_key: str, **kw: Any) -> bool:
        w.log.append(("edges", kw["to_namespace"], kw["scope"]))
        w.written.append(("edges", kw["to_key"]))
        w.target_edges = True
        land()
        for namespace in w.redacted_after_copy:
            redact(namespace)
        for namespace, filed in w.filed_after_copy.items():
            w.asks[namespace] |= dict.fromkeys(filed, AFTER)
        return not w.edges_short

    async def copy_asks(org: str, ids: Any, **kw: Any) -> bool:
        """The move's copy of the change requests at or below its stamp (`since` None), or a
        carry's of those above the key's stamp and at or below the one it drew, logged as
        `copy` and `asks`."""
        since, until, source = kw["since"], kw["until"], kw["from_namespace"]
        kind = "copy" if since is None else "asks"
        w.log.append((kind, source, kw["to_namespace"], kw["to_key"], sorted(ids)))
        if since is not None:
            if source in w.carries_fail_out_of:
                raise OverloadedError("the store is busy")
            if w.carries_fail:
                w.carries_fail -= 1
                raise OverloadedError("the store is busy")
            w.asks[source] |= w.filed_during_carry
            w.filed_during_carry = {}
        lowest = 0 if since is None else since
        w.asks[kw["to_namespace"]] |= {
            a: v for a, v in w.asks[source].items() if lowest < v <= until
        }
        if since is not None:
            for namespace in w.redacted_after_carry:
                redact(namespace)
            w.redacted_after_carry = set()
        return True

    async def redacted_keys(org: str, namespace: str, keys: Any, **_: Any) -> set[str]:
        """Every key asked for, in a namespace a redaction stamped a version in."""
        if w.redactions_unread:
            raise OverloadedError("the store is busy")
        return set(keys) if namespace in w.versions_redacted else set()

    async def labelled_asks(org: str, namespace: str, ids: Any) -> list[AskLabel]:
        return [w.labelled[a] for a in sorted(w.asks[namespace]) if a in w.labelled]

    async def ready() -> bool:
        return True

    @dataclass(frozen=True)
    class Held:
        org: str
        namespace: str
        memory_key: str
        memory_id: str | None

        async def send(self, **kw: Any) -> list[Any]:
            add = list(kw.get("add", ()))
            w.log.append(("links", self.namespace, add))
            if self.memory_key in w.unsent:
                raise OverloadedError("the decision changed since its lease was taken")
            owner = (self.namespace, self.memory_key)
            w.links[owner] = merged(w.links.get(owner, []), add)
            return []

    def erase_links(
        namespace: str, keys: list[str], moved_to: str | None, renamed: Any = None
    ) -> None:
        """The purge's link step (`decision_lineage_links.erase_purged`): the purged
        decisions' sets erased, and each link another decision holds to one of them named
        where it moved, at the key it moved to, or dropped."""
        gone = {decision_address(namespace, k): k for k in keys}
        at = dict(renamed or {})
        to = (
            {a: decision_address(moved_to, at.get(k, k)) for a, k in gone.items()}
            if moved_to
            else {}
        )
        for k in keys:
            w.links.pop((namespace, k), None)
        for owner, held in w.links.items():
            w.links[owner] = merged(held, drop=() if to else gone.keys(), moved=to)

    def asks_held(namespace: str, keys: list[Any], kw: dict[str, Any]) -> None:
        """The purge's deletes take every change request of the keys' ids, once the store
        named to hold them (`asks_in`: the one it moves them to, or the one the decision
        whose copy it removes stays in) holds each written since the key's stamp, 0 for a
        key with none (`decision_purge.AsksLeft`)."""
        stamps = kw.get("asks_since", {})
        asks_in, since = kw.get("asks_in"), min(stamps.get(k[4], 0) for k in keys)
        held = w.asks[asks_in] if asks_in is not None else {}
        lacking = [a for a, v in w.asks[namespace].items() if v > since and held.get(a, 0) < v]
        if asks_in is not None and lacking:
            w.log.append(("asks left", namespace))
            raise decision_purge.AsksLeft({k[4]: {ID} for k in keys})
        w.asks[namespace] = {}

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        namespaces = sorted({k[0] for k in keys})
        held_there, kept_there = kw.get("held_there") or {}, kw.get("kept_there") or {}
        w.asked.append(
            (namespaces, kw.get("both_names", False), dict(held_there), dict(kept_there))
        )
        if namespaces == [COLLECTION]:
            asks_held(COLLECTION, keys, kw)
            w.undos += 1
            w.log.append(("undo", [k[4] for k in keys]))
            if w.undos <= w.undo_confirmed_after:
                return []
            # Confirmed: nothing of the copy is left, its history, edges and links included.
            w.target_versions, w.target_edges, w.records_there = [], False, False
            erase_links(COLLECTION, [k[4] for k in keys], kw["moved_to"], kw.get("renamed"))
            return list(keys)
        w.purges += 1
        w.purged.append([k[4] for k in keys])
        w.log.append(("purge", namespaces, kw["cause"], kw.get("held_at")))
        if w.fence_busy:
            return []
        if w.purges == 1 and (moved := [k[4] for k in keys if k[4] in w.moved_first]):
            raise decision_purge.HeadsMoved(moved)
        if w.moved_later and w.purges > 1:
            raise decision_purge.HeadsMoved([k[4] for k in keys])
        asks_held(MIRROR, keys, kw)
        if w.purges <= w.confirmed_after:
            return []
        erase_links(MIRROR, [k[4] for k in keys], kw["moved_to"], kw.get("renamed"))
        return list(keys)

    async def ids_of(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        if namespace == COLLECTION:
            return {k: {ID} for k in keys if w.target_versions or w.target_edges}
        return {k: {ID} | w.earlier for k in keys}

    async def edges_of(org: str, keys: list[Any], **_: Any) -> dict[Any, list[LineageEdge]]:
        if {k[0] for k in keys} == {MIRROR}:
            # The mirror's edges of a key whose row under the shadow a move judges.
            w.read.append(("edges", MIRROR, [k[4] for k in keys]))
            marks = [w.apart_edge] if w.apart_before is None else [w.apart_before, w.apart_edge]
            apart = [
                _edge(_row(), f"page-{i + 1}#{SOURCE_ID}", state=s, cause=c, kept_by=b)
                for i, (s, c, b) in enumerate(marks)
            ]
            return {k: apart for k in keys}
        assert {k[0] for k in keys} == {COLLECTION}
        w.read.append(("edges", COLLECTION, [k[4] for k in keys]))
        there = _row(namespace=COLLECTION)
        theirs = _row(namespace=COLLECTION, memory_id=OTHER_ID)
        other = [_edge(theirs, f"page-2#{SOURCE_ID}")] if w.other_edge else []
        own = [_edge(there, record_ids=(_RID,) if w.pinned == "live" else ())]
        if w.pinned not in ("", "live"):
            own.append(_edge(there, f"page-3#{SOURCE_ID}", state=w.pinned, record_ids=(_RID,)))
        return {k: [*own, *other] for k in keys if w.target_edges}

    async def record_ids(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        w.read.append(("records", namespace, list(keys)))
        if not (w.records_there if namespace == COLLECTION else w.source_records):
            return {}
        return {k: {"22222222-2222-4222-8222-222222222222"} for k in keys}

    async def no_sleep(_: float) -> None:
        return None

    async def key_versions(key: Any, memory_ids: Any) -> list[Version]:
        assert key[:2] in ((ORG, COLLECTION), (ORG, MIRROR)) and ID in memory_ids
        if key[1] == MIRROR:
            journal = w.journal_only if w.pg else []
            return [Version(v, "sha") for v in [*w.source_versions, *journal]]
        return list(w.target_history)

    async def kind_records(key: Any, schemas: Any) -> list[RecordStamp]:
        # The collection's key is read by no move; it answers so that one that read it
        # again would find the records a purge stopped partway left (`target_stamps`).
        assert key[:2] in ((ORG, MIRROR), (ORG, COLLECTION)) and list(schemas) == [SCHEMA_NAME]
        return list(w.source_stamps if key[1] == MIRROR else w.target_stamps)

    async def suggested_inputs(org: str, namespace: str, ids: Any) -> set[str]:
        assert namespace == COLLECTION
        return set(w.suggested)

    async def records_held(org: str, namespace: str, key: str, ids: Any) -> set[str]:
        # None of the records a redaction there could have taken is in the stores a purge
        # deletes first: a test of one that is runs the real read (`_RECORDS_HELD`) on the
        # `held` fixture.
        assert namespace == COLLECTION
        return set()

    def value_chunks(head: Any, rows: Any) -> frozenset[tuple[int, str]]:
        return w.value_chunks

    async def under_other_name(idents: list[Any]) -> dict[Any, Any]:
        assert {i[1] for i in idents} == {MIRROR}
        # Each key's row under the shadow carries that key.
        if w.apart is None:
            return {}
        return {i: SimpleNamespace(**{**vars(w.apart), "memory_key": i[5]}) for i in idents}

    async def authors(org: str, namespace: str, rows: list[Any]) -> dict[str, str]:
        assert namespace == MIRROR
        return {r.memory_key: w.apart_author for r in rows if w.apart_author is not None}

    async def whole_texts(org: str, key: Any, row: Any) -> Any:
        assert key == (MIRROR, EXTRACTOR_AGENT, "-", "-", KEY)
        w.redacted.append((key[4], int(row.version)))
        return decision_purge.WholeTexts({"sha-old"}, {"sha-now"}, [40, 41])

    async def stating(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
        assert set(texts) == {"sha-old"}
        assert kw == {"scrubbed": [40, 41], "scrubbed_at": key, "keeping": {"sha-now"}}
        return {3: "sha-old"}

    async def redact_there(org: str, key: Any, texts: Any, **kw: Any) -> Any:
        """The redaction of the kept row's history under the mirror's shadow, which stamps
        its versions there and, as `memory.redact` does, deletes the key's change requests
        under both names unless told to keep them."""
        assert kw["found"] == {3: "sha-old"}
        if kw.get("keep_requests"):
            w.versions_redacted.add(MIRROR)
        else:
            redact(MIRROR)
        return decision_purge.Redaction(left=w.redaction_left, refused=0)

    async def set_edge_state(edges: list[LineageEdge], **kw: Any) -> int:
        w.log.append(("edges", kw["state"], sorted({str(e.memory_id) for e in edges})))
        return len(edges) - int(w.edges_rewritten)

    @contextlib.asynccontextmanager
    async def fenced_many(names: list[str], **kw: Any) -> AsyncIterator[Any]:
        if not w.pg:  # every stripe of the namespace taken: each send holding one landed
            land()
        with rmt_carry.under_lease(time.monotonic() + 60):
            yield lambda _: None

    async def in_scope(org: str, namespaces: list[str]) -> list[Any]:
        assert namespaces in ([MIRROR], [COLLECTION])
        return ["row"] if w.in_flight and namespaces == [MIRROR] else []

    async def wait_gone(org: str, seen: list[Any], **_: Any) -> list[Any]:
        if seen:
            land()
        return []

    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m, "extractor_heads", heads)
    monkeypatch.setattr(m.store, "copied_keys", copied_keys)
    monkeypatch.setattr(m.decision_current, "held_versions", held_versions)
    monkeypatch.setattr(decision, "check_version_blacklist", check_blacklist)
    monkeypatch.setattr(m.decision_current, "audit_version", audit_version)
    monkeypatch.setattr(m.decision_lineage_links, "scope_links", scope_links)
    monkeypatch.setattr(m.decision_lineage_links, "ready", ready)
    monkeypatch.setattr(m.decision_lineage_links, "Held", Held)
    monkeypatch.setattr(m.records, "copy_records", copy_records)
    monkeypatch.setattr(m.records, "check_copy", check_copy)
    monkeypatch.setattr(m.records, "records_held", records_held)
    monkeypatch.setattr(m.store, "memory_versions", memory_versions)
    monkeypatch.setattr(m, "fetch_version_rows", fetch)
    monkeypatch.setattr(m.pg, "enabled", lambda: w.pg)
    monkeypatch.setattr(m.pg_memory, "key_versions", journal)
    monkeypatch.setattr(m, "build_memory_version_row", build)
    monkeypatch.setattr(m, "insert_memory_versions", insert_versions)
    monkeypatch.setattr(m.store, "embedding_rows", held_rows("documents"))
    monkeypatch.setattr(m.store, "chunk_rows", held_rows("chunks"))
    monkeypatch.setattr(m, "insert_embedding_rows", insert_documents)
    monkeypatch.setattr(m, "insert_content_rows", insert_chunks)
    monkeypatch.setattr(m.store, "proposal_rows", held_rows("proposals"))
    monkeypatch.setattr(m.store, "insert_proposals", insert_proposals)
    monkeypatch.setattr(m.store, "copy_rows", copy_rows)
    monkeypatch.setattr(m.store, "copy_edges", copy_edges)
    monkeypatch.setattr(m.store, "copy_change_requests", copy_asks)
    monkeypatch.setattr(m.store, "redacted_keys", redacted_keys)
    monkeypatch.setattr(m.decision_purge, "next_version", next_version)
    monkeypatch.setattr(m.decision_purge.lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(m.decision_purge.content_deliveries, "in_scope", in_scope)
    monkeypatch.setattr(m.decision_purge.content_deliveries, "wait_gone", wait_gone)
    monkeypatch.setattr(m.change_requests, "labelled_asks", labelled_asks)
    monkeypatch.setattr(m.decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(m.purge_store, "incarnations", ids_of)
    monkeypatch.setattr(m.purge_store, "record_ids", record_ids)
    monkeypatch.setattr(m.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(m.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(m.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(m, "key_versions", key_versions)
    monkeypatch.setattr(m, "kind_records", kind_records)
    monkeypatch.setattr(m.store, "suggested_inputs", suggested_inputs)
    monkeypatch.setattr(m, "_value_chunks", value_chunks)
    monkeypatch.setattr(m.decision_purge, "rows_under_other_name", under_other_name)
    monkeypatch.setattr(m, "content_authors_of", authors)
    monkeypatch.setattr(m.decision_purge, "whole_texts", whole_texts)
    monkeypatch.setattr(m.decision_purge, "stating_under_other_name", stating)
    monkeypatch.setattr(m.decision_purge, "redact_other_name", redact_there)
    return w


def _move(to_key: str = KEY) -> decision_moves.Moved:
    return asyncio.run(
        decision_moves.move(
            ORG,
            KEY,
            from_store=MIRROR,
            to_store=COLLECTION,
            to_key=to_key,
            set_keys=decision_moves.WIDENED,
        )
    )


def _names(world: _World) -> list[str]:
    return [entry[0] for entry in world.log]


def test_a_move_writes_the_target_whole_before_the_source_goes(world: _World) -> None:
    """Fails when a move writes outside the decision's review lease or releases it before
    the source's purge, skips the target's blacklist, copies the edges before any other
    row, copies the records before any other write (an older build takes records stating
    a part's versions at their times for its copy of that part, and would purge the
    collection's decision onto a move stopped after them), keeps the list origin in a
    moved record or proposal, writes a memory version under another id or version or
    without its stored trace, sends the links before the target is whole, purges the
    source before the target holds the decision or at another version than the copy
    read, or leaves no audit row once the move is done."""
    assert _move() == decision_moves.Moved(KEY, "")
    assert _names(world) == [
        "lease",
        "blacklist",
        "version",
        "kept",
        "version",
        "kept",
        "version",
        "kept",
        "documents",
        "proposal",
        "rows",
        "copy",
        "edges",
        "records",
        "set_keys",
        "links",
        "purge",
        "audit",
        "released",
    ]
    assert ("blacklist", COLLECTION, {"outcome": "x"}) in world.log
    assert ("audit", COLLECTION, "moved", ID) in world.log
    assert ("set_keys", {"scope": "", "origin_item": ""}) in world.log
    assert [e for e in world.log if e[0] == "version"] == [
        ("version", COLLECTION, ID, 40),
        ("version", COLLECTION, ID, 41),
        ("version", COLLECTION, ID, 42),
    ]
    # Each version as stored: the server's markers on its trace and expiry stay.
    assert ("kept", "amend:41", "") in world.log
    assert ("rows", [ID], COLLECTION) in world.log
    assert ("copy", MIRROR, COLLECTION, KEY, [ID]) in world.log
    # Restamped as the records are: every key of `set_keys` set, held or not.
    proposal = '{"origin_item": "", "outcome": "x", "scope": ""}'
    assert ("proposal", COLLECTION, proposal) in world.log
    assert ("edges", COLLECTION, "") in world.log
    assert ("links", COLLECTION, [LINK]) in world.log
    assert ("purge", [MIRROR], "moved", {KEY: 42}) in world.log


NEW_KEY = "decision:0123456789abcdef~fedcba9876543210"


APART = shadow_of(MIRROR)
# The tombstone a move back to the mirror's name left under its derived shadow, over the
# history of the time the decision lived there.
MOVED_BACK = {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE}


LIVE = ("live", "", "")


@pytest.mark.parametrize(
    ("there", "author", "edge", "mark"),
    [
        (None, SYNC_WORKER_ACTOR, LIVE, ""),
        (MOVED_BACK, SYNC_WORKER_ACTOR, LIVE, ""),
        ({}, SYNC_WORKER_ACTOR, LIVE, ""),
        ({"status": "rejected"}, "alice", LIVE, ""),
        ({"pinned": True}, SYNC_WORKER_ACTOR, LIVE, "pinned"),
        ({}, "alice", LIVE, "edited"),
        ({}, None, LIVE, AUTHOR_UNREAD),
        ({"pinned": True}, None, LIVE, "pinned"),
        ({}, SYNC_WORKER_ACTOR, ("kept", "", RESTORED), RESTORED),
        ({"pinned": True}, SYNC_WORKER_ACTOR, ("kept", "", RESTORED), RESTORED),
        ({}, SYNC_WORKER_ACTOR, ("deleted", MOVED_CAUSE, RESTORED), RESTORED),
        ({"pinned": True}, SYNC_WORKER_ACTOR, ("live", ORPHANED_CAUSE, ""), ""),
    ],
    ids=[
        "nothing there",
        "history under a move back's tombstone",
        "a served row no one stands behind",
        "a row in a status no verdict judges",
        "a pinned row",
        "a person's edit",
        "a row whose author was not read",
        "a pinned row whose author was not read",
        "a restored row",
        "a restored row pinned since",
        "a restore a confirm cut short left on a deleted edge",
        "a pinned row the orphaned purge marked",
    ],
)
def test_a_moves_purge_takes_the_sources_rows_under_its_derived_shadow(
    world: _World,
    there: dict[str, Any] | None,
    author: str | None,
    edge: tuple[str, str, str],
    mark: str,
) -> None:
    """A labelled write of an earlier build stored the decision under the mirror's derived
    shadow with its identity and id, and the move copies the rows under the mirror's name
    alone. Fails when the move's purge of the mirror leaves the rows under the shadow's
    name (`purge_keys`' `both_names`): their text would stay there once the key's edges
    read `deleted`, out of reach of every later erasure of the decision, which works on its
    key in the collection. Fails too when the purge is not told the version of the row
    there the move read under the decision's lease, so a pin since would go with it, or
    when it takes a served row there a person or a process stands behind (a pin, an edit,
    an author not read, which the frozen rule never guesses), which stays, as the cascade's
    delete leaves such a row, once its history there lost the decision's texts; a row in a
    status no verdict judges has no one behind it, nor does a row the orphaned purge
    marked, whatever freezes it. Fails too when a kept key is not passed with why it stays
    for the confirm to write to `kept_by` of the key's `deleted` edges (`purge_keys`'
    `kept_there`), which the lineage worker's residue pass judges the row by again: a
    restore the row's own edge records, whatever reason comes first, the reason the row
    shows, its author read or not, or `AUTHOR_UNREAD` where it shows none; or when a restore a confirm that stopped partway left
    there, its `kept` edge deleted, is not read back: the row it keeps would go at the
    next call, which no longer sees the `kept` edge."""
    if there is not None:
        world.apart = _row(namespace=APART, version=9, **there)
    world.apart_author = author
    world.apart_edge = edge
    assert _move() == decision_moves.Moved(KEY, "")
    held = {} if there is None else {KEY: 9}
    assert world.asked == [([MIRROR], True, held, {KEY: mark} if mark else {})]
    assert world.redacted == ([(KEY, 9)] if mark else [])


def test_a_moves_purge_keeps_a_row_there_a_person_restored_whichever_edge_comes_first(
    world: _World,
) -> None:
    """A person restored the decision's row under the mirror's derived shadow while one of
    its documents was gone: its edge kept for the restore comes after one kept for a
    version a person attested. Fails when the move reads the first `kept` edge alone: the
    row shows no reason, so the purge takes the row a person restored."""
    world.apart = _row(namespace=APART, version=9)
    world.apart_before = ("kept", "", "attested")
    world.apart_edge = ("kept", "", RESTORED)
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.asked == [([MIRROR], True, {KEY: 9}, {KEY: RESTORED})]
    assert world.redacted == [(KEY, 9)]


def test_a_kept_row_whose_history_still_states_the_decisions_text_holds_the_purge(
    world: _World,
) -> None:
    """A person pinned the decision's row under the mirror's derived shadow, and the
    redaction of the decision's texts from that row's history left a version (a mutation
    still running). Fails when the mirror is purged all the same: the purge takes the
    records and memory versions the redaction reads its texts from, so a later call could
    no longer find them, and the row's history would keep the decision's text out of
    reach of every later erasure. The key is left `purging` with nothing of the mirror
    deleted and the copy kept, and a later call redacts and purges it."""
    world.apart = _row(namespace=APART, version=9, pinned=True)
    world.redaction_left = True
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert world.redacted == [(KEY, 9)] and world.asked == []
    assert "undo" not in _names(world) and "audit" not in _names(world)


def test_a_kept_rows_redaction_that_fails_leaves_its_key_purging_and_the_others_move(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two decisions move together, each with a row a person pinned under the mirror's
    derived shadow, and the read of one key's texts fails. Fails when that failure stops
    the purge of the other key, whose move then ends `failed` with its copy beside a whole
    source, or when the failed key is purged: its row's history there may still state the
    decision's text. The failed key waits, `purging`, for a later call."""
    world.there = _row(namespace=COLLECTION)  # the two copies land as `_linked_pair`'s do
    world.apart = _row(namespace=APART, version=9, pinned=True)
    texts = decision_purge.whole_texts

    async def failing(org: str, key: Any, row: Any) -> Any:
        if key[4] == OTHER_KEY:
            raise RuntimeError("the read of the decision's texts failed")
        return await texts(org, key, row)

    monkeypatch.setattr(decision_purge, "whole_texts", failing)
    assert _move_keys(KEY, OTHER_KEY) == {KEY: "", OTHER_KEY: "purging"}
    assert world.purged == [[KEY]]
    assert world.redacted == [(KEY, 9)]


def test_a_finished_move_purges_the_rows_under_the_sources_shadow_too(world: _World) -> None:
    """A move whose source rows went before its purge confirmed (`_finish_gone`) finishes
    that purge. Fails when it leaves the rows under the mirror's derived shadow, or when it
    is not told the version of the row there it read."""
    world.apart = _row(namespace=APART, version=9, **MOVED_BACK)
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.records_there = True
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.asked == [([MIRROR], True, {KEY: 9}, {})]


# The redaction of a kept row's history as the purge runs it, over the fakes of its reads.
_REDACTION = {
    name: getattr(decision_purge, name)
    for name in ("whole_texts", "stating_under_other_name", "redact_other_name")
}


@pytest.mark.parametrize(
    "published", [True, False], ids=["its copy's history read", "its copy's head not read yet"]
)
def test_a_row_pinned_before_a_move_finishes_loses_the_decisions_texts_read_from_its_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    """The move judged the decision's row under the mirror's derived shadow one no one
    stands behind and purged the mirror, and the key stayed unconfirmed (a row written
    there since, a busy fence, time run out). A person then pinned that row, and a later
    widening finishes the move (`_finish_gone`), which keeps it. The mirror's records and
    memory versions are gone with its purge, so the texts the row's history loses are read
    from the copy in the collection, which holds every one the move copied. Fails when
    that call reads them from the mirror, finds none and confirms the key while version 3
    of the row's history still states the decision's text, where no later erasure of the
    decision, which works on its key in the collection, reaches it: the key is confirmed
    only once a redaction left no such version. Fails too when the copy's history is read
    as whole before it holds the copy's head version, as under the Postgres authority
    before the copy's publication reaches ClickHouse: the key waits."""
    for name, real in _REDACTION.items():
        monkeypatch.setattr(decision_purge, name, real)
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
    history = {3: "sha-old"}  # version 3 of the row's history there states the decision
    redactions: list[list[int]] = []
    copy_key = (COLLECTION, EXTRACTOR_AGENT, "-", "-", KEY)

    async def stated(org: str, key: Any) -> decision_purge.Stated:
        if key == copy_key:
            return decision_purge.Stated([frozenset({"sha-old"})], [40, 41, 42][: 2 + published])
        assert key == (MIRROR, EXTRACTOR_AGENT, "-", "-", KEY)
        return decision_purge.Stated([], [])  # the move's purge took the mirror's

    async def stating(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
        assert key == (APART, EXTRACTOR_AGENT, "-", "-", KEY)
        at = (kw["scrubbed_in"], kw.get("scrubbed_key", KEY))
        return dict(history) if "sha-old" in texts or at == copy_key[::4] else {}

    async def redact(org: str, key: Any, versions: Any, **kw: Any) -> Any:
        redactions.append(sorted(versions))
        if len(redactions) > 1:  # the first redaction's mutation ran past its call
            history.clear()
        return decision_purge._Redacted(0, 0)

    monkeypatch.setattr(decision_purge, "stated_by_key", stated)
    monkeypatch.setattr(decision_purge.store, "versions_stating", stating)
    monkeypatch.setattr(decision_purge, "_redact_versions", redact)
    world.apart, world.confirmed_after = _row(namespace=APART, version=9), 1
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert [a[:3] for a in world.asked] == [([MIRROR], True, {KEY: 9})] and redactions == []
    # The mirror's rows are gone, the copy stands in the collection, and the row is pinned.
    world.head, world.there = None, _row(namespace=COLLECTION)
    world.apart = _row(namespace=APART, version=10, pinned=True)
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert len(world.asked) == 1 and redactions == ([[3]] if published else [])
    assert _move() == decision_moves.Moved(KEY, "" if published else "purging")
    if published:
        assert redactions == [[3], [3]] and history == {}
        assert world.asked[-1] == ([MIRROR], True, {KEY: 10}, {KEY: "pinned"})
    else:
        assert redactions == [] and len(world.asked) == 1


def test_a_copys_removal_takes_the_collections_name_alone(world: _World) -> None:
    """A move that stops once its purge found the mirror's head moved removes its copy.
    Fails when that removal takes rows under the collection's derived shadow: the copy is
    written under the collection's name alone, and what the shadow holds there is no copy
    of the move's."""
    world.apart = _row(namespace=APART, version=9, **MOVED_BACK)
    world.moved_first = {KEY}
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert world.asked == [
        ([MIRROR], True, {KEY: 9}, {}),
        ([COLLECTION], False, {}, {}),
    ]


def test_a_move_under_another_key_lands_there_and_the_links_to_it_follow(
    world: _World,
) -> None:
    """Fails when a move under another key (a narrowing's keeper, at the key its part's
    list origin derives) writes a record, version, search document, proposal, keyed row,
    edge or link set of the target at the source's key, or when a link another decision
    holds to the moved one keeps the source's address, which the purge erases, or is
    dropped; or when its audit row names another key than the one it moved to."""
    audits: list[dict[str, Any]] = []

    async def audit_version(
        org: str, namespace: str, subject: dict[str, Any], *, row: Any = None
    ) -> None:
        audits.append(dict(subject))

    world.links = {
        (MIRROR, KEY): [LINK],
        (MIRROR, OTHER_KEY): [ScopeLink("restates", decision_address(MIRROR, KEY))],
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves.decision_current, "audit_version", audit_version)
        assert _move(NEW_KEY) == decision_moves.Moved(KEY, "")
    kinds = ("records", "version", "documents", "proposal", "rows", "edges")
    assert set(world.written) == {(kind, NEW_KEY) for kind in kinds}
    assert world.links == {
        (COLLECTION, NEW_KEY): [LINK],
        (MIRROR, OTHER_KEY): [ScopeLink("restates", decision_address(COLLECTION, NEW_KEY))],
    }
    assert ("purge", [MIRROR], "moved", {KEY: 42}) in world.log
    assert audits == [
        {
            "memory_key": NEW_KEY,
            "action": "moved",
            "from_namespace": MIRROR,
            "memory_id": ID,
        }
    ]


def test_a_long_values_chunks_move_under_the_session_of_the_key_they_move_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a chunk moved under another key keeps the session, parent key or
    `source_url` its old key derives, which a read of the new key's chunks by its session
    (`set_chunk_session_id`) never finds, or when a `source_url` that is no session's is
    rewritten. Every other column is kept."""
    from server.memory.domain.set_chunk_session import set_chunk_session_id

    old, new = set_chunk_session_id(KEY), set_chunk_session_id(NEW_KEY)
    held = [
        {"namespace": MIRROR, "session_id": old, "parent_memory_key": KEY, "source_url": old},
        {"namespace": MIRROR, "session_id": old, "parent_memory_key": KEY, "source_url": "u"},
    ]
    written: list[tuple[str, list[dict[str, Any]]]] = []

    async def no_documents(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def chunk_rows(org: str, namespace: str, memory_key: str, **_k: Any) -> list[Any]:
        assert (namespace, memory_key) == (MIRROR, KEY)
        return [{**r, "chunk_index": i, "content": f"part {i}"} for i, r in enumerate(held)]

    async def insert(_client: Any, table: str, rows: list[dict[str, Any]]) -> None:
        written.append((table, rows))

    m = decision_moves
    monkeypatch.setattr(m.store, "embedding_rows", no_documents)
    monkeypatch.setattr(m.store, "chunk_rows", chunk_rows)
    monkeypatch.setattr(m, "insert_content_rows", insert)
    asyncio.run(m._copy_search(ORG, KEY, from_store=MIRROR, to_store=COLLECTION, to_key=NEW_KEY))
    ((table, rows),) = written
    assert table == "loom.memory_chunks"
    assert rows == [
        {
            "namespace": COLLECTION,
            "session_id": new,
            "parent_memory_key": NEW_KEY,
            "source_url": url,
            "chunk_index": i,
            "content": f"part {i}",
        }
        for i, url in enumerate([new, "u"])
    ]


def test_a_repeat_after_a_failed_purge_copies_only_what_is_missing(world: _World) -> None:
    """Fails when a purge that raised is taken for one whose deletes never ran, which would
    remove the copy while the source may be gone, or when the move repeated after it
    inserts a version the target already holds or does not finish the purge."""
    world.target_versions, world.there = [40], _row(namespace=COLLECTION, version=40)

    async def failing(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        raise RuntimeError("the store refused a delete")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves.decision_purge, "purge_keys", failing)
        assert _move() == decision_moves.Moved(KEY, "failed")
    assert [e[3] for e in world.log if e[0] == "version"] == [41, 42]
    assert "undo" not in _names(world)
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert "version" not in _names(world)
    assert _names(world)[-4:] == ["links", "purge", "audit", "released"]


def test_a_purge_not_confirmed_is_asked_again_then_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge whose mutations still run is not called again, or when one never
    confirmed within the wait is reported as done or audited."""
    world.confirmed_after = 2
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.purges == 3
    world.log.clear()
    world.purges, world.confirmed_after = 0, 99
    world.there = _row(namespace=COLLECTION)
    # Room for the lease, none for a second call after the first wait.
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert world.purges == 1
    assert not {"audit", "undo"} & set(_names(world))


@pytest.mark.parametrize(
    ("raised", "left"),
    [
        (OverloadedError("a send still owes the key", retry_after_s=1), "busy"),
        (records.CopyRefused("another record holds the key"), "refused"),
        (RuntimeError("the store refused"), "failed"),
    ],
)
def test_a_copy_that_fails_leaves_the_source_whole(
    world: _World, raised: BaseException, left: str
) -> None:
    """Fails when a move whose records' checks failed writes anything at the target,
    sends links, purges anything at the source, or removes from the target what another
    decision holds there; or when one whose records' copy failed, after everything else
    was written, sends links, purges the source or leaves its copy in the target."""
    world.check_fails = raised
    assert _move() == decision_moves.Moved(KEY, left)
    assert _names(world) == ["lease", "blacklist", "released"]
    world.check_fails, world.copy_fails = None, raised
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, left)
    assert "edges" in _names(world)
    assert not {"links", "purge", "audit"} & set(_names(world))
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]


def test_a_copy_written_short_copies_no_edge_and_is_removed(world: _World) -> None:
    """Fails when a keyed copy that wrote fewer rows than the source holds is followed by
    the edges' copy, which would mark the copy done, or by links or a purge of the
    source; when edges written short are taken for a whole copy; or when the part copied
    is left in the target or removed outside the lease."""
    world.short = ["loom.decision_reviews"]
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert "edges" not in _names(world)
    assert not {"audit", "links", "purge"} & set(_names(world))
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]
    world.short, world.edges_short, world.target_edges = [], True, False
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert not {"audit", "links", "purge"} & set(_names(world))
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]


@pytest.mark.parametrize("filed", ["before", "during"])
def test_a_copy_whose_asks_label_no_shadow_holds_fails_and_is_removed(
    world: _World, monkeypatch: pytest.MonkeyPatch, filed: str
) -> None:
    """Fails when a move goes on past a labelled ask, held by the source at the first read
    (`before`) or found at the target after the copy (`during`), whose label set neither
    the source's shadow nor the target's holds, so no label erasure would find its copy;
    or when it leaves at the target what it copied before the label read failed. The move
    ends `failed` with no edge, link or purge of the source, and its copy is removed under
    the move's lease."""
    ask = AskLabel(("r#5",), 7)
    read: list[tuple[str, int]] = []

    async def labelled_asks(org: str, namespace: str, ids: Any) -> list[AskLabel]:
        at_source = filed == "before" and namespace == MIRROR
        return [ask] if at_source or (namespace == COLLECTION and "rows" in _names(world)) else []

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[()]]:
        read.append((shadow, label_set))
        raise LabelStateUnavailable()

    monkeypatch.setattr(decision_moves.change_requests, "labelled_asks", labelled_asks)
    monkeypatch.setattr(decision_moves.labels, "items_of_set", items_of_set)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert read == [(shadow_of(MIRROR), 7), (shadow_of(COLLECTION), 7)]
    assert ("rows" in _names(world)) == (filed == "during")
    assert not {"edges", "audit", "links", "purge"} & set(_names(world))
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]
    assert _names(world).count("lease") == 1
    assert (world.target_versions, world.records_there) == ([], False)


@pytest.mark.parametrize(
    "memory_id", [OTHER_ID, EARLIER_INCARNATION], ids=["its own", "an earlier incarnation's"]
)
def test_another_decision_at_the_target_key_is_refused_before_any_write(
    world: _World, memory_id: str
) -> None:
    """Fails when a target that holds another decision at the key, its edges included, is
    taken for a landed copy, which would purge the source's decision uncopied, written
    over, or purged as a copy: a head under a memory id the source's key never held, or
    under an earlier incarnation's at a version the source does not hold, a write made
    there since."""
    world.earlier = {EARLIER_INCARNATION}
    world.there = _row(namespace=COLLECTION, memory_id=memory_id, version=50)
    world.target_edges = True
    assert _move() == decision_moves.Moved(KEY, "refused")
    assert _names(world) == ["lease", "released"]


def test_a_move_goes_on_over_its_own_copy_stopped_at_an_earlier_incarnation(
    world: _World,
) -> None:
    """A repeat of a move whose copy stopped partway, its newest row in the target under
    an earlier incarnation of the source's key, since the versions copy oldest first.
    Fails when that head is taken for another decision's and the move refused, which
    leaves the decision in both stores for good, its copy never finished nor removed. A
    head under a memory id the source's key never held is still refused (above)."""
    world.earlier = {EARLIER_INCARNATION}
    world.there = _row(namespace=COLLECTION, memory_id=EARLIER_INCARNATION, version=40)
    world.target_versions = [40]
    assert _move() == decision_moves.Moved(KEY, "")
    assert {"records", "purge"} <= set(_names(world))


def test_a_decision_the_target_blacklist_refuses_is_not_moved(world: _World) -> None:
    """Fails when a decision whose active record the target's blacklist refuses is written
    there, or its source purged."""
    world.blacklisted = True
    assert _move() == decision_moves.Moved(KEY, "refused")
    assert _names(world) == ["lease", "blacklist", "released"]


def test_a_repeat_over_its_own_copy_skips_the_blacklist(world: _World) -> None:
    """Fails when a move repeated over the copy an earlier call wrote is refused by a
    blacklist entry added since, which would leave the decision in both stores."""
    world.there = _row(namespace=COLLECTION)
    world.blacklisted = True
    assert _move() == decision_moves.Moved(KEY, "")
    assert "blacklist" not in _names(world)


def test_a_link_set_not_sent_leaves_the_source_unpurged(world: _World) -> None:
    """Fails when a key whose lineage link set the new owner was not sent is purged, which
    would erase the only copy of its scope links, or is reported other than `busy`, or
    its copy is left in the target; and when a repeat once the set goes through does not
    move it."""
    world.unsent = {KEY}
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert "purge" not in _names(world)
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]
    world.unsent = set()
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert _names(world)[-4:] == ["links", "purge", "audit", "released"]


def test_a_move_under_another_key_that_stops_removes_its_copy_there(world: _World) -> None:
    """A move under another key (a narrowing's keeper) whose link set was not sent stops
    before the source's purge. Fails when its copy is looked for, or removed, at the
    source's key rather than the key it was written at, which would leave the copy at
    that key beside the decision under the same memory id; or when a link another
    decision holds to the copy is dropped, or kept naming the copy, rather than named at
    the decision where it stays, at the source's key."""
    held = (MIRROR, OTHER_KEY)
    world.unsent = {NEW_KEY}
    world.links = {
        (MIRROR, KEY): [LINK],
        held: [ScopeLink("restates", decision_address(COLLECTION, NEW_KEY))],
    }
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "busy")
    assert "purge" not in _names(world)
    assert world.log[-2:] == [("undo", [NEW_KEY]), ("released", ID)]
    assert world.links[held] == [ScopeLink("restates", decision_address(MIRROR, KEY))]
    assert (world.target_versions, world.target_edges) == ([], False)


def test_a_move_under_another_key_whose_source_is_gone_finishes_at_that_key(
    world: _World,
) -> None:
    """A move under another key whose source rows went (its purge sent, not confirmed)
    only finishes. Fails when its landed copy is looked for at the source's key, so the
    source's purge is never finished or the move reads `gone`; when that purge names the
    decision at the source's key in a link another decision holds to it; when the audit
    row names another key than the one it moved to; or when edges a removal of the copy
    left at that key, with no head there, are taken for a landed copy or removed at the
    source's key."""
    held = (COLLECTION, OTHER_KEY)
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.records_there = True
    world.links = {held: [ScopeLink("restates", decision_address(MIRROR, KEY))]}
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "")
    assert world.log == [("purge", [MIRROR], "moved", None), ("audit", COLLECTION, "moved", ID)]
    assert world.links[held] == [ScopeLink("restates", decision_address(COLLECTION, NEW_KEY))]
    world.log.clear()
    world.there = None
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "gone")
    assert world.log == [("undo", [NEW_KEY])]


@pytest.mark.parametrize("rewritten", [False, True], ids=["written", "one rewritten since"])
def test_a_head_under_another_id_at_the_target_is_no_landed_copy(
    world: _World, rewritten: bool
) -> None:
    """A move whose source rows went finds the decision's edges at the target key, but the
    head there is under another memory id: a write over the copy since, not the copy.
    Fails when that head is taken for the landed copy, which finishes the source's purge
    as a move to it and names the other decision in each link to the moved one, or when
    the key is purged at the target as edges a removal left, which takes that decision's
    rows. Nothing is purged: the decision's edges there alone are written `deleted`, and
    the move reads `gone`, or `purging` while one rewritten since its read is left. Fails
    too when those edges stay, read as the other decision's at each document they cite,
    or when the other decision's own edge there is written `deleted` with them."""
    world.head, world.target_edges, world.other_edge = None, True, True
    world.edges_rewritten = rewritten
    world.there = _row(namespace=COLLECTION, memory_id=OTHER_ID)
    want = "purging" if rewritten else "gone"
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, want)
    assert [e for e in world.log if e[0] in ("purge", "undo", "audit", "edges")] == [
        ("edges", "deleted", [ID])
    ]


@dataclass
class _LeftCopy:
    """A narrowing's move of `KEY` from the collection to the mirror under `NEW_KEY` that
    stopped after its copy, its removal not confirmed, the collection still holding the
    decision under `ID`: the mirror's newest row there (`there`, None for records alone),
    the versions the collection holds of the key, whether a removal is confirmed, whether
    another holds the decision's lease, the scope links each decision's set holds by its
    store and key, and what the removal did, in order (`log`); whether the mirror's rows
    there carry the decision's records (`copied`), its edges there, and how many of them an
    edge write lands (`landed`, None for all)."""

    there: Any = None
    versions: list[int] = field(default_factory=lambda: [40, 41, 42])
    incarnations: set[str] = field(default_factory=lambda: {ID})
    copied: bool = True
    edges: list[LineageEdge] = field(default_factory=list)
    landed: int | None = None
    confirmed: bool = True
    busy: bool = False
    links: dict[tuple[str, str], list[ScopeLink]] = field(default_factory=dict)
    log: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture
def left_copy(monkeypatch: pytest.MonkeyPatch) -> _LeftCopy:
    w = _LeftCopy()
    m = decision_moves

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        if w.busy:
            raise OverloadedError("the decision's lease is held", retry_after_s=1)
        w.log.append(("lease", memory_id))
        yield

    async def heads(org: str, namespace: str, keys: Any, **_: Any) -> dict[str, Any]:
        if namespace == COLLECTION:
            return {k: _row(k, namespace=COLLECTION) for k in keys if k == KEY}
        return {k: w.there for k in keys if k == NEW_KEY and w.there is not None}

    async def edges_of(org: str, keys: list[Any], **_: Any) -> dict[Any, list[LineageEdge]]:
        return {k: [e for e in w.edges if e.key == k] for k in keys}

    async def set_edge_state(edges: list[LineageEdge], **kw: Any) -> int:
        w.log.append(("edges", [(e.memory_id, e.state) for e in edges], kw))
        return len(edges) if w.landed is None else w.landed

    async def ids_of(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        if namespace == COLLECTION:
            return {k: set(w.incarnations) for k in keys if k == KEY}
        return {k: {str(w.there.memory_id) if w.there else ID} for k in keys if k == NEW_KEY}

    async def record_ids(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        if namespace == COLLECTION:
            return {k: {"22222222-2222-4222-8222-222222222222"} for k in keys if k == KEY}
        rid = (
            "22222222-2222-4222-8222-222222222222"
            if w.copied
            else "33333333-3333-4333-8333-333333333333"
        )
        return {k: {rid} for k in keys if k == NEW_KEY}

    async def memory_versions(org: str, namespace: str, memory_key: str, **_: Any) -> list[int]:
        assert (namespace, memory_key) == (COLLECTION, KEY)
        return list(w.versions)

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        w.log.append(("purge", [k[0] for k in keys], [k[4] for k in keys], kw["held_at"]))
        if not w.confirmed:
            return []
        to = {
            decision_address(MIRROR, k[4]): decision_address(
                kw["moved_to"], kw["renamed"].get(k[4], k[4])
            )
            for k in keys
        }
        w.links = {o: merged(held, moved=to) for o, held in w.links.items()}
        return list(keys)

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m, "extractor_heads", heads)
    monkeypatch.setattr(m.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(m.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(m.purge_store, "incarnations", ids_of)
    monkeypatch.setattr(m.purge_store, "record_ids", record_ids)
    monkeypatch.setattr(m.store, "memory_versions", memory_versions)
    monkeypatch.setattr(m.decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(m.asyncio, "sleep", no_sleep)
    return w


def _remove_moved() -> str:
    """`remove_moved` with the move's stamp read as its one caller reads it."""

    async def removed() -> str:
        copies = await decision_moves.copies_of(ORG, KEY, ID, [ID], from_store=COLLECTION)
        return await decision_moves.remove_moved(ORG, copies, to_store=MIRROR, to_key=NEW_KEY)

    return asyncio.run(removed())


@pytest.mark.parametrize(
    "served",
    ["row", "", "earlier"],
    ids=["its row too", "its records", "an earlier incarnation's row"],
)
def test_what_a_stopped_move_left_under_another_key_is_removed_there(
    left_copy: _LeftCopy, served: str
) -> None:
    """A narrowing about to copy a part asks for the removal of what its move of the
    decision whole left in the mirror under the part's key (`remove_moved`): its records,
    its newest row too, or a newest row under an earlier incarnation of the collection's
    key, which a copy stopped partway leaves, since the versions copy oldest first. Fails
    when the copy is looked for, or removed, at the decision's own key, which leaves it
    under the decision's memory id; when a partial copy is kept as a write made there
    since, which leaves it there for good; when it is removed without the decision's
    review lease, or over another row than the one read; or when a link another decision
    holds to the copy keeps naming it rather than the decision in the collection."""
    held = (COLLECTION, OTHER_KEY)
    left_copy.links = {held: [ScopeLink("restates", decision_address(MIRROR, NEW_KEY))]}
    version = {"row": 42, "earlier": 40}.get(served)
    if served == "earlier":
        left_copy.incarnations = {ID, EARLIER_INCARNATION}
        left_copy.there = _row(NEW_KEY, version=40, memory_id=EARLIER_INCARNATION)
    elif served == "row":
        left_copy.there = _row(NEW_KEY, version=42)
    assert _remove_moved() == ""
    at = {NEW_KEY: version} if version else {}
    assert left_copy.log == [("lease", ID), ("purge", [MIRROR], [NEW_KEY], at)]
    assert left_copy.links[held] == [ScopeLink("restates", decision_address(COLLECTION, KEY))]


def test_a_removal_not_confirmed_or_under_a_lease_another_holds_is_busy(
    left_copy: _LeftCopy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removal of a move's copy whose purge is not confirmed, or whose
    decision's lease another call holds, reads as done: the narrowing would copy the part
    beside rows that keep the decision's memory id."""
    left_copy.there = _row(NEW_KEY, version=42)
    left_copy.confirmed = False
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
    assert _remove_moved() == "busy"
    assert left_copy.log == [("lease", ID), ("purge", [MIRROR], [NEW_KEY], {NEW_KEY: 42})]
    left_copy.log.clear()
    left_copy.busy = True
    assert _remove_moved() == "busy"
    assert left_copy.log == []


def test_a_removal_carries_the_asks_of_every_id_its_caller_names(
    left_copy: _LeftCopy, control: _Control, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy at the key holds the head's memory id alone, and the decision's caller
    names an earlier incarnation of the collection's key too (`copies_of`). Since the
    move's stamp an agent filed an ask under that other id, at another key of the mirror.
    Fails when the removal's check counts only the copy's own id: its purge then carries
    nothing, and a carry the caller makes at another key raises the stamp past that ask,
    which the clearing of that key, counting from the raised stamp, deletes uncarried.
    Another ask, on the copy, is versioned above the stamp the first carry draws, as one
    filed between that draw and its copy. Fails too when a carry copies a request above
    the stamp it drew: the raise would then stand for a request whose write may not have
    landed. The real check (`decision_purge._asks_held`) finds the asks missing from the
    collection, where the decision stays; the removal carries the first there at the
    decision's key up to the stamp it drew, raises the stamp's raise for the mirror to
    that one, finds the second missing above it, carries that one up to the next stamp it
    draws, raises the raise again, stored and in the caller's value, and then removes the
    copy."""
    left_copy.there = _row(NEW_KEY, version=42)
    key = f"decision_move_stamp:{ORG}/{ID}"
    body = {"from": COLLECTION, "since": STAMP}
    control.keys[key] = control_state.Versioned(key, 1, "g", "", body)
    asked = ("asked at another key", EARLIER_INCARNATION)
    during = ("asked on the copy during the carry", ID)
    asks: dict[str, dict[tuple[str, str], int]] = {
        MIRROR: {asked: AFTER, during: DURING},
        COLLECTION: {},
    }
    carried: list[tuple[Any, ...]] = []
    # The stamps the carries draw, in order: the second above the ask filed during the first.
    later = DURING + 50
    drawn = iter([RAISED, later])
    purge = decision_purge.purge_keys

    async def not_held_in(
        org: str, namespace: str, held_in: str, ids: Any, *, since: Any
    ) -> set[str]:
        return {
            i
            for (a, i), v in asks[namespace].items()
            if i in ids and v > since[i] and asks[held_in].get((a, i), 0) < v
        }

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        held = {k[4]: {ID} for k in keys}
        await decision_purge._asks_held(
            org, MIRROR, kw["asks_in"], held, since=kw["asks_since"], of=kw["asks_of"]
        )
        return await purge(org, keys, **kw)

    async def copy_asks(org: str, ids: Any, **kw: Any) -> bool:
        since, until = kw["since"], kw["until"]
        copied = {
            (a, i): v for (a, i), v in asks[MIRROR].items() if i in ids and since < v <= until
        }
        carried.append((kw["to_key"], sorted(ids), since, sorted(a for a, _ in copied)))
        asks[COLLECTION] |= copied
        return True

    async def no_labels(*_a: Any) -> list[AskLabel]:
        return []

    async def request_stamp(org: str, namespace: str) -> int:
        assert namespace == MIRROR
        return next(drawn)

    async def not_redacted(org: str, namespace: str, keys: Any, **_: Any) -> set[str]:
        assert namespace == COLLECTION
        return set()

    async def removed() -> tuple[str, Any]:
        copies = await decision_moves.copies_of(
            ORG, KEY, ID, [EARLIER_INCARNATION], from_store=COLLECTION
        )
        got = await decision_moves.remove_moved(ORG, copies, to_store=MIRROR, to_key=NEW_KEY)
        return got, copies

    monkeypatch.setattr(decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(decision_purge.change_requests, "not_held_in", not_held_in)
    monkeypatch.setattr(decision_purge, "request_stamp", request_stamp)
    monkeypatch.setattr(decision_moves.store, "copy_change_requests", copy_asks)
    monkeypatch.setattr(decision_moves.store, "redacted_keys", not_redacted)
    monkeypatch.setattr(decision_moves.change_requests, "labelled_asks", no_labels)
    got, copies = asyncio.run(removed())
    assert got == ""
    assert asks[COLLECTION] == {asked: AFTER, during: DURING}
    ids = sorted([ID, EARLIER_INCARNATION])
    assert carried == [(KEY, ids, STAMP, [asked[0]]), (KEY, ids, RAISED, [during[0]])]
    assert copies.stamps.stored == {ID: decision_moves._Stamp(STAMP, {MIRROR: later})}
    raised = {"from": COLLECTION, "since": STAMP, "raised": {MIRROR: later}}
    assert [v.body for v in control.keys.values()] == [raised]


@pytest.mark.parametrize(
    "there",
    [
        _row(NEW_KEY, version=50),
        _row(NEW_KEY, version=39),
        _row(NEW_KEY, version=42, memory_id=OTHER_ID),
        _row(NEW_KEY, version=50, memory_id=EARLIER_INCARNATION),
    ],
    ids=[
        "past the source's head",
        "stamped below it",
        "under another memory id",
        "under an earlier incarnation, at no version of the source's",
    ],
)
def test_a_copy_a_write_there_since_keeps_is_refused_never_purged(
    left_copy: _LeftCopy, there: Any
) -> None:
    """The mirror's newest row at the key is no version the collection holds of the
    decision under a memory id the collection's key held: a write made there since the
    copy. Fails when it is purged with the copy, which would delete a write no one asked
    to delete (the two stores stamp versions each on their own, so one below the
    collection's head is no older write, and a head under an earlier incarnation is the
    copy's only at a version the collection holds), or when the removal reads as done or
    as one to wait for, which would leave the narrowing asking again for ever, rather
    than `refused`. The copy's rows are there too, so its edges stay with them, untouched:
    no edge reads `deleted` while a row of its decision is readable."""
    left_copy.incarnations = {ID, EARLIER_INCARNATION}
    left_copy.there = there
    left_copy.edges = [_edge(_row(NEW_KEY), "page-1")]
    got = _remove_moved()
    assert left_copy.log == [("lease", ID)]
    assert got == "refused"


@pytest.mark.parametrize("landed", [None, 1], ids=["written", "one rewritten since its read"])
def test_edges_a_removal_left_where_another_decision_took_the_key_are_written_deleted(
    left_copy: _LeftCopy, landed: int | None
) -> None:
    """The removal of a move's copy purged its rows and stopped before its edges were
    written `deleted`, and the mirror then mined the item's copy at that key under a new
    memory id: the key holds the decision's live and kept edges beside the mined
    decision's rows and edge. Fails when the removal answers `refused` there, which would
    leave the decision in the collection and its edges in the mirror for every later run;
    when it purges the key, which would delete the mined decision; or when it writes any
    edge but the decision's live and kept ones (`retired` and `deleted` are left as they
    are), under its memory id or an earlier incarnation's of the collection's key, whose
    edges a move copies as they are, or reads as done while one is not written."""
    copy = _row(NEW_KEY)
    mined = _row(NEW_KEY, memory_id=OTHER_ID, version=3)
    left_copy.there, left_copy.copied, left_copy.landed = mined, False, landed
    left_copy.incarnations = {ID, EARLIER_INCARNATION}
    left_copy.edges = [
        _edge(copy, "page-1"),
        _edge(copy, "page-2", state="kept"),
        _edge(copy, "page-3", state="retired"),
        _edge(copy, "", state="deleted"),
        _edge(_row(NEW_KEY, memory_id=EARLIER_INCARNATION), "page-5"),
        _edge(mined, "page-4"),
    ]
    assert _remove_moved() == ("busy" if landed else "")
    assert left_copy.log == [
        ("lease", ID),
        (
            "edges",
            [(ID, "live"), (ID, "kept"), (EARLIER_INCARNATION, "live")],
            {"state": "deleted", "cause": "moved", "pass_id": "decision.move"},
        ),
    ]


def test_a_write_since_the_copy_keeps_the_source_and_removes_the_copy(world: _World) -> None:
    """Fails when a source whose head moved after the copy read it (a pin or an outcome,
    which take no review lease) is purged, which would lose that write, when the move is
    reported other than `busy`, or when its stale copy stays in the target."""
    world.moved_first = {KEY}
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert world.purges == 1
    assert "audit" not in _names(world)
    assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]


def _labels_carried(
    monkeypatch: pytest.MonkeyPatch, world: _World, *, held_in: str | None
) -> list[tuple[str, int]]:
    """Each label `_carry_ask_labels` records, as (the store it records under, its set),
    with the sets of asks read in `held_in`'s shadow alone (LabelStateUnavailable in every
    shadow for None); each record logged as `label`."""
    carried: list[tuple[str, int]] = []

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[()]]:
        if held_in is None or shadow != shadow_of(held_in):
            raise LabelStateUnavailable()
        return label_set, ()

    async def record_carried(org: str, target: str, label: Any, *, actor: str) -> None:
        carried.append((target, label.item_set_id))
        world.log.append(("label", target))

    monkeypatch.setattr(decision_moves.labels, "items_of_set", items_of_set)
    monkeypatch.setattr(decision_moves.labels, "record_carried", record_carried)
    return carried


def _purge_steps(world: _World) -> list[tuple[Any, ...]]:
    """The log from the first purge of either store on."""
    first = next(i for i, e in enumerate(world.log) if e[0] in ("purge", "asks left", "undo"))
    return [e[:2] if e[0] in ("purge", "undo") else e for e in world.log[first:]]


def _asks(world: _World) -> dict[str, set[str]]:
    """The change requests each store holds, by name."""
    return {namespace: set(held) for namespace, held in world.asks.items()}


def test_an_ask_filed_after_the_copy_is_carried_before_the_source_is_purged(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source's purge deletes an ask an agent filed at the source after the
    move copied the change requests (filing one takes no lease), which the purge takes with
    every request of the decision's memory ids. The purge deletes nothing while the target
    lacks the ask; the move copies the key's requests written since its stamp there, at
    the key it moves to, the ask's label recorded under the target first, then purges again
    and completes, all under its lease."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.labelled = {"asked after": AskLabel(("r#5",), 7)}
    carried = _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked before", "asked after"}}
    assert carried == [(COLLECTION, 7)]
    assert _purge_steps(world) == [
        ("purge", [MIRROR]),
        ("asks left", MIRROR),
        ("label", COLLECTION),
        ("asks", MIRROR, COLLECTION, NEW_KEY, [ID]),
        ("purge", [MIRROR]),
        ("audit", COLLECTION, "moved", ID),
        ("released", ID),
    ]


def test_an_ask_filed_on_the_copy_of_a_move_that_stops_is_carried_to_the_source(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal of a stopped move's copy deletes an ask an agent filed in the
    target on the copy, whose head serves it there: the removal's purge takes every request
    of the decision's memory ids. Its deletes wait while the source, where the decision
    stays, lacks the ask; the move carries the copy's requests there, at the source's key,
    the ask's label, which its own write recorded under the target's shadow, recorded under
    the source's, and then removes the copy, all under its lease. Fails too when the move's
    stamp outlives the removal confirmed."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.labelled = {"asked on the copy": AskLabel(("q#5",), 9)}
    world.copy_fails = RuntimeError("the store refused")
    carried = _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "failed")
    assert world.control.keys == {}
    assert _asks(world) == {MIRROR: {"asked before", "asked on the copy"}, COLLECTION: set()}
    assert carried == [(MIRROR, 9)]
    assert _purge_steps(world) == [
        ("asks left", COLLECTION),
        ("label", MIRROR),
        ("asks", COLLECTION, MIRROR, KEY, [ID]),
        ("undo", [NEW_KEY]),
        ("released", ID),
    ]
    assert (world.target_versions, world.target_edges, world.records_there) == ([], False, False)


def test_a_request_a_redaction_deleted_in_the_target_after_the_copy_stays_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redaction of the copy in the collection, which takes no lease, deleted every
    change request the copy brought there, and an agent then filed an ask at the source.
    Fails when the carry copies back the request the redaction deleted, which quotes or
    answers the redacted text (one written before the move's stamp was there for the
    copy), or when the ask filed since is deleted with the source."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.redacted_after_copy = {COLLECTION}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked after"}}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_request_a_redaction_deleted_in_the_source_before_the_move_stopped_stays_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A redaction in the mirror, where the decision stays, deleted its change requests
    after the copy brought them to the collection, an agent filed an ask on the copy, and
    the move then stopped. Fails when the copy's removal carries a request back to the
    mirror, or leaves the copy: no time the mirror's versions store tells a request the
    redaction deleted there from an ask filed on the copy after it, so the removal carries
    nothing back and removes the copy with every request on it, the ask filed there too,
    and the stamp with it."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.redacted_after_copy = {MIRROR}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert "asks" not in _names(world)
    assert (world.target_versions, world.target_edges, world.records_there) == ([], False, False)
    assert world.control.keys == {}


def test_an_ask_not_carried_keeps_the_source_and_the_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source is purged, or the copy removed, once an ask filed after the
    copy could not be carried to the target (here its label set, which no shadow holds):
    the purge would delete the ask, and a removal would take the copy while the source's
    deletes may have run. The key is left `purging`, the ask and the copy in place, for the
    next call, whose copy carries the ask."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.labelled = {"asked after": AskLabel(("r#5",), 7)}
    carried = _labels_carried(monkeypatch, world, held_in=None)
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert _asks(world) == {MIRROR: {"asked before", "asked after"}, COLLECTION: {"asked before"}}
    assert carried == []
    assert _purge_steps(world) == [("purge", [MIRROR]), ("asks left", MIRROR), ("released", ID)]
    assert world.target_versions == [40, 41, 42]


def _left_purging(world: _World, monkeypatch: pytest.MonkeyPatch, authority: str) -> None:
    """A move whose purge's fence stayed busy through its wait, under `authority`: the key
    is left `purging`, the source's head and its requests in place and the copy serving in
    the collection, with the move's stamp stored."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.fence_busy = True
    with monkeypatch.context() as patch:
        # Room for the lease, none for a second call after the first wait.
        patch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
        assert _move() == decision_moves.Moved(KEY, "purging")
    assert _asks(world) == {MIRROR: {"asked before"}, COLLECTION: {"asked before"}}
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    world.fence_busy, world.there = False, _row(namespace=COLLECTION)
    world.log.clear()


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_does_not_bring_back_a_request_a_redaction_there_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, and a redaction of the copy in
    the collection, which takes no lease, then deleted the change request the copy brought.
    Fails when the next assignment's move, over that landed copy, copies the request back
    from the source, where it still stands: a copy up to a stamp of its own reads it. The
    move keeps the stamp the earlier one stored, copies only the requests above it, an ask
    filed at the source since among them, and purges the source."""
    _left_purging(world, monkeypatch, authority)
    world.asks_redacted[COLLECTION], world.asks[COLLECTION] = set(world.asks[COLLECTION]), {}
    world.asks[MIRROR]["asked since"] = AFTER
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked since"}}
    assert ("asks", MIRROR, COLLECTION, KEY, [ID]) in world.log
    assert "copy" not in _names(world)
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_checks_from_its_own_stamp_once_its_copy_lands(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, an ask filed at the source
    since, and the next assignment's move over that landed copy, which brings the ask; a
    redaction of the copy in the collection then deleted it before the purge's check.
    Fails when the check counts from the kept stamp rather than the move's own, once its
    copy landed: the ask, below the move's stamp, was in the collection for that copy, and
    carrying it back would undo the redaction."""
    _left_purging(world, monkeypatch, authority)
    world.asks[MIRROR]["asked since"] = AFTER
    world.redacted_after_copy = {COLLECTION}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_that_stops_carries_an_ask_filed_on_it_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, an agent then filed an ask on
    the copy in the collection, and the next assignment's move over that copy stopped (its
    records' copy failed). Fails when the copy's removal deletes the ask with the copy: the
    removal's check counts the collection's requests from the stamp the move stored, and a
    stamp drawn since, stored over the earlier one, would hide an ask filed between the
    two. The removal carries the ask to the source first."""
    _left_purging(world, monkeypatch, authority)
    world.asks[COLLECTION]["asked on the copy"] = AFTER
    world.copy_fails = RuntimeError("the store refused")
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert _asks(world) == {MIRROR: {"asked before", "asked on the copy"}, COLLECTION: set()}
    assert world.control.keys == {}


# The repeat tests over a copy a redaction in the collection changed since it landed.
# When the value's chunks were written, and when a later write tombstoned the earlier ones.
WRITTEN = datetime(2026, 3, 1, 9, 0, 0, tzinfo=UTC)
LATER = datetime(2026, 3, 2, 9, 0, 0, tzinfo=UTC)
# The source's records of the decision, as a redaction pairs them with their versions:
# the earlier version's and the head's.
_STAMPS = [
    RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME),
    RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
]
# A record a person erasure emptied and kept: it states no text.
_ERASED_JSON = '{"scrubbed": true, "scope": "ch-1", "origin_item": "page-1"}'

# The collection's copy of a deleted key whose newest text a redaction there scrubbed.
_NEWEST_SCRUBBED = [
    Version(40, FIRST),
    Version(41, EARLIER),
    Version(42, NOW, redacted=True),
    Version(43, NOW, tombstoned=True, redacted=True),
]


def _held(world: _World, kind: str, *cols: str) -> list[tuple[Any, ...]]:
    """`cols` of each row of `kind` the collection holds, sorted."""
    return sorted(tuple(r[c] for c in cols) for r in getattr(world, kind)[COLLECTION])


def _redact(world: _World, kind: str, col: str, value: Any) -> None:
    """A redaction in the collection deletes its rows of `kind` whose `col` is `value`."""
    held = getattr(world, kind)
    held[COLLECTION] = [r for r in held[COLLECTION] if r[col] != value]


def _earlier_redacted(world: _World) -> None:
    """A redaction of the copy's earlier version 41 in the collection, which takes no lease:
    the version keeps its content hash, scrubbed, and the head, version 42, stays live."""
    world.head = _row(content_sha256=NOW)
    world.there = _row(namespace=COLLECTION, content_sha256=NOW)
    world.target_history = [
        Version(40, FIRST),
        Version(41, EARLIER, redacted=True),
        Version(42, NOW),
    ]
    world.source_stamps = list(_STAMPS)


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_does_not_bring_back_a_proposal_a_redaction_there_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, and a redaction of an earlier
    version of the copy in the collection, which takes no lease, then deleted the proposal
    built on that version's record, which holds its text. At the source a person has since
    declined another proposal, which writes it at its read version + 1, and a new one was
    stated. Fails when the next assignment's move, over that landed copy, writes the
    deleted proposal again from the source, where it still stands, or leaves out the new
    one or the declined state of the one the collection holds."""
    world.proposals[MIRROR] = [
        _proposal("p-earlier", 41, base=_OLD),
        _proposal("p-open", 50, base=_RID),
    ]
    _left_purging(world, monkeypatch, authority)
    _earlier_redacted(world)
    _redact(world, "proposals", "proposal_id", "p-earlier")
    world.proposals[MIRROR] = [
        _proposal("p-earlier", 41, base=_OLD),
        _proposal("p-open", 51, "declined", base=_RID),
        _proposal("p-since", AFTER, base=_RID),
    ]
    assert _move() == decision_moves.Moved(KEY, "")
    assert _held(world, "proposals", "proposal_id", "version", "state") == [
        ("p-open", 51, "declined"),
        ("p-since", AFTER, "pending"),
    ]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_does_not_bring_back_search_rows_a_redaction_there_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, and a redaction of an earlier
    version of the copy in the collection, which takes no lease, then deleted the rows that
    do not hold the live head's text: its search document, under the model it was embedded
    with then, the first version's, and its chunk, which the head's write tombstoned,
    keeping its creation time. At the source the head's value has since been embedded
    under another model, at the memory version + 1 a re-embedding writes, its stub document
    written in full at the stub's own version, as the after-answer step writes it, a
    fence and a document with no content hash written, and a chunk of the head's value
    written. Fails when the next assignment's move, over that landed copy, writes the
    deleted rows again from the source, where they still stand, or a document that names
    no text, or leaves out the fence, a search document or chunk of the head's value the
    collection lacks, or the full document over its stub."""
    world.documents[MIRROR] = [
        _document("m-first", 40, FIRST),
        _document("m-old", 41, EARLIER),
        _document("m", 42, excerpt="stub"),
    ]
    world.chunks[MIRROR] = [
        _chunk(0, "earlier text", WRITTEN, tombstoned=LATER),
        _chunk(0, "text now", LATER),
    ]
    _left_purging(world, monkeypatch, authority)
    _earlier_redacted(world)
    for model in ("m-first", "m-old"):
        _redact(world, "documents", "embedding_model", model)
    _redact(world, "chunks", "content_sha256", "earlier text")
    world.documents[MIRROR] = [
        _document("m-first", 40, FIRST),
        _document("m-old", 41, EARLIER),
        _document("m", 42, excerpt="in full"),
        _document("m-new", 43),
        _document("m-fence", 42, "", excerpt=""),
        _document("m-bare", 42, "", excerpt="bare"),
    ]
    world.chunks[MIRROR].append(_chunk(1, "more text now", LATER))
    world.value_chunks = frozenset({(0, "text now"), (1, "more text now")})
    assert _move() == decision_moves.Moved(KEY, "")
    held = (
        _held(world, "documents", "embedding_model", "version", "content_excerpt"),
        _held(world, "chunks", "chunk_index", "content_sha256", "tombstoned_at"),
    )
    assert held == (
        [("m", 42, "in full"), ("m-fence", 42, ""), ("m-new", 43, "x")],
        [(0, "text now", None), (1, "more text now", None)],
    )


def test_a_repeat_over_a_landed_copy_does_not_bring_back_a_record_a_redaction_there_deleted(
    world: _World, held: _Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key left `purging` with the source's head standing, and a redaction of an earlier
    version of the copy in the collection, which takes no lease, then deleted that
    version's record (`redaction.kind_record_scrubs`) and kept the head's. Fails when the
    next assignment's move, over that landed copy, copies the deleted record again from the
    source, where it still stands: the collection lacks it, which a copy takes for a record
    an earlier call did not write."""
    monkeypatch.setattr(records, "copy_records", _COPY_RECORDS)
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    _left_purging(world, monkeypatch, "clickhouse")
    copied = {str(r["record_id"]): int(r["version"]) for r in held.inserted}
    assert sorted(copied) == sorted([_RID, _OLD])
    _earlier_redacted(world)
    world.records_there = True
    held.there, held.inserted = {_RID: copied[_RID]}, []
    assert _move() == decision_moves.Moved(KEY, "")
    assert held.inserted == []


# The versions before the head: another text, or the head's text at the version that
# stamped the decision's record, which the head, a pin, repeats.
_BEFORE_HEAD = {"restated": (EARLIER, 42), "pinned": (NOW, 41)}


@pytest.mark.parametrize("before", sorted(_BEFORE_HEAD))
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_copy_a_redaction_there_took_every_record_of_brings_nothing_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str, before: str
) -> None:
    """A key left `purging` with the source's head standing, and a person then deleted the
    copy in the collection and redacted its text, which takes no lease: the redaction of
    the newest text scrubbed that version and the tombstone that copies it, and deleted
    the decision's one record, the proposal built on it, its search document, its chunks
    and every change request, and blanked its code links' suggestions. Where the head is a
    pin of the version that stamped the record, the copy's record, written after both,
    went with the head. Fails when the next assignment's move reads the copy, which holds
    no record, as one stopped before its records and copies it whole again from the
    source, where everything still stands: the move keeps the stamp the earlier one
    stored, as over any landed copy, and writes back none of what the redaction removed."""
    text, stamped = _BEFORE_HEAD[before]
    world.source_stamps = [RecordStamp(_RID, stamped, _NOW_JSON, SCHEMA_NAME)]
    world.head = _row(content_sha256=NOW)
    world.proposals[MIRROR] = [_proposal("p-1", 42, base=_RID)]
    world.chunks[MIRROR] = [_chunk(0, "text now", WRITTEN)]
    world.value_chunks = frozenset({(0, "text now")})
    _left_purging(world, monkeypatch, authority)
    world.there = _row(namespace=COLLECTION, version=43, content_sha256=NOW, tombstoned_at=LATER)
    world.target_history = [
        Version(40, FIRST),
        Version(41, text),
        Version(42, NOW, redacted=True),
        Version(43, NOW, tombstoned=True, redacted=True),
    ]
    world.records_there = False
    for kind in ("documents", "chunks", "proposals"):
        getattr(world, kind)[COLLECTION] = []
    world.asks_redacted[COLLECTION], world.asks[COLLECTION] = set(world.asks[COLLECTION]), {}
    assert _move() == decision_moves.Moved(KEY, "")
    there = (world.documents, world.chunks, world.proposals, world.asks)
    assert [held[COLLECTION] for held in there] == [[], [], [], {}]
    assert (world.dropped[-1], world.links_kept_from[-1]) == ({_RID}, set())
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_copies_a_record_a_redaction_of_an_earlier_version_of_its_text_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The source's head restates the text of its first version, whose record it stamped,
    after another text, and a redaction of the copy's first version in the collection kept
    that record: the copy's records, written after every version, paired it with the live
    head. Fails when the next assignment's move, over that landed copy, pairs the record
    at the source's stamp, with the scrubbed first version, and leaves out the source's
    state of a record the collection kept."""
    _left_purging(world, monkeypatch, authority)
    _earlier_redacted(world)
    world.target_history = [
        Version(40, NOW, redacted=True),
        Version(41, EARLIER),
        Version(42, NOW),
    ]
    world.source_stamps = [
        RecordStamp(_RID, 40, _NOW_JSON, SCHEMA_NAME),
        RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME),
    ]
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.dropped[-1] == set()


@pytest.mark.parametrize(
    ("held", "source", "stamps", "named"),
    [
        # A pin repeats the text of the version that stamped the record: the copy's
        # record, written after both, is paired with the pin, which the redaction of the
        # deleted key's newest text scrubbed.
        (
            [
                Version(41, NOW),
                Version(42, NOW, redacted=True),
                Version(110, NOW, tombstoned=True, redacted=True),
            ],
            {40, 41, 42},
            [RecordStamp(_RID, 41, _NOW_JSON, SCHEMA_NAME)],
            {_RID: True},
        ),
        # The head restates the text of the first version, whose record is paired with
        # the head in the target, and the redaction of the first version keeps it.
        (
            [Version(40, NOW, redacted=True), Version(41, EARLIER), Version(42, NOW)],
            {40, 41, 42},
            [
                RecordStamp(_RID, 40, _NOW_JSON, SCHEMA_NAME),
                RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME),
            ],
            {_RID: False, _OLD: False},
        ),
        # The source restated the first version's text since the copy, whose redaction
        # of that version took its record: paired with the target's versions alone, the
        # record is not kept by the restatement the target never held.
        (
            [Version(40, NOW, redacted=True), Version(41, EARLIER)],
            {40, 41, 42},
            [
                RecordStamp(_RID, 40, _NOW_JSON, SCHEMA_NAME),
                RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME),
            ],
            {_RID: True, _OLD: False},
        ),
        # A record the source stamped at a version it wrote since the copy was not there
        # for the copy: it is not named, though at the copy's stamp it would be paired
        # with the scrubbed version of its text.
        (
            [Version(40, EARLIER), Version(41, NOW, redacted=True)],
            {40, 41, 42},
            [RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME)],
            {},
        ),
        (
            [Version(40, NOW), Version(41, EARLIER, redacted=True)],
            {40, 41, 42},
            [
                RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME),
                RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
            ],
            {_OLD: True},
        ),
        # A record is stamped after the version it was written with: the head's, stamped
        # above every version the copy wrote and below the next one the source wrote, or
        # with none written since, was there for the copy.
        (
            [
                Version(40, FIRST),
                Version(41, EARLIER),
                Version(42, NOW, redacted=True),
                Version(43, NOW, tombstoned=True, redacted=True),
            ],
            {40, 41, 42, 60},
            [RecordStamp(_RID, 50, _NOW_JSON, SCHEMA_NAME)],
            {_RID: True},
        ),
        (
            [Version(41, EARLIER), Version(42, NOW, redacted=True)],
            {41, 42},
            [RecordStamp(_RID, 50, _NOW_JSON, SCHEMA_NAME)],
            {_RID: True},
        ),
        # A history record, written with no memory version of its own since the copy, of
        # a text no version the target holds states: no redaction there takes it.
        (
            [Version(42, NOW, redacted=True), Version(43, NOW, tombstoned=True, redacted=True)],
            {42},
            [
                RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
                RecordStamp(_OLD, 60, _EARLIER_JSON, SCHEMA_NAME),
            ],
            {_RID: True},
        ),
        # A person erasure scrubbed the record at the source and kept it: it states no text
        # and is paired as if it stated its own version's, which the redaction scrubbed.
        (
            [
                Version(41, EARLIER),
                Version(42, NOW, redacted=True),
                Version(43, NOW, tombstoned=True, redacted=True),
            ],
            {41, 42},
            [RecordStamp(_RID, 42, _ERASED_JSON, SCHEMA_NAME)],
            {_RID: True},
        ),
        # An erased record of an earlier version the redaction scrubbed, outside the live
        # head's run, went with it.
        (
            [Version(40, FIRST), Version(41, EARLIER, redacted=True), Version(42, NOW)],
            {40, 41, 42},
            [RecordStamp(_OLD, 41, _ERASED_JSON, SCHEMA_NAME)],
            {_OLD: True},
        ),
        # A redaction of the newest text kept the earlier version's record, which an
        # erasure at the source scrubbed since: its rewrite is copied over the copy.
        (
            _NEWEST_SCRUBBED,
            {40, 41, 42},
            [RecordStamp(_OLD, 41, _ERASED_JSON, SCHEMA_NAME)],
            {_OLD: False},
        ),
        # An erased record of a version a pin repeats pairs with the pin.
        (
            [
                Version(41, NOW),
                Version(42, NOW, redacted=True),
                Version(110, NOW, tombstoned=True, redacted=True),
            ],
            {40, 41, 42},
            [RecordStamp(_RID, 41, _ERASED_JSON, SCHEMA_NAME)],
            {_RID: True},
        ),
        # A target that holds no version of the source's holds none of its records.
        (
            [Version(7, NOW, redacted=True)],
            {40, 41, 42},
            [RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME)],
            {},
        ),
    ],
)
def test_the_source_records_a_redaction_there_took_are_paired_as_the_target_paired_them(
    held: list[Version], source: set[int], stamps: list[RecordStamp], named: dict[str, bool]
) -> None:
    """Fails when a source's record is paired with the target's versions at the stamp the
    source wrote it at, or with a version the target never held, not as the redaction in
    the target paired the copy's record: a copy writes every record at one version drawn
    after the versions it copies. Fails too when a record the source wrote since the copy
    or one the target's versions pair with none is named, the record of the newest version
    the copy wrote is not, or one an erasure scrubbed is paired other than by the text of
    the version its stamp falls on."""
    assert decision_moves._records_gone(held, stamps, source) == named


# The versions the collection holds of the copy, a redaction there having scrubbed its
# earlier version: the head stands, or a person since deleted the key, after the source
# wrote its head, version 42, which the copy lacks.
_EARLIER_SCRUBBED = [Version(40, FIRST), Version(41, EARLIER, redacted=True), Version(42, NOW)]
_DELETED_SINCE = [
    Version(40, FIRST),
    Version(41, EARLIER, redacted=True),
    Version(43, EARLIER, tombstoned=True, redacted=True),
]


@pytest.mark.parametrize(
    ("history", "stamps", "journal", "took"),
    [
        (_EARLIER_SCRUBBED, [RecordStamp(_OLD, 41, _EARLIER_JSON, SCHEMA_NAME)], None, {KEY}),
        (_EARLIER_SCRUBBED, _STAMPS, None, set()),
        (_DELETED_SINCE, _STAMPS, None, {KEY}),
        # A history record the source wrote since, of a text the collection holds in no
        # version, which no redaction there takes.
        (
            _NEWEST_SCRUBBED,
            [
                RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
                RecordStamp(_OLD, 60, '{"outcome": "v", "scope": "ch-1"}', SCHEMA_NAME),
            ],
            None,
            {KEY},
        ),
        # The head's record, which a person erasure at the source scrubbed and kept.
        (_NEWEST_SCRUBBED, [RecordStamp(_RID, 42, _ERASED_JSON, SCHEMA_NAME)], None, {KEY}),
        # Under the Postgres authority the source restated the earlier text at version 50,
        # which ClickHouse does not hold yet, and stamped its record after it.
        (
            _NEWEST_SCRUBBED,
            [
                RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
                RecordStamp(_OLD, 55, _EARLIER_JSON, SCHEMA_NAME),
            ],
            [50],
            {KEY},
        ),
    ],
)
def test_a_copy_holding_no_record_landed_only_when_a_redaction_took_each(
    world: _World,
    history: list[Version],
    stamps: list[RecordStamp],
    journal: list[int] | None,
    took: set[str],
) -> None:
    """The collection holds the copy with no record, and a redaction there scrubbed one of
    its versions. Fails when the copy reads as landed while a record of the source the
    copy wrote belongs to a version the collection does not hold scrubbed (the head's),
    which only a move stopped before its records leaves missing, or reads as cut when the
    records the copy wrote went with the scrubbed versions: a record the source stamped at
    a version it wrote since the copy, one the Postgres journal holds among them, a
    history record no version there pairs with, or the scrubbed version's record an
    erasure at the source kept."""
    world.target_history = list(history)
    world.source_stamps = list(stamps)
    world.pg, world.journal_only = journal is not None, list(journal or [])
    found = asyncio.run(
        decision_moves._records_redacted(
            ORG, {KEY: KEY}, {KEY: {ID}}, {KEY}, from_store=MIRROR, to_store=COLLECTION
        )
    )
    assert found == took


@pytest.mark.parametrize(
    ("history", "source", "took"),
    [
        (
            [Version(42, NOW, redacted=True), Version(43, NOW, tombstoned=True, redacted=True)],
            [40, 41, 42],
            {KEY},
        ),
        # A pin repeats the head's text, and the redaction of the deleted key's newest text
        # scrubbed the pin and the tombstone: the copy's record went with the pin.
        (
            [
                Version(41, NOW),
                Version(42, NOW, redacted=True),
                Version(43, NOW, tombstoned=True, redacted=True),
            ],
            [40, 41, 42],
            {KEY},
        ),
        ([Version(41, EARLIER, redacted=True), Version(42, NOW)], [40, 41, 42], set()),
        # A pin in the collection repeats the copy's text, whose run keeps the record a
        # redaction of the copy's version leaves.
        ([Version(40, NOW, redacted=True), Version(41, NOW)], [40], set()),
        # A person wrote another text after the copy, whose versions a redaction scrubbed:
        # the copy's record went with them, whatever the later version holds.
        (
            [
                Version(41, EARLIER, redacted=True),
                Version(42, NOW, redacted=True),
                Version(50, FIRST),
            ],
            [40, 41, 42],
            {KEY},
        ),
        # The copy's text, scrubbed, then another and the copy's text again, the live head:
        # the redaction keeps only the head's run's record, not the copy's.
        (
            [Version(40, NOW, redacted=True), Version(50, FIRST), Version(60, NOW)],
            [40],
            {KEY},
        ),
        # The source's versions are gone too: every version there is one a copy's record
        # could pair with.
        (
            [Version(42, NOW, redacted=True), Version(43, NOW, tombstoned=True, redacted=True)],
            [],
            {KEY},
        ),
        ([Version(41, EARLIER, redacted=True), Version(50, FIRST)], [], set()),
    ],
)
def test_a_copy_whose_source_holds_no_record_landed_when_a_redaction_took_each_text(
    world: _World, history: list[Version], source: list[int], took: set[str]
) -> None:
    """A purge of the source deleted its records but was not confirmed, and the copy in the
    collection holds no record either. Fails when a copy whose every text a redaction there
    scrubbed at the newest version holding it, which took every record a copy could write,
    reads as one stopped before its records, which `_finish_gone` removes, a copy whose
    key a person wrote since among them; or when one holding such a version no redaction
    scrubbed, or of the live head's run of copies, reads as landed."""
    world.target_history = history
    world.source_versions = source
    found = asyncio.run(
        decision_moves._records_redacted(
            ORG, {KEY: KEY}, {KEY: {ID}}, set(), from_store=MIRROR, to_store=COLLECTION
        )
    )
    assert found == took


@pytest.mark.parametrize(
    ("history", "stamps", "kept"),
    [
        # The redaction ran while a later version restated the copy's earlier text, whose
        # run kept the copy's record; the erasure at the source scrubbed the record since.
        (
            [
                Version(40, FIRST),
                Version(41, EARLIER, redacted=True),
                Version(42, NOW),
                Version(50, EARLIER),
            ],
            [RecordStamp(_OLD, 45, _EARLIER_JSON, SCHEMA_NAME)],
            [RecordStamp(_OLD, 41, _ERASED_JSON, SCHEMA_NAME)],
        ),
        # A history record of another text than any version's, which no redaction takes,
        # that an erasure at the source scrubbed: erased, it reads as a version's record.
        (
            _EARLIER_SCRUBBED,
            [RecordStamp(_OLD, 45, '{"outcome": "v", "scope": "ch-1"}', SCHEMA_NAME)],
            [RecordStamp(_OLD, 41, _ERASED_JSON, SCHEMA_NAME)],
        ),
    ],
)
@pytest.mark.parametrize("where", ["clickhouse", "postgres", "pending"])
def test_a_record_the_target_still_holds_is_never_left_out(
    world: _World,
    held: _Records,
    monkeypatch: pytest.MonkeyPatch,
    history: list[Version],
    stamps: list[RecordStamp],
    kept: list[RecordStamp],
    where: str,
) -> None:
    """The collection holds a copy's record that a redaction there kept, and a person
    erasure at the source scrubbed the record since, so it states no text. The copy is
    superseded: under Postgres the key's head is the live record's, and the copy is in
    `loom.memory_records`, or only in a row a pending send carries. Fails when the move
    leaves the record out as one a redaction took, which keeps the collection's unerased
    copy over the erasure's rewrite: a redaction's purge deletes a record there first, so
    one the collection holds there no redaction began to take."""
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    world.target_history = list(history)
    world.source_stamps = list(kept)
    copies = {s.record_id: s.first_version for s in stamps}
    if where == "clickhouse":
        held.there = copies
    else:
        world.pg = held.pg = True
        held.pg_heads_there = [_RID]
        held.there = {_RID: 45, **copies} if where == "postgres" else {_RID: 45}
        if where == "pending":
            held.owed_there = [{"memory_key": KEY, "record_id": r} for r in copies]
    found = _target_redacted(world)
    assert found.scrubbed and found.records == frozenset()


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_record_a_purge_in_the_target_stopped_partway_through_is_still_left_out(
    world: _World, held: _Records, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A redaction of the copy's earlier version in the collection took its superseded
    record, and the purge of that record stopped partway: it deleted the record's row in
    `loom.memory_records` and failed before the version mirror, which a read of the key
    over both record tables still finds it in. Under Postgres the key's head, the live
    record's, stands. Fails when the move reads the record as one the collection holds and
    copies it back from the source, with the text the redaction removed."""
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    _earlier_redacted(world)
    world.target_stamps = [
        RecordStamp(_OLD, 45, _EARLIER_JSON, SCHEMA_NAME),
        RecordStamp(_RID, 45, _NOW_JSON, SCHEMA_NAME),
    ]
    held.there = {_RID: 45}
    if authority == "postgres":
        world.pg = held.pg = True
        held.pg_heads_there = [_RID]
    assert _target_redacted(world).records == frozenset({_OLD})


def test_an_active_record_whose_head_a_purge_in_the_target_deleted_is_still_left_out(
    world: _World, held: _Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a redaction of the copy's newest text in the collection took the
    head's record, and the purge of that record stopped partway: its first step deleted the
    authority's head, and it failed before the record's row in `loom.memory_records`,
    which still reads active. Fails when the move reads the record as one the collection
    holds and copies it back from the source, with the text the redaction removed."""
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    world.target_history = list(_NEWEST_SCRUBBED)
    world.source_stamps = list(_STAMPS)
    world.target_stamps = [
        RecordStamp(_OLD, 45, _EARLIER_JSON, SCHEMA_NAME),
        RecordStamp(_RID, 45, _NOW_JSON, SCHEMA_NAME),
    ]
    world.pg = held.pg = True
    held.there = {_RID: 45, _OLD: 45}
    assert _target_redacted(world).records == frozenset({_RID})


def test_a_tombstoned_record_a_purge_in_the_target_has_not_reached_reads_as_held(
    world: _World, held: _Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a person deleted the key in the collection, which retired the head
    and left the head's record's row `tombstoned` in `loom.memory_records`, then redacted
    the newest text, whose purge of that record stopped before that table. No purge of
    records reached the row, so the record reads as held and is not left out, the window
    the docs name among the move's limits. Fails when a row at a status other than active
    and with no head is read as one a purge stopped partway through."""
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    world.target_history = list(_NEWEST_SCRUBBED)
    world.source_stamps = list(_STAMPS)
    world.pg = held.pg = True
    held.there = {_RID: 45, _OLD: 45}
    held.states_there = {_RID: "tombstoned"}
    assert _target_redacted(world).records == frozenset()


def _target_redacted(world: _World) -> decision_moves._Redacted:
    """What a move of the source's head, the copy adding no version, reads a redaction of
    the copy in the collection removed there."""
    versions = decision_moves._Versions([], 42, {ID}, [], frozenset({40, 41, 42}))
    return asyncio.run(
        decision_moves._target_redacted(
            ORG,
            _row(content_sha256=NOW),
            _row(namespace=COLLECTION, content_sha256=NOW),
            versions,
            from_store=MIRROR,
            to_store=COLLECTION,
            to_key=KEY,
        )
    )


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_writes_an_erasures_rewrite_over_a_copy_the_target_still_holds(
    world: _World, held: _Records, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing. A redaction in the collection
    scrubbed the copy's earlier version while a later version restated its text, so it
    kept the copy's record, and a person erasure at the source then rewrote that record at
    a newer version. Under Postgres the key's head is the live record's, and the copy is a
    superseded record in `loom.memory_records`. Fails when the next assignment's move
    leaves the record out as one the redaction took, or writes other than the erasure's
    rewrite over the copy: the collection would keep the unerased text."""
    monkeypatch.setattr(records, "copy_records", _COPY_RECORDS)
    monkeypatch.setattr(records, "records_held", _RECORDS_HELD)
    held.pg = authority == "postgres"
    _left_purging(world, monkeypatch, authority)
    copied = {str(r["record_id"]): int(r["version"]) for r in _sent(held)}
    _earlier_redacted(world)
    world.target_history = [*world.target_history, Version(50, EARLIER)]
    world.source_stamps = [
        RecordStamp(_OLD, 41, _ERASED_JSON, SCHEMA_NAME),
        RecordStamp(_RID, 42, _NOW_JSON, SCHEMA_NAME),
    ]
    world.records_there = True
    held.texts = {_OLD: _ERASED_JSON}
    held.there, held.pg_heads_there = {_RID: copied[_RID], _OLD: 3}, [_RID]
    held.inserted, held.sent = [], []
    assert _move() == decision_moves.Moved(KEY, "")
    # The erasure's rewrite, which states no text, under the keys a widening sets.
    rewrite = {**json.loads(_ERASED_JSON), **decision_moves.WIDENED}
    assert [(r["record_id"], json.loads(r["record_json"])) for r in _sent(held)] == [
        (_OLD, rewrite)
    ]


def _sent(held: _Records) -> list[dict[str, Any]]:
    """The record rows a copy wrote: under Postgres those it sent through the authority's
    copy of the heads, else those it inserted."""
    return held.sent if held.pg else held.inserted


def test_a_copy_adds_the_chunks_the_planner_writes_for_the_source_heads_value() -> None:
    """A long value of the source's head under the mirror's key, its chunks written by a
    build whose cap was higher than today's. Fails when `_value_chunks` does not name each
    chunk the real planner (`set_chunks`) writes for that value under that key, as far as
    the highest index written, or names one of another value."""
    from server.memory.app import set_chunks

    def value(word: str) -> dict[str, str]:
        return {
            "outcome": " ".join(
                f"Sentence {i} says the team {word} option {i % 7} for part {i}."
                for i in range(800)
            )
        }

    head = SimpleNamespace(value=value("kept"), memory_type="decision", memory_key=KEY)

    def rows(of: dict[str, str]) -> list[dict[str, Any]]:
        planned, _clipped = set_chunks.plan_set_chunks(of, "decision", KEY, at_least=60)
        return [
            {"chunk_index": i, "content_sha256": hashlib.sha256(c.encode()).hexdigest()}
            for i, (c, _start, _end) in enumerate(planned)
        ]

    written = rows(head.value)
    assert len(written) > set_chunks._max_chunks()
    named = decision_moves._value_chunks(head, written)
    assert {(r["chunk_index"], r["content_sha256"]) for r in written} <= named
    other = rows(value("dropped"))
    assert not {(r["chunk_index"], r["content_sha256"]) for r in other} & named


def test_a_repeat_after_a_carry_raised_the_stamp_copies_what_the_source_wrote_before_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move whose purge carried an ask filed after its copy, which raised the key's stamp,
    and then found the source's deletes unconfirmed until its time ran out, leaving the key
    `purging` with the source's head standing; the source's value was embedded again under
    another model after the copy and before the carry's stamp, a write that takes no lease.
    Fails when the next assignment's move, over that landed copy, leaves out the search
    document the collection lacks, as a copy bounded by the carry's stamp would: the carry
    copied change requests alone."""
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.confirmed_after = 99
    with monkeypatch.context() as patch:
        patch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
        assert _move() == decision_moves.Moved(KEY, "purging")
    assert [v.body for v in world.control.keys.values()] == [
        {"from": MIRROR, "since": STAMP, "raised": {MIRROR: RAISED}}
    ]
    world.there, world.confirmed_after = _row(namespace=COLLECTION), 0
    world.documents[MIRROR].append(_document("m-new", 43))
    assert _move() == decision_moves.Moved(KEY, "")
    assert _held(world, "documents", "embedding_model", "version") == [("m", 42), ("m-new", 43)]


def _link(path: str, suggestion: str, version: int, inputs: str) -> dict[str, Any]:
    """The decision's code link to `path` in the mirror, made from the value `inputs` names
    and holding `suggestion`."""
    return {
        "org": ORG,
        "code_namespace": "repo",
        "path": path,
        "qualified_name": "f",
        "namespace": MIRROR,
        "memory_id": ID,
        "memory_key": KEY,
        "agent": EXTRACTOR_AGENT,
        "state": "fresh",
        "inputs_hash": inputs,
        "suggestion": suggestion,
        "judged_hash": "judged" if suggestion else "",
        "version": version,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_repeat_over_a_landed_copy_does_not_bring_back_a_code_link_suggestion_a_redaction_blanked(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A key left `purging` with the source's head standing, and a redaction of an earlier
    version of the copy in the collection, which takes no lease, then blanked in place, at
    the link's version, the suggestion of the code link made from that version's value,
    and kept the one made from the head's (`redaction.key_derivative_scrubs`). The source
    has since updated the first link at its version + 1, keeping its suggestion, and made
    another link from the head's value. Fails, on clickhouse-local, when the next
    assignment's move, over that landed copy, writes the first link's suggestion back, at
    its version, which the table serves over the blanked row, or at the version above it,
    or leaves out a suggestion made from the head's value."""
    tables = (
        "memory_code_links",
        "memory_event_refs",
        "memory_instruction_refs",
        "memory_belief_sources",
        "memory_doc_stats",
        "memory_folds",
        "decision_rederivations",
        "decision_reviews",
    )
    ch = KeptCH(tmp_path, *(ddl(t) for t in tables))
    links = [
        _link("a.py", "earlier rewrite", 10, "inputs-41"),
        _link("b.py", "rewrite now", 10, "inputs-42"),
    ]
    asyncio.run(ch.insert("loom.memory_code_links", links))

    async def copy_rows(org: str, memory_key: str, ids: Any, **kw: Any) -> list[str]:
        await _COPY_ROWS(org, memory_key, ids, ch=ch, **kw)
        return []  # clickhouse-local answers no written rows to count

    async def suggested_inputs(org: str, namespace: str, ids: Any) -> set[str]:
        return await _SUGGESTED_INPUTS(org, namespace, ids, ch=ch)

    monkeypatch.setattr(move_store, "copy_rows", copy_rows)
    _left_purging(world, monkeypatch, "clickhouse")
    _earlier_redacted(world)
    monkeypatch.setattr(move_store, "suggested_inputs", suggested_inputs)
    blank = (
        "ALTER TABLE loom.memory_code_links UPDATE suggestion = '', judged_hash = ''"
        " WHERE namespace = {ns:String} AND inputs_hash = 'inputs-41'"
    )
    asyncio.run(ch.execute(f"{blank} SETTINGS mutations_sync = 2", {"ns": COLLECTION}))
    since = [
        _link("a.py", "earlier rewrite", 11, "inputs-41"),
        _link("c.py", "rewrite since", AFTER, "inputs-42"),
    ]
    asyncio.run(ch.insert("loom.memory_code_links", since))
    assert _move() == decision_moves.Moved(KEY, "")
    held = asyncio.run(
        ch.query_all(
            "SELECT path, suggestion, judged_hash FROM loom.memory_code_links FINAL"
            " WHERE namespace = {ns:String} ORDER BY path",
            {"ns": COLLECTION},
        )
    )
    assert [(r["path"], r["suggestion"], r["judged_hash"]) for r in held] == [
        ("a.py", "", ""),
        ("b.py", "rewrite now", "judged"),
        ("c.py", "rewrite since", "judged"),
    ]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_over_a_landed_copy_that_stops_before_writing_keeps_the_stamp(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, and the next assignment's move
    over that landed copy stopped before writing anything (its records' check was busy), so
    the copy still serves in the collection. A redaction of the copy then deleted the
    change request it brought. Fails when the stopped move drops the stamp it kept: the move
    after it would store a stamp of its own and copy the request back from the source."""
    _left_purging(world, monkeypatch, authority)
    world.check_fails = OverloadedError("the store is busy")
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    world.check_fails = None
    world.asks_redacted[COLLECTION], world.asks[COLLECTION] = set(world.asks[COLLECTION]), {}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_repeat_whose_stored_stamp_is_not_read_stores_none_over_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A key left `purging` with the source's head standing, a redaction of the copy in the
    collection then deleted the change request it brought, and the next assignment's read
    of the stored stamp failed. Fails when the move takes the unread stamp for none stored
    and stores its own over it, copying the request back from the source: the key is left
    `busy` with nothing copied, and the move after it keeps the stamp."""
    _left_purging(world, monkeypatch, authority)
    world.asks_redacted[COLLECTION], world.asks[COLLECTION] = set(world.asks[COLLECTION]), {}
    world.control.reads_fail = 1
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    assert _asks(world) == {MIRROR: {"asked before"}, COLLECTION: set()}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.control.keys == {}


def test_a_removal_carries_nothing_back_where_the_source_holds_a_redacted_version(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ClickHouse alone an ask filed at the mirror after the copy was carried to the
    collection, a redaction in the mirror then deleted it there, and a pin at the mirror
    stopped the move, whose copy is removed. Fails when the removal's check, which counts
    the collection's requests from the move's own stamp, carries the ask back to the
    mirror, undoing the redaction, or when it leaves the copy, which the next move would
    take for a landed one and keep with the ask: the mirror holds a redacted version, so
    the removal carries nothing back and removes the copy with every request on it, as on
    a build that carries none, and the next move copies the mirror's requests afresh, the
    redacted one not among them."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.drawn = [STAMP, RAISED]
    world.redacted_after_carry = {MIRROR}
    world.moved_later = True
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert [e[0] for e in world.log].count("asks") == 1
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert (world.target_versions, world.target_edges, world.records_there) == ([], False, False)
    assert world.control.keys == {}
    world.moved_later, world.filed_after_copy = False, {}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_removal_whose_read_of_the_sources_redactions_fails_carries_nothing_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """An agent filed an ask on the copy of a move that then stopped, and the removal's
    read of the mirror's redactions failed. Fails when the removal carries the ask back
    without knowing whether a redaction at the mirror deleted it there, or leaves the copy:
    it carries nothing back and removes the copy with the ask."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    world.redactions_unread = True
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert "asks" not in _names(world)
    assert _asks(world) == {MIRROR: {"asked before"}, COLLECTION: set()}
    assert (world.target_versions, world.target_edges, world.records_there) == ([], False, False)
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_kept_rows_redaction_leaves_the_requests_for_the_purge_to_carry(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A person pinned the decision's row under the mirror's derived shadow, and an agent
    filed an ask at the mirror after the copy. Fails when the move's redaction of that
    row's history deletes the key's change requests, as `memory.redact` does: the purge's
    check then finds nothing the collection lacks and deletes the ask uncarried. The
    redaction keeps them, and the purge carries the ask before it deletes them."""
    world.pg = authority == "postgres"
    world.apart = _row(namespace=APART, version=9, pinned=True)
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.redacted == [(KEY, 9)]
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked before", "asked after"}}
    assert world.control.keys == {}


def test_a_removal_left_at_a_request_under_postgres_is_finished_by_the_next_move(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a move stopped after its copy, an agent had filed an ask on the copy,
    and the removal's carry of it back to the mirror failed: the removal's deletes of the
    copy's heads in the authority ran, its ClickHouse rows stay, and the stamp stays. The
    next move of the key, a person standing behind it, finds no head at the collection.
    Fails when it stores its own stamp over the one the removal counts from and answers
    `busy` on the copy's history, dropping that stamp too, so every later move stops there
    and the ask goes with the next removal: the move first removes the copy with the
    stored stamp, carrying the ask back, and then moves the decision with it."""
    world.pg = True
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    world.carries_fail_out_of = {COLLECTION}
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert _asks(world) == {
        MIRROR: {"asked before"},
        COLLECTION: {"asked before", "asked on the copy"},
    }
    assert world.target_versions != []
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    world.copy_fails, world.carries_fail_out_of, world.filed_after_copy = None, set(), {}
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked before", "asked on the copy"}}
    assert world.control.keys == {}
    steps = [e[:2] for e in world.log if e[0] in ("asks left", "asks", "undo", "version", "purge")]
    assert steps[:4] == [
        ("asks left", COLLECTION),
        ("asks", COLLECTION),
        ("undo", [KEY]),
        ("version", COLLECTION),
    ]


def _headless_copy(world: _World, authority: str) -> None:
    """A stopped move's copy in the collection whose removal was left once the copy's
    head went, under `authority`: its history and edges stay, no head, and an ask an agent
    filed on the copy before the removal ran, which the mirror lacks."""
    world.pg = authority == "postgres"
    world.target_versions, world.target_edges = [40, 41, 42], True
    world.asks[COLLECTION] = {"asked on the copy": AFTER}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_headless_copy_whose_stored_stamp_is_not_read_leaves_the_key_busy(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The next move of a key whose copy a removal left with no head fails to read the
    stamp the stopped move stored. Fails when it removes the copy without that stamp, which
    deletes the ask filed on the copy uncarried or leaves it for good, or stores its own
    stamp over it, which the copy's removal would then count from: the key is `busy` with
    nothing removed, copied or stored, and the move after it removes the copy with the
    stamp, carrying the ask back, then moves the decision."""
    _headless_copy(world, authority)
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    key = f"decision_move_stamp:{ORG}/{ID}"
    stored = control_state.Versioned(key, 1, "g", "", {"from": MIRROR, "since": STAMP})
    world.control.keys[key], world.control.reads_fail = stored, 1
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert set(_names(world)) == {"lease", "released"}
    assert world.control.keys == {key: stored}
    assert world.target_versions == [40, 41, 42]
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked on the copy"}}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked on the copy"}}
    assert ("asks", COLLECTION, MIRROR, KEY, [ID]) in world.log
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_headless_copy_with_no_stamp_stored_keeps_a_request_the_source_lacks(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The next move of a key whose copy a removal left with no head finds no stamp stored
    (a build that stores none made the move), and the copy holds an ask the mirror lacks.
    Fails when the move removes the copy with the ask, which no stamp tells from a request
    a redaction in the mirror deleted, or stores a stamp of its own and copies over the
    left history: the key is `busy`, the copy and the ask kept and no stamp stored."""
    _headless_copy(world, authority)
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert ("asks left", COLLECTION) in world.log
    assert not {"asks", "undo", "version"} & set(_names(world))
    assert world.target_versions == [40, 41, 42]
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked on the copy"}}
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_removals_raise_above_every_version_is_read_back_by_the_next_removal(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A redaction in the mirror deleted its change requests after the copy, an agent filed
    an ask on the copy, and the move stopped. Its removal carries nothing back over that
    redaction and stores the key's stamp for the collection's checks raised above every
    version, and its purge call after the raise then fails, the copy and the ask left.
    Fails when the raise is not stored, or the next move, which removes the copy first,
    does not read it back: its check would count the ask from the move's stamp again. It
    counts none, removes the copy with the ask, and moves the decision."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.redacted_after_copy = {MIRROR}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    purge = decision_moves.decision_purge.purge_keys
    fails = [True]

    async def left_after_the_raise(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        if fails[0] and kw["asks_since"].get(KEY) == decision_moves._ABOVE_EVERY_VERSION:
            raise OverloadedError("the store is busy")
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_moves.decision_purge, "purge_keys", left_after_the_raise)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert "asks" not in _names(world)
    assert world.target_versions == [40, 41, 42]
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked before", "asked on the copy"}}
    raised = {"from": MIRROR, "since": STAMP, "raised": {COLLECTION: 2**63 - 1}}
    assert [v.body for v in world.control.keys.values()] == [raised]
    fails[0], world.copy_fails = False, None
    world.redacted_after_copy, world.filed_after_copy = set(), {}
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert ("asks left", COLLECTION) not in world.log
    assert "asks" not in _names(world)
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.control.keys == {}


@pytest.mark.parametrize(("authority", "left"), [("clickhouse", "busy"), ("postgres", "purging")])
def test_a_head_moved_once_an_ask_was_carried(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str, left: str
) -> None:
    """A pin written at the source between the carry of an ask filed after the copy and
    the purge's next call. Under ClickHouse alone the purge that found the ask missing ran
    no delete, so the pin is a write the move missed: fails when the key is not `busy`
    with the source kept whole and the copy removed. Under Postgres the authority's
    deletes ran before the check, so the copy may hold the only head: the key is left
    `purging` with the copy kept."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.moved_later, world.pg = True, authority == "postgres"
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, left)
    assert ("asks", MIRROR, COLLECTION, KEY, [ID]) in world.log
    assert _asks(world)[MIRROR] == {"asked before", "asked after"}
    if authority == "clickhouse":
        assert world.log[-2:] == [("undo", [KEY]), ("released", ID)]
        assert (world.target_versions, _asks(world)[COLLECTION]) == ([], set())
    else:
        assert "undo" not in _names(world)
        assert world.target_versions == [40, 41, 42]


def test_a_finished_move_with_no_stamp_stored_keeps_a_key_whose_target_lacks_a_request(
    world: _World,
) -> None:
    """The source's head is gone and its copy landed: a purge whose Postgres deletes ran
    found an ask filed after the copy missing at the target and its carry failed, and the
    control state holds no stamp of that move (a move of an older build stores none). The
    later call cannot tell that ask from one a redaction deleted at the target. Fails when
    it purges the source, deleting the ask, or carries every request back. The key stays
    `purging`, the ask in place."""
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.records_there = True
    world.asks = {MIRROR: {"asked before": BEFORE, "asked after": AFTER}, COLLECTION: {}}
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert [e[0] for e in world.log] == ["purge", "asks left"]
    assert _asks(world) == {MIRROR: {"asked before", "asked after"}, COLLECTION: set()}


def test_a_carry_that_failed_is_finished_by_a_later_call_with_the_moves_stamp(
    world: _World,
) -> None:
    """Under Postgres the purge deletes the source's head before it checks the change
    requests. The carry of an ask filed after the copy failed once, so the key is left
    `purging`, and a redaction then deleted at the target the request the copy brought
    there. The next call finds no head at the source. Fails when that call leaves the key
    `purging` for good, not telling the ask from the redacted request, or carries the
    redacted one back. The move stored its stamp until its purge is confirmed
    (`_keep_stamps`): the later call carries the ask with it, purges the source and deletes
    the stamp."""
    world.pg = True
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.carries_fail = 1
    assert _move() == decision_moves.Moved(KEY, "purging")
    (stamp,) = world.control.keys.values()
    assert (stamp.key, stamp.body) == (
        f"decision_move_stamp:{ORG}/{ID}",
        {"from": MIRROR, "since": STAMP},
    )
    assert _asks(world) == {MIRROR: {"asked before", "asked after"}, COLLECTION: {"asked before"}}
    # The authority's deletes ran: the source's head is gone, and the copy's serves.
    world.head, world.there = None, _row(namespace=COLLECTION)
    world.asks[COLLECTION] = {}
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: {"asked after"}}
    assert [e[:2] for e in world.log if e[0] in ("purge", "asks left", "asks")] == [
        ("purge", [MIRROR]),
        ("asks left", MIRROR),
        ("asks", MIRROR),
        ("purge", [MIRROR]),
    ]
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_an_ask_whose_insert_runs_as_the_move_draws_its_stamp_is_copied(
    world: _World, authority: str
) -> None:
    """An ask filed at the source drew its version before the move drew its stamp, and its
    insert still runs when the move copies. Fails when the copy reads the requests before it
    lands: the purge counts only requests newer than the stamp, so it deletes the ask with
    the source. The move draws its stamp once no request below it can still land
    (`decision_purge.request_stamp`): under ClickHouse alone inside the fence that takes
    every stripe of the namespace, one of which the ask holds until its insert lands, and
    under Postgres before it reads and waits out the namespace's content sends, whose rows
    commit before their asks draw a version. A move done leaves no stamp stored."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.in_flight = {"asked as the move began": BEFORE + 1}
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {
        MIRROR: set(),
        COLLECTION: {"asked before", "asked as the move began"},
    }
    assert world.control.keys == {}


def test_a_move_whose_stamp_the_fence_refuses_copies_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move copies while the fence its stamp is drawn in is busy: a request
    whose insert still runs could be older than the stamp and missed by the copy. The key
    is `busy` with nothing written."""

    @contextlib.asynccontextmanager
    async def busy(names: list[str], **_: Any) -> AsyncIterator[Any]:
        if names:
            raise decision_purge.lease_writes.FenceUnavailableError("busy", kind="busy")
        yield None

    monkeypatch.setattr(decision_purge.lease_writes, "fenced_many", busy)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert (world.written, world.control.keys) == ([], {})


def test_a_key_whose_stamp_is_not_stored_is_not_copied(world: _World) -> None:
    """Fails when a move copies a decision whose stamp is not stored: a carry that then
    failed, or a removal of the copy left unconfirmed, would leave a key or a copy that no
    later call can finish. The key is `busy` with nothing written, the source whole."""
    world.control.fails = True
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert (world.written, world.control.keys) == ([], {})
    assert "purge" not in _names(world)


def test_a_copy_whose_carry_failed_is_removed_by_a_later_widening_with_the_moves_stamp(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move stopped after an agent filed an ask on its copy, and its removal's carry of
    that ask to the mirror failed, so the copy is left. Fails when the widening that finds
    the copy later cannot carry the ask and leaves the copy for good, or removes it with the
    ask. The move's stamp stays stored while its copy is left; the later removal carries
    the ask with it, removes the copy and deletes the stamp."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    world.carries_fail = 1
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert _asks(world) == {
        MIRROR: {"asked before"},
        COLLECTION: {"asked before", "asked on the copy"},
    }
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    left = asyncio.run(
        decision_moves._remove_strays(
            ORG, [KEY], from_store=MIRROR, to_store=COLLECTION, until=FOREVER
        )
    )
    assert left == decision_moves._Strays()
    assert _asks(world) == {MIRROR: {"asked before", "asked on the copy"}, COLLECTION: set()}
    assert (world.target_versions, world.control.keys) == ([], {})


@pytest.mark.parametrize("left", ["copy cut before its records", "edges", "head taken"])
def test_a_key_gone_when_its_move_is_finished_leaves_no_stamp(world: _World, left: str) -> None:
    """A move stored its stamp and stopped before its purge, and the source's rows went
    since, by another writer. The next call finds at the target a copy cut before its
    records, or only the copy's edges, and removes it, or a head another write put there
    under another memory id, and writes the copy's edges `deleted`: the key is `gone`.
    Fails when the stamp stays, which no later call of the move reads: it would hold the
    decision's namespace and its org until the org's deletion."""
    world.head, world.target_edges = None, True
    world.there = {
        "copy cut before its records": _row(namespace=COLLECTION),
        "edges": None,
        "head taken": _row(namespace=COLLECTION, memory_id=OTHER_ID),
    }[left]
    world.other_edge = left == "head taken"
    key = f"decision_move_stamp:{ORG}/{ID}"
    world.control.keys[key] = control_state.Versioned(
        key, 1, "g", "", {"from": MIRROR, "since": STAMP}
    )
    assert _move() == decision_moves.Moved(KEY, "gone")
    assert world.control.keys == {}


def test_a_stamp_drop_deletes_only_the_stamp_its_call_used(control: _Control) -> None:
    """`_finish_gone` deletes a stamp without the decision's review lease, so a move of the
    same memory id holding it may have stored its own since. Fails when a drop deletes a
    stamp other than the one it used: a stamp drawn later, or one of a move from the other
    store; the one it used goes."""
    key = f"decision_move_stamp:{ORG}/{ID}"
    control.keys[key] = control_state.Versioned(key, 1, "g", "", {"from": MIRROR, "since": AFTER})

    def drop(stamp: decision_moves._Stamp, from_store: str) -> None:
        asyncio.run(decision_moves._drop_stamps(ORG, {ID: stamp}, from_store=from_store))

    drop(decision_moves._Stamp(STAMP), MIRROR)
    drop(decision_moves._Stamp(AFTER), COLLECTION)
    drop(decision_moves._Stamp(AFTER, {MIRROR: RAISED}), MIRROR)
    assert [v.body for v in control.keys.values()] == [{"from": MIRROR, "since": AFTER}]
    drop(decision_moves._Stamp(AFTER), MIRROR)
    assert control.keys == {}


@pytest.mark.parametrize("carried_to", [COLLECTION, MIRROR])
def test_a_carried_request_a_redaction_deleted_is_not_carried_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, carried_to: str
) -> None:
    """A purge found an ask missing where the decision goes: one filed at the source after
    the copy (to the collection), or one filed on the copy of a move that then stopped,
    whose removal carries it to the mirror. Its carry landed, and a redaction there, which
    takes no lease, then deleted the decision's change requests. Fails when the purge's
    next check counts the carried ask again and carries it back, where it quotes or answers
    the redacted text: the carry draws a stamp before its copy, as the move does, and
    raises the key's to it once it lands."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.drawn = [STAMP, RAISED]
    world.redacted_after_carry = {carried_to}
    if carried_to == COLLECTION:
        world.filed_after_copy = {MIRROR: {"asked after"}}
        _labels_carried(monkeypatch, world, held_in=MIRROR)
        assert _move() == decision_moves.Moved(KEY, "")
    else:
        world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
        world.copy_fails = RuntimeError("the store refused")
        _labels_carried(monkeypatch, world, held_in=COLLECTION)
        assert _move() == decision_moves.Moved(KEY, "failed")
        assert world.target_versions == []
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert [e[0] for e in world.log].count("asks") == 1
    assert world.control.keys == {}


def test_a_later_call_does_not_carry_back_a_request_deleted_after_its_carry(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a carry of an ask filed after the copy landed and raised the move's
    stamp, and a pin written at the source then left the key `purging` with the source's
    head gone. A redaction in the collection then deleted the decision's change requests.
    Fails when the stamp stored for the next call is not the raised one: that call would
    carry the ask back, quoting or answering the redacted text."""
    world.pg, world.moved_later = True, True
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.drawn = [STAMP, RAISED]
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert [v.body for v in world.control.keys.values()] == [
        {"from": MIRROR, "since": STAMP, "raised": {MIRROR: RAISED}}
    ]
    world.asks[COLLECTION] = {}
    world.head, world.there, world.moved_later = None, _row(namespace=COLLECTION), False
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert "asks" not in _names(world)
    assert world.control.keys == {}


def test_a_later_removal_does_not_carry_back_a_request_deleted_after_its_carry(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move stopped after an agent filed an ask on its copy; its removal carried the ask
    to the mirror and raised the move's stamp, but the removal was not confirmed in time,
    so the copy is left. A redaction in the mirror then deleted the decision's change
    requests. Fails when the widening that finds the copy later carries the ask back from
    the copy, quoting or answering the redacted text, or keeps the copy or the stamp."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {COLLECTION: {"asked on the copy"}}
    world.copy_fails = RuntimeError("the store refused")
    world.drawn = [STAMP, RAISED]
    world.undo_confirmed_after = 99
    _labels_carried(monkeypatch, world, held_in=COLLECTION)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
        assert _move() == decision_moves.Moved(KEY, "failed")
    assert [v.body for v in world.control.keys.values()] == [
        {"from": MIRROR, "since": STAMP, "raised": {COLLECTION: RAISED}}
    ]
    assert _asks(world)[MIRROR] == {"asked before", "asked on the copy"}
    world.asks[MIRROR], world.undo_confirmed_after = {}, 0
    world.log.clear()
    left = asyncio.run(
        decision_moves._remove_strays(
            ORG, [KEY], from_store=MIRROR, to_store=COLLECTION, until=FOREVER
        )
    )
    assert left == decision_moves._Strays()
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert "asks" not in _names(world)
    assert (world.target_versions, world.control.keys) == ([], {})


def test_a_stamp_raise_changes_only_the_stamp_its_call_used(control: _Control) -> None:
    """A carry raises the move's stored stamp without the decision's review lease when a
    later call finishes the move, so a move of the same memory id holding it may have
    stored its own since. Fails when a raise writes over a stamp other than the one its
    call stored, raises the stored one where it left the control state as it was, or
    raises the other store's: each store's raise bounds that store's checks alone. The
    call's own checks count from the raise, stored or not."""
    key = f"decision_move_stamp:{ORG}/{ID}"
    control.keys[key] = control_state.Versioned(key, 1, "g", "", {"from": MIRROR, "since": AFTER})

    def lift(since: int, from_store: str) -> tuple[int, int, int]:
        stamps = decision_moves._Stamps.held(
            from_store, {ID: decision_moves._Stamp(since)}, {KEY: ID}
        )
        asyncio.run(decision_moves._raise_stamps(ORG, stamps, {ID: RAISED}, namespace=MIRROR))
        return (
            stamps.stored[ID].of(MIRROR),
            stamps.used[ID].of(MIRROR),
            stamps.used[ID].of(COLLECTION),
        )

    assert lift(STAMP, MIRROR) == (STAMP, RAISED, STAMP)
    assert lift(AFTER, COLLECTION) == (AFTER, RAISED, AFTER)
    assert [v.body for v in control.keys.values()] == [{"from": MIRROR, "since": AFTER}]
    assert lift(AFTER, MIRROR) == (RAISED, RAISED, AFTER)
    assert [v.body for v in control.keys.values()] == [
        {"from": MIRROR, "since": AFTER, "raised": {MIRROR: RAISED}}
    ]


def test_a_stamp_raise_read_back_after_its_own_write_is_the_one_stored(
    control: _Control, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`control_state.mutate` decides again on what it reads back when its write reads as
    lost though it landed. Fails when the raise, finding its own raised body there, answers
    that it left the stamp as it was: the call would keep the lower stamp as stored, and
    its drop, comparing with it, would leave the raised stamp in the control state."""
    key = f"decision_move_stamp:{ORG}/{ID}"
    control.keys[key] = control_state.Versioned(key, 1, "g", "", {"from": MIRROR, "since": STAMP})
    real_cas = control.cas

    async def lost(key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        await real_cas(key, rev, gen, body)
        return False

    monkeypatch.setattr(control, "cas", lost)
    stamps = decision_moves._Stamps.held(MIRROR, {ID: decision_moves._Stamp(STAMP)}, {KEY: ID})
    asyncio.run(decision_moves._raise_stamps(ORG, stamps, {ID: RAISED}, namespace=MIRROR))
    assert stamps.stored[ID] == decision_moves._Stamp(STAMP, {MIRROR: RAISED})
    monkeypatch.setattr(control, "cas", real_cas)
    asyncio.run(decision_moves._drop_stamps(ORG, stamps.stored_of([ID]), from_store=MIRROR))
    assert control.keys == {}


@pytest.mark.parametrize("removed", ["in the call", "by a later removal"])
def test_a_carry_out_of_the_source_leaves_the_removals_check_of_the_copy_as_drawn(
    world: _World, monkeypatch: pytest.MonkeyPatch, removed: str
) -> None:
    """Under ClickHouse alone an ask filed at the mirror after the copy is carried to the
    collection, and the carry raises the mirror's stamp above an ask an agent filed on the
    copy in the collection meanwhile. A pin at the mirror then stops the move, whose copy is
    removed, in the call or, its carry failing there, by a later widening. Fails when the
    removal's check of the collection counts from the mirror's raise: it skips the ask filed
    on the copy, and the removal deletes it, never carried, though its caller was told it
    was recorded. The removal counts from the move's own stamp for the collection, carries
    the ask to the mirror, and its stamp goes once the copy is removed."""
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}, COLLECTION: {"asked on the copy"}}
    world.drawn = [STAMP, RAISED]
    world.moved_later = True
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    if removed == "by a later removal":
        world.carries_fail_out_of = {COLLECTION}
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert ("asks", MIRROR, COLLECTION, KEY, [ID]) in world.log
    if removed == "by a later removal":
        assert [v.body for v in world.control.keys.values()] == [
            {"from": MIRROR, "since": STAMP, "raised": {MIRROR: RAISED}}
        ]
        assert _asks(world)[COLLECTION] == {"asked before", "asked after", "asked on the copy"}
        world.carries_fail_out_of = set()
        left = asyncio.run(
            decision_moves._remove_strays(
                ORG, [KEY], from_store=MIRROR, to_store=COLLECTION, until=FOREVER
            )
        )
        assert left == decision_moves._Strays()
    assert _asks(world) == {
        MIRROR: {"asked before", "asked after", "asked on the copy"},
        COLLECTION: set(),
    }
    assert (world.target_versions, world.control.keys) == ([], {})


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_request_filed_between_the_stamp_and_the_copy_a_redaction_deleted_stays_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """An agent filed an ask at the mirror after the move drew its stamp and before its copy
    of the change requests, and one after the copy; a redaction in the collection, which
    takes no lease, then deleted the decision's requests there. Fails when the purge carries
    back a request the redaction deleted, where it quotes or answers the redacted text, or
    deletes one it never saw. The move's copy reads the requests at or below its stamp
    alone, every one of which landed before the stamp was drawn, so the ask filed since is
    not in it: the purge's check finds the collection lacks both asks and carries them."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_before_copy = {"asked between": BETWEEN}
    world.redacted_after_copy = {COLLECTION}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "")
    filed = {"asked before", "asked between", "asked after"}
    assert _asks(world) == {MIRROR: set(), COLLECTION: filed - world.asks_redacted[COLLECTION]}
    assert world.asks_redacted[COLLECTION] == {"asked before"}
    assert world.control.keys == {}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_request_filed_between_a_carrys_stamp_and_its_copy_a_redaction_deleted_stays_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A purge found an ask filed at the mirror after the copy missing in the collection,
    and an agent filed another after the carry drew its stamp and before its copy; a
    redaction in the collection then deleted the decision's requests there. Fails when a
    request the redaction deleted is carried back, or one it never saw is deleted with the
    mirror. The carry copies the requests at or below the stamp it drew, to which it raises
    the key's, so the ask filed since is not in it: the next check finds the collection
    lacks that ask alone and carries it."""
    world.pg = authority == "postgres"
    world.asks[MIRROR] = {"asked before": BEFORE}
    world.filed_after_copy = {MIRROR: {"asked after"}}
    world.filed_during_carry = {"asked during the carry": DURING}
    world.redacted_after_carry = {COLLECTION}
    _labels_carried(monkeypatch, world, held_in=MIRROR)
    assert _move() == decision_moves.Moved(KEY, "")
    filed = {"asked before", "asked after", "asked during the carry"}
    assert _asks(world) == {MIRROR: set(), COLLECTION: filed - world.asks_redacted[COLLECTION]}
    assert world.asks_redacted[COLLECTION] == {"asked before", "asked after"}
    assert [e[0] for e in world.log].count("asks") == 2
    assert world.control.keys == {}


def test_a_carry_raises_only_the_stamps_of_the_keys_it_carried(world: _World) -> None:
    """A purge found two keys lacking a request at the target, and the carry of the first
    failed. Fails when the carry raises the stamp of a key it did not carry: that key's
    next check would skip a request written since its own stamp, and its purge would delete
    it uncarried. The carried key's stamp is raised, in the call and as stored."""
    ids = {KEY: ID, OTHER_KEY: OTHER_ID}
    since = asyncio.run(decision_purge.request_stamp(ORG, MIRROR))
    assert asyncio.run(decision_moves._keep_stamps(ORG, ids, from_store=MIRROR, since=since)) == [
        KEY,
        OTHER_KEY,
    ]
    world.asks[MIRROR] = {"asked after": AFTER}
    # The stamps the two carries draw, the first of which fails.
    world.carries_fail, world.drawn = 1, [AFTER, RAISED]
    stamps = decision_moves._Stamps.held(
        MIRROR, {i: decision_moves._Stamp(STAMP) for i in ids.values()}, ids
    )
    carried = asyncio.run(
        decision_moves._carry_asks(
            ORG,
            {KEY: {ID}, OTHER_KEY: {OTHER_ID}},
            from_store=MIRROR,
            to_store=COLLECTION,
            renamed={},
            stamps=stamps,
        )
    )
    assert carried == {OTHER_KEY}
    assert stamps.by_key(MIRROR) == {KEY: STAMP, OTHER_KEY: RAISED}
    assert {
        k[len("decision_move_stamp:acme/") :]: v.body for k, v in world.control.keys.items()
    } == {
        ID: {"from": MIRROR, "since": STAMP},
        OTHER_ID: {"from": MIRROR, "since": STAMP, "raised": {MIRROR: RAISED}},
    }


def test_a_key_whose_head_moved_keeps_its_stamp_for_the_removal_of_its_copy(
    world: _World,
) -> None:
    """A pin at the mirror between the copy and the purge leaves the key `busy`, and the
    removal of its copy is not confirmed in the call. Fails when the move deletes the stamp
    before that removal: the widening that finds the copy later would carry nothing, and a
    copy holding an ask filed on it would be left for good. The stamp stays until that
    removal, which deletes it."""
    world.moved_first = {KEY}
    world.undo_confirmed_after = 99
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
        assert _move() == decision_moves.Moved(KEY, "busy")
    assert [v.body for v in world.control.keys.values()] == [{"from": MIRROR, "since": STAMP}]
    world.undo_confirmed_after = 0
    left = asyncio.run(
        decision_moves._remove_strays(
            ORG, [KEY], from_store=MIRROR, to_store=COLLECTION, until=FOREVER
        )
    )
    assert left == decision_moves._Strays()
    assert (world.target_versions, world.control.keys) == ([], {})


def test_a_head_moved_after_the_deletes_ran_keeps_the_copy(world: _World) -> None:
    """Fails when a head found moved on a purge's later call, once its deletes ran, takes
    the copy away, the one place the decision may now be held."""
    world.confirmed_after, world.moved_later = 9, True
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert world.purges == 2
    assert "undo" not in _names(world)


def test_a_removal_not_confirmed_at_first_is_asked_again(world: _World) -> None:
    """Fails when the removal of a copy a stopped move left is asked once: its first call
    seldom confirms, as the history's delete is never awaited, so the copy's edges would
    stay live and its link set sent, for a key the target holds no row of."""
    world.unsent, world.undo_confirmed_after = {KEY}, 1
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert world.log[-3:] == [("undo", [KEY]), ("undo", [KEY]), ("released", ID)]
    assert not world.target_edges


def test_a_removed_copys_history_still_being_deleted_leaves_the_key_busy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move writes over a copy whose removal still deletes its history at the
    target: the version copy would take the versions that history lists for copied, the
    target would hold no row of them, and the source's purge would leave the decision
    nowhere. The move runs that removal again first (`_finish_removals`), and while it is
    not confirmed the key is `busy` with nothing copied."""
    world.target_versions = [40, 41, 42]
    world.undo_confirmed_after = 10**6
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert set(_names(world)) == {"lease", "undo", "released"}
    assert world.target_versions == [40, 41, 42]


def test_a_move_past_its_budget_takes_no_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move waits for another lease once its budget is spent, which a
    widening of many keys a second holder holds would wait for each in turn."""
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", -1.0)
    assert _move() == decision_moves.Moved(KEY, "later")
    assert world.log == []


def _move_keys(*keys: str) -> dict[str, str]:
    """`keys` moved together, their leases held at once, with one purge of the source."""
    return asyncio.run(
        decision_moves._move_keys(
            ORG,
            keys,
            from_store=MIRROR,
            to_store=COLLECTION,
            renamed={},
            set_keys=decision_moves.WIDENED,
            until=FOREVER,
        )
    )


def _linked_pair(world: _World) -> None:
    """`KEY` and `OTHER_KEY` in the source, each linking to the other there and to
    `LINK`, a decision that does not move."""
    world.there = _row(namespace=COLLECTION)
    world.links = {
        (MIRROR, KEY): sorted([ScopeLink("restates", decision_address(MIRROR, OTHER_KEY)), LINK]),
        (MIRROR, OTHER_KEY): sorted([ScopeLink("restates", decision_address(MIRROR, KEY)), LINK]),
    }


def _linking(store: str, to: str) -> list[ScopeLink]:
    return sorted([ScopeLink("restates", decision_address(store, to)), LINK])


def test_a_link_between_two_decisions_of_one_move_names_where_they_land(
    world: _World,
) -> None:
    """Fails when a link between two decisions moved together is lost, or keeps an address
    in the source, which the purge erases; or when a link to a decision that does not move
    is rewritten."""
    _linked_pair(world)
    assert _move_keys(KEY, OTHER_KEY) == {KEY: "", OTHER_KEY: ""}
    assert world.links == {
        (COLLECTION, KEY): _linking(COLLECTION, OTHER_KEY),
        (COLLECTION, OTHER_KEY): _linking(COLLECTION, KEY),
    }


def test_a_link_between_two_decisions_moved_apart_names_where_they_land(world: _World) -> None:
    """Fails when the links between two decisions moved by two calls (two purges of a
    widening, or two assignments) are lost: the first purge must name the moved decision
    in the collection in the set of the one that stays, which the second move copies,
    and the second purge the other in the set of the first, now in the collection."""
    _linked_pair(world)
    assert _move_keys(KEY) == {KEY: ""}
    assert world.links == {
        (MIRROR, OTHER_KEY): _linking(COLLECTION, KEY),
        (COLLECTION, KEY): _linking(MIRROR, OTHER_KEY),
    }
    assert _move_keys(OTHER_KEY) == {OTHER_KEY: ""}
    assert world.links == {
        (COLLECTION, KEY): _linking(COLLECTION, OTHER_KEY),
        (COLLECTION, OTHER_KEY): _linking(COLLECTION, KEY),
    }


@pytest.mark.parametrize("stopped", ["links not sent", "written since the copy"])
def test_a_link_to_a_decision_of_the_move_that_stays_names_it_where_it_stays(
    world: _World, stopped: str
) -> None:
    """Fails when the move of one of two linked decisions loses a link between them once
    the other stops after its copy and stays in the source: the purge must name the moved
    one in the collection in the set the staying one keeps, and the moved one must keep
    naming the staying one in the source, with nothing left of the removed copy's set."""
    _linked_pair(world)
    if stopped == "links not sent":
        world.unsent = {OTHER_KEY}
    else:
        world.moved_first = {OTHER_KEY}
    assert _move_keys(KEY, OTHER_KEY) == {KEY: "", OTHER_KEY: "busy"}
    assert ("undo", [OTHER_KEY]) in world.log
    assert world.links == {
        (MIRROR, OTHER_KEY): _linking(COLLECTION, KEY),
        (COLLECTION, KEY): _linking(MIRROR, OTHER_KEY),
    }


def test_a_decision_rewritten_before_its_lease_is_busy(world: _World) -> None:
    """Fails when a move copies a decision whose row was replaced (another memory id)
    between its read and its lease, under a lease that no longer covers it."""
    world.head_later = _row(memory_id=OTHER_ID)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert _names(world) == ["lease", "released"]


def test_a_version_only_the_authority_holds_leaves_the_key_busy(world: _World) -> None:
    """Fails when, under Postgres, a move copies the versions ClickHouse holds while the
    authority's journal holds one it does not yet, and purges the source with that
    version uncopied; or when it writes anything at the target first, its records
    included, which go last; or when that `busy`, answered before any write, runs the
    undo, which would remove a copy an earlier run left there that the next move goes on
    from."""
    world.pg, world.journal_only = True, [43]
    # An earlier run's copy, stopped after its first version.
    world.target_versions, world.there = [40], _row(namespace=COLLECTION)
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert not {"version", "records", "purge", "undo"} & set(_names(world))
    assert world.written == []
    assert world.log[-1] == ("released", ID)
    world.journal_only = []
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")


@pytest.mark.parametrize("why", ["", "changed"])
def test_a_moves_first_step_runs_under_the_lease_its_copy_holds(world: _World, why: str) -> None:
    """Fails when a move's first step runs outside the review lease the copy takes, or
    after any copy, so what it takes off the decision could come back before the copy;
    or when a step that answers why not still copies, links or purges anything."""

    async def before_copy() -> str:
        world.log.append(("before",))
        return why

    got = asyncio.run(
        decision_moves.move(
            ORG,
            KEY,
            from_store=MIRROR,
            to_store=COLLECTION,
            to_key=KEY,
            set_keys=decision_moves.WIDENED,
            before_copy=before_copy,
        )
    )
    assert got == decision_moves.Moved(KEY, why)
    names = [entry[0] for entry in world.log]
    if why:
        assert names == ["lease", "before", "released"]
    else:
        assert names[:2] == ["lease", "before"] and "records" in names
        assert names.index("purge") < names.index("released")


def test_a_gone_decision_is_not_moved(world: _World) -> None:
    """Fails when a key with no row at the source and no copy at the target is purged or
    reported as moved, and when one whose copy landed is not purged and audited under the
    id the target holds."""
    world.head = None
    assert _move() == decision_moves.Moved(KEY, "gone")
    assert world.log == []
    world.target_edges, world.there = True, _row(namespace=COLLECTION)
    world.records_there = True
    assert _move() == decision_moves.Moved(KEY, "")
    assert _names(world) == ["purge", "audit"]
    assert ("purge", [MIRROR], "moved", None) in world.log


@pytest.mark.parametrize(
    ("pinned", "source_records", "to_key"),
    [("live", False, KEY), ("", True, KEY), ("retired", False, KEY), ("", True, NEW_KEY)],
    ids=[
        "an edge of the copy names a record",
        "the source still holds records, its edges never placed",
        "only a retired edge names one",
        "the source still holds records, the copy under another key",
    ],
)
def test_a_copy_stopped_before_its_records_is_no_landed_copy(
    world: _World, pinned: str, source_records: bool, to_key: str
) -> None:
    """A move wrote the decision's head and edges at the target and stopped before its
    records, which go last; the source's rows went since, by another writer than the move,
    whose purge runs only once the records landed. What shows it: an edge of the copy, in
    any state, that names a record, as a placement pins one, or records the source's key
    still holds, as a memory retention window or a purge stopped before its record deletes
    leaves them under a decision whose edges no placement pinned. Fails when that copy is
    taken for a landed move, which would purge the source's records and keep a decision
    with no record at the target, or when it is not removed at the head's version, at the
    key it was copied to. Fails too when the source's records are looked for at that key
    rather than the source's own, or when the copy's edges are read where the source's
    records already show the cut."""
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.pinned, world.source_records = pinned, source_records
    assert _move(to_key) == decision_moves.Moved(KEY, "gone")
    assert world.log == [("undo", [to_key])]
    assert not world.target_edges
    assert ("records", MIRROR, [KEY]) in world.read
    edges_read = [r for r in world.read if r[0] == "edges"]
    assert edges_read == ([] if source_records else [("edges", COLLECTION, [to_key])])


def test_the_copy_of_a_decision_with_no_record_finishes_its_move(world: _World) -> None:
    """A move of a decision with no record, as a pinned decision whose record write failed
    after its row: the source's key holds no record in any version and no edge names one.
    The move copied every row and sent the source's purge, which was not confirmed, and
    the source's head went. Fails when its copy, which holds no record because the
    decision has none, is taken for a move stopped before its records and removed, which
    would delete the decision from both stores. The source's purge is finished instead
    and the move audited."""
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.pinned, world.source_records = "", False
    assert _move() == decision_moves.Moved(KEY, "")
    assert _names(world) == ["purge", "audit"]
    assert ("purge", [MIRROR], "moved", None) in world.log


AUDIT_VERSION = decision_moves.decision_current.audit_version
REMOVAL = "docs#2:default_label"


@pytest.mark.parametrize("path", ["copied", "finished"])
def test_the_audit_row_of_a_move_carries_the_label_of_the_decision_it_moved(
    world: _World, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A narrowing moves a collection's decision into the mirror with its label columns,
    and a widening moves it back: a move of a decision that carries its document's removal
    entry, done whole (`copied`) or finished once the source's rows went (`finished`,
    `_finish_gone`), which writes nothing a note reaches. Fails when its `moved` row,
    filed under the collection, carries no label of the decision, so every reader of the
    collection would be served the decision's key and memory id, a reader the removal
    hides included. A reader that holds the entry is served it."""
    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
        emitted.append(subject)
        return "h"

    monkeypatch.setattr(decision_moves.decision_current, "audit_version", AUDIT_VERSION)
    monkeypatch.setattr(audit, "emit", emit)
    if path == "copied":
        world.head = _row(reach_removed=[REMOVAL])
    else:
        world.head, world.target_edges = None, True
        world.there = _row(namespace=COLLECTION, reach_removed=[REMOVAL])
        world.pinned, world.source_records = "", False
    assert _move() == decision_moves.Moved(KEY, "")
    (moved,) = emitted
    assert (moved["action"], moved["memory_id"]) == ("moved", ID)
    served = asyncio.run(
        served_with_and_without(monkeypatch, "decision.version", ORG, COLLECTION, moved, REMOVAL)
    )
    assert served == [True, False]


def test_edges_a_removed_copy_left_are_no_landed_copy(world: _World) -> None:
    """Fails when the edges a copy's removal left at the target, with no head there, are
    taken for a landed copy, which would report a move that never happened, or when that
    removal is not finished: the key is `purging` until it is confirmed, then `gone`."""
    world.head, world.target_edges = None, True
    world.undo_confirmed_after = 99
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
        assert _move() == decision_moves.Moved(KEY, "purging")
    world.log.clear()
    world.undo_confirmed_after = 0
    assert _move() == decision_moves.Moved(KEY, "gone")
    assert world.log == [("undo", [KEY])]


@pytest.mark.parametrize("stamped", [True, False], ids=["stamp stored", "no stamp stored"])
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_copy_whose_source_went_is_removed_with_the_asks_filed_on_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, authority: str, stamped: bool
) -> None:
    """A move wrote the decision's head and edges at another key of the target and stopped
    before its records, an agent filed an ask on the copy, and the decision purge then
    took the source's rows and their change requests, so no store holds the decision any
    more. Fails when the removal of that copy (`_finish_gone`) carries the ask to the
    source, where it would lie under a memory id with no head, closed by its next reader
    and its text kept after the purge, or when it checks the requests and leaves a copy
    with no stamp `purging` for good: nothing there changes again. The copy goes with its
    requests, the links to it dropped, and the move's stamp is deleted."""
    world.pg = authority == "postgres"
    world.head, world.target_edges, world.there = None, True, _row(namespace=COLLECTION)
    world.asks = {MIRROR: {}, COLLECTION: {"asked before": BEFORE, "asked on the copy": AFTER}}
    if stamped:
        key = f"decision_move_stamp:{ORG}/{ID}"
        body = {"from": MIRROR, "since": STAMP}
        world.control.keys[key] = control_state.Versioned(key, 1, "g", "", body)
    asked: list[tuple[Any, ...]] = []
    purge = decision_moves.decision_purge.purge_keys

    async def recorded(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        asked.append((kw["moved_to"], kw.get("asks_in"), dict(kw.get("asks_since", {}))))
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_moves.decision_purge, "purge_keys", recorded)
    assert _move(NEW_KEY) == decision_moves.Moved(KEY, "gone")
    assert _asks(world) == {MIRROR: set(), COLLECTION: set()}
    assert world.log == [("undo", [NEW_KEY])]
    assert asked == [(None, None, {})]
    assert (world.target_edges, world.control.keys) == (False, {})


@dataclass
class _Lineage:
    """Rows, edges, records and content authors of the source's decisions, the
    collection's heads and edges, and which documents have a copy in either."""

    rows: dict[str, Any] = field(default_factory=dict)
    edges: dict[str, list[LineageEdge]] = field(default_factory=dict)
    authors: dict[str, str] = field(default_factory=dict)
    records: dict[str, str] = field(default_factory=dict)
    there: dict[str, Any] = field(default_factory=dict)
    there_edges: dict[str, list[LineageEdge]] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)  # mirror addresses whose copy was deleted
    sent: set[str] = field(default_factory=set)  # collection addresses holding a copy


@pytest.fixture
def lineage(monkeypatch: pytest.MonkeyPatch) -> _Lineage:
    held = _Lineage()
    m = decision_moves

    async def source_keys(
        org: str, namespace: str, name: str, states: Any, *, uri_suffix: str = "", **_: Any
    ) -> list:
        return sorted(
            k
            for k, edges in held.edges.items()
            if any(
                e.source_name == name and e.source_uri.endswith(uri_suffix) and e.state in states
                for e in edges
            )
        )

    async def head_facts(org: str, namespace: str, uris: Any) -> dict[str, Any]:
        if namespace == MIRROR:
            return {u: SimpleNamespace(deleted=u in held.gone) for u in uris}
        return {u: SimpleNamespace(deleted=False) for u in uris if u in held.sent}

    async def heads(idents: list[tuple], **kw: Any) -> dict[tuple, Any]:
        stored = {MIRROR: held.rows, COLLECTION: held.there}
        rows = {i: stored[i[1]][i[5]] for i in idents if i[5] in stored[i[1]]}
        if kw.get("include_tombstoned"):
            return rows
        return {i: r for i, r in rows.items() if r.tombstoned_at is None}

    async def edges_of(org: str, keys: list[Any], **_: Any) -> dict[Any, list[LineageEdge]]:
        stored = {MIRROR: held.edges, COLLECTION: held.there_edges}
        return {k: stored[k[0]].get(k[4], []) for k in keys}

    async def versions(org: str, namespace: str, keys: list[str]) -> dict[str, list]:
        return {
            k: [SimpleNamespace(status="active", record_json=held.records.get(k, "{}"))]
            for k in keys
        }

    async def authors(org: str, namespace: str, pairs: list[tuple[str, str]], **_: Any) -> dict:
        return {k: held.authors[k] for k, _ in pairs if k in held.authors}

    monkeypatch.setattr(m.store, "source_keys", source_keys)
    monkeypatch.setattr(m, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(m.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(m.decision_current, "held_versions_by_key", versions)
    monkeypatch.setattr(m.decision_sources, "content_authors", authors)
    monkeypatch.setattr(m.document_state, "head_facts", head_facts)
    return held


def _decision(held: _Lineage, key: str, *, author: str | None, **row: Any) -> Any:
    r = _row(key, memory_id=f"id-{key}", **row)
    held.rows[key] = r
    held.edges[key] = [_edge(r)]
    if author is not None:
        held.authors[key] = author
    return r


def test_the_dry_run_counts_from_lineage(lineage: _Lineage) -> None:
    """Fails when the dry run counts a decision another source also supports, one whose
    only edge from the source is neither live nor kept, one not served, or an earlier
    incarnation's edge; or does not count a pinned, edited or outcome-recorded decision,
    or one whose author was not read, as moving, and an unreviewed one, one whose only
    edge is kept included, as retiring: the rule a widening judges by."""
    _decision(lineage, "pinned", author=SYNC_WORKER_ACTOR, pinned=True)
    _decision(lineage, "edited", author="user:alice")
    _decision(lineage, "unknown", author=None)
    _decision(lineage, "outcome", author=SYNC_WORKER_ACTOR)
    lineage.records["outcome"] = '{"realized_outcome": "It shipped."}'
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    _decision(lineage, "mined-too", author=SYNC_WORKER_ACTOR)
    shared = _decision(lineage, "shared", author=SYNC_WORKER_ACTOR)
    lineage.edges["shared"].append(_edge(shared, "other.md", source_name="other"))
    kept = _decision(lineage, "kept-only", author=SYNC_WORKER_ACTOR)
    lineage.edges["kept-only"] = [_edge(kept, state="kept")]
    retired = _decision(lineage, "retired-edge", author=SYNC_WORKER_ACTOR)
    lineage.edges["retired-edge"] = [_edge(retired, state="retired")]
    _decision(lineage, "gone", author=SYNC_WORKER_ACTOR, tombstoned_at="2030-01-01")
    earlier = _decision(lineage, "earlier", author=SYNC_WORKER_ACTOR)
    lineage.edges["earlier"] = [_edge(earlier, memory_id="an-earlier-id")]
    got = asyncio.run(decision_moves.dry_run(ORG, MIRROR, SOURCE, source_id=SOURCE_ID))
    assert got == decision_moves.MoveCounts(move=4, retire=3)


def test_a_decision_a_person_restored_is_judged_frozen_whichever_edge_comes_first(
    lineage: _Lineage,
) -> None:
    """A decision a person restored, one own edge kept for the restore and another, before
    it, kept for a version a person attested. Fails when the move's judgement reads the
    frozen rule over the first kept edge alone: the restored decision is judged with no
    frozen reason, which a widening retires rather than moves."""
    r = _decision(lineage, "restored", author=SYNC_WORKER_ACTOR)
    lineage.edges["restored"] = [
        _edge(r, state="kept", cause="deleted", kept_by="attested"),
        _edge(r, f"page-2#{SOURCE_ID}", state="kept", cause="deleted", kept_by="restored"),
    ]
    judged = asyncio.run(decision_moves._judge(ORG, DOCS, ["restored"]))
    assert judged["restored"].frozen == "restored"


def test_a_narrowing_preview_counts_as_the_dry_run_and_lists_what_it_splits(
    lineage: _Lineage,
) -> None:
    """Fails when a narrowing's preview, from its one lineage read, counts other than the
    dry run, or leaves out of the decisions it judges by version a pinned one another
    source also supports, one whose only edge from the source is kept, or an unreviewed
    one another source supports too, or lists an unreviewed one only the source supports;
    or when a decision it judges is handed on without its head or any own edge, in any
    state, the split reads, or with an earlier incarnation's; or when the narrowing's own
    read finds other decisions to split, or other unreviewed ones to retire whole than
    those only the source supports."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    _decision(lineage, "edited", author="user:alice")
    shared = _decision(lineage, "shared", author=SYNC_WORKER_ACTOR, pinned=True)
    other = _edge(shared, "other.md", source_name="other")
    refused = _edge(shared, "refused.md", state="refused")
    earlier = _edge(shared, "earlier.md", memory_id="an-earlier-id")
    lineage.edges["shared"] += [other, refused, earlier]
    kept = _decision(lineage, "kept-only", author="user:alice")
    lineage.edges["kept-only"] = [_edge(kept, state="kept")]
    mixed = _decision(lineage, "mixed", author=SYNC_WORKER_ACTOR)
    lineage.edges["mixed"].append(_edge(mixed, "other.md", source_name="other"))
    counts, found = asyncio.run(decision_moves.narrowing_preview(ORG, MIRROR, SOURCE))
    assert counts == asyncio.run(decision_moves.dry_run(ORG, MIRROR, SOURCE))
    assert counts == decision_moves.MoveCounts(move=2, retire=1)
    assert sorted(found) == ["edited", "kept-only", "mixed", "shared"]
    assert (found["shared"].row, found["shared"].edges) == (
        shared,
        [_edge(shared), other, refused],
    )
    assert [k for k, f in sorted(found.items()) if not f.frozen] == ["mixed"]
    unreviewed, split = asyncio.run(decision_moves.narrowing_of(ORG, MIRROR, SOURCE))
    assert (unreviewed, split) == ({"mined": "id-mined"}, found)


@pytest.mark.parametrize("reached", [True, False], ids=["asked", "ask not sent"])
def test_an_unreviewed_decision_another_source_supports_retires_with_every_edge(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch, reached: bool
) -> None:
    """Fails when retiring an unreviewed decision another source supports too
    (`retire_shared`) leaves that source's edge live, retires outside the decision's lease
    or at another version, or retires one a person stood behind since its read; when the
    other source's document is not asked to be mined again once the decision is
    withdrawn, or the source's own is; or when a document the ask did not reach is not
    handed back to the narrowing that counts it."""
    mixed = _decision(lineage, "mixed", author=SYNC_WORKER_ACTOR, version=4)
    lineage.edges["mixed"].append(_edge(mixed, "other.md", source_name="other"))
    pinned = _decision(lineage, "pinned", author=SYNC_WORKER_ACTOR, pinned=True)
    lineage.edges["pinned"].append(_edge(pinned, "other.md", source_name="other"))
    log: list[tuple[Any, ...]] = []

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        log.append(("lease", memory_id))
        yield

    async def drop(org: str, edges: list[LineageEdge], **_: Any) -> list[LineageEdge]:
        log.append(("drop", sorted(e.source_uri for e in edges)))
        return edges

    async def delete(inp: Any) -> Any:
        log.append(("delete", inp.memory_key, inp.version))
        return SimpleNamespace(tombstoned=True, found=True)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def ask(org: str, namespace: str, asks: list[tuple[str, str, str]]) -> None:
        log.append(("ask", namespace, asks))
        if not reached:
            raise RuntimeError("the store refused")

    from server.knowledge.app import decision_mining
    from server.memory.app import handlers

    m = decision_moves
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m.decision_sources, "drop_edges", drop)
    monkeypatch.setattr(handlers, "handle_memory_delete_version", delete)
    monkeypatch.setattr(m, "_audit", nothing)
    monkeypatch.setattr(m.placing, "supersede_pending", nothing)
    monkeypatch.setattr(decision_mining, "ask_compare", ask)
    ids = {"mixed": "id-mixed", "pinned": "id-pinned"}
    unasked: set[Any] = set()
    retired = m.retire_shared(ORG, MIRROR, SOURCE, ids, spent=lambda: False, unasked=unasked)
    assert asyncio.run(retired) == (["mixed"], {"pinned": "kept"})
    assert unasked == (set() if reached else {(MIRROR, "other.md")})
    assert sorted(log) == [
        ("ask", MIRROR, [(MIRROR, "other.md", "mixed")]),
        ("delete", "mixed", 4),
        ("drop", ["other.md", f"page-1#{SOURCE_ID}"]),
        ("lease", "id-mixed"),
        ("lease", "id-pinned"),
    ]
    assert log.index(("delete", "mixed", 4)) < log.index(
        ("ask", MIRROR, [(MIRROR, "other.md", "mixed")])
    )


@pytest.mark.parametrize("retire", ["retire_unreviewed", "retire_shared"])
def test_a_narrowings_retire_starts_none_once_its_time_is_spent(
    monkeypatch: pytest.MonkeyPatch, retire: str
) -> None:
    """Fails when a narrowing's retire takes a decision's lease or writes anything once
    the run's time is spent, or leaves a decision it did not start unnamed: each is left
    `later`, for the next run."""

    async def unexpected(*_a: Any, **_k: Any) -> str:
        raise AssertionError("retired past the run's time")

    monkeypatch.setattr(decision_moves, "_retire", unexpected)
    ids = {"a": "id-a", "b": "id-b"}
    got = asyncio.run(getattr(decision_moves, retire)(ORG, MIRROR, SOURCE, ids, spent=lambda: True))
    assert got == ([], {"a": "later", "b": "later"})


def test_another_sources_documents_are_asked_to_mine_again_at_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an edge no longer live is asked for, when a document is asked twice,
    when an ask that fails raises past the decision it took off, or when the documents it
    did not reach are not answered, for the narrowing to count, or one asked is."""
    asked: list[Any] = []

    async def ask(org: str, namespace: str, asks: list[tuple[str, str, str]]) -> None:
        asked.append(asks)
        if len(asked) == 1:
            raise RuntimeError("the store refused")

    from server.knowledge.app import decision_mining

    monkeypatch.setattr(decision_mining, "ask_compare", ask)
    row = _row()
    edges = [
        _edge(row, "b.md", source_name="other"),
        _edge(row, "a.md", source_name="other"),
        _edge(row, "a.md", source_name="other", section="again"),
        _edge(row, "gone.md", source_name="other", state="deleted"),
    ]
    missed = asyncio.run(decision_moves.mine_again(ORG, COLLECTION, KEY, edges))
    assert asked == [[(MIRROR, "a.md", KEY), (MIRROR, "b.md", KEY)]]
    assert missed == {(MIRROR, "a.md"), (MIRROR, "b.md")}
    assert asyncio.run(decision_moves.mine_again(ORG, COLLECTION, KEY, edges[3:])) == set()
    assert len(asked) == 1
    assert asyncio.run(decision_moves.mine_again(ORG, COLLECTION, KEY, edges)) == set()
    assert len(asked) == 2


def test_a_widening_moves_nothing_before_the_fleet_reads_scoped_keys(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a widening reads or writes a decision before every live server reads a
    decision key that carries a scope."""

    async def closed() -> bool:
        return False

    async def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("read before the gate")

    monkeypatch.setattr(decision_moves.decision_gates, "scope_ready", closed)
    monkeypatch.setattr(decision_moves.store, "source_keys", refused)
    got = asyncio.run(
        decision_moves.widen(
            ORG,
            mirror=MIRROR,
            collection=COLLECTION,
            source_name=SOURCE,
            source_id=SOURCE_ID,
            in_transit=False,
        )
    )
    assert got == decision_moves.Widened()


@dataclass
class _Widening:
    """What a widening around its moves did, in order (`log`): the copies whose removal
    it asked for, the keys it retired and moved and where, with the keys each move
    leaves (`left`) and the target's ids by key (`there`)."""

    log: list[tuple[Any, ...]] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)
    there: dict[str, set[str]] = field(default_factory=dict)
    busy: set[str] = field(default_factory=set)  # memory ids whose lease another holds
    unconfirmed: bool = False  # a copy's removal is not confirmed
    # The versions the mirror holds of a key; its head's alone for a key not named.
    versions: dict[str, list[int]] = field(default_factory=dict)


@pytest.fixture
def widening(lineage: _Lineage, monkeypatch: pytest.MonkeyPatch) -> _Widening:
    w = _Widening()
    m = decision_moves

    async def opened() -> bool:
        return True

    async def copied_keys(org: str, keys: Any, **kw: Any) -> dict[str, set[str]]:
        w.log.append(("landed?", sorted(keys), kw["from_namespace"], kw["to_namespace"]))
        return {k: {ID} for k in {"moved"} & set(keys)}

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        if memory_id in w.busy:
            raise OverloadedError("the decision's lease is held", retry_after_s=1)
        w.log.append(("lease", memory_id))
        yield

    async def drop(org: str, edges: list[LineageEdge], **kw: Any) -> list[LineageEdge]:
        w.log.append(("drop", [e.key[4] for e in edges], kw.get("wait")))
        return edges

    async def delete(inp: Any) -> Any:
        w.log.append(("delete", inp.namespace, inp.agent, inp.memory_key, inp.version))
        w.log.append(("withdraw", inp.withdraw_version))
        return SimpleNamespace(tombstoned=True, found=True)

    async def audit(inp: Any) -> None:
        w.log.append(("audit", inp.memory_key))

    async def supersede(org: str, key: Any) -> None:
        w.log.append(("supersede", key[4]))

    async def ensure(org: str, namespace: str, spec: Any) -> None:
        w.log.append(("schema", namespace))

    async def move_keys(org: str, keys: list[str], **kw: Any) -> dict[str, str]:
        w.log.append(("move", list(keys), kw["from_store"], kw["to_store"], dict(kw["set_keys"])))
        return {k: w.left.get(k, "") for k in keys}

    async def ids_of(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        if namespace == COLLECTION:
            return {k: set(w.there[k]) for k in keys if k in w.there}
        return {k: {lineage.rows[k].memory_id} for k in keys if k in lineage.rows}

    async def no_records(org: str, namespace: str, keys: list[str], **_: Any) -> dict:
        return {}

    async def memory_versions(org: str, namespace: str, key: str, **_: Any) -> list[int]:
        assert namespace == MIRROR
        return list(w.versions.get(key, [lineage.rows[key].version]))

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        w.log.append(("undo", sorted({k[0] for k in keys}), [k[4] for k in keys]))
        w.log.append(("at", kw["held_at"]))
        return [] if w.unconfirmed else list(keys)

    from server.memory.app import handlers, kind_records

    monkeypatch.setattr(m.decision_gates, "scope_ready", opened)
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m.decision_sources, "drop_edges", drop)
    monkeypatch.setattr(handlers, "handle_memory_delete_version", delete)
    monkeypatch.setattr(m, "_audit", audit)
    monkeypatch.setattr(m.placing, "supersede_pending", supersede)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", ensure)
    monkeypatch.setattr(m, "_move_keys", move_keys)
    monkeypatch.setattr(m.store, "copied_keys", copied_keys)
    monkeypatch.setattr(m.purge_store, "incarnations", ids_of)
    monkeypatch.setattr(m.purge_store, "record_ids", no_records)
    monkeypatch.setattr(m.store, "memory_versions", memory_versions)
    monkeypatch.setattr(m.decision_purge, "purge_keys", purge_keys)
    return w


def _widen(*, in_transit: bool = False) -> decision_moves.Widened:
    return asyncio.run(
        decision_moves.widen(
            ORG,
            mirror=MIRROR,
            collection=COLLECTION,
            source_name=SOURCE,
            source_id=SOURCE_ID,
            in_transit=in_transit,
        )
    )


def test_a_widening_retires_the_unreviewed_and_moves_the_rest(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when a widening deletes a decision a person stands behind, keeps one nobody
    reviewed, withdraws other than the version read and under the extractor's identity,
    records a refusal the new scope's mining would meet, retires outside the decision's
    lease, moves other than into the collection with the list origin emptied, removes a
    copy when none was left, or reports a retired decision as moved."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR, version=9)
    _decision(lineage, "edited", author="user:alice")
    # A move an earlier call left: its row is gone from the mirror, its edges are not.
    lineage.edges["moved"] = [_edge(_row("moved", memory_id="id-moved"))]
    got = _widen()
    assert got == decision_moves.Widened(retired=["mined"], moved=["edited", "moved"], left={})
    assert widening.log == [
        ("lease", "id-mined"),
        ("drop", ["mined"], True),
        ("delete", MIRROR, EXTRACTOR_AGENT, "mined", 9),
        ("withdraw", True),
        ("audit", "mined"),
        ("supersede", "mined"),
        ("landed?", ["moved"], MIRROR, COLLECTION),
        ("schema", COLLECTION),
        ("move", ["edited", "moved"], MIRROR, COLLECTION, {"scope": "", "origin_item": ""}),
    ]


def test_an_earlier_source_of_the_same_name_keeps_its_decisions_in_the_mirror(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when a widening or its dry run takes a decision of an earlier source of the
    same name, whose copies stay in the mirror under that source's id, for this one's: a
    kept decision it moved would be read by every reader of the collection though only an
    item's list admitted it, an unreviewed one it retired would be withdrawn, and either
    would be counted in the preview."""
    _decision(lineage, "edited", author="user:alice")
    for key, pinned in (("earlier-kept", True), ("earlier-mined", False)):
        r = _decision(lineage, key, author=SYNC_WORKER_ACTOR, pinned=pinned)
        state = "kept" if pinned else "live"
        lineage.edges[key] = [_edge(r, f"page-1#{EARLIER_ID}", state=state)]
    # One an item of the earlier source supports too is not this source's alone.
    both = _decision(lineage, "both", author="user:alice")
    lineage.edges["both"].append(_edge(both, f"page-2#{EARLIER_ID}", state="kept"))
    counted = asyncio.run(decision_moves.dry_run(ORG, MIRROR, SOURCE, source_id=SOURCE_ID))
    assert counted == decision_moves.MoveCounts(move=1, retire=0)
    assert _widen() == decision_moves.Widened(moved=["edited"])
    assert [e for e in widening.log if e[0] in ("move", "delete")] == [
        ("move", ["edited"], MIRROR, COLLECTION, dict(decision_moves.WIDENED))
    ]


def test_a_decision_whose_items_all_left_before_the_switch_stays_in_the_mirror(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when a widening moves, or its dry run counts, a decision a person stands
    behind none of whose documents has a copy, in the mirror or sent to the collection:
    no reader of its item's list reads it now, and the move would open it to every reader
    of the collection; when one whose mirror copy is gone is not moved once the
    collection holds the copy the switch sent (the dry run, before the switch, reads the
    mirror alone); or when an unreviewed decision of a gone item does not retire."""
    for key, author in (
        ("kept", "user:alice"),
        ("gone", "user:alice"),
        ("sent", "user:alice"),
        ("mined", SYNC_WORKER_ACTOR),
    ):
        r = _decision(lineage, key, author=author)
        if key != "kept":
            lineage.edges[key] = [_edge(r, f"{key}#{SOURCE_ID}")]
            lineage.gone.add(f"{key}#{SOURCE_ID}")
    lineage.sent = {"sent"}
    counted = asyncio.run(decision_moves.dry_run(ORG, MIRROR, SOURCE, source_id=SOURCE_ID))
    assert counted == decision_moves.MoveCounts(move=1, retire=1)
    assert _widen() == decision_moves.Widened(retired=["mined"], moved=["kept", "sent"])


def test_a_decision_whose_copies_the_switch_still_sends_is_left_for_a_later_assignment(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when a widening made while the switch still sends the source's copies (its
    mirror's retirement queued, or its full listing not completed) leaves out a decision
    a person stands behind whose mirror copy the retirement removed before its copy in
    the collection arrived: it would stay in the mirror, read by no one, with nothing
    naming it `decisions_left` for the assignment that moves it; or when such a decision
    is moved, retired or has a copy removed before its documents are found."""
    for key, author in (("waiting", "user:alice"), ("sent", "user:alice")):
        r = _decision(lineage, key, author=author)
        lineage.edges[key] = [_edge(r, f"{key}#{SOURCE_ID}")]
        lineage.gone.add(f"{key}#{SOURCE_ID}")
    lineage.sent = {"sent"}
    got = _widen(in_transit=True)
    assert got == decision_moves.Widened(moved=["sent"], left={"waiting": "later"})
    assert [e for e in widening.log if e[0] in ("move", "undo", "drop")] == [
        ("move", ["sent"], MIRROR, COLLECTION, dict(decision_moves.WIDENED))
    ]
    # Once its copy arrives, the next assignment moves it.
    lineage.sent.add("waiting")
    assert _widen(in_transit=False) == decision_moves.Widened(moved=["sent", "waiting"])


def test_a_copy_left_of_a_decision_deleted_since_is_removed(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when the copy a failed move left in the collection of a decision a person
    deleted in the mirror since, or of one about to retire, stays there, served to the
    collection's readers; or when a collection decision that is no copy is removed."""
    _decision(lineage, "deleted", author="user:alice", tombstoned_at="2030-01-01")
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    _decision(lineage, "unrelated", author=SYNC_WORKER_ACTOR)
    widening.there = {
        "deleted": {"id-deleted"},
        "mined": {"id-mined"},
        "unrelated": {"another-id"},
    }
    got = _widen()
    assert got.retired == ["mined", "unrelated"]
    assert widening.log[:4] == [
        ("lease", "id-deleted"),
        ("lease", "id-mined"),
        ("undo", [COLLECTION], ["deleted", "mined"]),
        ("at", {}),
    ]


def test_a_copy_left_behind_is_removed_only_under_its_lease_and_never_over_a_newer_write(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when a widening removes from the collection a copy whose decision's lease
    another call holds, a move whose copy is in progress and whose purge would then leave
    the decision nowhere; when it removes a copy whose head is past the source's version,
    a write made in the collection since; or when it purges a copy's head at another
    version than it read under the lease."""
    _decision(lineage, "deleted", author="user:alice", tombstoned_at="2030-01-01", version=5)
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR, version=5)
    # Another source supports it too, so it stays in the mirror.
    shared = _decision(lineage, "shared", author=SYNC_WORKER_ACTOR, version=5)
    lineage.edges["shared"].append(_edge(shared, "other.md", source_name="other"))
    widening.there = {k: {f"id-{k}"} for k in ("deleted", "mined", "shared")}
    widening.versions = {"deleted": [4, 5]}
    lineage.there = {
        "deleted": _row("deleted", memory_id="id-deleted", namespace=COLLECTION, version=4),
        "shared": _row("shared", memory_id="id-shared", namespace=COLLECTION, version=6),
    }
    widening.busy = {"id-mined"}
    # The decision whose copy is left does not retire: its edges find the copy again.
    assert _widen() == decision_moves.Widened(left={"mined": "purging"})
    strays = [e for e in widening.log if e[0] in ("undo", "at")]
    assert strays == [("undo", [COLLECTION], ["deleted"]), ("at", {"deleted": 4})]


def test_a_copy_left_behind_whose_head_is_no_version_of_the_mirrors_is_kept(
    lineage: _Lineage, widening: _Widening
) -> None:
    """A widening finds in the collection, at the key a failed move copied, a head under
    the decision's memory id at a version the mirror never held, stamped below the
    mirror's head: a write made in the collection since the copy, whose stamp the
    collection drew on its own. Fails when the copy is purged for being older than the
    mirror's head, which deletes a write no one asked to delete: the two stores' stamps
    say nothing of which write came last."""
    _decision(lineage, "deleted", author="user:alice", tombstoned_at="2030-01-01", version=5)
    widening.there = {"deleted": {"id-deleted"}}
    widening.versions = {"deleted": [3, 5]}
    lineage.there = {
        "deleted": _row("deleted", memory_id="id-deleted", namespace=COLLECTION, version=4)
    }
    _widen()
    assert ("lease", "id-deleted") in widening.log
    assert [e for e in widening.log if e[0] in ("undo", "at")] == []


def test_a_widening_past_its_budget_leaves_the_rest_for_the_next_assignment(
    lineage: _Lineage, widening: _Widening, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a widening starts a retire or a move past its budget, which would hold
    the assignment's call for as long as the source has decisions, or does not name what
    it left `later`."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    _decision(lineage, "edited", author="user:alice")
    monkeypatch.setattr(decision_moves, "SWITCH_BUDGET_S", -1.0)
    got = _widen()
    assert got == decision_moves.Widened(left={"mined": "later", "edited": "later"})
    assert not {"move", "delete"} & {e[0] for e in widening.log}


def test_a_widening_moves_a_purge_at_a_time(
    lineage: _Lineage, widening: _Widening, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a widening holds more decisions' leases at once than one purge takes,
    or reports a key a move left as moved."""
    for i in range(3):
        _decision(lineage, f"edited-{i}", author="user:alice")
    widening.left = {"edited-1": "busy"}
    monkeypatch.setattr(decision_moves, "MOVES_A_PURGE", 2)
    got = _widen()
    assert [e[1] for e in widening.log if e[0] == "move"] == [
        ["edited-0", "edited-1"],
        ["edited-2"],
    ]
    assert got == decision_moves.Widened(moved=["edited-0", "edited-2"], left={"edited-1": "busy"})


def test_a_copy_whose_removal_is_not_confirmed_keeps_its_decision_from_retiring(
    lineage: _Lineage, widening: _Widening, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision whose copy in the collection was not yet removed retires,
    which drops the edges the next widening would find it, and so the copy, by; or when
    the key is not named `purging`."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    widening.there = {"mined": {"id-mined"}}
    widening.unconfirmed = True
    monkeypatch.setattr(decision_moves, "SWITCH_BUDGET_S", 0.45)
    assert _widen() == decision_moves.Widened(left={"mined": "purging"})
    assert "delete" not in {e[0] for e in widening.log}


def test_a_copy_whose_rows_went_before_its_edges_is_found_by_them(
    lineage: _Lineage, widening: _Widening
) -> None:
    """Fails when the copy a removal left with its rows gone and its edges still live is
    not found and removed again, which would leave the decision's quotes live in the
    collection with no row; or when a collection decision whose live edges carry another
    memory id, a move of an earlier decision at the key, is taken for one."""
    mined = _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    earlier = _decision(lineage, "earlier", author=SYNC_WORKER_ACTOR)
    lineage.there_edges = {
        "mined": [_edge(_row("mined", namespace=COLLECTION, memory_id=mined.memory_id))],
        "earlier": [_edge(_row("earlier", namespace=COLLECTION, memory_id="an-earlier-id"))],
    }
    assert earlier.memory_id != "an-earlier-id"
    got = _widen()
    assert [e for e in widening.log if e[0] == "undo"] == [("undo", [COLLECTION], ["mined"])]
    assert got.retired == ["earlier", "mined"]


@pytest.mark.parametrize(
    "since", ["placed", "deleted", "unpinned", "item gone", "item gone in transit"]
)
def test_a_decision_that_changed_between_the_read_and_the_lease_stays(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """Fails when a widening moves a decision it does not judge again under the review
    lease it moves it under: one another source's item gained an edge on since the
    widening read it would move with that source's quotes, one a person deleted would
    move too, and one whose pin was taken off, which nobody stands behind any more, would
    move rather than retire, and one whose last item's copy was deleted would open its
    words to every reader of the collection; or when such a decision is named as left for
    a later assignment to move, except one whose last copy went while the switch still
    sends the copies, which may be the switch's own retirement and is named `later`."""
    pinned = _decision(lineage, "pinned", author=SYNC_WORKER_ACTOR, pinned=True)
    m = decision_moves

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        if since == "placed":
            lineage.edges["pinned"].append(_edge(pinned, "other.md", source_name="other"))
        elif since == "deleted":
            lineage.rows["pinned"] = _row("pinned", memory_id=pinned.memory_id, tombstoned_at="x")
        elif since.startswith("item gone"):
            lineage.gone.add(f"page-1#{SOURCE_ID}")
        else:
            lineage.rows["pinned"] = _row("pinned", memory_id=pinned.memory_id)
        yield

    async def opened() -> bool:
        return True

    async def ensure(org: str, namespace: str, spec: Any) -> None:
        return None

    async def copied(*_: Any, **__: Any) -> Any:
        raise AssertionError("copied")

    from server.memory.app import kind_records

    monkeypatch.setattr(m.decision_gates, "scope_ready", opened)
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", ensure)
    monkeypatch.setattr(m, "_write_target", copied)
    in_transit = since == "item gone in transit"
    left = {"pinned": "later"} if in_transit else {}
    assert _widen(in_transit=in_transit) == decision_moves.Widened(left=left)


def test_a_decision_no_longer_served_when_its_retire_reads_it_is_not_left(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision the cascade retired between the widening's read and its
    retire's lease is named left, for a later assignment to move, when nothing of it
    remains to retire or move."""
    mined = _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        lineage.rows["mined"] = _row("mined", memory_id=mined.memory_id, tombstoned_at="x")
        yield

    monkeypatch.setattr(decision_moves, "review_lease", lease)
    judged = asyncio.run(decision_moves._judge(ORG, DOCS, ["mined"]))
    got = asyncio.run(decision_moves._retire_judged(ORG, DOCS, judged, until=FOREVER))
    assert got == ([], {})


def test_a_retire_whose_delete_raises_writes_the_edges_back(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision whose withdraw raised keeps its row served with its live edges
    dropped, which the cascade finds it by, or when the failure is reported as retired."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR)
    written: list[list[str]] = []

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def drop(org: str, edges: list[LineageEdge], **_: Any) -> list[LineageEdge]:
        return edges

    async def write_back(edges: list[LineageEdge], **kw: Any) -> None:
        assert kw == {"at_read": True}
        written.append([e.key[4] for e in edges])

    async def delete(inp: Any) -> Any:
        raise OverloadedError("the key's lock is busy", retry_after_s=1)

    from server.memory.app import handlers

    m = decision_moves
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m.decision_sources, "drop_edges", drop)
    monkeypatch.setattr(m.decision_sources, "write_edges", write_back)
    monkeypatch.setattr(handlers, "handle_memory_delete_version", delete)
    judged = asyncio.run(m._judge(ORG, DOCS, ["mined"]))
    retired, others = asyncio.run(m._retire_judged(ORG, DOCS, judged, until=FOREVER))
    assert (retired, others, written) == ([], {"mined": "left"}, [["mined"]])


class _Counting:
    """A client whose counts answer `held` rows of a table and whose inserts report `wrote`
    rows written, recording each insert with its keywords and each read's parameters."""

    def __init__(self, held: dict[str, int], wrote: dict[str, int] | None = None) -> None:
        self.held, self.wrote = held, wrote or {}
        self.inserts: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"n": self.held.get(sql.split(" FROM ")[1].split()[0], 0)}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.reads.append(dict(params))
        return [{"memory_key": KEY, "source_key": KEY, "ids": [ID]}]

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        table = sql.split()[2]
        self.inserts.append((table, kw))
        self.sent.append(dict(params))
        return self.wrote.get(table, 0)


def test_every_copy_filters_its_rows_in_an_inner_query() -> None:
    """Fails when a copy filters on a column its REPLACE shadows: `namespace = {ns}` would
    then compare the target's name, and the copy would write nothing."""
    for copy in (
        *move_store._BY_KEY,
        *move_store._BY_IDS,
        move_store._CODE_LINKS_BLANKED,
        move_store._ASKS,
        move_store._ASKS_SINCE,
        move_store._REVIEWS,
        move_store._EDGES,
    ):
        head, _, inner = copy.insert.partition(" FROM (SELECT * FROM ")
        assert "REPLACE (" in head and "WHERE" not in head, copy.table
        assert inner.endswith(")") and "namespace = {ns:String}" in inner, copy.table
        assert copy.count.startswith(f"SELECT count() AS n FROM {copy.source or copy.table}")


def test_a_copy_that_writes_fewer_rows_than_the_source_holds_is_named() -> None:
    """Fails when a copy that wrote fewer rows than its count read is not named, a table
    with no row to copy is inserted into, an insert carries a deduplication token, which
    would drop a retry's blocks, or edges written short read as whole; or when a copy
    is not sent the key it writes at."""
    held = {"loom.memory_doc_stats": 1, "loom.decision_reviews": 2}
    client = _Counting(held, {"loom.memory_doc_stats": 3})
    short = asyncio.run(
        move_store.copy_rows(
            ORG,
            KEY,
            [ID],
            from_namespace=MIRROR,
            to_namespace=COLLECTION,
            to_key=NEW_KEY,
            ch=client,
        )
    )
    assert short == ["loom.decision_reviews"]
    assert client.inserts == [
        ("loom.memory_doc_stats", {"dedup": False}),
        ("loom.decision_reviews", {"dedup": False}),
    ]
    assert {(p["key"], p["to_key"]) for p in client.sent} == {(KEY, NEW_KEY)}
    edges = _Counting({"loom.decision_sources": 2}, {"loom.decision_sources": 1})
    copied = move_store.copy_edges(
        ORG,
        KEY,
        from_namespace=MIRROR,
        to_namespace=COLLECTION,
        to_key=NEW_KEY,
        scope="",
        ch=edges,
    )
    assert asyncio.run(copied) is False
    assert [(p["key"], p["to_key"]) for p in edges.sent] == [(KEY, NEW_KEY)]


def test_every_copy_writes_the_key_it_is_sent() -> None:
    """Fails when a copy keeps the source's key, so a move under another key (a
    narrowing's keeper) would leave its rows at a key the target does not read."""
    for copy in (
        *move_store._BY_KEY,
        *move_store._BY_IDS,
        move_store._CODE_LINKS_BLANKED,
        move_store._ASKS,
        move_store._ASKS_SINCE,
        move_store._REVIEWS,
        move_store._EDGES,
    ):
        assert "{to_key:String} AS memory_key" in copy.replace, copy.table


def test_a_landed_copy_is_read_by_the_memory_id_of_the_source_edges() -> None:
    """Fails when the read of a landed copy names other than both namespaces, counts an
    edge neither live nor kept, asks for no key, or reads the target at another key than
    the one the copy writes, or answers it in place of the source's."""
    client = _Counting({})
    got = asyncio.run(
        move_store.copied_keys(
            ORG, {KEY: NEW_KEY}, from_namespace=MIRROR, to_namespace=COLLECTION, ch=client
        )
    )
    assert got == {KEY: {ID}}
    (params,) = client.reads
    assert (params["ns"], params["to"], params["keys"]) == (MIRROR, COLLECTION, [KEY])
    assert params["to_keys"] == [NEW_KEY]
    assert params["states"] == list(SUPPORTING_STATES)
    assert "(memory_key, memory_id) IN (" in move_store._COPIED
    assert (
        asyncio.run(
            move_store.copied_keys(
                ORG, {}, from_namespace=MIRROR, to_namespace=COLLECTION, ch=client
            )
        )
        == {}
    )


def test_a_sources_decisions_in_its_mirror_are_read_by_its_id() -> None:
    """Fails when the read of the decisions a source's documents hold edges to leaves out
    the address end the source's id gives its copies in a mirror, which would take the
    decisions of an earlier source of the same name for its own, or narrows a namespace's
    read past the source's name."""
    client = _Counting({})
    suffix = f"#{SOURCE_ID}"
    asyncio.run(
        move_store.source_keys(ORG, MIRROR, SOURCE, SUPPORTING_STATES, uri_suffix=suffix, ch=client)
    )
    asyncio.run(move_store.source_keys(ORG, COLLECTION, SOURCE, SUPPORTING_STATES, ch=client))
    assert [(r["ns"], r["name"], r["suffix"]) for r in client.reads] == [
        (MIRROR, SOURCE, suffix),
        (COLLECTION, SOURCE, ""),
    ]


_FIELDS = {
    name: {"field_name": name, "field_type": "string"}
    for name in ("outcome", "scope", "origin_item")
}


@dataclass
class _Records:
    """The source's records of the key (each at version 5, stating its text of `texts`
    where it has one), what the target holds in `loom.memory_records` (record id ->
    version; a copy keeps each record's status, unless `states_there` names another) and
    receives, and under Postgres the
    authority's heads at the source and at the target, the rows its jobs owe ClickHouse
    there, the ids and the rows each copy of the heads was sent."""

    ids: list[str] = field(default_factory=lambda: sorted([_RID, _OLD]))
    heads_copied: list[list[str]] = field(default_factory=list)
    there: dict[str, int] = field(default_factory=dict)
    states_there: dict[str, str] = field(default_factory=dict)
    active_there: set[str] = field(default_factory=set)
    inserted: list[dict[str, Any]] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)
    pg: bool = False
    pg_heads: list[str] = field(default_factory=list)
    pg_heads_there: list[str] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)
    owed: list[dict[str, Any]] = field(default_factory=list)
    owed_there: list[dict[str, Any]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    keys_read: list[str] = field(default_factory=list)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> _Records:
    from server.memory.store import pg_records, record_rewrites

    state = _Records()
    rows = {
        _RID: ("active", '{"outcome": "x", "scope": "ch-1", "origin_item": "page-1"}'),
        _OLD: ("superseded", '{"outcome": "w", "scope": "ch-1", "origin_item": "page-1"}'),
    }

    async def ids(org: str, namespace: str, schema: str, key: str, writer: Any) -> list[str]:
        assert namespace == MIRROR
        return list(state.ids)

    async def schema(org: str, namespace: str, name: str) -> tuple:
        return "schema-1", list(_FIELDS.values()), _FIELDS, ""

    async def versions(org: str, namespace: str, schema: str, key: str, wanted: Any) -> tuple:
        assert namespace == COLLECTION
        state.keys_read.append(key)
        return {r: v for r, v in state.there.items() if r in wanted}, set(state.active_there)

    async def record_states(
        org: str, namespace: str, schema: str, key: str, wanted: Any
    ) -> dict[str, str]:
        assert namespace == COLLECTION
        return {r: state.states_there.get(r, rows[r][0]) for r in state.there if r in wanted}

    async def stored(org: str, namespace: str, schema: str, key: str, wanted: Any, names: Any):
        assert namespace == MIRROR
        out = {
            rid: record_rewrites.StoredRecord(
                status,
                5,
                {
                    "record_id": rid,
                    "org": ORG,
                    "namespace": namespace,
                    "schema_id": "schema-0",
                    "memory_key": key,
                    "memory_id": ID,
                    "record_json": state.texts.get(rid, text),
                    "status": status,
                    "version": 5,
                    "label_set_id": 0,
                    "reach_removed": [],
                },
            )
            for rid, (status, text) in rows.items()
            if rid in wanted
        }
        values = {
            rid: {
                "outcome": record_rewrites.StoredField("x", "value", None, "string", 0.0, False),
                "scope": record_rewrites.StoredField("ch-1", "value", None, "string", 0.0, False),
            }
            for rid in out
        }
        return out, {_RID}, values

    async def insert(records_: list, fields_: list) -> None:
        state.inserted += records_
        state.fields += fields_

    async def pending(org: str, namespace: str, keys: Any, schemas: Any, writer: Any) -> list:
        assert (list(keys), list(schemas)) == ([KEY], ["decision"])
        return list(state.owed if namespace == MIRROR else state.owed_there)

    async def heads(org: str, namespace: str, keys: Any, schemas: Any, writer: Any) -> list:
        rids = state.pg_heads if namespace == MIRROR else state.pg_heads_there
        return [pg_records.Head("decision", KEY, rid, ID, 5, "{}") for rid in rids]

    monkeypatch.setattr(records.record_store, "writer_record_ids", ids)
    monkeypatch.setattr(records, "_active_schema", schema)
    monkeypatch.setattr(records.record_rewrites, "versions", versions)
    monkeypatch.setattr(records.record_rewrites, "record_states", record_states)
    monkeypatch.setattr(records.record_rewrites, "stored", stored)
    monkeypatch.setattr(records.record_store, "insert_copies", insert)
    monkeypatch.setattr(records.pg, "enabled", lambda: state.pg)
    monkeypatch.setattr(records.pg_records, "pending_records", pending)

    async def copy_heads(org: str, schema: str, key: str, **kw: Any) -> Any:
        state.heads_copied.append(sorted(str(r["record_id"]) for r in kw["rows"]))
        state.sent += kw["rows"]
        return "job"

    async def send_held(job: Any) -> None:
        return None

    monkeypatch.setattr(records.pg_records, "writer_heads", heads)
    monkeypatch.setattr(records.pg_records, "copy_heads", copy_heads)
    monkeypatch.setattr(records.record_publish, "send_held", send_held)
    return state


def _copy_records(to_key: str = KEY) -> int:
    return asyncio.run(
        records.copy_records(
            ORG,
            KEY,
            from_namespace=MIRROR,
            to_namespace=COLLECTION,
            to_key=to_key,
            set_keys=decision_moves.WIDENED,
        )
    )


def test_copied_records_keep_their_ids_and_lose_their_list_origin(held: _Records) -> None:
    """Fails when a copied record takes another id, status, key or memory id, stays in the
    source namespace or schema, keeps its list origin or governing item, or loses a field
    row; or when the copies are written at two versions."""
    assert _copy_records() == 2
    by_id = {str(r["record_id"]): r for r in held.inserted}
    assert sorted(by_id) == sorted([_RID, _OLD])
    assert {r["status"] for r in by_id.values()} == {"active", "superseded"}
    for row in by_id.values():
        assert (row["namespace"], row["schema_id"], row["memory_key"], row["memory_id"]) == (
            COLLECTION,
            "schema-1",
            KEY,
            ID,
        )
        record = records.parse_record_json(row["record_json"])
        assert (record["scope"], record["origin_item"]) == ("", "")
    assert len({r["version"] for r in held.inserted}) == 1
    states = {(f["record_id"], f["field_name"]): f["value_state"] for f in held.fields}
    assert states[(_RID, "outcome")] == "value"
    assert states[(_RID, "scope")] == "absent"
    assert {f["namespace"] for f in held.fields} == {COLLECTION}


def test_records_copied_under_another_key_are_read_and_written_there(held: _Records) -> None:
    """Fails when a copy under another key (a narrowing's keeper, which moves to the key
    its list origin derives) reads the target's records at the source's key or writes a
    copy there."""
    assert _copy_records(OTHER_KEY) == 2
    assert held.keys_read == [OTHER_KEY]
    assert {(r["memory_key"], r["memory_id"]) for r in held.inserted} == {(OTHER_KEY, ID)}


def test_a_repeat_copies_only_what_the_target_lacks(held: _Records) -> None:
    """Fails when a record the target holds from a copy drawn after the source's write is
    written again, or one it lacks is not."""
    held.there = {_RID: 9}
    assert _copy_records() == 1
    assert [str(r["record_id"]) for r in held.inserted] == [_OLD]
    held.there = {_RID: 9, _OLD: 9}
    held.inserted.clear()
    assert _copy_records() == 0
    assert held.inserted == []


def test_a_record_the_source_wrote_since_its_copy_is_copied_again(held: _Records) -> None:
    """Fails when a record the source restamped after an earlier copy (a confirm or an
    outcome between a move's copy and its purge) keeps the target's older copy, which the
    source's purge would leave as the decision's only text."""
    held.there = {_RID: 3, _OLD: 9}
    assert _copy_records() == 1
    (row,) = held.inserted
    assert str(row["record_id"]) == _RID and row["version"] > 5


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_copy_leaves_out_the_records_a_redaction_in_the_target_deleted(
    held: _Records, authority: str
) -> None:
    """The target lacks the superseded record, which a redaction of its version there
    deleted. Fails when a copy told to leave that record out (`drop`) writes it, which
    brings back the text the redaction deleted, or, under Postgres, sends the authority's
    copy of the heads it; or when it leaves out the head's record the target lacks too."""
    held.pg = authority == "postgres"
    copy = records.copy_records(
        ORG,
        KEY,
        from_namespace=MIRROR,
        to_namespace=COLLECTION,
        to_key=KEY,
        set_keys=decision_moves.WIDENED,
        drop={_OLD},
    )
    assert asyncio.run(copy) == 1
    if held.pg:
        assert held.heads_copied == [[_RID]]
    else:
        assert [str(r["record_id"]) for r in held.inserted] == [_RID]


def test_a_target_holding_another_decision_at_the_key_is_refused(held: _Records) -> None:
    """Fails when the copy writes over a target whose key holds another active record, which
    would leave the key two active decisions, or when the checks a move runs before its
    first write (`check_copy`, its records going last) let that target through."""
    held.active_there = {"44444444-4444-4444-8444-444444444444"}
    with pytest.raises(records.CopyRefused):
        _copy_records()
    with pytest.raises(records.CopyRefused):
        asyncio.run(
            records.check_copy(ORG, KEY, from_namespace=MIRROR, to_namespace=COLLECTION, to_key=KEY)
        )
    assert held.inserted == []
    held.active_there = set()
    asyncio.run(
        records.check_copy(ORG, KEY, from_namespace=MIRROR, to_namespace=COLLECTION, to_key=KEY)
    )
    assert held.inserted == []


@pytest.mark.parametrize(
    ("ids", "owed", "pg_heads"),
    [
        ([], [{"record_id": _RID}], []),
        ([], [], [_RID]),
        ([_OLD], [], [_RID]),
    ],
)
def test_a_record_only_the_authority_holds_leaves_the_copy_busy(
    held: _Records, ids: list[str], owed: list[dict[str, Any]], pg_heads: list[str]
) -> None:
    """Fails when, under Postgres, a copy reads the source's records from ClickHouse while
    a job still owes it a row of the key or the authority's head is a record it does not
    hold, and answers what ClickHouse holds, no record included, so the move purges a
    record it never copied."""
    held.pg, held.ids, held.owed, held.pg_heads = True, ids, owed, pg_heads
    with pytest.raises(OverloadedError):
        _copy_records()
    assert held.inserted == []
    held.owed, held.pg_heads = [], list(ids)
    if not ids:
        assert _copy_records() == 0


@dataclass
class _Left:
    """What `decision_moves.purge_left` did over fakes: the review leases it took, each
    purge it asked (`purge_keys`' keyword arguments with the keys and the leases held
    then), and the keys whose deletes ran past the purge's fence on the key's head."""

    leases: list[str] = field(default_factory=list)
    purges: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)


def _purging_left(
    monkeypatch: pytest.MonkeyPatch,
    *,
    busy_lease: str = "",
    head: SimpleNamespace | None = None,
    since: str = "",
    confirmed: bool = True,
    holders: list[tuple[str, str]] | Exception | None = None,
) -> _Left:
    """Fakes for `decision_moves.purge_left` at `OTHER_KEY` of the mirror: the review
    lease of `busy_lease` held by another; `head`, the key's newest row as read before the
    purge; a head (`head`) or a tombstone (`tombstone`) written there `since` that read,
    which the purge's fence finds; a purge `confirmed` or not; and the lineage read of the
    decisions whose links name the key (`holders`, or what it raises)."""
    out = _Left()

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        if memory_id == busy_lease:
            raise OverloadedError("held")
        out.leases.append(memory_id)
        yield

    async def read_head(idents: list[Any], **_kw: Any) -> dict[Any, Any]:
        return {} if head is None else {i: head for i in idents}

    async def fence_head(idents: list[Any], **kw: Any) -> dict[Any, Any]:
        if since == "head" or (since == "tombstone" and kw.get("include_tombstoned")):
            return {i: SimpleNamespace(memory_id="m-new", version=1) for i in idents}
        return {} if head is None else {i: head for i in idents}

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        out.purges.append({**kw, "keys": keys, "held": sorted(out.leases)})
        # The fence `decision_purge._purge_group` runs before its deletes.
        await decision_purge._unmoved([(org, *k) for k in keys], kw["held_at"])
        out.deleted.extend(k[-1] for k in keys)
        return list(keys) if confirmed else []

    async def lineage_holders(_org: str, address: str) -> list[tuple[str, str]]:
        assert address == decision_address(MIRROR, OTHER_KEY)
        if isinstance(holders, Exception):
            raise holders
        return list(holders or [])

    from server.knowledge.app import item_links_read

    monkeypatch.setattr(decision_moves, "review_lease", lease)
    monkeypatch.setattr(decision_moves, "memory_rows_by_identity_keys", read_head)
    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", fence_head)
    monkeypatch.setattr(decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(item_links_read, "lineage_holders", lineage_holders)
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.45)
    return out


@pytest.mark.parametrize(
    ("busy_lease", "since", "confirmed", "left"),
    [
        ("", "", True, ""),
        ("", "", False, "busy"),
        ("", "head", True, "busy"),
        ("", "tombstone", True, "busy"),
        (OTHER_ID, "", True, "busy"),
    ],
    ids=["confirmed", "not confirmed", "a head written since", "a tombstone since", "a lease held"],
)
async def test_what_other_decisions_left_at_a_key_with_no_row_is_purged_under_their_leases(
    monkeypatch: pytest.MonkeyPatch, busy_lease: str, since: str, confirmed: bool, left: str
) -> None:
    """A key that holds only what other decisions left, no row: their records, history or
    edges, as a memory retention window or a removal not confirmed leaves them. The purge
    runs under the review lease of every memory id those carry, takes those ids' rows by
    id with the key, drops the links to them (no store holds them), and deletes only while
    the key still holds no head, a tombstone neither, as `decision_purge` judges an empty
    `held_at`. '' once confirmed; `busy` while not, while another holds a lease (a removal
    running), or once a write lands there since, which keeps every row. Fails when the
    purge runs with no fence on the key's head: a decision mined there meanwhile loses its
    rows and edges."""
    done = _purging_left(monkeypatch, busy_lease=busy_lease, since=since, confirmed=confirmed)
    got = await decision_moves.purge_left(ORG, MIRROR, OTHER_KEY, {ID, OTHER_ID})
    assert got == left
    if busy_lease:
        assert done.purges == []
        return
    ids = sorted({ID, OTHER_ID})
    first = done.purges[0]
    assert (first["keys"], first["moved_to"], sorted(first["leased"]), first["held"]) == (
        [(MIRROR, EXTRACTOR_AGENT, "-", "-", OTHER_KEY)],
        None,
        ids,
        ids,
    )
    assert (first["held_at"], first["with_ids"]) == ({}, {OTHER_KEY: {ID, OTHER_ID}})
    assert done.deleted == ([] if since else [OTHER_KEY] * len(done.purges))


@pytest.mark.parametrize(
    "holders",
    [
        [(MIRROR, decision_address(MIRROR, "decision:holder"))],
        OverloadedError("lineage read refused"),
    ],
    ids=["a holder's link left", "the holders not read"],
)
async def test_a_key_purged_while_a_link_may_still_name_it_is_busy(
    monkeypatch: pytest.MonkeyPatch, holders: Any
) -> None:
    """The caller moves a decision to the key once its purge is done, so a link another
    decision holds to what was purged there would then name the decision moved in. The
    purge is confirmed, but a holder whose link to the key is left (its set not sent), or
    holders that cannot be read, keep the key `busy`. Fails when the purge answers '' on
    its confirmation alone."""
    _purging_left(monkeypatch, holders=holders)
    assert await decision_moves.purge_left(ORG, MIRROR, OTHER_KEY, {OTHER_ID}) == "busy"


async def test_a_holder_whose_lease_stays_busy_keeps_the_purged_key_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge sends the set of each decision whose link names the key without that
    link (`decision_lineage_links._relink_holders`, run here as the purge runs it), under
    that holder's review lease. Another holds the lease past its wait, so the set is not
    sent and the purge only logs it, confirmed all the same. Fails when the key answers ''
    then: the decision moved there next would be named by the holder's link, which it
    never stated."""
    from server.memory.app import decision_lineage_links, decision_review

    holder = (MIRROR, decision_address(MIRROR, "decision:holder"))
    done = _purging_left(monkeypatch, holders=[holder])
    purge = decision_purge.purge_keys
    sends: list[str] = []

    @contextlib.asynccontextmanager
    async def holder_lease(_org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        sends.append(memory_id)
        raise OverloadedError("held past its wait")
        yield

    async def holder_head(_org: str, _ns: str, memory_key: str) -> Any:
        assert memory_key == "decision:holder"
        return SimpleNamespace(memory_id="m-holder")

    async def gates_open() -> bool:
        return True

    async def purge_and_relink(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        got = await purge(org, keys, **kw)
        await decision_lineage_links._relink_holders(
            org, MIRROR, [k[-1] for k in keys], moved_to=None, renamed={}, leased=kw["leased"]
        )
        return got

    monkeypatch.setattr(decision_review, "review_lease", holder_lease)
    monkeypatch.setattr(decision_lineage_links, "_head", holder_head)
    monkeypatch.setattr(decision_lineage_links, "ready", gates_open)
    monkeypatch.setattr(decision_purge, "purge_keys", purge_and_relink)
    assert await decision_moves.purge_left(ORG, MIRROR, OTHER_KEY, {OTHER_ID}) == "busy"
    assert (sends, done.deleted) == (["m-holder"], [OTHER_KEY])


@pytest.mark.parametrize(
    ("head_id", "copy", "copied", "left"),
    [
        (ID, True, True, ""),
        (ID, True, False, "refused"),
        (ID, False, False, "refused"),
        ("m-new", True, False, "busy"),
    ],
    ids=[
        "the copy a move of the decision made",
        "a write over that copy",
        "a decision of its ids, no move named",
        "a decision mined there",
    ],
)
async def test_a_key_with_a_head_is_purged_only_over_the_copy_a_move_made(
    monkeypatch: pytest.MonkeyPatch, head_id: str, copy: bool, copied: bool, left: str
) -> None:
    """The key holds a head beside what other decisions left. The copy an earlier move of
    the decision named by `copy` made there (`_copied_head`) is purged with the rest, at
    the version read, which the purge's fence holds it to; any other head keeps the key:
    `refused` under one of the memory ids the key carries (that decision stands there),
    else `busy`, for the caller to read the key again. Fails when a head the move did not
    copy is purged, or when the move's own copy keeps the key for good."""
    head = SimpleNamespace(memory_id=head_id, version=7)
    done = _purging_left(monkeypatch, head=head)
    asked: list[tuple[Any, ...]] = []

    async def copied_head(_org: str, row: Any, *of: str) -> bool:
        asked.append((row.memory_id, *of))
        return copied

    monkeypatch.setattr(decision_moves, "_copied_head", copied_head)
    source = (COLLECTION, "decision:0123456789abcdef", ID) if copy else None
    copies = (
        None
        if source is None
        else decision_moves.CopiesOf(
            *source, frozenset({ID}), decision_moves._Stamps.held(COLLECTION, {}, {})
        )
    )
    got = await decision_moves.purge_left(ORG, MIRROR, OTHER_KEY, {ID, OTHER_ID}, copy=copies)
    assert got == left
    assert asked == ([(head_id, *source)] if source else [])
    if left:
        assert done.purges == []
        return
    assert [p["held_at"] for p in done.purges] == [{OTHER_KEY: 7}]
    assert done.deleted == [OTHER_KEY]


@pytest.mark.parametrize(
    ("stamped", "redacted", "left"),
    [(True, "", ""), (False, "", "busy"), (True, "redacted", ""), (True, "unread", "")],
    ids=["stamp stored", "no stamp stored", "redacted at the collection", "redactions unread"],
)
async def test_an_ask_filed_on_the_copy_a_purged_key_held_is_carried_to_where_it_stays(
    monkeypatch: pytest.MonkeyPatch, control: _Control, stamped: bool, redacted: str, left: str
) -> None:
    """The key holds another decision's leftovers beside the copy an earlier move of the
    collection's decision (`copy`) made there, and an agent filed an ask on that copy
    while its head served it, and another on a copy of the decision's earlier incarnation
    at another key of the mirror. Fails when the purge of the key (`purge_left`), which
    takes every change request of the key's memory ids, deletes the first ask, or when its
    carry, which raises the move's stamp, leaves the second below it for the purge of that
    other key to delete. Both are carried to the collection, where the decision stays, at
    its key there, with the stamp the move stored (`copies_of`, which the caller read),
    before the key's deletes run, and the carry raises that stamp's raise for the mirror,
    stored and in the caller's value; the links to the key are dropped all the same, and
    the stamp is left for the caller to delete once every copy is clear. Only the
    decision's memory ids (the copy's `ids`) are checked: a request of the other decision's
    leftovers goes with the key, as one the copy brought there, written before the stamp,
    does. With no stamp stored nothing is carried and the key stays `busy`, every request
    in place. Where the collection's key holds a redacted version, at any time, or that read
    fails (`_redacted`), nothing is carried back: a carry out of the collection may have
    brought a request to the copy that the redaction deleted there, and carrying it back
    would undo that delete. The carry raises the stamp's raise for the mirror above every
    version instead, stored and in the caller's value, so the key goes with every request
    on it, the ask on the copy included, and the purge confirms."""
    done = _purging_left(monkeypatch, head=SimpleNamespace(memory_id=ID, version=7))
    asks: dict[str, dict[tuple[str, str], int]] = {
        MIRROR: {
            ("copied", ID): BEFORE,
            ("asked on the copy", ID): AFTER,
            ("asked of the other", OTHER_ID): AFTER,
            ("asked at another key", EARLIER_INCARNATION): AFTER,
        },
        COLLECTION: {("copied", ID): BEFORE},
    }
    key = f"decision_move_stamp:{ORG}/{ID}"
    if stamped:
        body = {"from": COLLECTION, "since": STAMP}
        control.keys[key] = control_state.Versioned(key, 1, "g", "", body)
    carried: list[tuple[Any, ...]] = []

    async def copied_head(_org: str, row: Any, *of: str) -> bool:
        return True

    async def not_held_in(
        org: str, namespace: str, held_in: str, ids: Any, *, since: Any
    ) -> set[str]:
        return {
            i
            for (a, i), v in asks[namespace].items()
            if i in ids and v > since[i] and asks[held_in].get((a, i), 0) < v
        }

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        done.purges.append({**kw, "keys": keys, "asks_since": dict(kw["asks_since"])})
        if (asks_in := kw.get("asks_in")) is not None:
            await decision_purge._asks_held(
                org,
                MIRROR,
                asks_in,
                {OTHER_KEY: {ID, OTHER_ID}},
                since=kw["asks_since"],
                of=kw["asks_of"],
            )
        asks[MIRROR] = {(a, i): v for (a, i), v in asks[MIRROR].items() if i not in (ID, OTHER_ID)}
        done.deleted.append(OTHER_KEY)
        return list(keys)

    async def copy_asks(org: str, ids: Any, **kw: Any) -> bool:
        to, since, until = kw["to_namespace"], kw["since"], kw["until"]
        carried.append((kw["from_namespace"], to, kw["to_key"], sorted(ids), since))
        asks[to] |= {
            (a, i): v for (a, i), v in asks[MIRROR].items() if i in ids and since < v <= until
        }
        return True

    async def no_labels(org: str, namespace: str, ids: Any) -> list[AskLabel]:
        return []

    async def request_stamp(org: str, namespace: str) -> int:
        assert namespace == MIRROR
        return RAISED

    redactions: list[tuple[str, list[str]]] = []

    async def redacted_keys(org: str, namespace: str, keys: Any, **_: Any) -> set[str]:
        redactions.append((namespace, sorted(keys)))
        if redacted == "unread":
            raise OverloadedError("the store is busy")
        return set(keys) if redacted else set()

    monkeypatch.setattr(decision_moves, "_copied_head", copied_head)
    monkeypatch.setattr(decision_moves.store, "redacted_keys", redacted_keys)
    monkeypatch.setattr(decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(decision_purge.change_requests, "not_held_in", not_held_in)
    monkeypatch.setattr(decision_purge, "request_stamp", request_stamp)
    monkeypatch.setattr(decision_moves.store, "copy_change_requests", copy_asks)
    monkeypatch.setattr(decision_moves.change_requests, "labelled_asks", no_labels)
    copy = await decision_moves.copies_of(
        ORG, KEY, ID, {EARLIER_INCARNATION}, from_store=COLLECTION
    )
    got = await decision_moves.purge_left(ORG, MIRROR, OTHER_KEY, {ID, OTHER_ID}, copy=copy)
    assert got == left
    if stamped:
        assert redactions == [(COLLECTION, [KEY])]
    if redacted:
        above = decision_moves._ABOVE_EVERY_VERSION
        assert asks == {
            MIRROR: {("asked at another key", EARLIER_INCARNATION): AFTER},
            COLLECTION: {("copied", ID): BEFORE},
        }
        assert (carried, done.deleted, len(done.purges)) == ([], [OTHER_KEY], 2)
        raised = {"from": COLLECTION, "since": STAMP, "raised": {MIRROR: above}}
        assert [v.body for v in control.keys.values()] == [raised]
        stored = decision_moves._Stamp(STAMP, {MIRROR: above})
        since = (copy.stamps.stored, done.purges[-1]["asks_since"])
        assert since == ({ID: stored}, {OTHER_KEY: above})
    elif stamped:
        assert asks == {
            MIRROR: {("asked at another key", EARLIER_INCARNATION): AFTER},
            COLLECTION: {
                ("copied", ID): BEFORE,
                ("asked on the copy", ID): AFTER,
                ("asked at another key", EARLIER_INCARNATION): AFTER,
            },
        }
        assert carried == [(MIRROR, COLLECTION, KEY, sorted([ID, EARLIER_INCARNATION]), STAMP)]
        assert done.deleted == [OTHER_KEY]
        raised = {"from": COLLECTION, "since": STAMP, "raised": {MIRROR: RAISED}}
        assert [v.body for v in control.keys.values()] == [raised]
        stored = decision_moves._Stamp(STAMP, {MIRROR: RAISED})
        since = (copy.stamps.stored, done.purges[-1]["asks_since"])
        assert since == ({ID: stored}, {OTHER_KEY: RAISED})
    else:
        assert ("asked on the copy", ID) in asks[MIRROR]
        assert (carried, done.deleted, len(done.purges), control.keys) == ([], [], 1, {})
    first = done.purges[0]
    assert (first["moved_to"], first["asks_in"], first["held_at"]) == (
        None,
        COLLECTION,
        {OTHER_KEY: 7},
    )
    assert first["asks_of"] == {OTHER_KEY: {ID, EARLIER_INCARNATION}}
    assert first["asks_since"] == ({OTHER_KEY: STAMP} if stamped else {})


def test_only_a_narrowing_moves_a_decision_into_a_store() -> None:
    """`decision_moves.move` writes a decision's records at its target key before its
    versions; a key purge judges that no other move copies there meanwhile because only a
    narrowing calls it, which moves the decisions of one base key one after another
    (`decision_narrowing._keeper_key`). Fails when another module calls `move`, by the
    module or by an imported name."""
    server = Path(__file__).resolve().parents[2] / "server"
    callers: set[str] = set()
    for path in server.rglob("*.py"):
        tree = ast.parse(path.read_text(), str(path))
        moved = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and (node.module or "").endswith("app.decision_moves")
            for alias in node.names
            if alias.name == "move"
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            by_module = (
                isinstance(f, ast.Attribute)
                and f.attr == "move"
                and isinstance(f.value, ast.Name)
                and f.value.id == "decision_moves"
            )
            if by_module or (isinstance(f, ast.Name) and f.id in moved):
                callers.add(str(path.relative_to(server.parent)))
    assert callers == {"server/memory/app/decision_narrowing.py"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_read_of_a_sources_redactions_finds_any_redacted_version_of_each_key() -> None:
    """`store.redacted_keys` on clickhouse-local, over `loom.memory_versions` as schema.sql
    defines it. Fails when it misses a key one of whose versions a redaction stamped, at
    any time (a redaction begins before it deletes the key's change requests, so no time
    bounds when a request went), under the namespace's name or its derived shadow's, or an
    `anonymize` expiry's version a redaction scrubbed since, which keeps the expiry's
    reason; or when it finds a key none of whose versions is stamped (`redacted_at` NULL),
    one whose only stamped version is the one an `anonymize` expiry wrote, which deletes
    no change request, one held in another namespace, one another writer holds, or one not
    asked for."""
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, "
        "version, redacted_at, redaction_reason"
    )
    expired = f"{ANONYMIZED_REASON}|stale"
    shell, scrubbed = json.dumps(ANONYMIZED_VALUE), REDACTED_VALUE

    def row(namespace: str, key: str, redacted: str | None, **over: Any) -> str:
        agent, version = over.get("agent", EXTRACTOR_AGENT), over.get("version", 1)
        value, reason = over.get("value", "v"), over.get("reason", "pii|")
        at = "NULL" if redacted is None else f"'{redacted}'"
        ident = f"'{ORG}', '{namespace}', '{agent}', '-', '-', '{key}'"
        return f"({ident}, 'decision', '{value}', {version}, {at}, '{reason}')"

    rows = [
        row(MIRROR, "named", "2020-01-01 00:00:00"),
        row(MIRROR, "named", None, version=2, reason=""),
        row(APART, "shadowed", "2026-01-01 00:00:01"),
        row(MIRROR, "clean", None, reason=""),
        row(MIRROR, "expired", "2026-01-01 00:00:01", value=shell, reason=expired),
        row(APART, "expired then redacted", "2026-01-01 00:00:02", value=scrubbed, reason=expired),
        row(COLLECTION, "elsewhere", "2026-01-01 00:00:01"),
        row(MIRROR, "another writer", "2026-01-01 00:00:01", agent="agent-x"),
        row(MIRROR, "not asked", "2026-01-01 00:00:01"),
    ]
    ch = LocalCH(
        ddl("memory_versions"),
        f"INSERT INTO loom.memory_versions ({columns}) VALUES " + ", ".join(rows),
    )
    asked = [
        "named",
        "shadowed",
        "clean",
        "expired",
        "expired then redacted",
        "elsewhere",
        "another writer",
    ]
    found = asyncio.run(move_store.redacted_keys(ORG, MIRROR, asked, ch=ch))
    assert found == {"named", "shadowed", "expired then redacted"}

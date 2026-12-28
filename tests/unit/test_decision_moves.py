"""A mined decision moved between the two stores of its collection
(`server/memory/app/decision_moves.py`): which decisions a source's switch counts, retires
and moves, the order a move writes in (the target whole before the source's purge, the
memory id, key and versions kept), what refuses or stops a move before the source is
purged, a repeat that runs only the steps left, and the copy statements: each filtered in
an inner query and checked against its count."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import OverloadedError
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision, decision_lineage, decision_moves, records
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.lineage import EXTRACTOR_AGENT, SUPPORTING_STATES, LineageEdge
from server.memory.store import decision_moves as move_store

ORG = "acme"
MIRROR = "acl-0123456789abcdef01234567"
COLLECTION = "docs"
SOURCE = "notes"
ID = "11111111-1111-4111-8111-111111111111"
KEY = "decision:0123456789abcdef~0123456789abcdef"
LINK = ScopeLink("restates", "decision:docs/decision:fedcba9876543210")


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
    )
    return SimpleNamespace(**(base | over))


def _edge(row: Any, uri: str = "page-1", **over: Any) -> LineageEdge:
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
    head, the target's (`there`), whether the target holds the copy's edges, the copies
    that write short (`short`), whether the link set is sent and the target's blacklist
    refuses the decision."""

    log: list[tuple[Any, ...]] = field(default_factory=list)
    target_edges: bool = False
    target_versions: list[int] = field(default_factory=list)
    head: Any = field(default_factory=_row)
    there: Any = None
    confirmed_after: int = 0  # purge calls before a key is confirmed
    purges: int = 0
    copy_fails: BaseException | None = None
    short: list[str] = field(default_factory=list)
    edges_short: bool = False
    links_sent: bool = True
    blacklisted: bool = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    m = decision_moves

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        w.log.append(("lease", memory_id))
        try:
            yield
        finally:
            w.log.append(("released", memory_id))

    async def head(org: str, namespace: str, memory_key: str) -> Any:
        return w.head if namespace == MIRROR else w.there

    async def copied_keys(org: str, keys: Any, **kw: Any) -> set[str]:
        assert (kw["from_namespace"], kw["to_namespace"]) == (MIRROR, COLLECTION)
        return set(keys) if w.target_edges else set()

    async def held_versions(org: str, namespace: str, key: str) -> list[Any]:
        return [SimpleNamespace(status="active", record_json='{"outcome": "x"}')]

    async def check_blacklist(org: str, namespace: str, payload: Any) -> None:
        w.log.append(("blacklist", namespace, dict(payload)))
        if w.blacklisted:
            raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

    async def audit_version(org: str, namespace: str, subject: dict[str, Any]) -> None:
        w.log.append(("audit", namespace, subject["action"], subject["memory_ids"]))

    async def scope_links(org: str, namespace: str, memory_key: str) -> list[ScopeLink]:
        return [LINK] if namespace == MIRROR else []

    async def copy_records(org: str, memory_key: str, **kw: Any) -> int:
        if w.copy_fails is not None:
            raise w.copy_fails
        w.log.append(("records", memory_key, kw["from_namespace"], kw["to_namespace"]))
        w.log.append(("set_keys", dict(kw["set_keys"])))
        return 2

    async def memory_versions(org: str, namespace: str, memory_key: str, **_: Any) -> list[int]:
        return [40, 41, 42] if namespace == MIRROR else list(w.target_versions)

    async def fetch(org: str, namespace: str, pairs: list[tuple[str, int]], **_: Any) -> list:
        return [_row(k, version=v) for k, v in pairs]

    def build(row: Any, **over: Any) -> dict[str, Any]:
        return {
            "memory_key": row.memory_key,
            "memory_id": row.memory_id,
            "version": row.version,
            "namespace": row.namespace,
        } | over

    async def insert_versions(rows: list[dict[str, Any]], **_: Any) -> int:
        w.log.extend(("version", r["namespace"], r["memory_id"], r["version"]) for r in rows)
        return len(rows)

    async def documents(org: str, namespace: str, memory_key: str, **_: Any) -> list[dict]:
        return [{"namespace": namespace, "memory_key": memory_key, "version": 42}]

    async def none(org: str, namespace: str, memory_key: str, **_: Any) -> list[dict]:
        return []

    async def insert_documents(rows: list[dict[str, Any]], **_: Any) -> list:
        w.log.append(("documents", rows[0]["namespace"]))
        return rows

    async def proposals(org: str, namespace: str, memory_key: str, **_: Any) -> list[dict]:
        return [{"namespace": namespace, "record_json": '{"scope": "ch-1", "outcome": "x"}'}]

    async def insert_proposals(rows: list[dict[str, Any]], **_: Any) -> None:
        w.log.extend(("proposal", r["namespace"], r["record_json"]) for r in rows)

    async def copy_rows(org: str, memory_key: str, ids: Any, **kw: Any) -> list[str]:
        w.log.append(("rows", sorted(ids), kw["to_namespace"]))
        return list(w.short)

    async def copy_edges(org: str, memory_key: str, **kw: Any) -> bool:
        w.log.append(("edges", kw["to_namespace"], kw["scope"]))
        w.target_edges = True
        return not w.edges_short

    async def assert_set(org: str, namespace: str, memory_key: str, **kw: Any) -> bool:
        w.log.append(("links", namespace, list(kw.get("add", ()))))
        return w.links_sent

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        w.purges += 1
        w.log.append(("purge", [k[0] for k in keys], kw["cause"]))
        return list(keys) if w.purges > w.confirmed_after else []

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m, "_head", head)
    monkeypatch.setattr(m.store, "copied_keys", copied_keys)
    monkeypatch.setattr(m.decision_current, "held_versions", held_versions)
    monkeypatch.setattr(decision, "check_version_blacklist", check_blacklist)
    monkeypatch.setattr(m.decision_current, "audit_version", audit_version)
    monkeypatch.setattr(m.decision_lineage_links, "scope_links", scope_links)
    monkeypatch.setattr(m.decision_lineage_links, "assert_set", assert_set)
    monkeypatch.setattr(m.records, "copy_records", copy_records)
    monkeypatch.setattr(m.store, "memory_versions", memory_versions)
    monkeypatch.setattr(m, "fetch_version_rows", fetch)
    monkeypatch.setattr(m, "build_memory_version_row", build)
    monkeypatch.setattr(m, "insert_memory_versions", insert_versions)
    monkeypatch.setattr(m.store, "embedding_rows", documents)
    monkeypatch.setattr(m.store, "chunk_rows", none)
    monkeypatch.setattr(m, "insert_embedding_rows", insert_documents)
    monkeypatch.setattr(m.store, "proposal_rows", proposals)
    monkeypatch.setattr(m.store, "insert_proposals", insert_proposals)
    monkeypatch.setattr(m.store, "copy_rows", copy_rows)
    monkeypatch.setattr(m.store, "copy_edges", copy_edges)
    monkeypatch.setattr(m.decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(m.asyncio, "sleep", no_sleep)
    return w


def _move() -> decision_moves.Moved:
    return asyncio.run(
        decision_moves.move(
            ORG,
            KEY,
            from_store=MIRROR,
            to_store=COLLECTION,
            set_keys=decision_moves.WIDENED,
        )
    )


def test_a_move_writes_the_target_whole_before_the_source_goes(world: _World) -> None:
    """Fails when a move skips the target's blacklist, writes outside the decision's review
    lease, copies the edges before any other row, keeps the list origin in a moved record
    or proposal, writes a memory version under another id or version, leaves no audit
    row, sends the links before the target is whole, or purges the source before the
    target holds the decision."""
    assert _move() == decision_moves.Moved(KEY, "")
    names = [entry[0] for entry in world.log]
    assert names == [
        "blacklist",
        "lease",
        "records",
        "set_keys",
        "version",
        "version",
        "version",
        "documents",
        "proposal",
        "rows",
        "edges",
        "released",
        "audit",
        "links",
        "purge",
    ]
    assert ("blacklist", COLLECTION, {"outcome": "x"}) in world.log
    assert ("audit", COLLECTION, "moved", [ID]) in world.log
    assert ("set_keys", {"scope": "", "origin_item": ""}) in world.log
    assert [e for e in world.log if e[0] == "version"] == [
        ("version", COLLECTION, ID, 40),
        ("version", COLLECTION, ID, 41),
        ("version", COLLECTION, ID, 42),
    ]
    assert ("rows", [ID], COLLECTION) in world.log
    # Restamped as the records are: every key of `set_keys` set, held or not.
    proposal = '{"origin_item": "", "outcome": "x", "scope": ""}'
    assert ("proposal", COLLECTION, proposal) in world.log
    assert ("edges", COLLECTION, "") in world.log
    assert ("links", COLLECTION, [LINK]) in world.log
    assert world.log[-1] == ("purge", [MIRROR], "moved")


def test_a_repeat_after_a_failed_purge_copies_nothing_again(world: _World) -> None:
    """Fails when a move repeated after its copies landed and its purge failed copies a
    row again, or does not finish the purge; and when a version the target already holds
    is inserted again."""
    world.target_versions = [40]

    async def failing(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        raise OverloadedError("the purge's fence is busy", retry_after_s=1)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_moves.decision_purge, "purge_keys", failing)
        with pytest.raises(OverloadedError):
            _move()
    copied = list(world.log)
    assert [e[3] for e in copied if e[0] == "version"] == [41, 42]
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert [e[0] for e in world.log] == ["links", "purge"]


def test_a_purge_not_confirmed_is_asked_again_then_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge whose mutations still run is not called again, or when one never
    confirmed within the wait is reported as done."""
    world.confirmed_after = 2
    assert _move() == decision_moves.Moved(KEY, "")
    assert world.purges == 3
    world.log.clear()
    world.purges, world.confirmed_after = 0, 99
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.0)
    assert _move() == decision_moves.Moved(KEY, "purging")
    assert world.purges == 1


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
    """Fails when a move whose copy failed sends links or purges anything at the source."""
    world.copy_fails = raised
    assert _move() == decision_moves.Moved(KEY, left)
    assert [e[0] for e in world.log] == ["blacklist", "lease", "released"]


def test_a_copy_written_short_copies_no_edge_and_keeps_the_source(world: _World) -> None:
    """Fails when a keyed copy that wrote fewer rows than the source holds is followed by
    the edges' copy, which would mark the copy done, or by links or a purge; and when edges
    written short are taken for a whole copy."""
    world.short = ["loom.decision_reviews"]
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert "edges" not in [e[0] for e in world.log]
    assert not {"audit", "links", "purge"} & {e[0] for e in world.log}
    world.short, world.edges_short, world.target_edges = [], True, False
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "failed")
    assert not {"audit", "links", "purge"} & {e[0] for e in world.log}


def test_another_decision_at_the_target_key_is_refused_before_any_write(world: _World) -> None:
    """Fails when a target that holds another decision at the key, its edges included, is
    taken for a landed copy, which would purge the source's decision uncopied, or is
    written over."""
    world.there = _row(namespace=COLLECTION, memory_id="44444444-4444-4444-8444-444444444444")
    world.target_edges = True
    assert _move() == decision_moves.Moved(KEY, "refused")
    assert world.log == []


def test_a_decision_the_target_blacklist_refuses_is_not_moved(world: _World) -> None:
    """Fails when a decision whose active record the target's blacklist refuses is written
    there, or its source purged."""
    world.blacklisted = True
    assert _move() == decision_moves.Moved(KEY, "refused")
    assert [e[0] for e in world.log] == ["blacklist"]


def test_a_link_set_not_sent_leaves_the_source_unpurged(world: _World) -> None:
    """Fails when a key whose lineage link set the new owner was not sent is purged, which
    would erase the only copy of its scope links, or is reported other than `busy`; and
    when a repeat once the set goes through does not copy nothing and purge."""
    world.links_sent = False
    assert _move() == decision_moves.Moved(KEY, "busy")
    assert "purge" not in [e[0] for e in world.log]
    world.links_sent = True
    world.log.clear()
    assert _move() == decision_moves.Moved(KEY, "")
    assert [e[0] for e in world.log] == ["links", "purge"]


def test_a_gone_decision_is_not_moved(world: _World) -> None:
    """Fails when a key with no row at the source and no copy at the target is purged or
    reported as moved, and when one whose copy landed is not purged."""
    world.head = None
    assert _move() == decision_moves.Moved(KEY, "gone")
    assert world.log == []
    world.target_edges = True
    assert _move() == decision_moves.Moved(KEY, "")
    assert [e[0] for e in world.log] == ["links", "purge"]


@dataclass
class _Lineage:
    """Rows, edges, records and content authors of the source's decisions."""

    rows: dict[str, Any] = field(default_factory=dict)
    edges: dict[str, list[LineageEdge]] = field(default_factory=dict)
    authors: dict[str, str] = field(default_factory=dict)
    records: dict[str, str] = field(default_factory=dict)


@pytest.fixture
def lineage(monkeypatch: pytest.MonkeyPatch) -> _Lineage:
    held = _Lineage()
    m = decision_moves

    async def source_keys(org: str, namespace: str, name: str, states: Any, **_: Any) -> list:
        return sorted(
            k
            for k, edges in held.edges.items()
            if any(e.source_name == name and e.state in states for e in edges)
        )

    async def heads(idents: list[tuple], **_: Any) -> dict[tuple, Any]:
        return {i: held.rows[i[5]] for i in idents if i[5] in held.rows}

    async def edges_of(org: str, keys: list[Any], **_: Any) -> dict[Any, list[LineageEdge]]:
        return {k: held.edges.get(k[4], []) for k in keys}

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
    got = asyncio.run(decision_moves.dry_run(ORG, MIRROR, SOURCE))
    assert got == decision_moves.MoveCounts(move=4, retire=3)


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
        decision_moves.widen(ORG, mirror=MIRROR, collection=COLLECTION, source_name=SOURCE)
    )
    assert got == decision_moves.Widened()


def test_a_widening_retires_the_unreviewed_and_moves_the_rest(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a widening deletes a decision a person stands behind, keeps one nobody
    reviewed, withdraws other than the version read and under the extractor's identity,
    records a refusal the new scope's mining would meet, retires outside the decision's
    lease, moves other than into the collection with the list origin emptied, or reports
    a retired decision as moved."""
    _decision(lineage, "mined", author=SYNC_WORKER_ACTOR, version=9)
    _decision(lineage, "edited", author="user:alice")
    # A move an earlier call left: its row is gone from the mirror, its edges are not.
    lineage.edges["moved"] = [_edge(_row("moved", memory_id="id-moved"))]
    log: list[tuple[Any, ...]] = []

    async def opened() -> bool:
        return True

    async def copied_keys(org: str, keys: Any, **kw: Any) -> set[str]:
        log.append(("landed?", sorted(keys), kw["from_namespace"], kw["to_namespace"]))
        return {"moved"} & set(keys)

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **_: Any) -> AsyncIterator[None]:
        log.append(("lease", memory_id))
        yield

    async def drop(org: str, edges: list[LineageEdge], **kw: Any) -> list[LineageEdge]:
        log.append(("drop", [e.key[4] for e in edges], kw.get("wait")))
        return edges

    async def delete(inp: Any) -> Any:
        log.append(("delete", inp.namespace, inp.agent, inp.memory_key, inp.version))
        log.append(("withdraw", inp.withdraw_version))
        return SimpleNamespace(tombstoned=True, found=True)

    async def audit(inp: Any) -> None:
        log.append(("audit", inp.memory_key))

    async def supersede(org: str, key: Any) -> None:
        log.append(("supersede", key[4]))

    async def ensure(org: str, namespace: str, spec: Any) -> None:
        log.append(("schema", namespace))

    async def copied(org: str, key: str, **kw: Any) -> tuple[str, list]:
        log.append(("copy", key, kw["from_store"], kw["to_store"], dict(kw["set_keys"])))
        return "", []

    async def finish(org: str, copied: Any, **kw: Any) -> dict[str, str]:
        log.append(("finish", sorted(copied), kw["from_store"], kw["to_store"]))
        return dict.fromkeys(copied, "")

    from server.memory.app import handlers, kind_records

    m = decision_moves
    monkeypatch.setattr(m.decision_gates, "scope_ready", opened)
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m.decision_sources, "drop_edges", drop)
    monkeypatch.setattr(handlers, "handle_memory_delete_version", delete)
    monkeypatch.setattr(m, "_audit", audit)
    monkeypatch.setattr(m.placing, "supersede_pending", supersede)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", ensure)
    monkeypatch.setattr(m, "_copied", copied)
    monkeypatch.setattr(m, "_finish", finish)
    monkeypatch.setattr(m.store, "copied_keys", copied_keys)
    got = asyncio.run(m.widen(ORG, mirror=MIRROR, collection=COLLECTION, source_name=SOURCE))
    assert got == decision_moves.Widened(retired=["mined"], moved=["edited", "moved"], left={})
    assert log == [
        ("lease", "id-mined"),
        ("drop", ["mined"], True),
        ("delete", MIRROR, EXTRACTOR_AGENT, "mined", 9),
        ("withdraw", True),
        ("audit", "mined"),
        ("supersede", "mined"),
        ("landed?", ["moved"], MIRROR, COLLECTION),
        ("schema", COLLECTION),
        ("copy", "edited", MIRROR, COLLECTION, {"scope": "", "origin_item": ""}),
        ("copy", "moved", MIRROR, COLLECTION, {"scope": "", "origin_item": ""}),
        ("finish", ["edited", "moved"], MIRROR, COLLECTION),
    ]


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

    async def head(org: str, namespace: str, memory_key: str) -> Any:
        return lineage.rows[memory_key]

    from server.memory.app import handlers

    m = decision_moves
    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m.decision_sources, "drop_edges", drop)
    monkeypatch.setattr(m.decision_sources, "write_edges", write_back)
    monkeypatch.setattr(handlers, "handle_memory_delete_version", delete)
    monkeypatch.setattr(m, "_head", head)
    retired, others = asyncio.run(m.retire_unreviewed(ORG, MIRROR, SOURCE))
    assert (retired, others, written) == ([], {"mined": "left"}, [["mined"]])


class _Counting:
    """A client whose counts answer `held` rows of a table and whose inserts report `wrote`
    rows written, recording each insert with its keywords and each read's parameters."""

    def __init__(self, held: dict[str, int], wrote: dict[str, int] | None = None) -> None:
        self.held, self.wrote = held, wrote or {}
        self.inserts: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"n": self.held.get(sql.split(" FROM ")[1].split()[0], 0)}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.reads.append(dict(params))
        return [{"memory_key": KEY}]

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        table = sql.split()[2]
        self.inserts.append((table, kw))
        return self.wrote.get(table, 0)


def test_every_copy_filters_its_rows_in_an_inner_query() -> None:
    """Fails when a copy filters on a column its REPLACE shadows: `namespace = {ns}` would
    then compare the target's name, and the copy would write nothing."""
    for copy in (*move_store._BY_KEY, *move_store._BY_IDS, move_store._REVIEWS, move_store._EDGES):
        head, _, inner = copy.insert.partition(" FROM (SELECT * FROM ")
        assert "REPLACE (" in head and "WHERE" not in head, copy.table
        assert inner.endswith(")") and "namespace = {ns:String}" in inner, copy.table
        assert copy.count.startswith(f"SELECT count() AS n FROM {copy.table}")


def test_a_copy_that_writes_fewer_rows_than_the_source_holds_is_named() -> None:
    """Fails when a copy that wrote fewer rows than its count read is not named, a table
    with no row to copy is inserted into, an insert carries a deduplication token, which
    would drop a retry's blocks, or edges written short read as whole."""
    held = {"loom.memory_doc_stats": 1, "loom.decision_reviews": 2}
    client = _Counting(held, {"loom.memory_doc_stats": 3})
    short = asyncio.run(
        move_store.copy_rows(
            ORG, KEY, [ID], from_namespace=MIRROR, to_namespace=COLLECTION, ch=client
        )
    )
    assert short == ["loom.decision_reviews"]
    assert client.inserts == [
        ("loom.memory_doc_stats", {"dedup": False}),
        ("loom.decision_reviews", {"dedup": False}),
    ]
    edges = _Counting({"loom.decision_sources": 2}, {"loom.decision_sources": 1})
    copied = move_store.copy_edges(
        ORG, KEY, from_namespace=MIRROR, to_namespace=COLLECTION, scope="", ch=edges
    )
    assert asyncio.run(copied) is False


def test_a_landed_copy_is_read_by_the_memory_id_of_the_source_edges() -> None:
    """Fails when the read of a landed copy names other than both namespaces, counts an
    edge neither live nor kept, or asks for no key."""
    client = _Counting({})
    got = asyncio.run(
        move_store.copied_keys(
            ORG, [KEY], from_namespace=MIRROR, to_namespace=COLLECTION, ch=client
        )
    )
    assert got == {KEY}
    (params,) = client.reads
    assert (params["ns"], params["to"], params["keys"]) == (MIRROR, COLLECTION, [KEY])
    assert params["states"] == list(SUPPORTING_STATES)
    assert "(memory_key, memory_id) IN (" in move_store._COPIED
    assert (
        asyncio.run(
            move_store.copied_keys(
                ORG, [], from_namespace=MIRROR, to_namespace=COLLECTION, ch=client
            )
        )
        == set()
    )


_RID = "22222222-2222-4222-8222-222222222222"
_OLD = "33333333-3333-4333-8333-333333333333"
_FIELDS = {
    name: {"field_name": name, "field_type": "string"}
    for name in ("outcome", "scope", "origin_item")
}


@dataclass
class _Records:
    """The source's records of the key and what the target holds and receives."""

    there: set[str] = field(default_factory=set)
    active_there: set[str] = field(default_factory=set)
    inserted: list[dict[str, Any]] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> _Records:
    from server.memory.store import record_rewrites

    state = _Records()
    rows = {
        _RID: ("active", '{"outcome": "x", "scope": "ch-1", "origin_item": "page-1"}'),
        _OLD: ("superseded", '{"outcome": "w", "scope": "ch-1", "origin_item": "page-1"}'),
    }

    async def ids(org: str, namespace: str, schema: str, key: str, writer: Any) -> list[str]:
        return sorted(rows)

    async def schema(org: str, namespace: str, name: str) -> tuple:
        return "schema-1", list(_FIELDS.values()), _FIELDS, ""

    async def stored(org: str, namespace: str, schema: str, key: str, wanted: Any, names: Any):
        if namespace == COLLECTION:
            return {r: None for r in state.there if r in wanted}, set(state.active_there), {}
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
                    "record_json": text,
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
                "outcome": record_rewrites.StoredField("x", "value", None),
                "scope": record_rewrites.StoredField("ch-1", "value", None),
            }
            for rid in out
        }
        return out, {_RID}, values

    async def insert(records_: list, fields_: list) -> None:
        state.inserted += records_
        state.fields += fields_

    monkeypatch.setattr(records.record_store, "writer_record_ids", ids)
    monkeypatch.setattr(records, "_active_schema", schema)
    monkeypatch.setattr(records.record_rewrites, "stored", stored)
    monkeypatch.setattr(records.record_store, "insert_copies", insert)
    monkeypatch.setattr(records.pg, "enabled", lambda: False)
    return state


def _copy_records() -> int:
    return asyncio.run(
        records.copy_records(
            ORG,
            KEY,
            from_namespace=MIRROR,
            to_namespace=COLLECTION,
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


def test_a_repeat_copies_only_what_the_target_lacks(held: _Records) -> None:
    """Fails when a record the target holds is written again, or one it lacks is not."""
    held.there = {_RID}
    assert _copy_records() == 1
    assert [str(r["record_id"]) for r in held.inserted] == [_OLD]
    held.there = {_RID, _OLD}
    held.inserted.clear()
    assert _copy_records() == 0
    assert held.inserted == []


def test_a_target_holding_another_decision_at_the_key_is_refused(held: _Records) -> None:
    """Fails when the copy writes over a target whose key holds another active record, which
    would leave the key two active decisions."""
    held.active_there = {"44444444-4444-4444-8444-444444444444"}
    with pytest.raises(records.CopyRefused):
        _copy_records()
    assert held.inserted == []

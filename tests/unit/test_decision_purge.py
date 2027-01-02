"""`purge_decisions`: its fence, the order of its deletes, every incarnation's id, the
history's mutation held back while entity rows remain, and edges written `deleted` only
for keys whose rows read clean, in ClickHouse and, under Postgres, in the authority, and
with no content send of the namespace still in flight. Also a kept decision's proposals
deleted only while one is stored."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterator, Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, content_keys, governance_journal, lease_writes, rmt_carry
from server.core.datetimes import UNIX_EPOCH
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.core.naming import is_shadow, shadow_of
from server.erasure.app import saga_steps
from server.knowledge.app import resting_documents
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_moves
from server.memory.app import decision_purge as app
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import (
    AUTHOR_UNREAD,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
    RESTORED,
)
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.store import decision_purge as store
from server.memory.store import pg_memory, redaction
from tests.unit.ch_fake import RecordingCH

ORG = "acme"


def _key(ns: str, k: str) -> tuple[str, str, str, str, str]:
    return (ns, EXTRACTOR_AGENT, "-", "-", k)


class _Edge(SimpleNamespace):
    pass


class _World:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.heads: dict[tuple, Any] = {}
        # The identities of each head read, in order.
        self.head_reads: list[list[tuple]] = []
        # The heads a read inside the fence finds, when a write landed before it.
        self.heads_in_fence: dict[tuple, Any] | None = None
        # The heads Postgres holds once the delete's transaction locks them, where a write
        # the fence does not hold back committed after the fenced check.
        self.heads_in_tx: dict[tuple, Any] = {}
        # Each Postgres delete's judged heads, and whether its record step took only the
        # records read.
        self.pg_judged: list[list[tuple]] = []
        self.only_read: list[bool] = []
        self.incarnations: dict[str, set[str]] = {}
        self.entity_rows: set[str] = set()  # ids with entity rows
        self.versions_left: set[str] = set()  # keys whose history is still readable
        # Keys with rows left under the derived shadow's name, where a labelled write stores
        # a decision, and the names whose history mutations do not finish at once.
        self.shadow_left: set[str] = set()
        self.slow_names: set[str] = set()
        # The name each lightweight delete bound: (step, namespace).
        self.deleted_under: list[tuple[str, str]] = []
        # Each call for the tables only a derived row fills: (namespace, identity, the kept
        # rows under that name, the kept rows under either name).
        self.derived_under: list[tuple[str, tuple[str, ...], list[Any], list[Any]]] = []
        self.running: dict[str, int] = {}
        self.edges: dict[tuple, list[Any]] = {}
        self.edge_writes: list[tuple[list[Any], dict[str, Any]]] = []
        # Each call's labels recorded on the edges: key -> (head's memory id, label).
        self.labels: list[dict[tuple, tuple[str, Any]]] = []
        # What the record raises, if anything, and whether a write of it was in flight,
        # which the store marks uncertain; and what the head read inside the fence raises.
        self.record_raises: tuple[BaseException, bool] | None = None
        self.fence_heads_raise: BaseException | None = None
        # Each fence block's end: released (True), or left to expire, marked uncertain.
        self.released: list[bool] = []
        self.fences: list[dict[str, Any]] = []
        self.fence_fails: set[str] = set()
        self.pg_pairs: list[list[tuple[str, str]]] = []
        self.pg_sagas: list[str] = []
        # Under Postgres: the extractor's record heads and the rows its pending record
        # jobs carry, by key; and the record ids each Postgres step scrubbed.
        self.record_heads: dict[str, set[str]] = {}
        self.pending_records: dict[str, set[str]] = {}
        self.record_scrubs: list[set[str]] = []
        self.deleted_records: list[list[str]] = []
        # In ClickHouse: the extractor's decision records under the namespace's name, by
        # key, which the group's delete takes by writer and key, or with `only_read` those
        # its reads found alone; and the records a decision write commits, by key, once the
        # Postgres record step ran, published to ClickHouse before the group's deletes.
        self.ch_records: dict[str, set[str]] = {}
        self.published_late: dict[str, set[str]] = {}
        self.review_ids: list[list[str]] = []
        self.inside = False
        self.instant = False  # a mutation sent finishes before the residue reads
        # The fence block's time, and the content sends each call's wait leaves.
        self.block_s = 57.0
        self.sends_left: list[list[Any]] = []
        self.waits: list[float] = []
        self.focused: list[tuple[str, str, list[str]]] = []  # focus_resting calls
        self.focus_fails = False
        # The identity each store step bound, and the promoted rows' heads under Postgres.
        self.identities: list[tuple[Any, ...]] = []
        self.shared_heads: dict[str, str] = {}
        # The derived purge's one call over the keys taken whole, the keys whose cached
        # answers it deletes, by the name it binds, and the groups that fail.
        self.key_calls: list[tuple[str, list[str], list[tuple[str, ...]]]] = []
        self.cited: list[tuple[str, list[str]]] = []
        # Whether each after-graph delete took the cached answers citing its keys.
        self.after_graph_caches: list[bool] = []
        self.failing: set[tuple[str, str, str]] = set()
        # The rows each group's statements were told the call keeps.
        self.kept: list[list[tuple[str, ...]]] = []
        # Each mutation sent: its table and what it binds (ids, or rows by identity and key).
        self.sent: list[tuple[str, list[Any]]] = []
        self.mutations_fail = False
        # The tag each call's mutations carry.
        self.tags: list[str] = []
        # The names each key's rows hold, each prune of the alias map, and a prune that
        # leaves a row. The names a write adds that the read inside the fence sees. The ids
        # of link rows naming a name whose memory row is gone, and of those the ids with a
        # live Postgres head.
        self.names: dict[str, list[str]] = {}
        self.names_in_fence: dict[str, list[str]] = {}
        self.unbacked: set[str] = set()
        self.live_heads: set[str] = set()
        self.prunes: list[dict[str, Any]] = []
        self.prune_fails = False
        # The ids a row of the namespace at another key holds, in ClickHouse and as the
        # authority's heads (id -> every key it holds one at, and the key of its newest,
        # which a read of one head per id picks); the ids each lightweight row delete
        # took; the ids with rows left in the tables a delete by id takes; and each
        # residue read's `by_id`.
        self.elsewhere: set[str] = set()
        self.pg_heads_at: dict[str, set[str]] = {}
        self.pg_newest: dict[str, str] = {}
        self.row_ids: list[dict[str, Any]] = []
        self.after_graph_ids: list[dict[str, Any]] = []
        self.by_id_left: set[str] = set()
        self.by_id: list[bool] = []
        # The memory ids whose change requests the store a decision move carries the keys
        # to lacks, each read of them (the namespace, that store, the ids and the move's
        # stamp), and what the read raises.
        self.asks_left: set[str] = set()
        self.asks_read: list[tuple[str, str, list[str], Mapping[str, int]]] = []
        self.asks_fail: BaseException | None = None
        # Each delete of the org's cached answers or precedents citing a key: (table, key,
        # namespace reported).
        self.cited: list[tuple[str, str, str]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    def note(name: str) -> None:
        w.log.append(f"{name}{'@fence' if w.inside else ''}")

    async def heads(keys: list, **kw: Any) -> dict:
        # The read under the keys' other name, for the keys the namespace holds no head of.
        note("heads:other" if any(is_shadow(k[1]) for k in keys) else "heads")
        w.head_reads.append(list(keys))
        assert kw == {"sequential": True, "include_tombstoned": True}
        if w.inside and w.fence_heads_raise is not None:
            raise w.fence_heads_raise
        found = w.heads if not w.inside or w.heads_in_fence is None else w.heads_in_fence
        return {k: found[k] for k in keys if k in found}

    async def incarnations(org: str, ns: str, keys: list[str], **kw: Any) -> dict:
        note("incarnations")
        w.identities.append(("incarnations", kw["identity"]))
        return {k: set(w.incarnations.get(k, set())) for k in keys if k in w.incarnations}

    async def record_ids(org: str, ns: str, keys: list[str], **kw: Any) -> dict:
        note("record_ids")
        w.identities.append(("record_ids", kw["identity"], kw["derived"]))
        return {k: set(w.ch_records[k]) for k in keys if k in w.ch_records and not is_shadow(ns)}

    async def shared_keys(org: str, ns: str, keys: list[str], **kw: Any) -> set[str]:
        note("shared_keys")
        return set()

    @contextlib.asynccontextmanager
    async def fenced_many(names: list[str], **kw: Any) -> AsyncIterator[Any]:
        w.fences.append({"names": names, **kw})
        if any(g in w.fence_fails for g in kw.get("gates", ())):
            raise lease_writes.FenceUnavailableError("busy", kind="busy")
        w.inside = True
        uncertain = [False]

        def mark(value: bool) -> None:
            uncertain[0] = value

        try:
            with rmt_carry.under_lease(time.monotonic() + w.block_s):
                yield mark
        finally:
            w.inside = False
            w.released.append(not uncertain[0])

    async def in_scope(org: str, namespaces: Any, conn: Any = None) -> list[Any]:
        note("sends")
        assert namespaces == ["team"] or len(namespaces) == 1
        return ["row"] if w.sends_left else []

    async def wait_gone(org: str, seen: list[Any], *, until: float | None = None) -> list[Any]:
        assert until is not None
        w.waits.append(until - time.monotonic())
        return w.sends_left.pop(0) if w.sends_left else []

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        note(f"embeddings:{kw['vectors']}")
        w.deleted_under.append(("embeddings", ns))

    async def request_index_purge(spec: Any, org: str, ns: str, **kw: Any) -> None:
        assert spec is MEMORY_CHUNK_INDEX
        note(f"chunk_vectors:{kw['vectors']}")

    async def delete_rows(
        org: str, ns: str, keys: list[str], ids: dict, records: list, **kw: Any
    ) -> int:
        note("rows")
        w.deleted_under.append(("rows", ns))
        w.row_ids.append({k: sorted(v) for k, v in ids.items()})
        w.deleted_records.append(list(records))
        if not is_shadow(ns):
            for k in keys:
                left = w.ch_records.pop(k, set())
                if kw.get("only_read") and left - set(records):
                    w.ch_records[k] = left - set(records)
        w.identities.append(("rows", kw["identity"], kw["derived"]))
        w.kept.append(list(kw["kept"]))
        return 1

    async def graph_owned_only(pair: Any, org: str, ns: str, keys: list[str]) -> list[int]:
        note("graph_owned_only")
        return [1]

    async def delete_graph(pair: Any, org: str, ns: str, owned: list[int]) -> int:
        note("graph_delete")
        return 1

    async def delete_links(org: str, ns: str, keys: list[str]) -> int:
        note("links")
        return 4

    async def delete_after_graph(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> int:
        note("after_graph")
        w.after_graph_ids.append({k: sorted(v) for k, v in ids.items()})
        w.after_graph_caches.append(kw.get("caches", True))
        return 1

    async def delete_derived(org: str, ns: str, keys: list[str], **kw: Any) -> int:
        note("derived")
        w.identities.append(("derived", kw["identity"]))
        w.derived_under.append((ns, kw["identity"], sorted(kw["kept"]), sorted(kw["side_kept"])))
        if kw["identity"] in w.failing:
            raise RuntimeError("store down")
        return 1

    async def delete_key_derived(
        org: str, ns: str, whole: list[str], rows: list, *, cited: list[str]
    ) -> int:
        note("key_derived")
        w.key_calls.append((ns, list(whole), list(rows)))
        w.cited.append((ns, list(cited)))
        return 1

    async def delete_reviews(org: str, ns: str, memory_ids: list[str]) -> None:
        note("reviews")
        w.review_ids.append(list(memory_ids))

    async def unfinished(*, tables: Any = store.MUTATION_TABLES) -> dict[str, int]:
        return {t: n for t, n in w.running.items() if t in tables}

    async def send_mutations(org: str, ns: str, rows: dict, *, tag: str = "") -> list[str]:
        """As the store decides: the entity rows by the ids they hold, the history of the
        rows none of whose ids they hold, each table only while it runs none."""
        note("mutations")
        w.tags.append(tag)
        if w.mutations_fail:
            raise RuntimeError("mutations refused")
        left = w.shadow_left if is_shadow(ns) else w.versions_left
        held = sorted({i for v in rows.values() for i in v} & w.entity_rows)
        ready = sorted(r for r, v in rows.items() if r[3] in left and not set(v) & set(held))
        sent = [
            (table, values)
            for table, values in (("entity_edge_rows", held), ("memory_versions", ready))
            if values and table not in w.running
        ]
        if w.instant and ready and "memory_versions" not in w.running and ns not in w.slow_names:
            left -= {r[3] for r in ready}
        w.sent += sent
        return [table for table, _ in sent]

    async def delete_heads(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        note("heads_delete")
        w.deleted_under.append(("heads", ns))
        w.identities.append(("heads_delete", kw["identity"]))

    async def residue(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> dict[str, int]:
        note("residue")
        w.by_id.append(kw.get("by_id", False))
        owner = {i: k for k, v in ids.items() for i in v}
        left = {k: 1 for k in keys if k in (w.shadow_left if is_shadow(ns) else w.versions_left)}
        left |= {k: 1 for k in keys if k in w.ch_records and not is_shadow(ns)}
        for i in w.entity_rows | (w.by_id_left if kw.get("by_id") else set()):
            if i in owner:
                left[owner[i]] = left.get(owner[i], 0) + 1
        return left

    async def ids_at_other_keys(org: str, ns: str, keys: list[str], ids: Any) -> set[str]:
        note("ids_elsewhere")
        return set(ids) & w.elsewhere

    async def not_held_in(
        org: str, ns: str, held_in: str, ids: Any, *, since: Mapping[str, int]
    ) -> set[str]:
        note("asks")
        w.asks_read.append((ns, held_in, sorted(ids), dict(since)))
        if w.asks_fail is not None:
            raise w.asks_fail
        return set(ids) & w.asks_left

    async def edges_of_decisions(org: str, keys: list) -> dict:
        note("edges")
        return {k: w.edges.get(k, [_Edge(key=k, state="live")]) for k in keys}

    async def set_edge_state(edges: list, **kw: Any) -> int:
        note("set_edge_state")
        w.edge_writes.append((list(edges), kw))
        return len(edges)

    async def record_purged_labels(
        org: str, heads: dict, *, uncertain: Callable[[bool], None]
    ) -> None:
        note("labels")
        w.labels.append(dict(heads))
        if w.record_raises is not None:
            raised, in_write = w.record_raises
            if in_write:
                uncertain(True)
            raise raised

    async def downgrade(org: str, ns: str, key: str) -> tuple[int, int]:
        note("downgrade")
        return 0, 0

    async def announce(changes: list, **_: Any) -> bool:
        note("announce")
        return True

    async def delete_pg(
        org: str,
        pairs: list,
        *,
        rows: list,
        saga: str = "",
        judged: Any = (),
        check: Any = None,
    ) -> int:
        note("pg")
        if judged:
            w.pg_judged.append(list(judged))
        if check is not None:
            # The transaction locks the judged heads and hands their versions over first.
            at = {**w.heads, **w.heads_in_tx}
            check({k: int(at[k].version) for k in judged if k in at})
        ns = rows[0]["namespace"]
        w.pg_pairs.append(list(pairs))
        w.pg_sagas.append(saga)
        gone = set(pairs)
        w.heads = {k: h for k, h in w.heads.items() if (k[1], h.memory_id) not in gone}
        w.shared_heads = {k: i for k, i in w.shared_heads.items() if (ns, i) not in gone}
        return len(pairs)

    async def pg_heads(keys: list, **kw: Any) -> dict:
        note("pg_heads")
        assert kw == {"include_tombstoned": True}
        return {k: w.heads[k] for k in keys if k in w.heads}

    async def pg_record_ids(org: str, ns: str, keys: list[str], **kw: Any) -> dict[str, set[str]]:
        note("pg_record_ids")
        w.identities.append(("pg_record_ids", kw["writer"], kw["schemas"]))
        out: dict[str, set[str]] = {}
        for held in (w.record_heads, w.pending_records):
            for k in keys:
                if k in held:
                    out.setdefault(k, set()).update(held[k])
        return out

    async def purge_record_heads(
        org: str, ns: str, keys: list[str], record_ids: set[str], **kw: Any
    ) -> dict[str, set[str]]:
        note("pg_records")
        w.only_read.append(bool(kw.get("only_read")))
        # With `only_read`, only the heads of the records read go.
        gone: dict[str, set[str]] = {}
        for k in keys:
            held = w.record_heads.pop(k, set())
            took = held & set(record_ids) if kw.get("only_read") else held
            if took:
                gone[k] = took
            if held - took:
                w.record_heads[k] = held - took
        w.record_scrubs.append(set(record_ids).union(*gone.values()))
        w.pending_records = {k: v for k, v in w.pending_records.items() if k not in keys}
        for k, late in w.published_late.items():
            w.record_heads.setdefault(k, set()).update(late)
            w.ch_records.setdefault(k, set()).update(late)
        w.published_late = {}
        return gone

    async def pg_record_heads(org: str, ns: str, keys: list[str], **kw: Any) -> set[str]:
        note("pg_record_heads")
        return {k for k in keys if k in w.record_heads}

    async def wait_projections(org: str, ns: str, *, wait_s: float) -> None:
        note("wait_projections")
        assert wait_s > 0

    async def names_held(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> list[str]:
        note("names")
        held = {n for k in keys for n in w.names.get(k, ())}
        if w.inside:
            held.update(n for k in keys for n in w.names_in_fence.get(k, ()))
        return sorted(held)

    async def links_without_rows(org: str, ns: str, names: Any) -> set[str]:
        note("links_without_rows")
        return set(w.unbacked)

    async def heads_by_ids(org: str, ns: str, ids: list[str]) -> dict[str, Any]:
        note("heads_by_ids")
        newest = {i: {"memory_key": k} for i, k in w.pg_newest.items() if i in ids}
        return {**{i: {} for i in ids if i in w.live_heads}, **newest}

    async def head_keys_by_ids(org: str, ns: str, ids: list[str]) -> dict[str, set[str]]:
        note("head_keys_by_ids")
        return {i: set(keys) for i, keys in w.pg_heads_at.items() if i in ids}

    async def prune_names(org: str, candidates: set, *, others: str, params: dict) -> int:
        note("prune")
        w.prunes.append({"candidates": candidates, "others": others, **params})
        if w.prune_fails:
            raise app.entity_names.EntityNamesLeft("1 alias map row still names an erased name")
        return len(candidates)

    monkeypatch.setattr(app, "memory_rows_by_identity_keys", heads)
    for name, fn in {
        "incarnations": incarnations,
        "record_ids": record_ids,
        "shared_keys": shared_keys,
        "delete_embeddings": delete_embeddings,
        "delete_rows": delete_rows,
        "request_index_purge": request_index_purge,
        "graph_owned_only": graph_owned_only,
        "delete_graph": delete_graph,
        "delete_links": delete_links,
        "delete_after_graph": delete_after_graph,
        "delete_derived": delete_derived,
        "delete_key_derived": delete_key_derived,
        "unfinished_mutations": unfinished,
        "send_mutations": send_mutations,
        "delete_heads": delete_heads,
        "residue": residue,
        "ids_at_other_keys": ids_at_other_keys,
        "names_held": names_held,
        "links_without_rows": links_without_rows,
    }.items():
        monkeypatch.setattr(app.store, name, fn)
    monkeypatch.setattr(app.change_requests, "not_held_in", not_held_in)
    monkeypatch.setattr(app.entity_names, "prune_names", prune_names)
    monkeypatch.setattr(app.graph_write_marks, "wait_projections", wait_projections)
    monkeypatch.setattr(app.lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(app.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(app.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(app.decision_sources, "record_purged_labels", record_purged_labels)
    monkeypatch.setattr(app, "downgrade_consolidated_dependents", downgrade)
    monkeypatch.setattr(app.webhooks, "announce", announce)
    monkeypatch.setattr(app, "memory_change", lambda r, v: {"memory_id": r.memory_id, "v": v})
    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    monkeypatch.setattr(app.pg_memory, "heads_by_keys", pg_heads)
    monkeypatch.setattr(app.pg_memory, "heads_by_ids", heads_by_ids)
    monkeypatch.setattr(app.pg_memory, "head_keys_by_ids", head_keys_by_ids)
    monkeypatch.setattr(app.pg_records, "record_ids_of", pg_record_ids)
    monkeypatch.setattr(app.pg_records, "purge_writer_heads", purge_record_heads)
    monkeypatch.setattr(app.pg_records, "writer_head_keys", pg_record_heads)

    async def promoted_heads(org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        note("pg_shared_heads")
        return {
            k: app.pg_shared.PromotedHead(w.shared_heads[k], None)
            for k in keys
            if k in w.shared_heads
        }

    monkeypatch.setattr(app.pg_shared, "promoted_heads", promoted_heads)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    monkeypatch.setattr(app.decision_reviews, "delete_by_memory_ids", delete_reviews)
    monkeypatch.setattr(app.content_deliveries, "in_scope", in_scope)
    monkeypatch.setattr(app.content_deliveries, "wait_gone", wait_gone)

    async def focus_resting(org: str, ns: str, keys: list[str]) -> int:
        note("focus_resting")
        w.focused.append((org, ns, list(keys)))
        if w.focus_fails:
            raise RuntimeError("focus store down")
        return len(keys)

    monkeypatch.setattr(resting_documents, "focus_resting", focus_resting)

    def deletes_cited(table: str) -> Callable[..., Any]:
        async def delete(org: str, key: str, *, namespace: str) -> int:
            note(f"cited:{table}")
            w.cited.append((table, key, namespace))
            return 1

        return delete

    monkeypatch.setattr(redaction, "delete_code_answers_by_key", deletes_cited("answers"))
    monkeypatch.setattr(redaction, "delete_ask_precedents_by_key", deletes_cited("precedents"))
    return w


def _head(memory_id: str, **over: Any) -> Any:
    return SimpleNamespace(
        **{
            "memory_id": memory_id,
            "tombstoned_at": None,
            "version": 7,
            "org": ORG,
            "namespace": "team",
            "agent": EXTRACTOR_AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_key": "decision:a",
            "source_trace": "",
            "reach_removed": [],
            **over,
        }
    )


@pytest.mark.parametrize(
    "held_by",
    ["clickhouse", "postgres"],
    ids=["a row at another key", "the authority's head at another key"],
)
async def test_an_id_a_decision_at_another_key_holds_keeps_its_rows_by_id(
    world: _World, held_by: str
) -> None:
    """A purge of what other decisions left at a key, the ids it carries named by the
    caller (`with_ids`): one of them, `m-twin`, is also the id of a decision living at
    another key of the namespace, as a twin's live copy beside the kept edges its stopped
    move left. Every step by id (the lightweight row deletes, the deletes after the graph,
    the review records, the authority's rows by id and the mutations) skips that id, and
    the residue check counts the rows by id of the ids it took (`by_id`). Fails when the
    shared id is deleted with the key: the live decision loses its reviews, change
    requests and every row its id names."""
    world.instant = True
    world.heads = {}
    # The key's history carries the twin's id too, as a copy it stopped there left it.
    world.incarnations = {"decision:a": {"m-twin"}}
    if held_by == "clickhouse":
        world.elsewhere = {"m-twin"}
    else:
        world.pg_heads_at = {"m-twin": {"decision:b"}, "m-left": {"decision:a"}}
    done = await app.purge_keys(
        ORG,
        [_key("team", "decision:a")],
        identity=store.EXTRACTOR,
        lineage=False,
        cause="moved",
        pass_id="p",
        vectors="now",
        held_at={},
        with_ids={"decision:a": {"m-twin", "m-left"}},
    )
    assert done == [_key("team", "decision:a")]
    assert world.row_ids == world.after_graph_ids == [{"decision:a": ["m-left"]}]
    assert world.review_ids == [["m-left"]]
    assert world.pg_pairs == [[("team", "m-left")]]
    assert world.by_id == [True]
    # The residue check counts a row by id that is left under an id the purge took.
    world.by_id, world.row_ids, world.review_ids = [], [], []
    world.by_id_left = {"m-left", "m-twin"}
    again = await app.purge_keys(
        ORG,
        [_key("team", "decision:a")],
        identity=store.EXTRACTOR,
        lineage=False,
        cause="moved",
        pass_id="p",
        vectors="now",
        held_at={},
        with_ids={"decision:a": {"m-twin", "m-left"}},
    )
    assert (again, world.by_id) == ([], [True])


async def test_an_id_whose_head_stands_at_the_purged_key_is_purged_with_it(
    world: _World,
) -> None:
    """The head at the purged key, the copy an earlier move of a decision made there, is
    under `m-copy`, as the memory authority reads it, and that move also left history of
    `m-copy` at another key of the namespace. Fails when that history keeps the id out of
    the purge: under Postgres the delete by (namespace, id) then skips the head, the
    residue check finds it at every call, and the key is never confirmed. The id is purged
    with the key, its head in the authority too."""
    world.instant = True
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-copy")}
    world.incarnations = {"decision:a": {"m-copy"}}
    world.elsewhere = {"m-copy"}
    world.pg_heads_at = {"m-copy": {"decision:a"}}
    done = await app.purge_keys(
        ORG,
        [_key("team", "decision:a")],
        identity=store.EXTRACTOR,
        lineage=False,
        cause="moved",
        pass_id="p",
        vectors="now",
        held_at={"decision:a": 7},
        with_ids={"decision:a": {"m-copy", "m-left"}},
    )
    assert done == [_key("team", "decision:a")]
    assert [sorted(pairs) for pairs in world.pg_pairs] == [[("team", "m-copy"), ("team", "m-left")]]
    assert world.review_ids == [["m-copy", "m-left"]]
    assert world.heads == {}


@pytest.mark.parametrize("newer", ["decision:a", "decision:b"])
async def test_an_id_whose_head_stands_at_the_purged_key_goes_whatever_another_key_holds(
    world: _World, newer: str
) -> None:
    """Two copies of one decision, two earlier moves of it, stand at two keys of the
    namespace under the one memory id `m-copy`, at different versions, the purged key's
    or the other's newer; `m-left`, with no head at the purged key, has one at a third.
    Fails when the purge keeps `m-copy` while its head stands at the purged key, as a read
    of one head per id (the newest) does when the other key's is newer, or as one that
    waits for the other key's head does: under Postgres the delete by (namespace, id)
    then skips the purged key's head, the residue check finds it at every call, and the
    key waits for a head the narrowing removes only once this key is clear. Fails too
    when `m-left` is taken, whose decision lives at that third key. The id headed here
    goes with the key, in both modes alike, its head at the other key with it under
    Postgres (the narrowing removes every key holding a decision's rows together,
    `decision_narrowing._moves_left`)."""
    world.instant = True
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-copy")}
    world.incarnations = {"decision:a": {"m-copy"}}
    world.elsewhere = {"m-copy"}
    world.pg_heads_at = {"m-copy": {"decision:a", "decision:b"}, "m-left": {"decision:c"}}
    world.pg_newest = {"m-copy": newer, "m-left": "decision:c"}
    done = await app.purge_keys(
        ORG,
        [_key("team", "decision:a")],
        identity=store.EXTRACTOR,
        lineage=False,
        cause="moved",
        pass_id="p",
        vectors="now",
        held_at={"decision:a": 7},
        with_ids={"decision:a": {"m-copy", "m-left"}},
    )
    assert done == [_key("team", "decision:a")]
    assert world.pg_pairs == [[("team", "m-copy")]]
    assert world.review_ids == [["m-copy"]]


async def test_mutations_behind_reads_each_table(monkeypatch: pytest.MonkeyPatch) -> None:
    real = store.unfinished_mutations
    for running, behind in (
        ({"memory_versions": 2}, True),
        ({"memory_versions": 1, "entity_edge_rows": 1, "entity_triple_rows": 1}, False),
        ({}, False),
    ):

        async def unfinished(*, tables: Any = store.MUTATION_TABLES, r: Any = running) -> dict:
            return r

        monkeypatch.setattr(app.store, "unfinished_mutations", unfinished)
        assert await app.mutations_behind() is behind
    ch = RecordingCH().on("system.mutations", [{"table": "memory_versions", "n": 2}])
    assert await real(ch=ch) == {"memory_versions": 2}
    assert "GROUP BY table" in ch.calls[0].sql
    assert ch.calls[0].params["tables"] == list(store.MUTATION_TABLES)


async def test_only_the_extractors_decisions_are_purged(world: _World) -> None:
    with pytest.raises(ValueError):
        await app.purge_decisions(
            ORG, [("team", "someone", "-", "-", "k")], cause="retention", pass_id="p", vectors="now"
        )
    assert world.log == []


async def test_keys_of_another_identity_are_purged_without_lineage(world: _World) -> None:
    shared = ("-", "-", "-")
    world.instant = True
    world.versions_left = {"proven_query:q:1"}
    keys = [("team", *shared, "proven_query:q:1"), ("team", *shared, "proven_query:q:2")]
    with pytest.raises(ValueError):
        await app.purge_keys(
            ORG,
            [*keys, _key("team", "decision:a")],
            identity=shared,
            lineage=False,
            cause="erasure",
            pass_id="s1",
            vectors="now",
        )
    assert world.log == []
    confirmed = await app.purge_keys(
        ORG,
        keys,
        identity=shared,
        lineage=False,
        cause="erasure",
        pass_id="s1",
        vectors="now",
        tag="erasure:s1:step",
    )
    # Both keys' rows read clean once the history's mutation ran; no edge is read or
    # written and no page is queued. Every mutation carries the caller's tag.
    assert confirmed == keys
    assert world.tags and set(world.tags) == {"erasure:s1:step"}
    assert not {"edges", "set_edge_state", "focus_resting"} & set(world.log)
    assert world.edge_writes == [] and world.focused == []
    assert {step[1] for step in world.identities if step[0] == "incarnations"} == {shared}


async def test_a_purge_under_the_callers_leases_deletes_only_the_heads_it_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge whose caller read the keys' heads under their review leases (a
    decision move) prunes the names of a key whose head moved past the version the caller
    read, or deletes it, which would lose a write the caller never copied; reads that head
    only outside the fence that holds the key's writes back; erases the links under a
    lease it takes again, rather than under those the caller names, or drops the links
    others hold to a decision the caller moved rather than naming it where it moved; or
    refuses a key whose head is gone already, as a call after its deletes finds it."""
    erased: list[tuple[Collection[str], str | None]] = []

    async def erase_purged(
        org: str,
        ns: str,
        keys: list[str],
        ids: dict[str, str],
        *,
        leased: Collection[str],
        moved_to: str | None,
        renamed: Mapping[str, str],
    ) -> list[str]:
        assert not renamed
        erased.append((leased, moved_to))
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    ident = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {ident: _head("m-a")}
    world.names = {"decision:a": ["ana ruiz"]}
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": "moved",
        "pass_id": "p",
        "vectors": "now",
        "leased": {"m-a"},
        "moved_to": "docs",
    }
    keys = [_key("team", "decision:a")]
    with pytest.raises(app.HeadsMoved) as moved:
        await app.purge_keys(ORG, keys, **args, held_at={"decision:a": 6})
    assert moved.value.keys == ("decision:a",)
    assert world.prunes == [] and world.fences == [] and erased == []

    # A write lands while the group waits for its fence.
    fake = app.lease_writes.fenced_many

    @contextlib.asynccontextmanager
    async def written_meanwhile(names: list[str], **kw: Any) -> AsyncIterator[Any]:
        world.heads = {ident: SimpleNamespace(**(vars(_head("m-a")) | {"version": 8}))}
        async with fake(names, **kw) as uncertain:
            yield uncertain

    world.log.clear()
    with monkeypatch.context() as patch:
        patch.setattr(app.lease_writes, "fenced_many", written_meanwhile)
        with pytest.raises(app.HeadsMoved):
            await app.purge_keys(ORG, keys, **args, held_at={"decision:a": 7})
    assert "heads@fence" in world.log
    assert not [step for step in world.log if step.startswith(("pg@", "rows@", "heads_delete"))]
    assert erased == []
    world.log.clear()
    world.heads = {ident: _head("m-a")}
    assert await app.purge_keys(ORG, keys, **args, held_at={"decision:a": 7}) == keys
    assert "pg@fence" in world.log and erased == [({"m-a"}, "docs")]
    world.heads = {}
    assert await app.purge_keys(ORG, keys, **args, held_at={"decision:a": 7}) == keys


async def test_an_erasure_purge_deletes_nothing_of_a_key_written_in_the_shadow_since(
    world: _World,
) -> None:
    """A speaker erasure's judgement purges a key over the heads it read under both names.
    Fails when the namespace's group deletes the key's rows and records while its head in
    the derived shadow stands at a version the judgement never read, as a person's edit
    there leaves it: the purge there keeps the edit, and the key has lost the records the
    next judgement judges it by. The head there is checked before the prune and again
    inside the fence, in the one read of the namespace's, and HeadsMoved names the key."""
    here = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    there = (ORG, shadow_of("team"), EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {
        here: _head("m-a", version=5),
        there: _head("m-a", namespace=shadow_of("team"), version=8),
    }
    keys = [_key("team", "decision:a")]
    args: dict[str, Any] = {"cause": "erasure", "pass_id": "e1", "vectors": "now", "saga": "e1"}
    with pytest.raises(app.HeadsMoved) as moved:
        await app.purge_decisions(
            ORG, keys, **args, held_at={"decision:a": 5}, held_there={"decision:a": 7}
        )
    assert moved.value.keys == ("decision:a",)
    assert world.prunes == [] and world.fences == []
    # The heads each id held, then the judged heads under both names.
    assert world.head_reads == [[here], [here, there]]
    # A write there lands while the group waits for its fence.
    world.log.clear()
    world.head_reads.clear()
    world.heads_in_fence = {
        **world.heads,
        there: _head("m-a", namespace=shadow_of("team"), version=9),
    }
    with pytest.raises(app.HeadsMoved):
        await app.purge_decisions(
            ORG, keys, **args, held_at={"decision:a": 5}, held_there={"decision:a": 8}
        )
    assert "heads:other@fence" in world.log
    assert world.head_reads == [[here], [here, there], [here, there]]
    assert not [step for step in world.log if step.startswith(("pg@", "rows@", "heads_delete"))]


async def test_a_postgres_write_after_the_fenced_check_stops_the_delete_in_its_transaction(
    world: _World,
) -> None:
    """Under the Postgres authority the fence holds back no write, so a person's write
    in the derived shadow can commit after the fenced check and before the transaction
    that deletes. Fails when that transaction deletes the key's heads under the judged
    versions it never compared: it locks the heads under both names with the pairs' and
    compares them before any delete, and the record step after it takes only the
    records the reads found."""
    here = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    there = (ORG, shadow_of("team"), EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {
        here: _head("m-a", version=5),
        there: _head("m-a", namespace=shadow_of("team"), version=8),
    }
    world.record_heads = {"decision:a": {"r1"}}
    keys = [_key("team", "decision:a")]
    args: dict[str, Any] = {"cause": "erasure", "pass_id": "e1", "vectors": "now", "saga": "e1"}
    held = {"held_at": {"decision:a": 5}, "held_there": {"decision:a": 8}}
    world.heads_in_tx = {there: _head("m-a", namespace=shadow_of("team"), version=9)}
    with pytest.raises(app.HeadsMoved) as moved:
        await app.purge_decisions(ORG, keys, **args, **held)
    assert moved.value.keys == ("decision:a",)
    assert world.pg_judged == [[here, there]]
    assert world.record_heads == {"decision:a": {"r1"}} and world.only_read == []
    assert not [step for step in world.log if step.startswith(("rows@", "heads_delete"))]
    # With no write since, the same purge deletes, its record step over the reads alone.
    world.heads_in_tx = {}
    world.pg_judged.clear()
    await app.purge_decisions(ORG, keys, **args, **held)
    assert world.pg_judged[0] == [here, there] and world.only_read[0] is True


async def test_a_record_published_after_the_postgres_deletes_keeps_its_clickhouse_copy(
    world: _World,
) -> None:
    """Under the Postgres authority the fence holds back no publication of a Postgres
    record to ClickHouse: a decision write commits a record at the key after the record
    step, which keeps its head (`only_read`), and its copy reaches ClickHouse before the
    group's deletes there. Fails when those deletes take the key's records by writer and
    key: the copy would go while its Postgres head stays. They take the records the reads
    found alone, and the new one stays in both stores, for the next call to read."""
    here = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    there = (ORG, shadow_of("team"), EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {
        here: _head("m-a", version=5),
        there: _head("m-a", namespace=shadow_of("team"), version=8),
    }
    world.record_heads = {"decision:a": {"r1"}}
    world.ch_records = {"decision:a": {"r1"}}
    world.published_late = {"decision:a": {"r8"}}
    keys = [_key("team", "decision:a")]
    args: dict[str, Any] = {"cause": "erasure", "pass_id": "e1", "vectors": "now", "saga": "e1"}
    held = {"held_at": {"decision:a": 5}, "held_there": {"decision:a": 8}}
    await app.purge_decisions(ORG, keys, **args, **held)
    assert world.deleted_records[0] == ["r1"] and world.only_read == [True]
    assert world.ch_records == {"decision:a": {"r8"}}
    assert world.record_heads == {"decision:a": {"r8"}}


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_moves_purge_deletes_no_change_request_the_other_store_lacks(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a decision move's purge (`moved_to`, `asks_in`) runs a ClickHouse delete
    while the store it moves the decision to lacks a change request of the key's memory
    ids, such as an ask filed after the move's copy, which the delete by id would take;
    when it reads them outside the fence that holds a request's write back, or under
    Postgres, where a request is a content send, before the wait that lets one in flight
    land; when it counts those written before the move's stamp, or when a purge that names
    no store to hold them reads them. Once that store holds them, the purge runs and
    confirms."""

    async def erase_purged(org: str, ns: str, keys: list[str], *_: Any, **__: Any) -> list[str]:
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(app.pg, "enabled", lambda: postgres)
    ident = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {ident: _head("m-a")}
    world.incarnations = {"decision:a": {"m-0", "m-a"}}
    world.asks_left = {"m-a"}
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": MOVED_CAUSE,
        "pass_id": "p",
        "vectors": "now",
        "leased": {"m-a"},
        "moved_to": "docs",
        "asks_in": "docs",
        "asks_since": {"decision:a": 100},
        "held_at": {"decision:a": 7},
    }
    keys = [_key("team", "decision:a")]
    with pytest.raises(app.AsksLeft) as left:
        await app.purge_keys(ORG, keys, **args)
    # Every id of the key: the carry raises its stamp, which then stands for them all.
    assert left.value.ids == {"decision:a": frozenset({"m-0", "m-a"})}
    assert world.asks_read == [("team", "docs", ["m-0", "m-a"], {"m-0": 100, "m-a": 100})]
    deletes = ("embeddings", "rows", "after_graph", "reviews", "heads_delete", "mutations")
    assert not [step for step in world.log if step.startswith(deletes)]
    assert world.edge_writes == [] and world.released == [True]
    # Under ClickHouse alone nothing was deleted, so nothing is announced gone.
    assert ("announce" in world.log) == postgres
    # Last before the ClickHouse deletes: inside the fence, past the wait for content sends.
    fenced = [step for step in world.log if step.endswith("@fence")]
    assert fenced[-1] == "asks@fence"
    assert ("sends@fence" in fenced) == postgres
    world.asks_left, world.asks_read = set(), []
    world.log.clear()
    assert await app.purge_keys(ORG, keys, **args) == keys
    assert world.asks_read == [("team", "docs", ["m-0", "m-a"], {"m-0": 100, "m-a": 100})]
    fenced = [step for step in world.log if step.endswith("@fence")]
    assert fenced.index("asks@fence") < fenced.index("embeddings:now@fence")
    world.asks_read = []
    await app.purge_keys(ORG, keys, **{**args, "asks_in": None})
    assert world.asks_read == []


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_purge_of_a_copy_beside_leftovers_keeps_the_copys_requests_where_it_stays(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A key holding another decision's leftovers (`m-left`) beside the copy an earlier move
    of a decision made there (`m-copy`), purged whole with the links to it dropped, since no
    store holds what it holds once its rows here are gone (`decision_moves.purge_left`).
    Fails when its ClickHouse deletes run while the store the copied decision stays in
    (`asks_in`) lacks a change request of the decision's memory ids written since the
    move's stamp (`asks_of`), such as an ask filed on the copy, which the delete by id
    would take; when the check counts or names the leftovers' ids, whose requests no store
    the decision stays in holds; when it leaves out an id of the decision this key does not
    hold (`m-earlier`), whose request another key's purge counts from the stamp this
    key's carry raises; or when it is read outside the fence, or under Postgres before the
    wait for content sends. Once that store holds them, the purge runs and confirms."""
    moved: list[str | None] = []

    async def erase_purged(
        org: str, ns: str, keys: list[str], *_: Any, moved_to: str | None, **__: Any
    ) -> list[str]:
        moved.append(moved_to)
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(app.pg, "enabled", lambda: postgres)
    world.instant = True
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-copy")}
    world.incarnations = {"decision:a": {"m-copy"}}
    world.asks_left = {"m-earlier", "m-left"}
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": MOVED_CAUSE,
        "pass_id": "p",
        "vectors": "now",
        "leased": {"m-copy", "m-left"},
        "held_at": {"decision:a": 7},
        "with_ids": {"decision:a": {"m-copy", "m-left"}},
        "asks_in": "docs",
        "asks_of": {"decision:a": {"m-copy", "m-earlier"}},
        "asks_since": {"decision:a": 100},
    }
    keys = [_key("team", "decision:a")]
    read = ("team", "docs", ["m-copy", "m-earlier"], {"m-copy": 100, "m-earlier": 100})
    with pytest.raises(app.AsksLeft) as left:
        await app.purge_keys(ORG, keys, **args)
    assert left.value.ids == {"decision:a": frozenset({"m-copy", "m-earlier"})}
    assert world.asks_read == [read]
    deletes = ("embeddings", "rows", "after_graph", "reviews", "heads_delete", "mutations")
    assert not [step for step in world.log if step.startswith(deletes)]
    fenced = [step for step in world.log if step.endswith("@fence")]
    assert fenced[-1] == "asks@fence"
    assert ("sends@fence" in fenced) == postgres
    world.asks_left, world.asks_read = {"m-left"}, []
    world.log.clear()
    assert await app.purge_keys(ORG, keys, **args) == keys
    assert world.asks_read == [read]
    assert moved == [None]


async def test_a_purge_of_a_copy_beside_leftovers_with_a_content_send_left_deletes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a change request is a content send, and one still on its way when the
    wait for the namespace's content sends ends may land after the check and go with the
    ClickHouse deletes by memory id. Fails when the purge of a key beside leftovers, which
    drops the links to the key (no `moved_to`) and checks the copy's requests against the
    store the decision stays in (`asks_in`), checks them or runs a ClickHouse delete with
    such a send left: the group answers unconfirmed, as a move's purge does, and announces
    once the heads the authority's deletes took."""
    moved: list[str | None] = []

    async def erase_purged(org: str, ns: str, keys: list[str], *_: Any, **kw: Any) -> list[str]:
        moved.append(kw.get("moved_to"))
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-copy")}
    world.incarnations = {"decision:a": {"m-copy"}}
    world.sends_left = [["row"]]
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": MOVED_CAUSE,
        "pass_id": "p",
        "vectors": "now",
        "leased": {"m-copy", "m-left"},
        "held_at": {"decision:a": 7},
        "with_ids": {"decision:a": {"m-copy", "m-left"}},
        "moved_to": None,
        "asks_in": "docs",
        "asks_of": {"decision:a": {"m-copy", "m-earlier"}},
        "asks_since": {"decision:a": 100},
    }
    assert await app.purge_keys(ORG, [_key("team", "decision:a")], **args) == []
    assert "sends@fence" in world.log
    assert world.asks_read == []
    deletes = ("embeddings", "rows", "after_graph", "reviews", "heads_delete", "mutations")
    assert not [step for step in world.log if step.startswith(deletes)]
    assert "residue" not in world.log and world.log.count("announce") == 1
    assert (moved, world.edge_writes, world.released) == ([], [], [True])


async def test_a_moves_purge_with_a_content_send_left_checks_and_deletes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a change request is a content send, admitted once its delivery row
    committed and its head read found the memory there, before the purge deleted the
    authority's head. One still on its way when the wait for the namespace's content sends
    ends may land after the check of the requests the target lacks and go with the
    ClickHouse deletes by memory id, never carried, while its caller was told recorded.
    Fails when a decision move's purge (`asks_in`) checks the requests or runs a
    ClickHouse delete with such a send left: the group answers unconfirmed, and the next
    call, the send landed, waits, checks and deletes. Fails too when the heads the
    authority's deletes took are not announced gone exactly once: the next call's read
    finds none, so the call whose deletes took them announces them."""

    async def erase_purged(org: str, ns: str, keys: list[str], *_: Any, **__: Any) -> list[str]:
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m-a")}
    # The ClickHouse versions, which no delete took, still name the key's id.
    world.incarnations = {"decision:a": {"m-a"}}
    world.sends_left = [["row"]]
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": MOVED_CAUSE,
        "pass_id": "p",
        "vectors": "now",
        "moved_to": "docs",
        "asks_in": "docs",
        "asks_since": {"decision:a": 100},
    }
    keys = [_key("team", "decision:a")]
    assert await app.purge_keys(ORG, keys, **args) == []
    assert "pg@fence" in world.log and "sends@fence" in world.log
    assert world.asks_read == []
    deletes = ("embeddings", "rows", "after_graph", "reviews", "heads_delete", "mutations")
    assert not [step for step in world.log if step.startswith(deletes)]
    assert "residue" not in world.log
    assert world.edge_writes == [] and world.released == [True]
    # The authority's deletes took the head: a later read finds none.
    assert world.heads == {}
    announced = world.log.count("announce")
    world.log.clear()
    assert await app.purge_keys(ORG, keys, **args) == keys
    assert world.asks_read == [("team", "docs", ["m-a"], {"m-a": 100})]
    fenced = [step for step in world.log if step.endswith("@fence")]
    assert fenced.index("sends@fence") < fenced.index("asks@fence") < fenced.index("rows@fence")
    assert (announced, world.log.count("announce")) == (1, 0)


@pytest.mark.parametrize("stopped", ["asks left", "check failed"])
async def test_a_moves_purge_stopped_after_the_authoritys_deletes_announces_their_heads_once(
    world: _World, monkeypatch: pytest.MonkeyPatch, stopped: str
) -> None:
    """Under Postgres a decision move's purge deletes the authority's heads before it
    checks the change requests the target lacks. Fails when a group the check stops, with
    `AsksLeft` or with a read that fails, does not announce the heads it took gone, or when
    the next call, whose read finds none, announces them again: exactly one
    `memory.tombstoned` in all."""

    async def erase_purged(org: str, ns: str, keys: list[str], *_: Any, **__: Any) -> list[str]:
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m-a")}
    world.incarnations = {"decision:a": {"m-a"}}
    if stopped == "asks left":
        world.asks_left = {"m-a"}
    else:
        world.asks_fail = BackendUnavailableError("the store is down")
    args: dict[str, Any] = {
        "identity": store.EXTRACTOR,
        "lineage": True,
        "cause": MOVED_CAUSE,
        "pass_id": "p",
        "vectors": "now",
        "moved_to": "docs",
        "asks_in": "docs",
        "asks_since": {"decision:a": 100},
    }
    keys = [_key("team", "decision:a")]
    with pytest.raises(app.AsksLeft if stopped == "asks left" else BackendUnavailableError):
        await app.purge_keys(ORG, keys, **args)
    assert world.heads == {}
    announced = world.log.count("announce")
    world.asks_left, world.asks_fail = set(), None
    world.log.clear()
    assert await app.purge_keys(ORG, keys, **args) == keys
    assert (announced, world.log.count("announce")) == (1, 0)


async def test_a_key_the_named_ids_leave_out_counts_its_own(world: _World) -> None:
    """`asks_of` names the memory ids whose requests count for the keys it names. Fails when
    a key it leaves out counts none, which would run that key's deletes over a request the
    other store lacks: such a key counts the ids it holds."""
    world.asks_left = {"m-b"}
    ids = {"decision:a": {"m-a"}, "decision:b": {"m-b"}}
    of = {"decision:a": {"m-a", "m-0"}}
    with pytest.raises(app.AsksLeft) as left:
        await app._asks_held(ORG, "team", "docs", ids, since={}, of=of)
    assert left.value.ids == {"decision:b": frozenset({"m-b"})}
    assert world.asks_read == [
        ("team", "docs", ["m-0", "m-a", "m-b"], {"m-0": 0, "m-a": 0, "m-b": 0})
    ]


async def test_each_keys_change_requests_count_from_its_own_stamp(world: _World) -> None:
    """A carry raises the stamp of each key it carried and no other's. Fails when the check
    before a move's deletes counts a key's requests from another key's stamp, which could
    skip one written since its own and delete it uncarried, or counts an id two keys hold
    from the higher stamp; a key with no stamp counts every request. Fails too when it names
    only the ids of a key whose requests the other store lacks: the carry copies the
    requests of the ids named and then raises the key's stamp, which would pass over a
    request of another id of the key written since the check."""
    ids = {
        "decision:a": {"m-a", "m-s"},
        "decision:b": {"m-b", "m-s"},
        "decision:c": {"m-c", "m-d"},
    }
    world.asks_left = {"m-c"}
    since = {"decision:a": 300, "decision:b": 100}
    with pytest.raises(app.AsksLeft) as left:
        await app._asks_held(ORG, "team", "docs", ids, since=since)
    assert left.value.ids == {"decision:c": frozenset({"m-c", "m-d"})}
    assert world.asks_read == [
        (
            "team",
            "docs",
            ["m-a", "m-b", "m-c", "m-d", "m-s"],
            {"m-a": 300, "m-b": 100, "m-c": 0, "m-d": 0, "m-s": 100},
        )
    ]


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_moves_stamp_is_drawn_once_no_change_request_below_it_can_still_land(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A change request draws its version once its write holds its place: a stripe of its
    namespace's scope under ClickHouse alone, a committed content delivery row under
    Postgres. Fails when the stamp a decision move draws before its copy
    (`request_stamp`) can be newer than a request whose insert still runs, which the copy
    would miss and the purge, counting only requests newer than the stamp, would delete:
    when it is drawn outside the forget fence of the namespace at user id '-', which takes
    every stripe, or under Postgres after the namespace's content sends are read, or when
    it answers a stamp while the fence is busy or a send is left at the wait's end."""
    monkeypatch.setattr(app.pg, "enabled", lambda: postgres)

    def next_version() -> int:
        world.log.append(f"stamp{'@fence' if world.inside else ''}")
        return 100

    monkeypatch.setattr(app, "next_version", next_version)
    assert await app.request_stamp(ORG, "team") == 100
    fence = app.refusals.forget_fence([{"org": ORG, "namespace": "team", "user_id": "-"}])
    (taken,) = world.fences
    assert (taken["names"], taken["gates"]) == (sorted(fence.names), fence.gates)
    assert world.log == (["stamp@fence", "sends@fence"] if postgres else ["stamp@fence"])
    assert world.released == [True]
    if postgres:
        world.sends_left = [["row"]]
        assert await app.request_stamp(ORG, "team") is None
    world.fence_fails = set(fence.gates)
    assert await app.request_stamp(ORG, "team") is None


async def test_the_deletes_run_inside_the_fence_and_the_rest_outside(world: _World) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1"}}
    world.versions_left = {"decision:a", "decision:b"}
    world.instant = True
    keys = [_key("team", "decision:a"), _key("team", "decision:b"), _key("team", "decision:c")]
    confirmed = await app.purge_decisions(
        ORG,
        keys,
        cause="retention",
        pass_id="p1",
        vectors="window",
        due_by=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert confirmed == 3
    (fence,) = world.fences
    assert fence["wait_s"] > 0 and fence["gates"] and fence["names"]
    assert fence["names"] == sorted(fence["names"])
    assert world.log == [
        "heads",
        "incarnations",
        "record_ids",
        "pg_record_ids",
        "shared_keys",
        "wait_projections",
        "names",
        # The heads again, whose labels are recorded inside the fence; the keys with no
        # head here read under their other name.
        "heads@fence",
        "heads:other@fence",
        "labels@fence",
        "names@fence",
        "pg@fence",
        "pg_records@fence",
        "sends@fence",
        "embeddings:window@fence",
        "rows@fence",
        # The chunk index's purge, once the chunks it copies are gone.
        "chunk_vectors:window@fence",
        "graph_owned_only@fence",
        "graph_delete@fence",
        "graph_owned_only@fence",
        "graph_delete@fence",
        "links@fence",
        "after_graph@fence",
        "reviews@fence",
        "heads_delete@fence",
        "mutations@fence",
        "downgrade",
        "downgrade",
        "downgrade",
        "announce",
        "residue",
        "pg_heads",
        "pg_record_heads",
        # The residue check under the shadow's name, which holds no row of the keys: no
        # group runs there.
        "residue",
        "pg_heads",
        "pg_record_heads",
        "edges",
        "set_edge_state",
        "focus_resting",
    ]
    # every incarnation's id reaches Postgres, and their review records go with them
    assert sorted(world.pg_pairs[0]) == [("team", "m1"), ("team", "m2")]
    assert world.review_ids == [["m1", "m2"]]
    # the group's one send of its history's mutation, the rows with a history left
    assert world.sent == [
        ("memory_versions", [(*store.EXTRACTOR, k) for k in ("decision:a", "decision:b")])
    ]
    (written, kw) = world.edge_writes[0]
    assert kw == {
        "state": "deleted",
        "cause": "retention",
        "kept_by": "",
        "pass_id": "p1",
        "recorded_label": True,
        "left_there": False,
    }
    assert len(written) == 3
    # The one head read records its label on its key's edges, inside the fence before any
    # delete.
    assert world.labels == [{_key("team", "decision:a"): ("m2", ("team", ()))}]


async def test_each_head_read_records_its_label_and_a_move_s_tombstone_the_other_name(
    world: _World,
) -> None:
    """Fails when a purge does not record on a key's edges, inside its fence and before any
    delete, the label of the head it read under the namespace's name (that name and the
    head's removal entries), which the key's `deleted` edges keep, when it records the
    plain tombstone a move left there as a plain head (the decision lives on under the
    other name, whose label it does not read, so it records that name, which no reader of
    the namespace's own rows admits), or when a call that finds no head records
    anything."""
    moved = {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE}
    world.heads = {
        (ORG, *_key("team", "decision:a")): _head("m-a", reach_removed=["r#0:default_label"]),
        (ORG, *_key("team", "decision:b")): _head("m-b", memory_key="decision:b", **moved),
    }
    world.versions_left = {"decision:a", "decision:b"}
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.labels == [
        {
            _key("team", "decision:a"): ("m-a", ("team", ("r#0:default_label",))),
            _key("team", "decision:b"): ("m-b", (shadow_of("team"), ())),
        }
    ]
    assert "labels" not in world.log
    assert world.log.index("labels@fence") < world.log.index("rows@fence")
    # The rows went; the next call reads no head, records nothing, and confirms.
    world.heads, world.versions_left, world.instant = {}, set(), True
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 2
    assert len(world.labels) == 1
    assert world.edge_writes[-1][1]["recorded_label"] is True


async def test_the_labels_recorded_are_those_of_the_heads_read_inside_the_fence(
    world: _World,
) -> None:
    """Fails when a purge records a label from the heads it read before its fence: a head
    that changed before the fence held the key's writes back (a move into the shadow
    leaves the plain tombstone, which records the other name) would count for a reader of
    the plain name, and a record outside the fence could land over the one another purge
    call of the key made inside its own. Only the heads read inside the fence are
    recorded; a key whose rows are gone by then is not."""
    moved = {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE}
    a, b, c = (_key("team", k) for k in ("decision:a", "decision:b", "decision:c"))
    world.heads = {
        (ORG, *a): _head("m-a"),
        (ORG, *b): _head("m-b", memory_key="decision:b"),
        (ORG, *c): _head("m-c", memory_key="decision:c"),
    }
    world.heads_in_fence = {
        (ORG, *a): _head("m-a", version=8, **moved),
        (ORG, *b): _head("m-b", memory_key="decision:b"),
    }
    world.versions_left = {"decision:a", "decision:b", "decision:c"}
    await app.purge_decisions(ORG, [a, b, c], cause="retention", pass_id="p", vectors="now")
    assert world.labels == [{a: ("m-a", (shadow_of("team"), ())), b: ("m-b", ("team", ()))}]
    log = world.log
    assert "labels" not in log and "heads:other" not in log
    assert log.index("heads@fence") < log.index("heads:other@fence") < log.index("labels@fence")
    assert log.index("labels@fence") < log.index("rows@fence")


@pytest.mark.parametrize("cause", [ERASURE_CAUSE, MOVED_CAUSE])
async def test_an_erasure_or_a_move_records_no_label(world: _World, cause: str) -> None:
    """Fails when an erasure's purge of both names or a decision move's records labels:
    that erasure's confirm deletes every edge of its keys, and no count takes the
    `deleted` edges a move writes, so the record would be work thrown away inside the
    fence."""
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-a")}
    world.versions_left = {"decision:a"}
    keys = [_key("team", "decision:a")]
    await app.purge_decisions(ORG, keys, cause=cause, pass_id="p", vectors="now")
    assert world.labels == [] and "heads@fence" not in world.log
    assert "heads:other" not in world.log


_CUT = BackendUnavailableError("the write was cut", operation="insert")
_FAILED = BackendUnavailableError("the read failed", operation="select")


@pytest.mark.parametrize(
    ("step", "raised", "released"),
    [
        ("write", _CUT, False),
        ("heads", _FAILED, True),
        ("read", _FAILED, True),
        ("rounds", PreconditionFailedError("the edges kept changing"), True),
    ],
    ids=["a write cut after it was sent", "the head read", "a label read", "edges kept changing"],
)
async def test_a_record_keeps_the_fence_held_only_while_a_cut_write_may_land(
    world: _World, step: str, raised: BaseException, released: bool
) -> None:
    """The record's `INSERT ... SELECT` was sent and the client lost it (the fence's
    deadline, a timeout, a closed connection); the server may still commit it. Fails when
    the block releases its stripes: another purge call of the key could enter, record a
    tighter label and read it back, and the cut write, landing later at the same version,
    would replace it. The store marks the write uncertain on the block's mark, and the
    block leaves it so. Fails too when a read of the record that raises (the heads inside
    the fence, a label read, or the one after the last write, which raises
    PreconditionFailedError once every write it sent returned) leaves the fence held: no
    write is in flight, and every write of the namespace would be refused busy until the
    leases' time to live ran out."""
    world.heads = {(ORG, *_key("team", "decision:a")): _head("m-a")}
    world.versions_left = {"decision:a"}
    if step == "heads":
        world.fence_heads_raise = raised
    else:
        world.record_raises = (raised, step == "write")
    keys = [_key("team", "decision:a")]
    with pytest.raises(type(raised)):
        await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now")
    assert world.released == [released]
    assert "rows@fence" not in world.log


async def test_a_key_with_no_head_here_records_the_label_of_its_row_under_the_other_name(
    world: _World,
) -> None:
    """The memory retention window takes each row by the window of its own name, so it may
    remove the tombstone a move left under the namespace's name while the row the move
    stored in the shadow stays. Fails when the purge records no label for such a key: its
    `deleted` edge would then record none, which a caller who reads every row of the
    namespace counts. The row's label names the other name. Fails too when it records the
    label of a move's tombstone there (a move back into the namespace left it, and the
    retention window or an earlier call took the row here): that tombstone carries no
    label of the decision, and it would record the namespace's name with no entry."""
    a, b = _key("team", "decision:a"), _key("team", "decision:b")
    shadow = shadow_of("team")
    moved = {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE}
    world.heads = {
        (ORG, shadow, *a[1:]): _head("m-a", namespace=shadow, reach_removed=["r#0:default_label"]),
        (ORG, shadow, *b[1:]): _head("m-b", namespace=shadow, memory_key="decision:b", **moved),
    }
    world.versions_left = {"decision:a", "decision:b"}
    await app.purge_decisions(ORG, [a, b], cause="retention", pass_id="p", vectors="now")
    assert world.labels == [{a: ("m-a", (shadow, ("r#0:default_label",)))}]
    log = world.log
    assert log.index("heads:other@fence") < log.index("labels@fence")


def _stored_apart(
    world: _World, identity: tuple[str, str, str] = (EXTRACTOR_AGENT, "-", "-")
) -> tuple[Any, ...]:
    """The decision `decision:a` of `team` (or another key of `identity`) a labelled write
    stored in the derived shadow: the plain tombstone it left under `team`
    (`SUPERSEDED_TRACE`) and its live head under the shadow's name, with the key's identity
    and id, each name with a history. Answers its key."""
    shadow = shadow_of("team")
    a = ("team", *identity, "decision:a")
    moved = {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE}
    who = dict(zip(("agent", "user_id", "session_id"), identity, strict=True))
    world.heads = {
        (ORG, *a): _head("m-a", **who, **moved),
        (ORG, shadow, *a[1:]): _head("m-a", **who, namespace=shadow, reach_removed=["r#0:set"]),
    }
    world.incarnations = {"decision:a": {"m-a"}}
    world.versions_left = {"decision:a"}
    world.shadow_left = {"decision:a"}
    return a


async def test_a_decision_stored_in_the_shadow_loses_its_rows_there_before_its_edges_go(
    world: _World,
) -> None:
    """A labelled write stored the decision in the derived shadow under its identity and
    id, leaving a plain tombstone under `team`, and the decision's edges stay under `team`.
    Fails when the purge deletes only the rows under `team` and confirms the key: the head
    under the shadow's name, its history, vectors and every other copy keep the decision's
    text after the edges read `deleted`, and no later pass finds the key again. Fails too
    when the rows under the shadow's name go before the fence under `team` recorded the
    key's label (the label would then be read from no row), when a label is recorded
    inside the shadow's fence, or when the edges are written before the shadow's rows are
    gone."""
    shadow = shadow_of("team")
    a = _stored_apart(world)
    world.instant = True
    assert await app.purge_decisions(ORG, [a], cause="retention", pass_id="p", vectors="now") == 1
    steps = ("embeddings", "rows", "heads")
    assert world.deleted_under == [(s, "team") for s in steps] + [(s, shadow) for s in steps]
    assert world.pg_pairs == [[("team", "m-a")], [(shadow, "m-a")]]
    assert world.shadow_left == set() and world.heads == {}
    here, there = world.fences
    assert here["gates"] != there["gates"]
    # One record, inside the fence under `team`, of the tombstone there: the other name.
    assert world.labels == [{a: ("m-a", (shadow, ()))}]
    log = world.log
    assert log.index("labels@fence") < log.index("rows@fence")
    last_delete = len(log) - 1 - log[::-1].index("heads_delete@fence")
    assert log.count("heads_delete@fence") == 2 and last_delete < log.index("set_edge_state")


async def test_a_key_whose_rows_under_the_other_name_are_left_keeps_its_edges(
    world: _World,
) -> None:
    """The deletes under the shadow's name ran, and the history's mutation there has not
    finished. Fails when the key is confirmed: its edges would read `deleted` while its
    history under the shadow's name holds its text. The next call finds nothing under
    either name, records no label over the one the first call's fence recorded, runs no
    group under the shadow's name, and confirms."""
    shadow = shadow_of("team")
    a = _stored_apart(world)
    world.instant = True
    world.slow_names = {shadow}
    assert await app.purge_decisions(ORG, [a], cause="retention", pass_id="p", vectors="now") == 0
    assert world.edge_writes == [] and world.shadow_left == {"decision:a"}
    assert ("heads", shadow) in world.deleted_under
    world.shadow_left, world.deleted_under, world.fences = set(), [], []
    assert await app.purge_decisions(ORG, [a], cause="retention", pass_id="p", vectors="now") == 1
    assert all(ns == "team" for _, ns in world.deleted_under) and len(world.fences) == 1
    assert world.labels == [{a: ("m-a", (shadow, ()))}]
    assert len(world.edge_writes) == 1


@pytest.mark.parametrize("storage", ["clickhouse", "postgres"])
async def test_a_record_written_after_an_erasure_purges_deletes_goes_with_the_key(
    world: _World, monkeypatch: pytest.MonkeyPatch, storage: str
) -> None:
    """A speaker erasure's purge over the heads its judgement read, of a decision stored
    in the derived shadow: the first call's deletes under `team` ran and its history there
    has not gone, so the key is unconfirmed with its rows under the shadow's name; then a
    record is written at the key with no row, in ClickHouse or as a Postgres record head.
    Fails when the next call leaves that record, which the residue check then finds, or
    the rows under the shadow's name, or the key's edges: under either authority it reads
    the key's records again under `team` and deletes those it read (`only_read`), takes
    the rows under the shadow's name, and writes the edges deleted."""
    monkeypatch.setattr(app.pg, "enabled", lambda: storage == "postgres")
    shadow = shadow_of("team")
    a = _stored_apart(world)
    args: dict[str, Any] = {"cause": "erasure", "pass_id": "e1", "vectors": "now", "saga": "e1"}
    held = {"held_at": {"decision:a": 7}, "held_there": {"decision:a": 7}}
    assert await app.purge_decisions(ORG, [a], **args, **held) == 0
    assert world.edge_writes == [] and world.shadow_left == {"decision:a"}
    assert ("heads", shadow) not in world.deleted_under
    if storage == "postgres":
        world.record_heads = {"decision:a": {"r9"}}
    else:
        world.ch_records = {"decision:a": {"r9"}}
    world.versions_left, world.instant, world.deleted_under = set(), True, []
    assert await app.purge_decisions(ORG, [a], **args, **held) == 1
    assert ("rows", "team") in world.deleted_under and ("heads", shadow) in world.deleted_under
    assert world.shadow_left == set() and len(world.edge_writes) == 1
    assert world.ch_records == {} and world.record_heads == {}
    if storage == "postgres":
        assert {"r9"} in world.record_scrubs and world.only_read[-1] is True


async def test_a_purge_under_the_other_name_alone_leaves_the_namespace_s_name_as_it_is(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version plan took what the derived shadow holds of a decision whose rows, edges
    and links under `team` stay the decision's (`purge_other_name`). Fails when that purge
    deletes anything under `team`, records a label, writes an edge or erases a lineage
    link. Each namespace's keys take their own group under their own shadow: a key with
    nothing there is confirmed at once, and one whose history's mutation there has not
    finished is not, until a later call finds nothing left."""
    shadow = shadow_of("team")
    a = _stored_apart(world)
    b = _key("ops", "decision:b")  # nothing under its shadow
    world.instant = True
    world.slow_names = {shadow}
    erased: list[Any] = []

    async def erase_purged(org: str, ns: str, keys: list[str], *a: Any, **kw: Any) -> list[str]:
        erased.append((ns, list(keys)))
        return list(keys)

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    assert await app.purge_other_name(ORG, [a, b], vectors="now") == [b]
    assert world.deleted_under == [("embeddings", shadow), ("rows", shadow), ("heads", shadow)]
    assert len(world.fences) == 1  # a's group under the shadow's name; b takes none
    assert world.shadow_left == {"decision:a"} and world.versions_left == {"decision:a"}
    assert (ORG, *a) in world.heads

    world.slow_names = set()
    assert await app.purge_other_name(ORG, [a], vectors="now") == [a]
    assert world.shadow_left == set() and world.versions_left == {"decision:a"}
    assert all(ns == shadow for _, ns in world.deleted_under)
    assert world.labels == [] and world.edge_writes == [] and erased == []


async def test_a_purge_under_the_other_name_alone_deletes_the_answers_citing_a_key_there(
    world: _World,
) -> None:
    """An ask of `team` is served the decision's row under the derived shadow, and the
    answer it caches or the precedent it stores cites the key under `team`, where a purge
    under the other name alone (`purge_other_name`) deletes nothing. Fails when that purge
    leaves the org's cached answers and precedents citing a key with rows there, deletes
    them after the rows there (a delete that failed then would be left for good: no later
    pass finds the key there), or deletes them for a key with nothing there. A purge under
    both names leaves them to its group under `team` (`store.delete_after_graph`)."""
    a = _stored_apart(world)
    b = _key("ops", "decision:b")  # nothing under its shadow
    world.instant = True
    assert sorted(await app.purge_other_name(ORG, [a, b], vectors="now")) == sorted([a, b])
    key = "decision:a"
    assert world.cited == [("answers", key, "team"), ("precedents", key, "team")]
    assert world.log.index("cited:precedents") < world.log.index("rows@fence")

    world.cited, world.log = [], []
    _stored_apart(world)
    assert await app.purge_decisions(ORG, [a], cause="retention", pass_id="p", vectors="now") == 1
    assert world.cited == [] and world.log.count("after_graph@fence") == 2


async def test_a_purge_under_the_other_name_over_a_head_written_since_deletes_nothing(
    world: _World,
) -> None:
    """The lineage worker judged a decision's row in the derived shadow at the version it
    read, and purges what a purge of the namespace's name alone left there over that
    version (`purge_other_name`'s `held_at`). Fails when the purge there deletes a row
    written since that read, or confirms its key: a pin or an edit may mean a person
    stands behind it now."""
    shadow = shadow_of("team")
    a = _stored_apart(world)
    world.instant = True
    assert await app.purge_other_name(ORG, [a], vectors="now", held_at={"decision:a": 6}) == []
    assert world.deleted_under == [] and world.fences == []
    assert await app.purge_other_name(ORG, [a], vectors="now", held_at={"decision:a": 7}) == [a]
    assert world.deleted_under and all(ns == shadow for _, ns in world.deleted_under)


async def _a_copys_removal(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _stored_apart(world)
    confirmed, stale = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic() + 5, moved_to=None
    )
    assert (confirmed, stale) == ({"decision:a"}, set())


async def _a_user_erasure(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _stored_apart(world, ("-", "-", "-"))

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id]

    async def records(org: str, spelled: list[str]) -> Any:
        return SimpleNamespace(own=lambda: {("team", "decision:a")})

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.proven_steps, "proven_records", records)
    monkeypatch.setattr(saga_steps, "current_saga", lambda: ("e1", "memory.proven_query"))
    monkeypatch.setattr(saga_steps, "step_tag", lambda: "erasure:e1:step")
    assert await saga_steps._step_purge_proven_queries_by_user(ORG, "u1") == 1


@pytest.mark.parametrize(
    "purge",
    [_a_copys_removal, _a_user_erasure],
    ids=["a move's copy removed at its target", "a user erasure's proven-query records"],
)
async def test_a_purge_of_one_name_leaves_the_rows_under_the_other(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    purge: Callable[[_World, pytest.MonkeyPatch], Any],
) -> None:
    """A decision move writes its copy under the target's name alone, so the removal of a
    copy a stopped move left takes that name alone, and a user erasure's census finds each
    proven-query record under the name that holds it and judges its writers there: neither
    purge (`decision_moves._purge`, `saga_steps._step_purge_proven_queries_by_user`) takes
    rows under the other name. Fails when one does, as with `both_names`."""
    world.instant = True
    await purge(world, monkeypatch)
    assert world.deleted_under and all(ns == "team" for _, ns in world.deleted_under)
    assert world.shadow_left == {"decision:a"} and len(world.fences) == 1


def _edge(key: Any, state: str = "live", cause: str = "", kept_by: str = "", **over: Any) -> Any:
    """An edge of the key's row `m-a`, from `a.md` unless `over` says otherwise."""
    return _Edge(
        **{
            "key": key,
            "state": state,
            "cause": cause,
            "kept_by": kept_by,
            "memory_id": "m-a",
            "source_uri": "a.md",
            **over,
        }
    )


def _moved_with_a_row_apart(
    world: _World, *, edges: list[Any] | None = None, memory_key: str = "decision:a", **there: Any
) -> Any:
    """The decision `memory_key` of `team` that a move copied and now purges: its served
    head under `team`, and under the derived shadow's name the row an earlier build's
    labelled write left there with the key's identity and id, served unless `there` says
    otherwise, each name with a history, and the key's `edges` under `team` (one live edge
    for None). Answers the head under `team`. Adds to what the world holds already."""
    shadow = shadow_of("team")
    a = _key("team", memory_key)
    head = _head("m-a", memory_key=memory_key)
    world.heads |= {
        (ORG, *a): head,
        (ORG, shadow, *a[1:]): _head(
            "m-a",
            memory_key=memory_key,
            namespace=shadow,
            reach_removed=["r#0:set"],
            status="active",
            **there,
        ),
    }
    world.incarnations[memory_key] = {"m-a"}
    world.versions_left.add(memory_key)
    world.shadow_left.add(memory_key)
    world.edges[a] = [_edge(a)] if edges is None else edges
    world.instant = True
    return head


def _authors(monkeypatch: pytest.MonkeyPatch, author: str | None) -> None:
    """The author of the content of each row the move judges under the shadow's name
    (`decision_lineage.content_authors_of`): None for one not read."""

    async def authors(org: str, namespace: str, rows: list[Any]) -> dict[str, str]:
        return {} if author is None else {r.memory_key: author for r in rows}

    monkeypatch.setattr(decision_moves, "content_authors_of", authors)


_PLAIN = {
    "pinned": False,
    "verified_by": "",
    "verified_sha256": "",
    "tags": [],
    "content_sha256": "sha-a",
    "value": "Decided.",
}


def _history_there(world: _World, monkeypatch: pytest.MonkeyPatch, *, left: bool = False) -> None:
    """The decision `decision:a` of `team` states `sha-old` in a record and holds memory
    versions 5 and 6 under `team` (`stated_by_key`), and the history of its row under the
    shadow's name holds version 3, stating `sha-old`, until a redaction takes it: every
    redaction leaves it with `left`. Each redaction is logged with the versions it took."""
    shadow = shadow_of("team")
    there = {3: "sha-old"}

    async def stated(org: str, key: Any) -> Any:
        world.log.append("stated")
        return app.Stated([frozenset({"sha-old"})], [5, 6])

    async def stating(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
        assert key == (shadow, EXTRACTOR_AGENT, "-", "-", "decision:a")
        assert set(texts) == {"sha-old"} and set(kw["keeping"]) == {"sha-a"}
        assert kw["scrubbed"] == [5, 6] and kw["scrubbed_in"] == "team"
        return dict(there)

    async def redact(org: str, key: Any, versions: Any, **kw: Any) -> Any:
        world.log.append(f"redacted:{sorted(versions)}")
        if not left:
            there.clear()
        return app._Redacted(0, 0)

    monkeypatch.setattr(app, "stated_by_key", stated)
    monkeypatch.setattr(app.store, "versions_stating", stating)
    monkeypatch.setattr(app, "_redact_versions", redact)


@pytest.mark.parametrize("storage", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    "there",
    [
        {"tombstoned_at": datetime(2026, 1, 1, tzinfo=UTC), "source_trace": SUPERSEDED_TRACE},
        _PLAIN,
    ],
    ids=["history under a move back's tombstone", "a served row no one stands behind"],
)
async def test_a_moves_purge_takes_the_decisions_rows_under_the_source_s_shadow(
    world: _World, monkeypatch: pytest.MonkeyPatch, storage: str, there: dict[str, Any]
) -> None:
    """A move copied the decision's rows under the source's name and purges the source
    (`decision_moves.purge_moved`, the purge a move's source side runs). Fails when the
    purge confirms the key with its rows under the source's derived shadow left: the
    history under the tombstone a move back left there, or a served row a supersede that
    failed left beside the head, would keep the decision's text there with the key's edges
    written `deleted`, where no later erasure of the decision, which works on its key in
    the target under both names, reaches it. Fails too when the edges are written before
    the rows there are gone, or when, under Postgres, the authority's head there stays."""
    monkeypatch.setattr(app.pg, "enabled", lambda: storage == "postgres")
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    shadow = shadow_of("team")
    head = _moved_with_a_row_apart(world, **there)
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == {"decision:a"}
    steps = ("embeddings", "rows", "heads")
    assert world.deleted_under == [(s, "team") for s in steps] + [(s, shadow) for s in steps]
    assert world.shadow_left == set() and len(world.fences) == 2
    if storage == "postgres":
        assert world.pg_pairs == [[("team", "m-a")], [(shadow, "m-a")]] and world.heads == {}
    last_delete = len(world.log) - 1 - world.log[::-1].index("heads_delete@fence")
    assert last_delete < world.log.index("set_edge_state")


@pytest.mark.parametrize(
    ("there", "author", "mark"),
    [
        ({**_PLAIN, "pinned": True}, SYNC_WORKER_ACTOR, "pinned"),
        (_PLAIN, "alice", "edited"),
        (_PLAIN, None, AUTHOR_UNREAD),
    ],
    ids=["pinned", "a person's edit", "its author not read"],
)
async def test_a_served_row_a_person_stands_behind_under_the_shadow_stays_through_a_move(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    there: dict[str, Any],
    author: str | None,
    mark: str,
) -> None:
    """The served row beside the head under the source's derived shadow is one a person
    stands behind, as the cascade judges such a row (a pin, a person's edit, or an author
    not read, which the frozen rule never guesses). Fails when the move's purge takes it,
    a row its writer never asked to delete, or leaves the key unconfirmed for it: the
    rows under the source's name go, the key is confirmed, and that row stays, as the
    cascade's delete leaves such a row. Fails too when that row's history keeps a version
    stating a text of the decision, which the move takes to its target, or when that
    version is redacted after the purge under `team`, which deletes the records and
    memory versions the redaction reads its texts from: the row's own text stays. Fails
    too when the `deleted` edges the confirm writes do not say why the row stays
    (`kept_by`): the lineage worker's residue pass judges a key a move wrote `deleted`
    only by that mark, and takes the row from it once nothing freezes it."""
    _authors(monkeypatch, author)
    _history_there(world, monkeypatch)
    shadow = shadow_of("team")
    head = _moved_with_a_row_apart(world, **there)
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == {"decision:a"}
    assert world.deleted_under and all(ns == "team" for _, ns in world.deleted_under)
    assert world.shadow_left == {"decision:a"} and len(world.fences) == 1
    assert (ORG, shadow, *_key("team", "decision:a")[1:]) in world.heads
    [(_written, kw)] = world.edge_writes
    assert kw["kept_by"] == mark
    log = world.log
    assert log.index("stated") < log.index("redacted:[3]") < log.index("rows@fence")


async def test_a_kept_row_whose_history_still_states_a_text_of_the_decision_holds_the_purge(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person pinned the row under the source's derived shadow, and the redaction of the
    decision's texts from that row's history left a version (a mutation that ran past its
    call). Fails when the move's purge runs all the same: it deletes the records and
    memory versions under `team` the redaction reads its texts from, so no later call
    could find that version again. Nothing under either name is deleted, the key is not
    confirmed, and a later call redacts again."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    _history_there(world, monkeypatch, left=True)
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.0)
    head = _moved_with_a_row_apart(world, **{**_PLAIN, "pinned": True})
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == set()
    assert world.deleted_under == [] and world.fences == [] and world.edge_writes == []
    assert "redacted:[3]" in world.log


async def test_a_row_written_under_the_shadow_since_the_moves_read_keeps_the_key_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin, which takes no review lease, landed on the row under the source's derived
    shadow after the move judged it as one no one stands behind. Fails when the purge takes
    that row, which the pin now keeps, or confirms the key: the rows under the source's
    name go, nothing under the shadow's name does, and no edge is written, so the move is
    left `purging` and a later call judges the row again."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    shadow = shadow_of("team")
    head = _moved_with_a_row_apart(world, **_PLAIN)
    read = app.rows_under_other_name

    async def read_before_the_pin(idents: list[Any]) -> dict[Any, Any]:
        found = await read(idents)
        return {i: SimpleNamespace(**(vars(row) | {"version": 6})) for i, row in found.items()}

    monkeypatch.setattr(app, "rows_under_other_name", read_before_the_pin)
    # One call: the purge is asked again only until its time is up.
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.0)
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == set()
    assert world.deleted_under and all(ns == "team" for _, ns in world.deleted_under)
    assert (
        world.shadow_left == {"decision:a"}
        and (ORG, shadow, *_key("team", "decision:a")[1:]) in world.heads
    )
    assert world.edge_writes == []


@pytest.mark.parametrize("storage", ["clickhouse", "postgres"])
@pytest.mark.parametrize("pinned", [False, True], ids=["restored", "restored, then pinned"])
async def test_a_row_a_person_restored_under_the_shadow_stays_and_its_edges_keep_the_restore(
    world: _World, monkeypatch: pytest.MonkeyPatch, storage: str, pinned: bool
) -> None:
    """A person restored the row under the source's derived shadow, as its own `kept` edge
    records, and may have pinned it since. Fails when the move's purge takes that row, or
    when the `deleted` edges its confirm writes do not carry the restore (`kept_by`): the
    row cannot show it, and once the `kept` edge is gone nothing else records why the row
    stays. Fails too when the `kept` edge is written with the other edges rather than in a
    write of its own once they are written. Under Postgres the authority's head there
    stays too."""
    monkeypatch.setattr(app.pg, "enabled", lambda: storage == "postgres")
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    _history_there(world, monkeypatch)
    shadow = shadow_of("team")
    a = _key("team", "decision:a")
    edges = [_edge(a, "kept", kept_by=RESTORED), _edge(a, source_uri="b.md")]
    head = _moved_with_a_row_apart(world, edges=edges, **{**_PLAIN, "pinned": pinned})
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == {"decision:a"}
    assert world.deleted_under and all(ns == "team" for _, ns in world.deleted_under)
    assert (ORG, shadow, *a[1:]) in world.heads and world.shadow_left == {"decision:a"}
    if storage == "postgres":
        assert world.pg_pairs == [[("team", "m-a")]]
    (first, kw1), (last, kw2) = world.edge_writes
    assert kw1["kept_by"] == kw2["kept_by"] == RESTORED
    assert [e.state for e in first] == ["live"] and [e.state for e in last] == ["kept"]


async def test_a_rerun_after_a_confirm_cut_short_keeps_a_row_kept_for_a_restore_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move's purge kept a row a person restored under the source's derived shadow. Its
    confirm wrote the key's other edge `deleted`, the restore in `kept_by` of the key's
    address-less `deleted` row, then found the `kept` edge rewritten since its read (a
    placement made it live again), so the key is unconfirmed. A later call
    (`decision_moves._finish_gone`, the same purge once the source's rows are gone, with
    no review lease) judges the row again. Fails when that call takes the row, whose
    restore alone keeps it and which no `kept` edge names any more, or confirms the key
    with a `deleted` edge that drops the restore."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    _history_there(world, monkeypatch)
    a = _key("team", "decision:a")
    _moved_with_a_row_apart(
        world, edges=[_edge(a, "kept", kept_by=RESTORED), _edge(a, source_uri="b.md")], **_PLAIN
    )
    write = app.decision_sources.set_edge_state

    async def rewritten_since(edges: list[Any], **kw: Any) -> int:
        await write(edges, **kw)
        if len(world.edge_writes) != 2:
            world.edges[a] = [e for e in world.edges[a] if e not in edges]
            return len(edges)
        # The first write landed: the key's address-less `deleted` row carries the restore.
        world.edges[a] = [
            _edge(a, kw["state"], kw["cause"], kw["kept_by"], source_uri=""),
            _edge(a),
        ]
        return 0

    monkeypatch.setattr(app.decision_sources, "set_edge_state", rewritten_since)
    done = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic(), moved_to=None, both_names=True
    )
    assert done == (set(), set())
    again = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic(), moved_to=None, both_names=True
    )
    assert again == ({"decision:a"}, set())
    assert all(ns == "team" for _, ns in world.deleted_under)
    assert world.shadow_left == {"decision:a"}
    assert [kw["kept_by"] for _edges, kw in world.edge_writes] == [RESTORED] * 3
    written = [[(e.state, e.source_uri) for e in edges] for edges, _kw in world.edge_writes]
    assert written == [[("live", "b.md")], [("kept", "a.md")], [("live", "a.md")]]


async def test_the_kept_edge_of_a_restore_no_mark_can_hold_goes_only_after_the_other_edges(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person restored the row under the source's derived shadow, as its own `kept` edge
    records, and the key's address-less row holds a deletion the counts take (an earlier
    decision at the key, purged for good before the key was mined again), so a move's
    confirm writes no row there and no mark (`decision_sources.set_edge_state`). The
    confirm finds the other edge rewritten since its read and leaves the key unconfirmed.
    Fails when the `kept` edge went in that write: nothing would record the restore any
    more, and the next call (`decision_moves._finish_gone`) would take the row a person
    restored. The `kept` edge goes in a write of its own once every other edge is written,
    so the next call reads the restore there, keeps the row and confirms the key."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    _history_there(world, monkeypatch)
    a = _key("team", "decision:a")
    kept, other = _edge(a, "kept", kept_by=RESTORED), _edge(a, source_uri="b.md")
    _moved_with_a_row_apart(world, edges=[kept, other], **_PLAIN)

    async def counted_held(edges: list[Any], **kw: Any) -> int:
        world.edge_writes.append((list(edges), kw))
        # No address-less row is written, and the first write finds b.md rewritten since.
        landed = [e for e in edges if len(world.edge_writes) > 1 or e is not other]
        world.edges[a] = [e for e in world.edges[a] if e not in landed]
        return len(landed)

    monkeypatch.setattr(app.decision_sources, "set_edge_state", counted_held)
    done = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic(), moved_to=None, both_names=True
    )
    assert done == (set(), set()) and world.edges[a] == [kept, other]
    again = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic(), moved_to=None, both_names=True
    )
    assert again == ({"decision:a"}, set())
    assert world.shadow_left == {"decision:a"}
    assert (ORG, shadow_of("team"), *a[1:]) in world.heads


async def test_a_pinned_row_under_the_shadow_goes_with_a_decision_the_orphaned_purge_marked(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The orphaned purge marked the decision's edge, and the row under the source's
    derived shadow is pinned. Fails when the move's purge keeps that row: a decision the
    orphaned purge takes is deleted whole, as the cascade judges it (R0o), so no freeze
    keeps its row there."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    shadow = shadow_of("team")
    a = _key("team", "decision:a")
    head = _moved_with_a_row_apart(
        world, edges=[_edge(a, cause=ORPHANED_CAUSE)], **{**_PLAIN, "pinned": True}
    )
    assert await decision_moves.purge_moved(ORG, "team", {"decision:a": head}) == {"decision:a"}
    steps = ("embeddings", "rows", "heads")
    assert world.deleted_under == [(s, "team") for s in steps] + [(s, shadow) for s in steps]
    assert world.shadow_left == set()


def _read_before_a_write(monkeypatch: pytest.MonkeyPatch, moved: set[str]) -> None:
    """The move's read of the rows under the shadow's name (`rows_under_other_name`) finds
    the rows of the keys `moved` at version 6, before a write there since (a pin, which
    takes no review lease) moved them to 7."""
    read = app.rows_under_other_name

    async def read_before(idents: list[Any]) -> dict[Any, Any]:
        found = await read(idents)
        return {
            i: SimpleNamespace(**(vars(row) | {"version": 6})) if i[5] in moved else row
            for i, row in found.items()
        }

    monkeypatch.setattr(app, "rows_under_other_name", read_before)


async def test_a_row_under_the_shadow_written_since_the_read_names_no_key_stale(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row under the source's derived shadow was written since the move read it. Fails
    when the purge names the key stale, which a write of the source's head since its read
    means: the move would answer `busy` and remove its copy at the target, though the
    decision's rows under the source's name are gone. The key is neither confirmed nor
    stale, nothing under the shadow's name is deleted, and no edge is written."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    _moved_with_a_row_apart(world, **_PLAIN)
    _read_before_a_write(monkeypatch, {"decision:a"})
    done = await decision_moves._purge(
        ORG, "team", ["decision:a"], until=time.monotonic(), moved_to=None, both_names=True
    )
    assert done == (set(), set())
    assert world.deleted_under and all(ns == "team" for _, ns in world.deleted_under)
    assert world.edge_writes == []


async def test_a_row_written_since_the_read_leaves_the_group_and_the_other_keys_rows_go(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two keys a move purges in one group, each with a row under the source's derived
    shadow no one stands behind, and the row of `decision:a` there written since the read.
    Fails when that write stops the other key's purge there, when it names either key
    stale, or when the other key's rows there wait for a later call: the group runs once
    under the shadow's name without `decision:a`, and `decision:b` is confirmed."""
    _authors(monkeypatch, SYNC_WORKER_ACTOR)
    shadow = shadow_of("team")
    _moved_with_a_row_apart(world, **_PLAIN)
    _moved_with_a_row_apart(world, memory_key="decision:b", **_PLAIN)
    _read_before_a_write(monkeypatch, {"decision:a"})
    done = await decision_moves._purge(
        ORG,
        "team",
        ["decision:a", "decision:b"],
        until=time.monotonic(),
        moved_to=None,
        both_names=True,
    )
    assert done == ({"decision:b"}, set())
    steps = ("embeddings", "rows", "heads")
    assert world.deleted_under == [(s, "team") for s in steps] + [(s, shadow) for s in steps]
    assert world.shadow_left == {"decision:a"}
    [(written, _kw)] = world.edge_writes
    assert {e.key[4] for e in written} == {"decision:b"}


async def test_the_names_only_the_group_holds_are_pruned_before_its_rows_go_and_after(
    world: _World,
) -> None:
    """The names the group's rows hold go to the prune before the fence, and with those a
    write added inside it, again once the rows are gone. No row of an id the key held, and
    no link row whose memory row is gone, holds one, unless Postgres still holds a live
    head of its id (a publication pending)."""
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1"}}
    world.names = {"decision:a": ["ana ruiz", "friday"]}
    world.names_in_fence = {"decision:a": ["monday"]}
    world.unbacked = {"x1", "x2"}
    world.live_heads = {"x2"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="erasure", pass_id="p", vectors="now") == 1
    others, params = store.name_holders({"m1", "m2", "x1"})
    before, after = world.prunes
    assert before == {
        "candidates": {("team", "ana ruiz"), ("team", "friday")},
        "others": others,
        **params,
    }
    assert after == {**before, "candidates": before["candidates"] | {("team", "monday")}}
    log = world.log
    assert log.index("wait_projections") < log.index("names") < log.index("prune")
    assert log.index("prune") < log.index("names@fence") < log.index("pg@fence")
    last = len(log) - 1 - log[::-1].index("prune")
    assert log.index("heads_delete@fence") < log.index("wait_projections", last - 4) < last
    assert last < log.index("residue")


async def test_a_prune_that_leaves_a_name_fails_the_group_before_its_rows_go(
    world: _World,
) -> None:
    """A row left naming a pruned name raises before the fence, so none of the group's
    rows goes and the next call reads its names again; no edge is written."""
    world.names = {"decision:a": ["ana ruiz"]}
    world.prune_fails = True
    keys = [_key("team", "decision:a")]
    with pytest.raises(app.entity_names.EntityNamesLeft):
        await app.purge_decisions(ORG, keys, cause="erasure", pass_id="p", vectors="now")
    assert world.log[-1] == "prune" and world.fences == [] and world.edge_writes == []


async def test_a_busy_fence_leaves_its_group_for_the_next_call(world: _World) -> None:
    from server.memory.store import refusals

    gate = refusals.forget_fence(
        [
            {
                "org": ORG,
                "namespace": "one",
                "agent": EXTRACTOR_AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k",
            }
        ]
    ).gates[0]
    world.fence_fails = {gate}
    confirmed = await app.purge_decisions(
        ORG, [_key("one", "k"), _key("two", "k")], cause="retention", pass_id="p", vectors="now"
    )
    assert confirmed == 1
    # The namespace's residue check and the one under its shadow's name, of the group whose
    # fence was free.
    assert world.log.count("residue") == 2 and world.log.count("pg@fence") == 1


async def test_a_key_committed_again_during_the_deletes_stays_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a delivery's send holds no stripe, so a key committed again after the
    purge's Postgres delete can land between its ClickHouse deletes: its head keeps the key
    unconfirmed until a call removes it from both stores."""
    head = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {head: _head("m1")}
    commits = [_head("m2")]

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        if commits:
            world.heads[head] = commits.pop()

    monkeypatch.setattr(app.store, "delete_embeddings", delete_embeddings)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.edge_writes == []
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.pg_pairs == [[("team", "m1")], [("team", "m2")]]
    assert len(world.edge_writes) == 1


async def test_a_content_send_left_at_the_budget_keeps_the_group_for_the_next_call(
    world: _World,
) -> None:
    """Under Postgres the namespace's content delivery rows are read after the Postgres
    deletes and waited for up to half the fence block's time left; the ClickHouse deletes
    run whatever the wait left, and a row still there answers 0 with no residue read and
    no edge written. The next call, the row gone, deletes again and confirms."""
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.block_s = 40.0
    world.sends_left = [["row"]]
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert 19 < world.waits[0] <= 20
    first = world.log[: world.log.index("downgrade")]
    assert first.index("pg@fence") < first.index("sends@fence") < first.index("rows@fence")
    assert "announce" in world.log
    assert "residue" not in world.log and world.edge_writes == []
    world.log.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert "sends@fence" in world.log and "rows@fence" in world.log
    assert "residue" in world.log and len(world.edge_writes) == 1


async def test_a_content_send_that_answers_in_the_wait_is_purged_in_one_call(
    world: _World,
) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.sends_left = [[]]  # the row went while the purge waited
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.waits and len(world.edge_writes) == 1


async def test_the_wait_for_content_sends_runs_inside_a_fence() -> None:
    with pytest.raises(RuntimeError, match="inside its fence"):
        await app._content_sends_left(ORG, "team")


async def test_clickhouse_alone_reads_no_postgres_heads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.record_heads = {"decision:a": {"r1"}}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert not [step for step in world.log if step.startswith("pg")]
    assert "sends@fence" not in world.log
    assert world.deleted_records == [[]]


async def test_postgres_record_heads_and_pending_rows_go_first_then_clickhouse(
    world: _World,
) -> None:
    """A record whose send is pending is in no ClickHouse table: its id comes from the
    record job, and the Postgres step scrubs it with the heads' ids before any
    ClickHouse delete, which names them all."""
    world.record_heads = {"decision:a": {"r1"}}
    world.pending_records = {"decision:b": {"r2"}}
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 2
    assert world.record_scrubs == [{"r1", "r2"}]
    assert world.deleted_records == [["r1", "r2"]]
    reads = ("names@fence", "heads@fence", "heads:other@fence")
    steps = [step for step in world.log if step.endswith("@fence") and step not in reads]
    assert steps[:4] == ["pg@fence", "pg_records@fence", "sends@fence", "embeddings:now@fence"]
    assert world.record_heads == {} and world.pending_records == {}
    assert world.pg_sagas == [""]


async def test_an_erasures_purge_names_its_saga_to_the_postgres_delete(world: _World) -> None:
    """A speaker erasure's purge passes its saga, so the mark of the keys it deletes raises
    that saga's receipt (`keys_retired`)."""
    keys = [_key("team", "decision:a")]
    assert (
        await app.purge_decisions(
            ORG, keys, cause="erasure", pass_id="e1", vectors="now", saga="e1"
        )
        == 1
    )
    assert world.pg_sagas == ["e1"]


async def test_a_record_head_committed_after_the_reads_is_purged_in_clickhouse_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that committed between the reads and the record lock left a head the
    reads missed: the Postgres step deletes it and names it, so its rows a send may have
    landed are deleted from ClickHouse with the rest."""
    real = app.pg_memory.delete_pg_memory_keys

    async def delete_pg(org: str, pairs: list, *, rows: list, **kw: Any) -> int:
        world.record_heads["decision:a"] = {"r9"}
        return await real(org, pairs, rows=rows, **kw)

    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.record_scrubs == [{"r9"}] and world.deleted_records == [["r9"]]


async def test_a_record_head_written_during_the_deletes_keeps_its_key_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write after the record lock commits a new head the next call removes: until
    then its key's edges stay live."""
    writes = [{"r2"}]

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        if writes:
            world.record_heads["decision:a"] = writes.pop()

    monkeypatch.setattr(app.store, "delete_embeddings", delete_embeddings)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.edge_writes == []
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.record_scrubs == [set(), {"r2"}]


async def test_a_group_with_entity_rows_waits_one_more_call_for_its_history(
    world: _World,
) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1", "m2"}}
    world.entity_rows = {"m1"}
    world.versions_left = {"decision:a"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [("entity_edge_rows", ["m1"])]
    assert "heads_delete@fence" in world.log and world.edge_writes == []
    # the entity mutation finished
    world.entity_rows = set()
    world.sent.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [("memory_versions", [(*store.EXTRACTOR, "decision:a")])]
    # the history's mutation finished
    world.versions_left = set()
    world.sent.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.sent == []


async def test_an_unfinished_history_mutation_is_not_queued_again(world: _World) -> None:
    world.versions_left = {"decision:a"}
    world.running = {"memory_versions": 1}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [] and "rows@fence" in world.log


async def test_six_hundred_keys_go_in_two_groups(world: _World) -> None:
    keys = [_key("team", f"decision:{i:04d}") for i in range(600)]
    world.versions_left = {k[4] for k in keys}
    await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now")
    assert len(world.fences) == 2
    assert [table for table, _ in world.sent] == ["memory_versions"] * 2


async def test_an_erasure_deletes_every_edge_and_another_cause_the_live_ones(world: _World) -> None:
    k = _key("team", "decision:a")
    world.edges = {k: [_Edge(key=k, state="deleted"), _Edge(key=k, state="live")]}
    await app.purge_decisions(ORG, [k], cause="retention", pass_id="p", vectors="now")
    assert [e.state for e in world.edge_writes[-1][0]] == ["live"]
    await app.purge_decisions(ORG, [k], cause="erasure", pass_id="p", vectors="now")
    assert [e.state for e in world.edge_writes[-1][0]] == ["deleted", "live"]


async def test_an_erasure_that_keeps_the_row_there_writes_its_edges_deleted(
    world: _World,
) -> None:
    """An erasure's purge that leaves the key's row under its other name, which a person
    restored and stands behind, records its head's label and writes the key's edges
    `deleted` with the restore, as a purge under any other cause does. Fails when its
    confirm deletes every edge of the key, as one that took both names does: no edge then
    tells the lineage worker's residue pass that the row there is residue, and the pass
    never takes it once nothing freezes it."""
    k = _key("team", "decision:a")
    world.heads = {(ORG, *k): _head("m-a")}
    world.versions_left = {"decision:a"}
    world.edges = {k: [_Edge(key=k, state="deleted"), _Edge(key=k, state="live")]}
    kept = {"kept_there": {"decision:a": RESTORED}}
    assert (
        await app.purge_decisions(ORG, [k], cause="erasure", pass_id="p", vectors="now", **kept)
        == 0
    )
    assert world.labels == [{k: ("m-a", ("team", ()))}]
    world.heads, world.versions_left, world.instant = {}, set(), True
    assert (
        await app.purge_decisions(ORG, [k], cause="erasure", pass_id="p", vectors="now", **kept)
        == 1
    )
    (written, kw) = world.edge_writes[-1]
    assert [e.state for e in written] == ["live"]
    assert (kw["state"], kw["cause"], kw["kept_by"], kw["left_there"]) == (
        "deleted",
        "erasure",
        RESTORED,
        True,
    )


async def test_a_group_too_wide_for_one_field_is_cut(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [_key("team", f"decision:{i:016x}") for i in range(500)]
    world.incarnations = {
        k[4]: {f"{i:08d}-0000-0000-0000-{j:012d}" for j in range(40)} for i, k in enumerate(keys)
    }
    world.names = {keys[0][4]: ["ana ruiz"]}
    parts: list[dict] = []
    checked: list[tuple[list[str], dict]] = []
    # The residue checks under the shadow's name, which bind the keys alone.
    probed: list[list[str]] = []

    async def delete_rows(
        org: str, ns: str, part: list[str], ids: dict, records: list, **kw: Any
    ) -> int:
        parts.append(ids)
        return 1

    async def residue(org: str, ns: str, part: list[str], ids: dict, **kw: Any) -> dict[str, int]:
        if is_shadow(ns):
            assert ids == {}
            probed.append(list(part))
        else:
            checked.append((list(part), ids))
        return {}

    monkeypatch.setattr(app.store, "delete_rows", delete_rows)
    monkeypatch.setattr(app.store, "residue", residue)
    confirmed = await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now")
    assert len(parts) > 1 and confirmed == 500
    # the residue check binds the same parts as the deletes, never the whole group
    assert [ids for _, ids in checked] == parts
    assert sorted(k for part, _ in checked for k in part) == sorted(k[4] for k in keys)
    assert sorted(k for part in probed for k in part) == sorted(k[4] for k in keys)
    for ids in parts:
        width = 2 + sum(ch_params.rendered_width(i) for v in ids.values() for i in v)
        assert width <= ch_params.FIELD_BYTES
    # the prune of the group's names holds none of its ids a holder, bound a field at a time
    every = {i for ids in parts for v in ids.values() for i in v}
    others, params = app.store.name_holders(every)
    assert len(params) > 1 and all(ch_params.fits(ids) for ids in params.values())
    for prune in world.prunes:
        assert prune["others"] == others
        assert {i for name in params for i in prune[name]} == every


async def test_the_embeddings_go_before_their_vectors_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    async def within(spec: Any, org: str, ns: str, **kw: Any) -> None:
        calls.append(("within", kw.get("due_by")))

    async def now(spec: Any, org: str, ns: str, **kw: Any) -> None:
        calls.append(("now", kw.get("due_by")))

    monkeypatch.setattr(store.index_state, "request_purge_within", within)
    monkeypatch.setattr(store.index_state, "request_purge", now)
    ch = RecordingCH()
    due = datetime(2026, 12, 4, tzinfo=UTC)
    await store.delete_embeddings(ORG, "team", ["k"], vectors="now", ch=ch)
    await store.delete_embeddings(ORG, "team", ["k"], vectors="window", due_by=due, ch=ch)
    assert calls == [("now", None), ("within", due)]
    assert all("memory_embeddings" in s.sql for s in ch.statements(kind="execute"))


async def test_graph_ownership_binds_the_unshared_keys() -> None:
    ch = RecordingCH().on("cityHash64", [{"h": 11}])
    owned = await store.graph_owned_only(store.GRAPH_PAIRS[0], ORG, "team", ["k1"], ch=ch)
    assert owned == [11]
    read = ch.calls[0]
    assert read.params == {"org": ORG, "ns": "team", "keys": ["k1"]}
    assert "countIf(memory_key NOT IN {keys:Array(String)}) = 0" in read.sql
    await store.delete_graph(store.GRAPH_PAIRS[0], ORG, "team", owned, ch=ch)
    assert "DELETE FROM loom.entity_edges" in ch.calls[1].sql


@pytest.mark.parametrize("pair", store.GRAPH_PAIRS, ids=lambda pair: pair[0])
async def test_the_graph_delete_is_inside_the_purges_path(
    census_guard: Callable[[Any], None], pair: tuple[str, str, str]
) -> None:
    """The purge deletes the graph rows only its keys link inside `decision.purge`, the
    one path it holds."""
    ch = RecordingCH()
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        assert await store.delete_graph(pair, ORG, "team", [11], ch=ch) == 1
    assert f"DELETE FROM {pair[0]} " in ch.calls[0].sql


async def test_residue_counts_every_incarnation_for_its_key() -> None:
    ch = RecordingCH()
    ch.on("FROM loom.memory WHERE", [])
    ch.on("FROM loom.memory_versions", [])
    ch.on("FROM loom.entity_edge_rows", [{"id": "m1", "n": 2}])
    ch.on("FROM loom.entity_triple_rows", [])
    left = await store.residue(ORG, "team", ["K"], {"K": {"m1", "m2"}}, ch=ch)
    assert left == {"K": 2}
    for s in ch.calls[2:]:
        assert sorted(s.params["ids"]) == ["m1", "m2"]


async def test_a_kept_decisions_proposals_are_deleted_only_while_one_is_stored() -> None:
    # The first read finds one stored and the delete goes; a rerun's read finds none and
    # sends no delete.
    ch = RecordingCH().on("FROM loom.decision_proposals", [{"n": 1}], times=1)
    ch.on("FROM loom.decision_proposals", [{"n": 0}])
    key = _key("team", "decision:a")
    for _ in range(2):
        await store.delete_proposals(ORG, key, ["p1", "p1"], ch=ch)
    assert len(ch.statements("SELECT count() AS n FROM loom.decision_proposals")) == 2
    (delete,) = ch.statements("DELETE FROM loom.decision_proposals", kind="execute")
    assert delete.params["ids"] == ["p1"] and delete.params["key"] == "decision:a"
    await store.delete_proposals(ORG, key, [], ch=ch)
    assert len(ch.calls) == 3


async def test_the_census_counts_the_edges_naming_a_deleted_proposal() -> None:
    """Fails when the census of a kept decision with deleted proposals and no scrubbed
    version leaves out the edges whose quotes support only those proposals."""
    ch = RecordingCH().on("SELECT count() AS n FROM loom.decision_sources", [{"n": 1}])
    ch.on("SELECT count() AS n FROM loom.decision_proposals", [{"n": 0}])
    key = _key("team", "decision:a")
    left = await store.scrub_left(ORG, "team", [], [], [], [(key, "p1")], ch=ch)
    assert left == {"loom.decision_sources": 1}
    edges, _proposals = ch.statements()
    assert edges.params["stamped"] == ["p1"] and edges.params["stamped_keys"] == ["decision:a"]
    assert "IN {stamped:Array(String)}" in edges.sql


async def test_the_postgres_delete_is_one_transaction_in_the_commits_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.domain import pg_followers
    from server.memory.store import refusals

    sent: list[str] = []
    marks: list[tuple[Any, ...]] = []

    class Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append(sql)
            if sql == content_keys._MARK:
                marks.append(args)

        async def fetchval(self, sql: str, *args: Any) -> int:
            sent.append(sql)
            return 0

        async def fetchrow(self, sql: str, *args: Any) -> dict:
            sent.append(sql)
            return {"n": 1, "left_s": [2.5], "live": 1}

        @contextlib.asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            sent.append("BEGIN")
            yield
            sent.append("COMMIT")

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[Conn]:
        assert kw == {"session_class": "long"}
        yield Conn()

    async def lock(conn: Any, rows: Any, **_: Any) -> None:
        sent.append("lock_postgres")

    async def scrub(conn: Any, org: str, pairs: Any) -> list[float]:
        sent.append(f"scrub_memories {[(ns, str(m)) for ns, m in pairs]}")
        return [1.0]

    async def apply(conn: Any, org: str, kind: Any, delta: int, **_: Any) -> None:
        sent.append(f"usage_counts.apply {delta}")

    waited: list[list[float]] = []

    async def wait_out(leases: Any) -> None:
        sent.append("wait_out")
        waited.append(list(leases))

    monkeypatch.setattr(pg_memory.pg, "dedicated", dedicated)
    monkeypatch.setattr(pg_memory.pg, "wait_out", wait_out)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(pg_memory.jobs, "scrub_memories", scrub)
    monkeypatch.setattr(pg_memory.usage_counts, "apply", apply)
    one = "00000000-0000-0000-0000-000000000001"
    pairs = [("team", one), ("team", one)]
    rows = [{"org": ORG, "namespace": "team"}]
    n = await pg_memory.delete_pg_memory_keys(ORG, pairs, rows=rows, saga="e1")
    assert n == 1
    order = [
        "BEGIN",
        "lock_postgres",
        "FROM loom.memory_current c WHERE",
        "loom.scope_generations",
        "FOR UPDATE OF d",
        pg_followers.lock_markers_sql(pg_memory._pairs_where("r.")),
        pg_followers.lock_late_sql(pg_memory._pairs_where("r.")),
        "DELETE FROM loom.memory_usage_counters",
        # the deliveries, found by seq in the journal rows deleted after them
        "DELETE FROM loom.memory_deliveries d USING owed",
        pg_followers.delete_followers_sql(pg_memory._pairs_where("r.")),
        "DELETE FROM loom.memory_current",
        # the promoted rows' heads at the same ids; their sources go by cascade
        "DELETE FROM loom.shared_current",
        pg_followers.DELETE_CONTENT_KEYS_SQL,
        f"scrub_memories {[('team', one)]}",
        "usage_counts.apply -1",
        content_keys._MARK,
        "COMMIT",
        "wait_out",
    ]
    at = [next(i for i, sql in enumerate(sent) if needle in sql) for needle in order]
    assert at == sorted(at)
    # The deliveries are found by seq in the journal, as an erasure page's are.
    (locking,) = [sql for sql in sent if sql.startswith("SELECT 1 FROM loom.memory_deliveries d")]
    assert "FROM loom.memory_journal r WHERE" in locking
    # one statement scrubs every pair's jobs
    assert sum(sql.startswith("scrub_memories") for sql in sent) == 1
    assert waited == [[2.5, 1.0]]
    # The mark, last, raises the saga's receipt.
    assert marks == [(ORG, ["e1"])]


async def test_the_postgres_delete_compares_the_judged_heads_under_their_locks_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge over judged head versions hands `delete_pg_memory_keys` the heads under
    both names. Fails when the transaction deletes before it compares them, or compares
    heads it does not hold: one statement locks the pairs' heads and the judged ones in
    the commit's order, after the refusal locks and before the generations, and the check
    that raises leaves nothing deleted."""
    from server.memory.store import refusals

    sent: list[str] = []
    one = "00000000-0000-0000-0000-000000000001"
    here = (ORG, "team", "agent", "-", "-", "k")
    there = (ORG, shadow_of("team"), "agent", "-", "-", "k")

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append(sql)
            assert args[3:] == tuple([k[i] for k in (here, there)] for i in range(6))
            cols = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
            return [
                {**dict(zip(cols, here, strict=True)), "version": 5},
                {**dict(zip(cols, there, strict=True)), "version": 9},
            ]

        async def execute(self, sql: str, *args: Any) -> None:
            sent.append(sql)

        @contextlib.asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            sent.append("BEGIN")
            yield
            sent.append("COMMIT")

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[Conn]:
        yield Conn()

    async def lock(conn: Any, rows: Any, **_: Any) -> None:
        sent.append("lock_postgres")

    monkeypatch.setattr(pg_memory.pg, "dedicated", dedicated)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    handed: list[dict[tuple, int]] = []

    def check(at: Any) -> None:
        handed.append(dict(at))
        if at.get(there) != 8:
            raise app.HeadsMoved(["k"])

    with pytest.raises(app.HeadsMoved):
        await pg_memory.delete_pg_memory_keys(
            ORG,
            [("team", one)],
            rows=[{"org": ORG, "namespace": "team"}],
            judged=[here, there],
            check=check,
        )
    assert handed == [{here: 5, there: 9}]
    assert sent[:2] == ["BEGIN", "lock_postgres"]
    (locking,) = sent[2:]
    assert locking == pg_memory._HELD_AND_PAIRS and "FOR UPDATE OF c" in locking
    assert locking.index("ORDER BY c.org, c.namespace") < locking.index("FOR UPDATE")


async def test_no_pairs_send_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def dedicated(**_: Any) -> Any:
        raise AssertionError("no transaction for no pairs")

    monkeypatch.setattr(pg_memory.pg, "dedicated", dedicated)
    assert await pg_memory.delete_pg_memory_keys(ORG, [], rows=[]) == 0


async def test_a_confirmed_group_focuses_its_resting_pages(world: _World) -> None:
    world.versions_left = {"decision:b"}
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.focused == [(ORG, "team", ["decision:a"])]
    assert world.log.index("focus_resting") > world.log.index("set_edge_state")


async def test_a_group_with_nothing_confirmed_focuses_nothing(world: _World) -> None:
    world.versions_left = {"decision:a"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.focused == []


async def test_a_failed_focus_leaves_the_purge_confirmed(world: _World) -> None:
    world.focus_fails = True
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert len(world.edge_writes) == 1 and world.focused == [(ORG, "team", ["decision:a"])]


async def test_a_key_whose_lineage_links_are_not_erased_stays_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key is confirmed purged, its edges written `deleted`, while a link row
    of its decision may still name it, or when the links are erased without the id of the
    row each key held before its deletes, which names the lease they are erased under."""
    asked: list[tuple[list[str], dict[str, str]]] = []

    async def erase_purged(
        org: str,
        ns: str,
        keys: list[str],
        ids: dict[str, str],
        *,
        leased: Collection[str],
        moved_to: str | None,
        renamed: Mapping[str, str],
    ) -> list[str]:
        assert not leased and moved_to is None and not renamed
        asked.append((list(keys), dict(ids)))
        return [k for k in keys if k != "decision:b"]

    monkeypatch.setattr(app.decision_lineage_links, "erase_purged", erase_purged)
    world.heads = {
        (ORG, "team", EXTRACTOR_AGENT, "-", "-", k): _head(m)
        for k, m in (("decision:a", "m-a"), ("decision:b", "m-b"))
    }
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert asked == [(["decision:a", "decision:b"], {"decision:a": "m-a", "decision:b": "m-b"})]
    assert world.focused == [(ORG, "team", ["decision:a"])]


DUE = datetime(2026, 12, 4, tzinfo=UTC)
PERSON = ("agent-x", "u1", "s1")
# The store's own delete, which the world replaces.
_REAL_DELETE_DERIVED = store.delete_derived
_REAL_DELETE_KEY_DERIVED = store.delete_key_derived
_REAL_DELETE_AFTER_GRAPH = store.delete_after_graph
DERIVED_ARGS: dict[str, Any] = {"cause": "rolling_expired", "pass_id": "p", "due_by": DUE}


@contextlib.contextmanager
def _noting(noted: list[str]) -> Iterator[None]:
    """The pass failures `note_failure` records, by what failed."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app.pass_context, "note_failure", lambda e, what="": noted.append(what))
        yield


async def test_a_derived_purge_binds_each_identity_and_writes_no_edge(world: _World) -> None:
    """Each group is one identity's keys: every step binds it, records of any schema, the
    tables only a derived row fills, vectors in the purge window, and no edge or focus, an
    extractor decision's included: its own cascade and the decision purge that follows own
    them. The tables that name no writer go once, before the call (`purge_key_derived`),
    at the keys no kept row holds, which are taken whole, and the suggestions of the rows
    at the other keys; every group's statements know the kept rows."""
    rows = [
        (ORG, "team", "agent-x", "-", "-", "note:a"),
        (ORG, "team", *PERSON, "note:b"),
        (ORG, "team", *PERSON, "note:c"),
        (ORG, "team", *store.EXTRACTOR, "decision:e"),
    ]
    kept = [
        (ORG, "team", "agent-y", "-", "-", "note:b"),
        (ORG, "team", "agent-y", "-", "-", "note:c"),
    ]
    await app.purge_key_derived(ORG, "team", rows, kept=kept)
    done = await app.purge_derived(ORG, "team", rows, kept=kept, **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set(rows))
    assert world.kept == [[i[2:] for i in kept]] * 3
    assert len(world.fences) == 3
    groups = [("agent-x", "-", "-"), PERSON, store.EXTRACTOR]
    for step in ("rows", "derived", "heads_delete", "pg_record_ids"):
        bound = [i[1:] for i in world.identities if i[0] == step]
        want = {"rows": (True,), "pg_record_ids": (None,)}.get(step, ())
        assert bound == [(identity, *want) for identity in groups]
    assert world.key_calls == [
        ("team", ["decision:e", "note:a"], [(*PERSON, "note:b"), (*PERSON, "note:c")])
    ]
    assert world.log.index("key_derived") < world.log.index("incarnations")
    assert "embeddings:window@fence" in world.log and "embeddings:now@fence" not in world.log
    edge_steps = {"edges", "set_edge_state", "labels", "focus_resting"}
    assert not edge_steps & set(world.log)
    assert world.edge_writes == [] and world.focused == []


async def test_the_key_tables_go_once_for_both_names_under_the_namespaces_name(
    world: _World,
) -> None:
    """A labelled write stored some of these rows in the derived shadow, and the learning
    candidates, procedure runs and suggestions their writes recorded went under the
    namespace's name. One step takes those there for the rows of both names, and a row kept
    under either name keeps what it shares: its key is not taken whole, and the
    suggestions of its identity stay. Fails when the step binds the shadow's name, where
    none of it is, or judges by the rows kept under one name alone, which deletes the runs,
    candidates and suggestions of a row kept under the other."""
    shadow = shadow_of("team")
    rows = [
        (ORG, shadow, "agent-x", "-", "-", "note:a"),
        (ORG, "team", "agent-z", "-", "-", "note:a"),
        (ORG, shadow, *PERSON, "note:b"),
        (ORG, shadow, *PERSON, "note:c"),
    ]
    # The same writer's row at note:b under the namespace's name, and another's at note:c.
    kept = [(ORG, "team", *PERSON, "note:b"), (ORG, shadow, "agent-y", "-", "-", "note:c")]
    await app.purge_key_derived(ORG, shadow, rows, kept=kept)
    assert world.key_calls == [("team", ["note:a"], [(*PERSON, "note:c")])]
    # The cached answers citing every key of the rows, whatever is kept there.
    assert world.cited == [("team", ["note:a", "note:b", "note:c"])]
    await app.purge_key_derived(ORG, "team", [], kept=kept)
    assert len(world.key_calls) == 1


async def test_a_derived_call_under_the_shadow_takes_each_table_under_the_name_it_is_written(
    world: _World,
) -> None:
    """A labelled write stored these rows in the derived shadow. A call under the shadow's
    name takes their copies there, a labelled capture's transcript chunk links among
    them, beside the rows kept there, and the procedure runs and corrections their writes
    recorded under the namespace's name, beside the rows kept under either name; the key
    tables and the cached answers citing the keys went before (`purge_key_derived`). Fails
    when the call takes the key tables again, or binds one name for every table."""
    shadow = shadow_of("team")
    rows = [(ORG, shadow, "agent-x", "-", "-", "note:a"), (ORG, shadow, *PERSON, "note:b")]
    kept = [(ORG, "team", *PERSON, "note:b"), (ORG, shadow, "agent-y", "-", "-", "note:b")]
    done = await app.purge_derived(ORG, shadow, rows, kept=kept, **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set(rows))
    assert world.key_calls == []
    here = [("agent-y", "-", "-", "note:b")]
    assert world.kept == [here] * 2
    assert {ns for _s, ns in world.deleted_under} == {shadow}
    # The cached answers citing the keys are the key step's, under the namespace's name.
    assert world.after_graph_caches == [False, False]
    side = sorted(i[2:] for i in kept)
    assert world.derived_under == [
        (shadow, ("agent-x", "-", "-"), here, side),
        (shadow, PERSON, here, side),
    ]


async def test_a_labelled_captures_chunk_links_go_with_its_row_in_the_shadow(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled capture stored a derived row and its transcript chunk links in the
    derived shadow; a row at the key under the namespace's name, of the same agent and
    session, stays. The links go under the shadow's name, and the procedure runs of that
    agent and session at the key stay under the namespace's name with the kept row, while
    the purged row's corrections go there. Fails when the call binds the namespace's name
    for the links: the kept row's agent and session leave none to take there, and the
    shadow's links keep naming the purged key."""
    shadow = shadow_of("team")
    row = (ORG, shadow, "agent-x", "u1", "s1", "note:a")
    kept = [(ORG, "team", "agent-x", "u2", "s1", "note:a")]
    ch = RecordingCH()

    async def delete_derived(org: str, ns: str, keys: list[str], **kw: Any) -> int:
        return await _REAL_DELETE_DERIVED(org, ns, keys, **kw, ch=ch)

    monkeypatch.setattr(store, "delete_derived", delete_derived)
    done = await app.purge_derived(ORG, shadow, [row], kept=kept, **DERIVED_ARGS)
    assert done == app.DerivedPurge({row}, {row})
    sent = {s.sql.split()[2]: s.params for s in ch.statements(kind="execute")}
    assert sorted(sent) == ["loom.memory_chunk_sources", "loom.memory_user_corrections"]
    links = sent["loom.memory_chunk_sources"]
    assert (links["ns"], links["session_keys"]) == (shadow, ["note:a"])
    corrections = sent["loom.memory_user_corrections"]
    assert (corrections["ns"], corrections["own_keys"]) == ("team", ["note:a"])


async def test_a_cached_answer_citing_a_row_stored_only_in_the_shadow_goes_under_the_name(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled write stored a derived row in the derived shadow alone, and an ask under
    the namespace whose caller reads the shadow's label cached an answer and a precedent
    citing its key, under the namespace's name, where an ask stores them. The key step
    deletes them there, though another row at the key stays, and the shadow's call sends
    none under the shadow's name, where none is. Fails when the caches go with the call's
    other statements under the name that holds the row: the precedent keeps an answer
    built from the text the provider's terms removed."""
    shadow = shadow_of("team")
    row = (ORG, shadow, "agent-x", "-", "-", "note:a")
    kept = [(ORG, shadow, "agent-y", "-", "-", "note:a")]
    ch = RecordingCH().on("SELECT DISTINCT fingerprint", [])

    async def delete_key_derived(org: str, ns: str, *a: Any, **kw: Any) -> int:
        return await _REAL_DELETE_KEY_DERIVED(org, ns, *a, **kw, ch=ch)

    async def delete_after_graph(org: str, ns: str, *a: Any, **kw: Any) -> int:
        return await _REAL_DELETE_AFTER_GRAPH(org, ns, *a, **kw, ch=ch)

    monkeypatch.setattr(store, "delete_key_derived", delete_key_derived)
    monkeypatch.setattr(store, "delete_after_graph", delete_after_graph)
    await app.purge_key_derived(ORG, shadow, [row], kept=kept)
    done = await app.purge_derived(ORG, shadow, [row], kept=kept, **DERIVED_ARGS)
    assert done == app.DerivedPurge({row}, {row})
    caches = [
        (s.sql.split()[2], s.params["ns"], s.params["keys"])
        for s in ch.statements(kind="execute")
        if s.sql.split()[2] in ("loom.code_answers", "loom.memory_ask_precedents")
    ]
    assert caches == [
        ("loom.code_answers", "team", ["note:a"]),
        ("loom.memory_ask_precedents", "team", ["note:a"]),
    ]


async def test_a_derived_call_sends_every_writers_mutations_once(world: _World) -> None:
    """The groups delete and check their rows; the mutations of the rows they leave go
    once, after the groups, in one fence over every writer's rows, so the history of the
    rows of many writers is one statement and no group waits for another's. A row whose
    id an entity table holds keeps its history until that mutation is done."""
    rows = [
        (ORG, "team", "agent-x", "-", "-", "note:a"),
        (ORG, "team", *PERSON, "note:b"),
        (ORG, "team", "agent-y", "u2", "s2", "note:c"),
        (ORG, "team", "agent-z", "-", "-", "note:d"),
    ]
    world.versions_left = {"note:a", "note:b", "note:c", "note:d"}
    world.incarnations = {"note:d": {"m-d"}}
    world.entity_rows = {"m-d"}
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set())
    assert world.log.count("mutations@fence") == 1
    last_residue = max(i for i, step in enumerate(world.log) if step == "residue")
    assert world.log.index("mutations@fence") > last_residue
    assert len(world.fences) == 5
    assert world.fences[-1]["names"] == sorted(world.fences[-1]["names"])
    assert set(world.fences[-1]["gates"]) == {g for f in world.fences[:-1] for g in f["gates"]}
    assert world.sent == [
        ("entity_edge_rows", ["m-d"]),
        ("memory_versions", sorted(r[2:] for r in rows[:3])),
    ]
    # Every mutation finished: the next pass confirms each row and sends none.
    world.versions_left, world.entity_rows = set(), set()
    world.log.clear()
    world.sent.clear()
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set(rows))
    assert len(world.fences) == 9 and world.sent == []


async def test_a_failed_send_of_the_mutations_leaves_the_rows_confirmed(world: _World) -> None:
    world.versions_left = {"note:b"}
    world.mutations_fail = True
    noted: list[str] = []
    rows = [(ORG, "team", *PERSON, "note:a"), (ORG, "team", "agent-x", "-", "-", "note:b")]
    with _noting(noted):
        done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), {rows[0]}) and noted == ["purge_derived"]


async def test_a_busy_fence_deletes_none_of_its_writers_rows(world: _World) -> None:
    """A group whose fence is busy deletes nothing: its rows are answered neither deleted
    nor confirmed and take no mutation, while the other writer's group goes on."""
    from server.memory.store import refusals

    person = (ORG, "team", *PERSON, "note:a")
    agent = (ORG, "team", "agent-x", "-", "-", "note:b")
    world.versions_left = {"note:a", "note:b"}
    columns = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    world.fence_fails = set(refusals.forget_fence([dict(zip(columns, person, strict=True))]).gates)
    done = await app.purge_derived(ORG, "team", [person, agent], kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({agent}, set())
    assert world.sent == [("memory_versions", [agent[2:]])]


async def test_a_failing_group_leaves_only_its_own_rows(world: _World) -> None:
    """A writer whose group fails keeps its rows for the next pass, noted; the other
    writers' groups still run."""
    world.failing = {PERSON}
    noted: list[str] = []
    rows = [(ORG, "team", *PERSON, "note:b"), (ORG, "team", "agent-x", "-", "-", "note:a")]
    with _noting(noted):
        done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({rows[1]}, {rows[1]}) and noted == ["purge_derived"]


async def test_a_stopped_pass_starts_no_further_group(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = iter([False, False, True])
    monkeypatch.setattr(app.pass_context, "stop_requested", lambda: next(asked))
    rows = [(ORG, "team", "agent-x", "-", "-", "note:a"), (ORG, "team", *PERSON, "note:b")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({rows[0]}, {rows[0]}) and len(world.fences) == 1


async def test_a_pass_stopped_before_the_call_sends_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tables that name no writer wait with the groups: a pass asked to stop before
    the call deletes nothing at the keys."""
    monkeypatch.setattr(app.pass_context, "stop_requested", lambda: True)
    rows = [(ORG, "team", "agent-x", "-", "-", "note:a")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(), set())
    assert world.log == [] and world.key_calls == []


async def test_no_row_sends_no_statement(world: _World) -> None:
    done = await app.purge_derived(ORG, "team", [], kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(), set())
    assert world.log == []


async def test_a_derived_row_with_history_left_is_deleted_but_unconfirmed(world: _World) -> None:
    world.versions_left = {"note:b"}
    rows = [(ORG, "team", *PERSON, "note:a"), (ORG, "team", *PERSON, "note:b")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), {rows[0]})


async def test_a_promoted_rows_head_goes_by_its_own_id(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a promoted row's head has an id no memory row holds: the purge reads
    it, deletes it with the group's pairs, and a head still there keeps the key."""
    world.shared_heads = {"note:a": "s-1", "note:b": "s-2"}
    rows = [(ORG, "team", *store.SHARED, "note:a"), (ORG, "team", *store.SHARED, "note:b")]

    async def delete_pg(org: str, pairs: list, *, rows: list, **_kw: Any) -> int:
        world.pg_pairs.append(list(pairs))
        world.shared_heads.pop("note:a")  # note:b was promoted again since the reads
        return 1

    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert sorted(world.pg_pairs[0]) == [("team", "s-1"), ("team", "s-2")]
    assert done == app.DerivedPurge(set(rows), {rows[0]})


async def test_the_authoritys_heads_join_the_identities_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a head a send has not landed counts, at its own write time, and the
    authority's id wins; another hand's delete there counts no write. The heads are read
    under both names, so a labelled write's head in the derived shadow counts under the
    shadow's name, and the tombstone it left under the namespace's name says it is a
    move's. A promoted head names no id: its own is no memory row's."""
    seen = datetime(2026, 12, 1, tzinfo=UTC)
    later = datetime(2026, 12, 2, 8, 30)  # naive, as Postgres answers a timestamp
    person = (ORG, "team", *PERSON, "note:b")

    async def identities_at(org: str, ns: str, keys: list[str]) -> dict:
        return {person: store.Held(seen, "m-ch", False)}

    async def pg_heads(org: str, ns: str, keys: list[str]) -> list:
        if ns == shadow_of("team"):  # a labelled write's head, not landed in ClickHouse
            return [("agent-y", "-", "-", "note:a", later, "m-y", False)]
        # agent-y's head here is the tombstone that write left, agent-x's another's delete.
        return [
            (*PERSON, "note:b", later, "m-pg", False),
            ("agent-x", "-", "-", "note:a", None, "m-a", False),
            ("agent-y", "-", "-", "note:a", None, "m-y", True),
        ]

    async def promoted_heads(org: str, ns: str, keys: list[str]) -> dict:
        return {"note:s": app.pg_shared.PromotedHead("s-1", later)}

    monkeypatch.setattr(app.store, "identities_at", identities_at)
    monkeypatch.setattr(app.pg_memory, "identities_at_keys", pg_heads)
    monkeypatch.setattr(app.pg_shared, "promoted_heads", promoted_heads)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    found = await app.derived_identities(ORG, "team", ["note:a", "note:b", "note:s"])
    aware = later.replace(tzinfo=UTC)
    assert found == {
        person: store.Held(aware, "m-pg", False),
        (ORG, "team", "agent-x", "-", "-", "note:a"): store.Held(UNIX_EPOCH, "m-a", False),
        (ORG, shadow_of("team"), "agent-y", "-", "-", "note:a"): store.Held(aware, "m-y", False),
        (ORG, "team", "agent-y", "-", "-", "note:a"): store.Held(UNIX_EPOCH, "m-y", True),
        (ORG, "team", *store.SHARED, "note:s"): store.Held(aware, "", False),
    }


async def test_the_extractors_statements_bind_its_identity_and_decision_records() -> None:
    ch = RecordingCH().on("memory_record_versions", [])
    await store.record_ids(ORG, "team", ["k"], ch=ch)
    await store.record_ids(ORG, "team", ["k"], identity=PERSON, derived=True, ch=ch)
    mine, theirs = ch.calls
    assert "schema_name = 'decision'" in mine.sql and "schema_name" not in theirs.sql
    assert (mine.params["agent"], mine.params["user"], mine.params["session"]) == store.EXTRACTOR
    assert (theirs.params["agent"], theirs.params["user"], theirs.params["session"]) == PERSON
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k"], {"k": {"m1"}}, ["r1"], ch=ch)
    deletes = [s.sql for s in ch.statements(kind="execute")]
    assert all("schema_name = 'decision'" in s for s in deletes if "loom.memory_records " in s)


async def test_a_long_values_chunks_go_by_their_set_session_alone() -> None:
    """A long value's chunks carry its `memory.set` session: the delete binds that session
    with the parent key, so a conversation's chunks naming the key as their parent stay."""
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k2", "k1"], {}, [], identity=PERSON, ch=ch)
    (chunks,) = ch.statements("loom.memory_chunks", kind="execute")
    assert "session_id IN {sessions:Array(String)}" in chunks.sql
    assert "parent_memory_key IN {user_keys:Array(String)}" in chunks.sql
    assert chunks.params["sessions"] == ["memory.set:k1", "memory.set:k2"]
    assert chunks.params["user_keys"] == ["k1", "k2"]
    assert (chunks.params["agent"], chunks.params["user"]) == PERSON[:2]


async def test_a_kept_row_keeps_what_serves_its_writer_at_the_key(
    census_guard: Callable[[Any], None],
) -> None:
    """Same agent and user, key k in two sessions, only one purged: the statements that
    name no session (a long value's chunks, the reinforcement and entity vector rows)
    leave k, and those bound to the session still take it. A kept row of the same agent
    and session under another user keeps the transcript chunk links and procedure runs at
    its key j."""
    kept = [("agent-x", "u1", "-", "k"), ("agent-x", "u2", "s1", "j")]
    ch = RecordingCH()
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_rows(ORG, "team", ["k", "j"], {}, [], identity=PERSON, kept=kept, ch=ch)
        await store.delete_after_graph(
            ORG, "team", ["k", "j"], {}, identity=PERSON, kept=kept, ch=ch
        )
        await store.delete_derived(
            ORG, "team", ["k", "j"], identity=PERSON, kept=kept, side_kept=kept, ch=ch
        )
    sent = {s.sql.split()[2]: s.params for s in ch.statements(kind="execute")}
    for table in (
        "loom.memory_chunks",
        "loom.memory_reinforcement",
        "loom.memory_folds",
        "loom.entity_vectors",
    ):
        assert sent[table]["user_keys"] == ["j"], table
    assert sent["loom.memory_chunks"]["sessions"] == ["memory.set:j"]
    for table in ("loom.memory_chunk_sources", "loom.procedure_runs"):
        assert sent[table]["session_keys"] == ["k"], table
    for table in ("loom.memory_doc_stats", "loom.decision_proposals"):
        assert sent[table]["keys"] == ["j", "k"], table
    assert sent["loom.memory_user_corrections"]["own_keys"] == ["j", "k"]


async def test_a_decision_purge_deletes_only_the_pending_rederivation_rows() -> None:
    """Fails when a decision purge deletes a re-derivation row that ended: its removal's
    counts, read from those rows onto each later version's audit row, would drop the
    versions of a decision it purged whole. Fails too when it leaves a pending row, which
    would mark a later decision under the key as being stated again."""
    ch = RecordingCH()
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_after_graph(ORG, "team", ["k"], {}, ch=ch)
    (stmt,) = [s for s in ch.statements(kind="execute") if "loom.decision_rederivations" in s.sql]
    assert "memory_key IN {keys:Array(String)}" in stmt.sql
    assert stmt.sql.split(" SETTINGS ")[0].endswith("AND state = 'pending'")
    assert stmt.params["keys"] == ["k"]


async def test_a_statement_every_key_of_which_is_kept_is_not_sent() -> None:
    kept = [("agent-x", "u1", "-", "k"), ("agent-x", "u2", "s1", "k")]
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k"], {}, [], identity=PERSON, kept=kept, ch=ch)
    await store.delete_after_graph(ORG, "team", ["k"], {}, identity=PERSON, kept=kept, ch=ch)
    sent = await store.delete_derived(
        ORG, "team", ["k"], identity=PERSON, kept=kept, side_kept=kept, ch=ch
    )
    tables = {s.sql.split()[2] for s in ch.statements(kind="execute")}
    assert not tables & {
        "loom.memory_chunks",
        "loom.memory_reinforcement",
        "loom.memory_folds",
        "loom.entity_vectors",
        "loom.memory_chunk_sources",
        "loom.procedure_runs",
    }
    assert sent == 1 and "loom.memory_user_corrections" in tables


async def test_a_row_kept_under_the_other_name_with_the_identity_keeps_its_corrections() -> None:
    """A labelled write stores a row in the derived shadow under its identity, so the
    same identity may hold a row at a key under each name, and the corrections its writes
    recorded under the namespace's name are one set. Fails when a purge of the row under
    one name deletes the corrections of the row kept under the other."""
    kept = [(*PERSON, "k")]
    ch = RecordingCH()
    sent = await store.delete_derived(
        ORG, "team", ["k", "j"], identity=PERSON, kept=kept, side_kept=kept, ch=ch
    )
    by_table = {s.sql.split()[2]: s for s in ch.statements(kind="execute")}
    corrections = by_table["loom.memory_user_corrections"]
    assert "memory_key IN {own_keys:Array(String)}" in corrections.sql
    assert corrections.params["own_keys"] == ["j"]
    assert sent == 3


async def test_a_shadow_rows_links_go_there_and_its_runs_and_corrections_under_the_name() -> None:
    """Under the shadow's name: the transcript chunk links bind it and leave a key a row
    kept there shares, and the procedure runs and corrections bind the namespace's name
    and leave a key a row kept under either name shares."""
    shadow = shadow_of("team")
    ch = RecordingCH()
    kept = [("agent-x", "u2", "s1", "j")]
    side = [*kept, ("agent-x", "u3", "s1", "k"), (*PERSON, "k")]
    sent = await store.delete_derived(
        ORG, shadow, ["k", "j"], identity=PERSON, kept=kept, side_kept=side, ch=ch
    )
    by_table = {s.sql.split()[2]: s.params for s in ch.statements(kind="execute")}
    assert sent == 2 and sorted(by_table) == [
        "loom.memory_chunk_sources",
        "loom.memory_user_corrections",
    ]
    links = by_table["loom.memory_chunk_sources"]
    assert (links["ns"], links["session_keys"]) == (shadow, ["k"])
    corrections = by_table["loom.memory_user_corrections"]
    assert (corrections["ns"], corrections["own_keys"]) == ("team", ["j"])


async def test_identities_at_reads_every_writer_its_history_and_the_promoted_rows() -> None:
    """The history counts, so a row whose head a purge deleted is found again; a row's
    write time leaves out another hand's delete, and a promoted row's is its promotion's.
    Both names of the namespace are read in the one statement, a row a labelled write
    stored in the derived shadow is answered under the shadow's name, and the move's
    tombstone it left under the namespace's name is answered as one."""
    at = datetime(2026, 12, 1, 9)
    ch = RecordingCH().on(
        "SELECT namespace, agent",
        [
            {
                "namespace": shadow_of("team"),
                "agent": "agent-y",
                "user_id": "u1",
                "session_id": "s1",
                "memory_key": "k",
                "written_at": at,
                "memory_id": "m-2",
                "moved": 0,
            },
            {
                "namespace": "team",
                "agent": "agent-x",
                "user_id": "u1",
                "session_id": "s1",
                "memory_key": "k",
                "written_at": at,
                "memory_id": "m-1",
                "moved": 1,
            },
            {
                "namespace": "team",
                "agent": store.SHARED[0],
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k",
                "written_at": at,
                "memory_id": "",
                "moved": 0,
            },
        ],
    )
    found = await store.identities_at(ORG, "team", ["k", "k"], ch=ch)
    aware = at.replace(tzinfo=UTC)
    assert found == {
        (ORG, shadow_of("team"), "agent-y", "u1", "s1", "k"): store.Held(aware, "m-2", False),
        (ORG, "team", *PERSON, "k"): store.Held(aware, "m-1", True),
        (ORG, "team", *store.SHARED, "k"): store.Held(aware, "", False),
    }
    (read,) = ch.calls
    for table in ("loom.memory", "loom.memory_versions", "loom.shared", "loom.shared_versions"):
        assert f"FROM {table} WHERE" in read.sql
    assert "FINAL" not in read.sql
    assert "tombstoned_at IS NULL OR startsWith(source_trace, {cascaded:String})" in read.sql
    # Whether the newest version under a name is the tombstone a move left there.
    moved = "argMax(tombstoned_at IS NOT NULL AND source_trace = {moved:String}, version)"
    assert moved in read.sql
    # A promotion writes under the namespace's name alone.
    assert "FROM loom.shared WHERE org = {org:String} AND namespace = {ns:String}" in read.sql
    assert read.params == {
        "org": ORG,
        "ns": "team",
        "names": ["team", shadow_of("team")],
        "shared": store.SHARED[0],
        "cascaded": "decision_cascade:privacy:",
        "moved": "superseded:label",
        "keys": ["k"],
    }


async def test_the_derived_tables_go_by_the_rows_identity(
    census_guard: Callable[[Any], None],
) -> None:
    """A person's row takes its transcript chunk links, procedure runs and corrections,
    the promoted row its copies: each bound to the group's identity."""
    for identity, tables in (
        (
            PERSON,
            ["loom.memory_chunk_sources", "loom.procedure_runs", "loom.memory_user_corrections"],
        ),
        (store.SHARED, ["loom.shared", "loom.shared_versions"]),
    ):
        ch = RecordingCH()
        census_guard(ch)
        with governance_journal.not_journalled("decision.purge"):
            sent = await store.delete_derived(
                ORG, "team", ["k"], identity=identity, kept=(), side_kept=(), ch=ch
            )
        deletes = ch.statements(kind="execute")
        assert sent == len(deletes) == len(tables)
        assert [s.sql.split()[2] for s in deletes] == tables
        assert all(
            (s.params["agent"], s.params["user"], s.params["session"]) == identity for s in deletes
        )


async def test_a_purged_procedures_runs_go_by_its_agent_and_session() -> None:
    """A run names the agent and session that reported it and no user: the purged row's
    runs go by those and its keys, at each key no kept row holds under both."""
    kept = [("agent-x", "u2", "s1", "j"), ("agent-y", "u1", "s1", "k")]
    ch = RecordingCH()
    await store.delete_derived(
        ORG, "team", ["k", "j"], identity=PERSON, kept=kept, side_kept=kept, ch=ch
    )
    (runs,) = ch.statements("loom.procedure_runs", kind="execute")
    assert (
        "agent = {agent:String} AND session_id = {session:String}"
        " AND memory_key IN {session_keys:Array(String)}"
    ) in runs.sql
    assert "user_id" not in runs.sql and "lightweight_deletes_sync = 2" in runs.sql
    assert (runs.params["agent"], runs.params["session"]) == (PERSON[0], PERSON[2])
    assert runs.params["session_keys"] == ["k"]


async def test_the_tables_that_name_no_writer_go_once_for_the_keys_taken_whole(
    census_guard: Callable[[Any], None],
) -> None:
    """The cached answers and precedents citing a purged row's key, the key's procedure
    runs and learning candidates, and every version of a suggestion at a whole key or of a
    purged row at another key, with its rejections, by fingerprint: one scan of the
    namespace's suggestions each."""
    ch = (
        RecordingCH()
        .on("memory_key IN {keys:Array(String)} OR", [{"fingerprint": b"f" * 64}])
        .on("IN {rows:Array(Tuple(", [{"fingerprint": b"g" * 64}])
    )
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        sent = await store.delete_key_derived(
            ORG, "team", ["k"], [(*PERSON, "kept")], cited=["kept", "k"], ch=ch
        )
    deletes = ch.statements(kind="execute")
    assert sent == len(deletes) == 6
    assert [s.sql.split()[2] for s in deletes] == [
        "loom.code_answers",
        "loom.memory_ask_precedents",
        "loom.procedure_runs",
        "loom.learnings_queue",
        "loom.memory_suggestions",
        "loom.memory_suggestion_rejections",
    ]
    assert all(s.params["keys"] == ["k", "kept"] for s in deletes[:2])
    assert "hasAny(arrayConcat(window_keys, cited_keys), {keys:Array(String)})" in deletes[1].sql
    assert all(s.params["keys"] == ["k"] for s in deletes[2:4])
    assert all(s.params["prints"] == ["f" * 64, "g" * 64] for s in deletes[4:])
    at_keys, of_rows = ch.statements(kind="query_all")
    assert "target_key IN {keys:Array(String)}" in at_keys.sql and "FINAL" not in at_keys.sql
    assert of_rows.params["rows"] == [(*PERSON, "kept")] and "FINAL" not in of_rows.sql


async def test_keys_taken_whole_wider_than_one_field_go_a_part_at_a_time() -> None:
    """A call may take thousands of keys whole: each statement binds a part of them that
    fits one form field, and together the parts bind every key once."""
    keys = [f"note:{i:06d}-{'x' * 40}" for i in range(3000)]
    assert not ch_params.fits(keys)
    ch = RecordingCH().on("SELECT DISTINCT fingerprint", [])
    sent = await store.delete_key_derived(ORG, "team", keys, [], cited=[], ch=ch)
    deletes = ch.statements(kind="execute")
    tables = ("loom.procedure_runs", "loom.learnings_queue")
    assert sent == len(deletes) > len(tables)
    for table in tables:
        bound = [s.params["keys"] for s in deletes if s.sql.split()[2] == table]
        assert all(ch_params.fits(part) for part in bound), table
        assert [k for part in bound for k in part] == sorted(keys), table


async def test_no_key_taken_whole_and_no_suggestion_found_deletes_none() -> None:
    ch = RecordingCH().on("IN {rows:Array(Tuple(", [])
    assert await store.delete_key_derived(ORG, "team", [], [(*PERSON, "k")], cited=[], ch=ch) == 0
    assert not ch.statements(kind="execute")
    assert len(ch.statements(kind="query_all")) == 1


async def test_the_shared_identitys_residue_counts_the_promoted_copies() -> None:
    ch = RecordingCH().on("FROM loom.shared WHERE", [{"memory_key": "k", "n": 1}]).on("", [])
    left = await store.residue(ORG, "team", ["k"], {}, identity=store.SHARED, ch=ch)
    assert left == {"k": 1}
    assert len(ch.statements("FROM loom.shared")) == 2


_ROW_COLUMNS = ("agent", "user_id", "session_id", "memory_key")


def _history_of(held: set[tuple[str, ...]]) -> Callable[[str, dict[str, Any]], list[Any]]:
    """The history read: the rows it binds that still hold a version."""
    return lambda sql, params: [
        dict(zip(_ROW_COLUMNS, r, strict=True)) for r in params["rows"] if r in held
    ]


async def test_one_mutation_a_table_takes_what_it_holds_of_every_writers_rows() -> None:
    """The entity rows go by the ids a table holds, the history by identity and key, one
    statement a table for the rows of every writer. A row whose id an entity table holds
    keeps its history, a row with no version left takes none, and a table running a
    mutation takes none."""
    a = ("agent-x", "-", "-", "note:a")
    b = (*PERSON, "note:b")
    c = (*store.EXTRACTOR, "decision:e")
    d = ("agent-y", "u2", "s2", "note:d")
    e = ("agent-z", "-", "-", "note:e")
    rows = {a: {"m-a"}, b: {"m-b"}, c: set(), d: {"m-d"}, e: {"m-e"}}
    ch = (
        RecordingCH()
        .on("system.mutations", [{"table": "entity_triple_rows", "n": 1}])
        .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
        .on("FROM loom.entity_triple_rows", [{"id": "m-b"}])
        .on("FROM loom.memory_versions", _history_of({c, d}))
    )
    sent = await store.send_mutations(ORG, "team", rows, ch=ch)
    assert sent == ["entity_edge_rows", "memory_versions"]
    (history_read,) = ch.statements("FROM loom.memory_versions", kind="query_all")
    assert history_read.params["rows"] == sorted([c, d, e])
    edges, history = ch.statements(kind="execute")
    assert edges.sql.startswith("ALTER TABLE loom.entity_edge_rows DELETE")
    assert edges.params["ids"] == ["m-a"]
    assert history.sql.startswith("ALTER TABLE loom.memory_versions DELETE")
    assert "(agent, user_id, session_id, memory_key) IN {rows:" in history.sql
    assert history.params["rows"] == sorted([c, d])


async def test_a_tagged_call_s_mutations_carry_the_tag_in_their_predicate() -> None:
    """The tag rides each statement's predicate as a tautology, which `system.mutations`
    keeps in the command for the caller to find its own; an untagged call binds none."""
    rows = {("agent-x", "-", "-", "note:a"): {"m-a"}, ("agent-y", "-", "-", "note:b"): set()}
    for tag in ("erasure:e1:step", ""):
        ch = (
            RecordingCH()
            .on("system.mutations", [])
            .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
            .on("FROM loom.entity_triple_rows", [])
            .on("FROM loom.memory_versions", _history_of(set(rows)))
        )
        sent = await store.send_mutations(ORG, "team", rows, tag=tag, ch=ch)
        assert sent == ["entity_edge_rows", "memory_versions"]
        for statement in ch.statements(kind="execute"):
            carried = statement.sql.endswith(" AND ({tag:String} = {tag:String})")
            assert carried is bool(tag)
            assert statement.params.get("tag") == (tag or None)


async def test_rows_wider_than_one_field_take_one_mutation_a_call() -> None:
    """A table takes one statement a call, binding the part of its list one form field
    holds: the rest is still held, and a later call sends it."""
    rows = {("agent-x", "u1", f"s{i:05d}", f"note:{i:05d}-{'x' * 40}"): set() for i in range(2000)}
    held = set(rows)
    ch = RecordingCH().on("system.mutations", []).on("FROM loom.memory_versions", _history_of(held))
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["memory_versions"]
    (first,) = ch.statements(kind="execute")
    part = first.params["rows"]
    assert part == ch_params.fitting(sorted(rows)) and len(part) < len(rows)
    held.difference_update(part)  # that mutation finished
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["memory_versions"]
    later = ch.statements(kind="execute")[1]
    assert later.params["rows"] == ch_params.fitting(sorted(held))


async def test_a_running_history_mutation_skips_the_reads_that_would_send_it() -> None:
    """While the history runs a mutation it takes none, so it is not read, and an entity
    table running one is not read either: no history waits on what it holds."""
    rows = {(*PERSON, "note:a"): {"m-a"}}
    running = [{"table": "memory_versions", "n": 1}, {"table": "entity_triple_rows", "n": 1}]
    ch = (
        RecordingCH()
        .on("system.mutations", running)
        .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
    )
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["entity_edge_rows"]
    reads = [s.sql for s in ch.statements(kind="query_all")]
    assert not [sql for sql in reads if "loom.memory_versions" in sql]
    assert not [sql for sql in reads if "loom.entity_triple_rows" in sql]


async def test_rows_with_nothing_left_take_no_mutation() -> None:
    ch = RecordingCH().on("system.mutations", []).on("", [])
    rows = {(*PERSON, "note:a"): {"m-a"}}
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == []
    assert not ch.statements(kind="execute")

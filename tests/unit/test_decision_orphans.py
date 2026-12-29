"""Orphaned decisions (`server.memory.app.decision_orphans`): whether a decision cascade
runs to finish a purge, the worklist entry a collection gets, the purge's dry run, its
confirmation and its refusals, and the mark it leaves on each decision's edges, a privacy
cause kept; then the cascade's side, over the fakes of
tests/unit/test_decision_cascade_versions.py: a marked key's verdict before any author
read, under the privacy cause behind it, its delete taking the whole key, never the version
plan, and phase 1 writing no edge that already carries the mark."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import PreconditionFailedError
from server.memory.api.models_decision import DecisionPurgeOrphanedInput
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.app import decision_orphans as orphans
from server.memory.app.decision_cascade_acts import verdict_of
from server.memory.domain.lineage import ORPHANED_CAUSE, Verdict
from server.memory.domain.worklist import DECISION_ORPHANED, KINDS, Caller
from server.settings import settings
from server.workers import registry
from tests.unit.test_decision_cascade_versions import KEY as CASCADE_KEY
from tests.unit.test_decision_cascade_versions import MID as CASCADE_MID
from tests.unit.test_decision_cascade_versions import T0
from tests.unit.test_decision_cascade_versions import _batch as _cascade_batch
from tests.unit.test_decision_cascade_versions import _edge as _cascade_edge
from tests.unit.test_decision_cascade_versions import _head as _cascade_head

ORG, COLLECTION, MIRROR = "acme", "eng", "acl-000000000000000000000001"
OLDEST = datetime(2026, 12, 1, 9)


@pytest.mark.parametrize(
    ("enabled", "storage", "workers", "running", "want"),
    [
        # The setting off refuses everywhere.
        (False, "clickhouse", "on", True, False),
        (False, "chdb", "on", True, False),
        # A server's serving replica runs no workers; a workers pod runs the cascade.
        (True, "clickhouse", "off", False, True),
        # Under chDB this process is the only one that could run it.
        (True, "chdb", "off", True, False),
        (True, "chdb", "on", True, True),
        (True, "chdb", "on", False, False),
    ],
)
def test_cascade_runs(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    storage: str,
    workers: str,
    running: bool,
    want: bool,
) -> None:
    """Fails when a purge is offered where no cascade would finish it, or refused on a
    serving replica of a server whose workers pod runs the cascade."""
    monkeypatch.setattr(settings, "decision_cascade_enabled", enabled)
    monkeypatch.setattr(settings, "storage", storage)
    monkeypatch.setattr(settings, "background_workers", workers)
    monkeypatch.setattr(settings, "deployment", True)
    names = ["decision_cascade"] if running else []
    monkeypatch.setattr(registry, "enabled_worker_names", lambda: names)
    assert orphans.cascade_runs() is want


def test_the_kind_settles_by_the_purge_for_admins() -> None:
    """Fails when the kind is listed or settled below a collection's admin, or counts a
    row of its own."""
    (kind,) = [k for k in KINDS if k.kind == DECISION_ORPHANED]
    assert (kind.settle_op, kind.settle_role, kind.listing_role, kind.row) == (
        "decision.purge_orphaned",
        "admin",
        "admin",
        False,
    )


def _counted(monkeypatch: pytest.MonkeyPatch, n: int, mirror: str = MIRROR) -> list[int]:
    """Answer the store's count with `n` orphaned decisions; the limits it was asked, 0 for
    a read of whether any is orphaned."""
    asked: list[int] = []

    async def item_mirror(org: str, collection: str) -> str:
        return mirror

    async def count(org: str, at: str, limit: int, **_: Any) -> tuple[int, datetime | None]:
        asked.append(limit)
        return min(n, limit), OLDEST if n else None

    async def exists(org: str, at: str, **_: Any) -> bool:
        asked.append(0)
        return n > 0

    monkeypatch.setattr(orphans.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(orphans.store, "count", count)
    monkeypatch.setattr(orphans.store, "exists", exists)
    return asked


@pytest.mark.asyncio
async def test_one_entry_per_collection_with_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the kind's total counts the decisions rather than the collection's one
    entry, or the entry names a decision."""
    asked = _counted(monkeypatch, 11)
    total, capped, entries = await orphans.orphaned_waiting(
        ORG, COLLECTION, 1, Caller("admin", "ana")
    )
    assert (total, capped, asked) == (1, False, [orphans.ORPHANS_MAX + 1])
    (entry,) = entries
    assert (entry.kind, entry.target_kind, entry.target_key, entry.agent, entry.ref) == (
        DECISION_ORPHANED,
        "memory",
        "",
        "-",
        "",
    )
    assert (entry.state, entry.label, entry.open_count, entry.waiting_since) == (
        "open",
        "Orphaned decisions",
        11,
        OLDEST,
    )
    # A count-only read gets the total and no entry, from a read of whether any is
    # orphaned, never the capped count.
    asked.clear()
    assert await orphans.orphaned_waiting(ORG, COLLECTION, 0, Caller("admin", "ana")) == (
        1,
        False,
        [],
    )
    assert asked == [0]
    _counted(monkeypatch, 0)
    assert await orphans.orphaned_waiting(ORG, COLLECTION, 0, Caller("admin", "ana")) == (
        0,
        False,
        [],
    )


@pytest.mark.asyncio
async def test_past_the_cap_the_entry_is_a_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a count past the cap is not a floor on a capped entry, or caps the kind."""
    _counted(monkeypatch, orphans.ORPHANS_MAX + 5)
    total, capped, (entry,) = await orphans.orphaned_waiting(
        ORG, COLLECTION, 10, Caller("admin", "ana")
    )
    assert (total, capped) == (1, False)
    assert (entry.state, entry.open_count) == ("capped", orphans.ORPHANS_MAX)


@pytest.mark.asyncio
async def test_no_entry_without_orphans_or_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a collection with none, or with no mirror read through its items, gets
    an entry."""
    _counted(monkeypatch, 0)
    assert await orphans.orphaned_waiting(ORG, COLLECTION, 10, Caller("admin", "a")) == (
        0,
        False,
        [],
    )
    asked = _counted(monkeypatch, 3, mirror="")
    assert await orphans.orphaned_waiting(ORG, COLLECTION, 10, Caller("admin", "a")) == (
        0,
        False,
        [],
    )
    assert asked == []


@pytest.mark.asyncio
async def test_whether_any_is_orphaned_neither_sorts_nor_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of whether a collection holds an orphaned decision sorts or
    counts them, or reads a collection with no mirror read through its items."""
    from server.memory.store import decision_orphans as store

    class _CH:
        def __init__(self, row: dict[str, Any] | None) -> None:
            self.row, self.sql, self.params = row, [], {}

        async def query_one(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            self.sql.append(sql)
            self.params = dict(params or {})
            return self.row

    for row, want in ((None, False), ({"found": 1}, True)):
        ch = _CH(row)
        assert await store.exists(ORG, MIRROR, ch=ch) is want  # type: ignore[arg-type]
        [sql] = ch.sql
        assert sql.rstrip().endswith("LIMIT 1") and "ORDER BY" not in sql
        assert ch.params["mirror"] == MIRROR and "limit" not in ch.params
    asked = _counted(monkeypatch, 3, mirror="")
    assert await orphans.any_orphaned(ORG, COLLECTION) is False and asked == []


def test_the_predicate_reads_no_edge_address_or_source() -> None:
    """Fails when the orphaned predicate reads where an edge points: a decision whose
    source was removed, or whose edges carry a collection copy's address, is then orphaned
    by its record alone, as any other, and an admin's count reads no source. Of the edges
    it reads only the purge's mark."""
    import re

    from server.memory.store import decision_orphans as store

    sql = store._ORPHANED
    for column in ("source_uri", "doc_namespace", "section", "source_name", "doc_user_id"):
        assert re.search(rf"\b{column}\b", sql) is None, column
    (edges,) = re.findall(r"FROM loom\.decision_sources FINAL(.*?)\)", sql, re.DOTALL)
    assert re.findall(r"\b(state|cause)\b", edges) == ["state", "cause"]


@pytest.mark.asyncio
async def test_the_mark_reads_its_keys_again_under_the_predicate_that_listed_them() -> None:
    """Fails when the purge's read of its keys before the mark tests them by another rule
    than the one that counted them, or under the caller's label scope: a key it drops is
    never marked and the count never falls, and a key it keeps that is no longer orphaned
    (no scope, relisted, marked) is deleted. Each of the predicate's three reads takes the
    keys, so none reads the whole mirror; no key, no read."""
    from server.memory.store import decision_orphans as store

    class _CH:
        def __init__(self) -> None:
            self.sql: list[str] = []
            self.params: dict[str, Any] = {}

        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            self.sql.append(sql)
            self.params = dict(params or {})
            return [{"memory_key": "k1"}]

    ch = _CH()
    assert await store.still_orphaned(ORG, MIRROR, [], ch=ch) == [] and ch.sql == []  # type: ignore[arg-type]
    assert await store.still_orphaned(ORG, MIRROR, ("k1", "k2"), ch=ch) == ["k1"]  # type: ignore[arg-type]
    [sql] = ch.sql
    keyed = " AND memory_key IN {keys:Array(String)}"
    assert sql.count(keyed) == 3 and sql.replace(keyed, "") == store._ORPHANED
    assert ch.params["keys"] == ["k1", "k2"] and ch.params["mirror"] == MIRROR


@pytest.mark.asyncio
async def test_the_read_before_the_mark_binds_a_confirmed_set_a_field_at_a_time() -> None:
    """Fails when the read before the mark binds every key of a confirmed set in one
    parameter: past one form field ClickHouse refuses it ("Field value too long"), so a set
    of a few thousand orphaned decisions could never be purged. Each slice fits one field,
    every key is asked once, in order, and the keys each slice answers are kept."""
    from server.core.ch_params import FIELD_BYTES, rendered_width
    from server.memory.store import decision_orphans as store

    class _CH:
        def __init__(self) -> None:
            self.slices: list[list[str]] = []

        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            keys = (params or {})["keys"]
            self.slices.append(keys)
            return [{"memory_key": k} for k in keys[::2]]

    keys = [f"decision:{i:016x}~{i:016x}" for i in range(orphans.ORPHANS_MAX)]
    ch = _CH()
    still = await store.still_orphaned(ORG, MIRROR, keys, ch=ch)  # type: ignore[arg-type]
    assert len(ch.slices) > 1
    assert all(2 + sum(map(rendered_width, s)) <= FIELD_BYTES for s in ch.slices)
    assert [k for s in ch.slices for k in s] == keys
    assert still == [k for s in ch.slices for k in s[::2]]


@dataclass
class _Purge:
    found: list[tuple[str, str]]
    marked: list[list[str]]


def _purge(
    monkeypatch: pytest.MonkeyPatch, found: list[tuple[str, str]], *, runs: bool = True
) -> _Purge:
    state = _Purge(found, [])

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR

    async def ids(org: str, mirror: str, limit: int, **_: Any) -> list[tuple[str, str]]:
        return sorted(state.found)[:limit]

    async def mark(org: str, mirror: str, keys: list[str]) -> int:
        state.marked.append(list(keys))
        return len(keys)

    monkeypatch.setattr(orphans, "cascade_runs", lambda: runs)
    monkeypatch.setattr(orphans.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(orphans.store, "ids", ids)
    monkeypatch.setattr(orphans, "mark", mark)
    return state


def _found(n: int) -> list[tuple[str, str]]:
    return [(f"00000000-0000-0000-0000-{i:012d}", f"decision:{i:032x}~{i:016x}") for i in range(n)]


@pytest.mark.asyncio
async def test_the_dry_run_counts_and_hashes_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call without a hash marks anything, or its hash is not the sorted ids'."""
    state = _purge(monkeypatch, _found(3))
    out = await orphans.handle_decision_purge_orphaned(
        DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION)
    )
    assert (out.count, out.capped, out.queued, state.marked) == (3, False, 0, [])
    assert out.preview_sha256 == orphans.preview_sha256([i for i, _ in _found(3)])


@pytest.mark.asyncio
async def test_the_confirmed_purge_marks_the_hashed_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call with the dry run's hash does not mark that set, or a stale hash is
    not refused `preview_changed` before anything is marked."""
    state = _purge(monkeypatch, _found(3))
    sha = orphans.preview_sha256([i for i, _ in _found(3)])
    with pytest.raises(PreconditionFailedError) as refused:
        await orphans.handle_decision_purge_orphaned(
            DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION, preview_sha256="0" * 64)
        )
    assert refused.value.extra["reason"] == "preview_changed"
    assert state.marked == []
    out = await orphans.handle_decision_purge_orphaned(
        DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION, preview_sha256=sha)
    )
    assert (out.count, out.queued) == (3, 3)
    assert state.marked == [[k for _, k in _found(3)]]


@pytest.mark.asyncio
async def test_past_the_cap_a_purge_takes_the_first_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a purge past the cap takes more than the first `ORPHANS_MAX` by memory id,
    or does not say it was capped."""
    monkeypatch.setattr(orphans, "ORPHANS_MAX", 2)
    state = _purge(monkeypatch, _found(3))
    dry = await orphans.handle_decision_purge_orphaned(
        DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION)
    )
    assert (dry.count, dry.capped) == (2, True)
    out = await orphans.handle_decision_purge_orphaned(
        DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION, preview_sha256=dry.preview_sha256)
    )
    assert state.marked == [[k for _, k in _found(2)]] and out.queued == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", ["", "0" * 64])
async def test_cascade_off_refuses_before_any_read(
    monkeypatch: pytest.MonkeyPatch, sha: str
) -> None:
    """Fails when a deployment that runs no cascade counts, hashes or marks anything."""
    state = _purge(monkeypatch, _found(3), runs=False)

    async def unread(*_: object, **__: object) -> None:
        raise AssertionError("read before the cascade check")

    monkeypatch.setattr(orphans.store, "ids", unread)
    with pytest.raises(PreconditionFailedError) as refused:
        await orphans.handle_decision_purge_orphaned(
            DecisionPurgeOrphanedInput(org=ORG, namespace=COLLECTION, preview_sha256=sha)
        )
    assert refused.value.extra["reason"] == "cascade_off"
    assert state.marked == []


@dataclass
class _Edge:
    key: tuple[str, ...]
    state: str
    cause: str


def _governed(monkeypatch: pytest.MonkeyPatch, items: dict[str, str] | None = None) -> None:
    """Each key the mark is given is still orphaned, but one `items` names a governing
    item for."""

    async def still_orphaned(org: str, mirror: str, keys: list[str], **_: Any) -> list[str]:
        return [k for k in keys if not (items or {}).get(k)]

    monkeypatch.setattr(orphans.store, "still_orphaned", still_orphaned)


@pytest.mark.asyncio
async def test_mark_writes_each_unmarked_edge_and_counts_marked_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mark rewrites a deleted or already marked edge, keeps the text,
    touches no write mark, or counts a key none of whose edges carries the mark."""
    live, deleted = _Edge(("k1",), "live", ""), _Edge(("k1",), "deleted", "")
    raced = _Edge(("k2",), "retired", "")
    written: list[tuple[list[_Edge], dict[str, Any]]] = []
    touched: list[tuple[str, str, str]] = []
    reads = iter(
        [
            {"k1": [live, deleted], "k2": [raced]},
            # k2's edge was rewritten between the read and the write.
            {"k1": [_Edge(("k1",), "retired", ORPHANED_CAUSE), deleted], "k2": [raced]},
        ]
    )

    async def edges_of_decisions(org: str, keys: list[tuple[str, ...]]) -> dict[str, Any]:
        return next(reads)

    async def set_edge_state(edges: list[_Edge], **kw: Any) -> None:
        written.append((edges, kw))

    monkeypatch.setattr(orphans.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(orphans.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(orphans.namespace_write_marks, "touch", lambda *a: touched.append(tuple(a)))
    _governed(monkeypatch)
    assert await orphans.mark(ORG, MIRROR, ["k1", "k2"]) == 1
    ((edges, kw),) = written
    assert edges == [live, raced]
    assert kw == {"state": "retired", "cause": ORPHANED_CAUSE, "scrub_text": True}
    assert touched == [(ORG, MIRROR, "memory")]


@pytest.mark.parametrize(
    ("edges", "want"),
    [
        # A privacy cause stays where another edge takes the mark.
        ([("live", ""), ("retired", "erasure"), ("kept", "rolling_expired")], [0]),
        # Every edge carries one: the first kept edge takes it, the erasure stamp stays.
        ([("kept", "erasure"), ("retired", "retention"), ("kept", "source_removed")], [0]),
        # Privacy marks alone, which select the decision already: none is written.
        ([("live", "retention"), ("refused", "erasure")], []),
        # A key marked before: the rest of its edges with no privacy cause.
        ([("retired", ORPHANED_CAUSE), ("kept", ""), ("kept", "source_removed")], [1]),
        ([("retired", ORPHANED_CAUSE), ("kept", "source_removed")], []),
    ],
)
@pytest.mark.asyncio
async def test_the_mark_keeps_each_privacy_cause_the_cascade_deletes_under(
    monkeypatch: pytest.MonkeyPatch, edges: list[tuple[str, str]], want: list[int]
) -> None:
    """Fails when the purge's mark overwrites an edge's privacy cause another edge could
    carry the mark for, so the cascade would delete the decision under `orphaned`: no
    derived purge for a provider's terms, no edge deleted for an erasure; or when a
    decision every edge of which carries one is left with no mark while it has a kept
    edge, so its purge could never be confirmed."""
    held = [_Edge(("k1",), state, cause) for state, cause in edges]
    written: list[list[_Edge]] = []

    async def edges_of_decisions(org: str, keys: list[tuple[str, ...]]) -> dict[str, Any]:
        return {"k1": held}

    async def set_edge_state(edges: list[_Edge], **kw: Any) -> None:
        written.append(edges)

    monkeypatch.setattr(orphans.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(orphans.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(orphans.namespace_write_marks, "touch", lambda *a: None)
    _governed(monkeypatch)
    await orphans.mark(ORG, MIRROR, ["k1"])
    assert written == [[held[i] for i in want]]


@pytest.mark.asyncio
async def test_a_key_relisted_since_the_dry_run_is_left_unmarked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the purge marks a decision a presenter listed again between the read of
    the set and the mark, whose active record names its item again: the cascade deletes a
    marked key whatever its head, so a decision its item's list reads would go."""
    held = {k: [_Edge((MIRROR, "decision-mining", "-", "-", k), "live", "")] for k in ("k1", "k2")}
    asked: list[list[str]] = []
    written: list[list[_Edge]] = []
    touched: list[tuple[str, ...]] = []

    async def edges_of_decisions(org: str, keys: list[tuple[str, ...]]) -> dict[str, Any]:
        asked.append([k[-1] for k in keys])
        return {k[-1]: held[k[-1]] for k in keys}

    async def set_edge_state(edges: list[_Edge], **kw: Any) -> None:
        written.append(edges)

    monkeypatch.setattr(orphans.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(orphans.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(orphans.namespace_write_marks, "touch", lambda *a: touched.append(a))
    _governed(monkeypatch, {"k2": "chat://acme/general/1#s1"})
    await orphans.mark(ORG, MIRROR, ["k1", "k2"])
    assert asked == [["k1"], ["k1"]] and written == [held["k1"]]
    # Every key relisted: nothing is read past the records, written or touched.
    asked.clear()
    written.clear()
    touched.clear()
    _governed(monkeypatch, {"k1": "chat://acme/general/1#s1", "k2": "chat://acme/general/2#s1"})
    assert await orphans.mark(ORG, MIRROR, ["k1", "k2"]) == 0
    assert (asked, written, touched) == ([], [], [])


# --- the cascade's orphaned purge ---------------------------------------------------------

# Two documents, the first one's edge marked by the purge.
_MARKED = [
    _cascade_edge("a.md", "states", ("v1",), state="retired", cause=ORPHANED_CAUSE),
    _cascade_edge("m.md", "changes", ("v2",)),
]


@pytest.mark.parametrize(
    "head",
    [_cascade_head(), _cascade_head(tombstoned_at=T0), _cascade_head(status="rejected"), None],
)
def test_a_marked_key_is_deleted_whole_before_its_author_is_read(head: Any) -> None:
    """Fails when a key the purge marked, whatever its head, waits for its author's read,
    which a served head's frozen rule needs, or is judged by any rule but the delete."""
    batch = _cascade_batch(head, _MARKED, gone={})
    assert verdict_of(batch, CASCADE_KEY, {}, set(), T0) == (Verdict("delete", ORPHANED_CAUSE), "")


@pytest.mark.parametrize("cause", ["rolling_expired", "retention"])
def test_a_marked_key_a_privacy_removal_reached_is_deleted_under_its_cause(cause: str) -> None:
    """Fails when the purge's mark hides the removal of one of the key's documents: under
    `orphaned`, a provider's terms would leave the rows derived from the decision, and the
    audit row and the purge's deadline would not name the removal."""
    batch = _cascade_batch(_cascade_head(), _MARKED, gone={"m.md": cause})
    assert verdict_of(batch, CASCADE_KEY, {}, set(), T0) == (Verdict("delete", cause), "")


def test_an_unmarked_served_key_waits_for_its_author() -> None:
    """The control: without the mark a served head's verdict waits for its author."""
    batch = _cascade_batch(_cascade_head(), _MARKED[1:], gone={})
    assert verdict_of(batch, CASCADE_KEY, {}, set(), T0) == (None, "")


@pytest.mark.asyncio
async def test_a_marked_key_goes_to_the_delete_never_the_version_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a marked key a privacy removal reached in part is judged version by
    version, which keeps what a person stood behind, rather than deleted whole, or is
    deleted under `orphaned` rather than the removal's cause."""
    deletes: list[tuple[str, Verdict]] = []

    async def delete_batch(batch: Any, rows: Any, now: Any, res: Any) -> None:
        deletes.extend((row.memory_key, verdict) for row, verdict in rows)

    async def act_versions(*_: object, **__: object) -> None:
        raise AssertionError("an orphaned key judged by version")

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dc, "by_version", lambda batch, key: True)
    monkeypatch.setattr(dc, "act_versions", act_versions)
    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc, "_delete_batch", delete_batch)
    batch = _cascade_batch(_cascade_head(), _MARKED, gone={"m.md": "retention"})
    row = dc.Candidate(memory_key=CASCADE_KEY, memory_id=CASCADE_MID, edges=(), fresh=False)
    await dc._decide_batch(batch, [row], {}, set(), dc.SweepResult())
    assert deletes == [(CASCADE_KEY, Verdict("delete", "retention"))]


@pytest.mark.asyncio
async def test_the_delete_s_mark_writes_no_edge_already_carrying_its_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when phase 1 of an orphaned delete rewrites an edge the purge marked: a key
    waiting on its purge would cost an edge write on every pass, and under a privacy cause
    a key whose tombstone failed would lose the mark that keeps it whole."""
    written: list[tuple[list[str], str]] = []

    async def set_edge_state(edges: Any, **kw: Any) -> int:
        written.append(([e.source_uri for e in edges], kw["cause"]))
        return len(edges)

    monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
    batch = _cascade_batch(_cascade_head(), _MARKED, gone={})
    assert await acts._mark(batch, CASCADE_KEY, ORPHANED_CAUSE) == 1
    assert written == [(["m.md"], ORPHANED_CAUSE)]
    written.clear()
    batch = _cascade_batch(_cascade_head(), _MARKED[:1], gone={})
    assert await acts._mark(batch, CASCADE_KEY, ORPHANED_CAUSE) == 0
    assert written == []
    # A privacy delete of a marked key leaves the mark, which keeps it whole.
    batch = _cascade_batch(_cascade_head(), _MARKED, gone={"m.md": "retention"})
    assert await acts._mark(batch, CASCADE_KEY, "retention") == 1
    assert written == [(["m.md"], "retention")]

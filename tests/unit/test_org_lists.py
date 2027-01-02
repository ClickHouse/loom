"""An org's IVF lists for whole-org content searches (server/knowledge/domain/org_lists.py,
server/knowledge/store/org_lists.py, server/knowledge/app/org_lists.py). Pure: a list id
carries its generation and a range holds about a page of members; the tree numbers its lists
in tree order, so each middle node holds one range; a beam over every top node finds the
nearest list, and a node with no list never ends a lookup; sums added and subtracted leave
nothing, and a list with no member has a zero centre that no row joins and no search probes;
the org arm needs the caller to read `min_share` of the org's rows. On clickhouse-local: the
org arm reads only the lists it is given, of every namespace, under the caller's bitmaps,
with no centre read; a retirement pages its namespaces' vectors; the cell's state, leaves,
filled lists and a retried insert. On fakes: an insert sends each row with every column its
batch names; the masking pass subtracts a version's members once and only where its
namespace's sums hold them, adds a shard's re-listed namespaces together, each member once,
and takes namespaces' members out of a model they no longer serve, together, each version
once from their vectors; a re-list finds what earlier attempts left in one read and starts
again when the slice's training replaces its source; a generation waits only for the
namespaces its training's sweep re-listed, though the masking pass covers one shard before
the training re-lists the next; a default page of keys, lists or namespaces is bound one
form field's worth a parameter; a check deletes what a cut deletion left and counts a shard
the org left as empty, and finishes the drop of a model no namespace serves that a failed
shard delete cut short, on every shard of the org though the model is served again
elsewhere; a move never lands in an emptied list; a writer codes into the complete and the
building generation, and into none without a set, and starts its org's check at most once an
interval; a whole-org search reads the org's lists on the shards where they cover every
namespace it reads, and its own lists elsewhere or when the org's read fails; a writer and a
search look under `content_org_tree_beam` nodes of the tree, and the org arm asks for
`knowledge_content_org_lists_min_share` of the org's rows; the masking run reads its
versions a page at a time; a restore drops every set under the Postgres authority alone, and
a shard's restore deletes its orgs' rows there, and its namespaces' on their other shards,
once their sets went. tests/integration/test_org_lists_pg.py runs them on ClickHouse and
Postgres."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from server.cli import restore as cli_restore
from server.core import ch, ch_params, content_directory, leases, org_registry, pg
from server.core.content_directory import Entry, ShardRange
from server.erasure.app import content_masking
from server.erasure.store import content_passes
from server.knowledge.app import content_search, vector_leg
from server.knowledge.app import org_lists as app
from server.knowledge.app.content_vectors import ToCode
from server.knowledge.domain import org_lists as domain
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.content_vectors import int8_of
from server.knowledge.domain.org_lists import (
    CENTRE,
    COMPLETE,
    COUNT,
    COVERED,
    FINE,
    GENERATION,
    RELISTED,
    SUBTRACTED,
    SUMMED,
    SUMMING,
    SWEPT,
    SummedVersion,
)
from server.knowledge.domain.vector_lists import GENERATION_SHIFT, Slice, SliceStats
from server.knowledge.store import org_lists as store
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.org_lists import GenerationState, MidNode, OrgState, TopNode
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.test_vector_leg import ANA, BOB, NS, ORG, Shard, _doc, _scope, _wide

needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")

DIM = 32
OTHER_NS = 11


def _clustered(rng: np.random.Generator, centres: int, per: int) -> np.ndarray:
    """int8 rows around `centres` random directions, `per` each."""
    heads = rng.normal(size=(centres, DIM))
    rows = np.concatenate([h + 0.1 * rng.normal(size=(per, DIM)) for h in heads])
    return np.stack([int8_of(r.astype(np.float32)).values for r in rows]).astype(np.int8)


def _upper(tree: domain.Tree, generation: int = 1) -> domain.Upper:
    ranges = domain.mid_ranges(tree.leaf_parent, len(tree.mid))
    return domain.Upper(
        generation,
        len(tree.leaves),
        tree.top,
        tree.mid,
        tree.mid_parent,
        [(domain.list_id(generation, f) if c else 0, c) for f, c in ranges],
    )


def _leaves(tree: domain.Tree, generation: int = 1) -> domain.Leaves:
    ids = np.asarray([domain.list_id(generation, i) for i in range(len(tree.leaves))])
    return domain.Leaves(ids, tree.leaves.astype(np.float64))


# -- the domain ----------------------------------------------------------------------------


def test_a_list_carries_its_generation_and_a_range_holds_about_a_page() -> None:
    first = domain.list_id(7, 0)
    assert domain.generation_of(first + 41) == 7
    assert domain.range_span(page_rows=1000, list_rows=40) == 25
    assert domain.range_span(page_rows=10, list_rows=400) == 1


def test_the_tree_numbers_lists_in_tree_order_so_a_middle_node_holds_one_range() -> None:
    rng = np.random.default_rng(1)
    tree = domain.build_tree(_clustered(rng, 12, 40), 27, min_rows=4, seed=3)
    assert len(tree.leaves) <= 27
    assert np.all(np.diff(tree.leaf_parent) >= 0)
    assert np.all(np.diff(tree.mid_parent) >= 0)
    ranges = domain.mid_ranges(tree.leaf_parent, len(tree.mid))
    assert sum(c for _, c in ranges) == len(tree.leaves)
    at = 0
    for first, count in ranges:
        assert first == at
        at += count
    assert set(tree.mid_parent.tolist()) <= set(range(len(tree.top)))
    # Deterministic for a seed.
    again = domain.build_tree(_clustered(np.random.default_rng(1), 12, 40), 27, min_rows=4, seed=3)
    assert np.array_equal(again.leaves, tree.leaves)


def test_a_beam_over_every_top_node_finds_the_nearest_list() -> None:
    rng = np.random.default_rng(2)
    tree = domain.build_tree(_clustered(rng, 16, 30), 30, min_rows=4, seed=1)
    upper, leaves = _upper(tree), _leaves(tree)
    rows = _clustered(rng, 16, 3)
    for row in rows:
        mids = domain.beam_mids(upper, row, beam=len(tree.top) + len(tree.mid))
        found = domain.nearest(leaves, row[None, :], [domain.lists_under(upper, mids)])
        best = int(leaves.lists[int(np.argmax(leaves.centres @ row.astype(np.float64)))])
        assert found == [best]
        # A narrow beam still lands under a middle node it chose.
        narrow = domain.beam_mids(upper, row, beam=1)
        allowed = domain.lists_under(upper, narrow)
        assert domain.nearest(leaves, row[None, :], [allowed])[0] in allowed


def test_a_middle_node_with_no_list_never_ends_a_lookup() -> None:
    top = np.eye(2, dtype=np.float32)
    mid = np.asarray([[1, 0], [0.9, 0.1], [0, 1]], dtype=np.float32)
    first = domain.list_id(1, 0)
    upper = domain.Upper(1, 2, top, mid, np.asarray([0, 0, 1]), [(0, 0), (first, 2), (0, 0)])
    mids = domain.beam_mids(upper, np.asarray([1.0, 0.0]), beam=1)
    assert mids == [0, 1]
    assert domain.lists_under(upper, mids) == [first, first + 1]


def test_sums_added_and_subtracted_leave_nothing() -> None:
    rng = np.random.default_rng(3)
    values = rng.integers(-127, 128, size=(50, DIM)).astype(np.int8)
    lists = [domain.list_id(1, int(i)) for i in rng.integers(0, 5, size=50)]
    sums: dict[int, np.ndarray] = {}
    members: dict[int, int] = {}
    domain.add_rows(sums, members, lists, values)
    domain.add_rows(sums, members, lists[:20], values[:20], sign=-1)
    for lst in set(lists):
        held = [i for i in range(20, 50) if lists[i] == lst]
        assert members[lst] == len(held)
        assert np.array_equal(sums[lst], values[held].astype(np.int64).sum(axis=0))
    domain.add_rows(sums, members, lists[20:], values[20:], sign=-1)
    assert all(not s.any() for s in sums.values()) and not any(members.values())


def test_a_list_with_no_member_has_a_zero_centre_no_row_joins_and_no_search_probes() -> None:
    sums = np.asarray([[3, 4], [5, 0], [0, 0]], dtype=np.int64)
    centres = domain.centres_from_sums(sums, np.asarray([2, 0, 0]))
    assert np.allclose(centres[0], [0.6, 0.8]) and not centres[1].any()
    first = domain.list_id(1, 0)
    leaves = domain.Leaves(np.asarray([first, first + 1, first + 2]), centres)
    allowed = [first, first + 1, first + 2]
    assert domain.nearest(leaves, np.asarray([[1.0, 0.0]]), [allowed]) == [first]
    assert domain.probed(leaves, allowed, np.asarray([1.0, 0.0]), probes=3) == [first]
    # Every allowed list empty: the lowest one, so a write still lands.
    empty = domain.Leaves(leaves.lists, np.zeros((3, 2)))
    assert domain.nearest(empty, np.asarray([[1.0, 0.0]]), [allowed]) == [first]


@pytest.mark.parametrize(
    ("readable", "org", "taken"),
    [(15, 100, True), (14, 100, False), (100, 100, True), (0, 0, False), (5, 0, False)],
)
def test_the_org_arm_needs_the_caller_to_read_its_share_of_the_org(
    readable: int, org: int, taken: bool
) -> None:
    assert domain.takes_org_arm(readable_rows=readable, org_rows=org, min_share=0.15) is taken


# -- the org arm on clickhouse-local -------------------------------------------------------


class OrgShard(Shard):
    TABLES = (*Shard.TABLES, "vector_codes_org")


@pytest.fixture
def org_shard(tmp_path: Path) -> OrgShard:
    return OrgShard(tmp_path)


def _org_codes(
    shard: OrgShard, vectors: np.ndarray, *, first: int, list_: int, ns: int, group: int = 1
) -> None:
    rows, records = [], []
    for i, v in enumerate(vectors):
        iv = int8_of(v)
        key = (_doc(first + i), 100 + first + i, 0)
        rows.append(store.code_row(ORG, ns, "m", key, iv.values, list_=list_, group_index=group))
        records.append(
            {
                "org_id": ORG,
                "ns_id": ns,
                "doc_key": key[0],
                "content_version": key[1],
                "chunk": 0,
                "model": "m",
                "vector": [int(x) for x in iv.values],
                "scale": iv.scale,
            }
        )
    shard.insert("vector_codes_org", rows)
    shard.insert("vectors", records)


@needs_ch
async def test_a_retirement_reads_each_version_once_from_its_namespaces_vectors(
    org_shard: OrgShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The leaving namespace's vectors under the model, two a page: a version whose chunks
    run past a page is handed over in that page alone, the next page starts after it, and a
    short page ends the read. Another namespace's, model's or org's vectors are never read."""

    def vector(org: int, ns: int, doc: int, cv: int, chunk: int, model: str) -> dict[str, Any]:
        return {
            "org_id": org,
            "ns_id": ns,
            "doc_key": _doc(doc),
            "content_version": cv,
            "chunk": chunk,
            "model": model,
            "vector": [1] * DIM,
            "scale": 1.0,
        }

    org_shard.insert(
        "vectors",
        [
            *(vector(ORG, NS, 1, 100, chunk, "m") for chunk in range(3)),
            vector(ORG, NS, 2, 101, 0, "m"),
            vector(ORG, OTHER_NS, 3, 102, 0, "m"),
            *(vector(ORG, NS, 4, 103, chunk, "m") for chunk in range(2)),
            vector(ORG, NS, 5, 104, 0, "n"),
            vector(ORG + 1, NS, 6, 105, 0, "m"),
        ],
    )
    first, full = await store.namespace_versions(org_shard, ORG, "m", [NS], limit=2, after=None)
    assert [(v.ns_id, v.doc_key, v.content_version, v.rows) for v in first] == [
        (NS, _doc(1), 100, 2)
    ]
    assert full
    handed: list[list[int]] = []

    async def subtract(c: Any, shard: int, names: Any, page: Any, **kw: Any) -> int:
        handed.append([v.content_version for v in page])
        return len(page)

    monkeypatch.setattr(settings, "content_relist_page_rows", 2)
    monkeypatch.setattr(app, "subtract", subtract)
    assert await app._subtract_namespaces(org_shard, SHARD, "o", ORG, "m", [NS]) == 3
    assert handed == [[100], [101, 103]]


@needs_ch
async def test_a_splits_read_of_versions_keeps_to_its_documents_keys(org_shard: OrgShard) -> None:
    """A split's drop reads the versions of the documents whose first 8 key bytes, read
    big-endian as the writer buckets cut them, run over its range: the range's ends are
    in it, the documents past them are not."""

    def vector(first: int, cv: int) -> dict[str, Any]:
        return {
            "org_id": ORG,
            "ns_id": NS,
            "doc_key": first.to_bytes(8, "big") + bytes(8),
            "content_version": cv,
            "chunk": 0,
            "model": "m",
            "vector": [1] * DIM,
            "scale": 1.0,
        }

    lo, hi = 1 << 63, (1 << 64) - 1
    org_shard.insert("vectors", [vector(lo - 1, 100), vector(lo, 101), vector(hi, 102)])
    found, full = await store.namespace_versions(
        org_shard, ORG, "m", [NS], limit=10, after=None, keys=(lo, hi)
    )
    assert [v.content_version for v in found] == [101, 102] and not full
    found, _ = await store.namespace_versions(
        org_shard, ORG, "m", [NS], limit=10, after=None, keys=(0, lo - 1)
    )
    assert [v.content_version for v in found] == [100]


async def _org_leg(
    shard: OrgShard, query: np.ndarray, lists: Sequence[int], scope: Any
) -> list[vl.Candidate]:
    from server.knowledge.store import content_search as search_store

    sql, params, run_with = search_store.candidate_sql(
        ORG,
        [NS, OTHER_NS],
        [Slice(NS, "m", 0), Slice(OTHER_NS, "m", 0)],
        {"m": code_store.leg_query(query)},
        scope,
        [],
        {},
        0.0,
        keep=100,
        lexical=0,
        coarse=8,
        org_lists=lists,
    )
    client: Any = shard
    return (await search_store.candidates(client, 1, ORG, sql, params, run_with)).vector


@needs_ch
async def test_the_org_arm_reads_its_lists_of_every_namespace_under_the_callers_bitmaps(
    org_shard: OrgShard,
) -> None:
    rng = np.random.default_rng(4)
    a, b = domain.list_id(1, 3), domain.list_id(1, 4)
    _org_codes(org_shard, rng.normal(size=(5, 64)).astype(np.float32), first=0, list_=a, ns=NS)
    _org_codes(org_shard, rng.normal(size=(4, 64)).astype(np.float32), first=10, list_=b, ns=NS)
    _org_codes(
        org_shard, rng.normal(size=(3, 64)).astype(np.float32), first=20, list_=a, ns=OTHER_NS
    )
    _wide(org_shard, [1], 9)
    _wide(org_shard, [1], 3, ns=OTHER_NS)
    scope = _scope(ANA, ordinary=(NS, OTHER_NS))
    query = rng.normal(size=64).astype(np.float32)
    found = await _org_leg(org_shard, query, [a], scope)
    assert sorted((c.ns_id, int.from_bytes(c.doc_key, "big")) for c in found) == [
        *((NS, i) for i in range(5)),
        *((OTHER_NS, i) for i in range(20, 23)),
    ]
    both = await _org_leg(org_shard, query, [a, b], scope)
    assert len(both) == 12
    sent = " ".join(sql for sql, _ in org_shard.sent)
    assert "vector_centres" not in sent and "FROM vector_codes_org" in sent
    # A namespace whose bitmap the caller does not read gives none of its rows.
    narrow = await _org_leg(org_shard, query, [a], _scope(BOB, ordinary=()))
    assert narrow == []


def test_the_org_arm_reads_one_model_and_no_centre() -> None:
    query = code_store.leg_query(np.ones(8, dtype=np.float32))
    parts = code_store.leg_parts(
        ORG,
        [Slice(NS, "m", 3)],
        {"m": query},
        readable=[NS],
        keep=10,
        coarse=4,
        org_lists=[5, 2],
    )
    assert parts.items == [] and parts.params["org_lists"] == [2, 5]
    assert "FROM vector_codes_org" in parts.scan and "probed" not in parts.scan
    # A filter's passing documents hold in the org's lists as in a namespace's.
    kept = "(ns_id, doc_key) IN {xp:Array(Tuple(UInt64, FixedString(16)))}"
    for org_lists in ([5, 2], None):
        passing = code_store.leg_parts(
            ORG,
            [Slice(NS, "m", 3)],
            {"m": query},
            readable=[NS],
            keep=10,
            coarse=4,
            org_lists=org_lists,
            docs=kept,
        )
        assert f"AND {kept} ORDER BY" in passing.scan
    with pytest.raises(ValueError, match="one model"):
        code_store.leg_parts(
            ORG,
            [Slice(NS, "m", 0), Slice(OTHER_NS, "n", 0)],
            {"m": query, "n": query},
            readable=[NS, OTHER_NS],
            keep=10,
            coarse=4,
            org_lists=[1],
        )


# -- the cell's statements on clickhouse-local ---------------------------------------------

_STRUCTURE = (
    "org String, org_id UInt64, model String, generation UInt8, level UInt8, list UInt32, "
    "shard UInt64, ns_id UInt64, doc_key String, content_version UInt64, run UInt64, "
    "parent UInt32, "
    "first UInt32, lists UInt32, dim UInt32, centre Array(Int8), scale Float32, "
    "delta Array(Int64), "
    "size Int64, rows UInt64"
)
_COLUMNS = [c.split()[0] for c in _STRUCTURE.split(", ")]


class Cell(clickhouse_local.KeptCH):
    """The cell's `loom.content_org_lists` on clickhouse-local: an insert is one block
    under its deduplication token, as the server sends it."""

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        data = "\n".join(
            json.dumps({k: v.hex() if isinstance(v, bytes) else v for k, v in r.items()})
            for r in rows
        )
        select = ", ".join(
            "toFixedString(unhex(doc_key), 16)" if c == "doc_key" else c for c in _COLUMNS
        )
        token = (settings or {}).get("insert_deduplication_token", "")
        dedup = f" SETTINGS insert_deduplication_token = '{token}'" if token else ""
        clickhouse_local.run(
            [
                "USE loom",
                f"INSERT INTO {table} ({', '.join(_COLUMNS)}){dedup} SELECT {select} "
                f"FROM format(JSONEachRow, '{_STRUCTURE}', $${data}$$)",
            ],
            "SELECT 1",
            path=self.path,
        )


@pytest.fixture
def cell(tmp_path: Path) -> Cell:
    return Cell(tmp_path, clickhouse_local.ddl("content_org_lists"))


def _tree(generation: int = 1) -> tuple[domain.Tree, list[dict[str, Any]]]:
    rng = np.random.default_rng(5)
    tree = domain.build_tree(_clustered(rng, 8, 30), 16, min_rows=4, seed=2)
    return tree, store.tree_rows("o", ORG, "m", tree, generation=generation, rows=240)


@needs_ch
async def test_the_state_reads_each_generation_its_namespaces_and_the_counts(cell: Cell) -> None:
    """Shard 3's namespaces NS and NS + 1 were summed by one masking run's sum (7), which
    got to list 6, and NS by an earlier one (5), cut short at list 4; NS + 1 was covered
    first, then NS. The training's sweep recorded both; OTHER_NS was re-listed after it, so
    the generation does not wait for it."""
    tree, rows = _tree()
    rec = store.record_row
    at = domain.list_id(1, 0)
    await store.insert(
        [
            *rows,
            rec("o", ORG, "m", 1, RELISTED, shard=3, ns_id=NS, rows=40),
            rec("o", ORG, "m", 1, RELISTED, shard=3, ns_id=NS + 1, rows=8),
            rec("o", ORG, "m", 1, SWEPT, shard=3, ns_id=NS),
            rec("o", ORG, "m", 1, SWEPT, shard=3, ns_id=NS + 1),
            rec("o", ORG, "m", 1, SUMMING, shard=3, ns_id=NS, run=5),
            rec("o", ORG, "m", 1, SUMMED, shard=3, list=at + 4, run=5, rows=9),
            rec("o", ORG, "m", 1, SUMMING, shard=3, ns_id=NS, run=7),
            rec("o", ORG, "m", 1, SUMMING, shard=3, ns_id=NS + 1, run=7),
            rec("o", ORG, "m", 1, SUMMED, shard=3, list=at + 2, run=7, rows=5),
            rec("o", ORG, "m", 1, SUMMED, shard=3, list=at + 6, run=7, rows=5),
        ],
        client=cell,
    )
    await store.insert([rec("o", ORG, "m", 1, COVERED, shard=3, ns_id=NS + 1)], client=cell)
    await store.insert([rec("o", ORG, "m", 1, COVERED, shard=3, ns_id=NS)], client=cell)
    await store.insert(
        [
            rec("o", ORG, "m", 1, RELISTED, shard=3, ns_id=OTHER_NS, rows=4),
            rec("o", ORG, "m", 1, COMPLETE),
            # A generation whose own row a cut deletion took: not in the state, but present.
            rec("o", ORG, "m", 2, RELISTED, shard=3, ns_id=NS, rows=4),
            rec("o", ORG, "", 0, COUNT, shard=3, rows=300),
            rec("o", ORG, "", 0, COUNT, shard=4, rows=20),
            rec("o", ORG, "", 0, COUNT, shard=5, rows=0),
        ],
        client=cell,
    )
    found = await store.state(ORG, client=cell)
    assert found.counts == {3: 300, 4: 20}
    assert list(found.generations) == [("m", 1)]
    assert await store.present(ORG, client=cell) == {("m", 1), ("m", 2)}
    g = found.generations[("m", 1)]
    assert (g.lists, g.rows, g.dim, g.complete) == (len(tree.leaves), 240, DIM, True)
    assert g.relisted == {(3, NS): 40, (3, NS + 1): 8, (3, OTHER_NS): 4}
    assert g.covered == {(3, NS), (3, NS + 1)}
    assert g.summed == {(3, NS): at + 6, (3, NS + 1): at + 6}
    assert g.awaited == {(3, NS), (3, NS + 1)}
    upper = g.upper
    assert g.upper is upper
    assert len(upper.top) == len(tree.top) and len(upper.mid) == len(tree.mid)
    assert sum(c for _, c in upper.mid_lists) == len(tree.leaves)
    assert await store.holders([ORG, ORG + 1], client=cell) == {ORG}


@needs_ch
async def test_leaves_are_the_trained_centres_then_the_unit_means_of_their_sums(
    cell: Cell,
) -> None:
    tree, rows = _tree()
    await store.insert(rows, client=cell)
    first = domain.list_id(1, 0)
    three = [first, first + 1, first + 2]
    trained = await store.leaves(ORG, "m", 1, three, from_sums=False, client=cell)
    assert trained.lists.tolist() == [first, first + 1, first + 2]
    for got, want in zip(trained.centres, tree.leaves[:3], strict=True):
        assert np.dot(got / np.linalg.norm(got), want) > 0.99
    sums = {first: np.asarray([3, 4] + [0] * (DIM - 2)), first + 2: np.ones(DIM, dtype=np.int64)}
    members = {first: 2, first + 2: 1}
    await store.insert(store.delta_rows("o", ORG, "m", sums, members), client=cell)
    taken = {first + 2: -np.ones(DIM, dtype=np.int64)}
    await store.insert(store.delta_rows("o", ORG, "m", taken, {first + 2: -1}), client=cell)
    held = await store.leaves(ORG, "m", 1, three, from_sums=True, client=cell)
    assert held.lists.tolist() == three
    assert np.allclose(held.centres[0][:2], [0.6, 0.8])
    assert not held.centres[1].any() and not held.centres[2].any()
    # The lists whose sums hold a member: the second never had one, the third lost its own.
    assert await store.filled_lists(ORG, "m", 1, client=cell) == {first}


async def test_an_insert_sends_every_row_with_the_columns_any_row_names() -> None:
    sent: list[tuple[str, list[dict[str, Any]], Any]] = []

    class Client:
        async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any) -> None:
            sent.append((table, rows, settings))

    done = store.record_row("o", ORG, "m", 1, COMPLETE)
    key = {"shard": 3, "ns_id": NS, "doc_key": b"k" * 16, "content_version": 9}
    gone = store.record_row("o", ORG, "m", 1, SUBTRACTED, **key)
    await store.insert([done, gone], token="t", client=Client())
    [(table, rows, settings)] = sent
    assert table == store.TABLE and settings == {"insert_deduplication_token": "t"}
    empty = {"shard": 0, "ns_id": 0, "doc_key": bytes(16), "content_version": 0}
    assert rows == [{**done, **empty}, gone]


@needs_ch
async def test_a_retried_insert_of_deltas_and_records_adds_nothing_twice(cell: Cell) -> None:
    first = domain.list_id(1, 0)
    rows = store.delta_rows("o", ORG, "m", {first: np.full(DIM, -2)}, {first: -1})
    rows.append(
        store.record_row(
            "o", ORG, "m", 1, SUBTRACTED, shard=3, ns_id=NS, doc_key=_doc(1), content_version=9
        )
    )
    for _ in range(2):
        await store.insert(rows, token="org-lists:subtract:3:1:0:0", client=cell)
    sums = await cell.query_all(
        "SELECT sumForEachMerge(sums) AS s, sum(size) AS n FROM loom.content_org_lists "
        "WHERE level = {fine:UInt8}",
        {"fine": FINE},
    )
    assert sums == [{"s": [-2] * DIM, "n": -1}]
    gone = await store.subtracted(
        ORG, "m", 3, [1], [(NS, _doc(1), 9), (NS, _doc(2), 9)], client=cell
    )
    assert gone == {(1, NS, _doc(1), 9)}
    # Keys past one form field's worth, bound in several parameters, find it the same way.
    page = [(NS, _doc(i), 9) for i in range(2_000)]
    assert len(ch_params.one_of("k", page, "keys", of=store._VERSION_KEY)[1]) > 1
    assert await store.subtracted(ORG, "m", 3, [1], page, client=cell) == gone


# -- the masking pass on fakes -------------------------------------------------------------

SHARD = 3
# A shard client the fakes below never call.
CLIENT: Any = object()


def _generation(**over: Any) -> GenerationState:
    first = domain.list_id(1, 0)
    values: dict[str, Any] = {
        "model": "m",
        "generation": 1,
        "lists": 8,
        "rows": 100,
        "dim": DIM,
        "ins_ms": 0,
        "complete": True,
        "relisted": {(SHARD, NS): 40},
        "covered": {(SHARD, NS)},
        "summed": {(SHARD, NS): first + 4},
        "top": [TopNode(0, [1] * DIM, 1.0)],
    }
    values.update(over)
    return GenerationState(**values)


class Inserted:
    def __init__(self) -> None:
        self.calls: list[tuple[list[dict[str, Any]], str]] = []

    async def __call__(
        self, rows: Sequence[Mapping[str, Any]], *, token: str = "", **_: Any
    ) -> None:
        self.calls.append(([dict(r) for r in rows], token))


def _version(doc: int, *, ns: int = NS, rows: int = 2) -> SummedVersion:
    return SummedVersion(ORG, "m", ns, _doc(doc), 9, rows)


async def test_the_masking_pass_subtracts_a_versions_members_once_where_the_sums_hold_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = domain.list_id(1, 0)
    unsummed = first + 4  # the namespace's sums reached the lists below it
    other = domain.list_id(2, 0)  # a generation the shard was never re-listed into
    rows = np.arange(5 * DIM, dtype=np.int64).reshape(5, DIM).astype(np.int8)
    found = store.Summed(
        np.asarray([first, first + 1, unsummed, other, first]),
        [
            (NS, _doc(1), 9),
            (NS, _doc(1), 9),
            (NS, _doc(2), 9),
            (NS, _doc(3), 9),
            # A namespace the generation re-listed on the shard but that no run summed yet:
            # its members are not in the sums.
            (OTHER_NS, _doc(4), 9),
        ],
        rows,
    )
    g = _generation(relisted={(SHARD, NS): 40, (SHARD, OTHER_NS): 4})
    state = OrgState(
        ORG, {("m", 1): g, ("m", 2): _generation(generation=2, relisted={(SHARD + 1, NS): 4})}, {}
    )
    marked: set[tuple[int, int, bytes, int]] = set()

    async def summed_rows(c: Any, org_id: int, model: str, keys: Any, *, dim: int) -> Any:
        assert dim == DIM
        return found

    async def subtracted(org_id: int, model: str, shard: int, gens: Any, keys: Any) -> Any:
        assert set(gens) == {1}
        return set(marked)

    async def read_state(org_id: int) -> OrgState:
        return state

    inserted = Inserted()
    monkeypatch.setattr(store, "summed_rows", summed_rows)
    monkeypatch.setattr(store, "subtracted", subtracted)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "insert", inserted)
    versions = [_version(1), _version(2), _version(3), _version(4, ns=OTHER_NS)]
    done = await app.subtract(CLIENT, SHARD, {ORG: "o"}, versions, run=77, step="ended", batch=0)
    assert done == 1
    ((sent, token),) = inserted.calls
    assert token == f"org-lists:subtract:{ORG}:m:{SHARD}:77:ended:0:0"
    deltas = {r["list"]: (r["delta"], r["size"]) for r in sent if r["level"] == FINE}
    assert deltas == {
        first: ([-int(x) for x in rows[0]], -1),
        first + 1: ([-int(x) for x in rows[1]], -1),
    }
    records = [r for r in sent if r["level"] == SUBTRACTED]
    assert [(r["generation"], r["shard"], r["ns_id"], r["doc_key"]) for r in records] == [
        (1, SHARD, NS, _doc(1))
    ]
    # Run again, as a later run that stages the version again does: the record skips it.
    marked.add((1, NS, _doc(1), 9))
    again = await app.subtract(CLIENT, SHARD, {ORG: "o"}, versions, run=78, step="ended", batch=0)
    assert again == 0
    assert len(inserted.calls) == 1


def test_a_page_of_versions_never_splits_a_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "content_relist_page_rows", 10)
    versions = [_version(k, rows=n) for k, n in enumerate([4, 5, 3, 30, 1])]
    pages = app._pages(versions)
    assert [[v.rows for v in p] for p in pages] == [[4, 5], [3], [30], [1]]


async def test_the_masking_pass_adds_a_shards_relisted_namespaces_together_each_member_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NS and OTHER_NS on the shard are re-listed and not covered, and an earlier sum got NS
    to list 4: one read finds the ranges of both, each range is read once for both, and a
    member of NS below list 4 is left out. Shard 4's namespace is another run's."""
    monkeypatch.setattr(settings, "content_relist_page_rows", 10)
    first = domain.list_id(1, 0)
    g = _generation(
        complete=False,
        relisted={(SHARD, NS): 40, (SHARD, OTHER_NS): 4, (SHARD + 1, NS + 1): 4},
        covered={(SHARD + 1, NS + 1)},
        summed={(SHARD, NS): first + 4},
        ins_ms=123,
    )
    state = OrgState(ORG, {("m", 1): g}, {})
    read: list[tuple[list[int], int]] = []
    held = {
        first: store.RangeRows(
            np.asarray([first, first + 1]), np.asarray([NS, OTHER_NS]), np.full((2, DIM), 1)
        ),
        first + 4: store.RangeRows(
            np.asarray([first + 4, first + 5]), np.asarray([NS, OTHER_NS]), np.full((2, DIM), 2)
        ),
    }

    async def holders(orgs: Any) -> set[int]:
        return {ORG}

    async def read_state(org_id: int) -> OrgState:
        return state

    async def ranges(
        c: Any, org_id: int, model: str, generation: int, ns_ids: Any, span: int
    ) -> Any:
        # 44 rows placed over 8 lists: about 5 a list, so a range of 2 holds a page of 10.
        assert (generation, list(ns_ids), span) == (1, [NS, OTHER_NS], 2)
        return {first: 2, first + 4: 2}

    async def range_rows(
        c: Any, org_id: int, model: str, ns_ids: Any, at: int, span: int, *, dim: int
    ) -> Any:
        read.append((list(ns_ids), at))
        return held[at]

    inserted = Inserted()
    monkeypatch.setattr(store, "holders", holders)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "ranges", ranges)
    monkeypatch.setattr(store, "range_rows", range_rows)
    monkeypatch.setattr(store, "insert", inserted)
    assert await app.sum_relisted(CLIENT, SHARD, {ORG: "o"}) == 2
    assert read == [([NS, OTHER_NS], first), ([NS, OTHER_NS], first + 4)]
    (summing, _), (low, low_token), (high, _), (covered, _) = inserted.calls
    run = summing[0]["run"]
    assert [(r["level"], r["shard"], r["ns_id"], r["run"]) for r in summing] == [
        (SUMMING, SHARD, NS, run),
        (SUMMING, SHARD, OTHER_NS, run),
    ]
    assert low_token == f"org-lists:sum:{ORG}:m:1:123:{SHARD}:{run}:{first + 2}"
    # NS's member in the first range was in the sums already: only OTHER_NS's is added.
    assert [(r["level"], r["list"], r.get("size")) for r in low] == [
        (FINE, first + 1, 1),
        (SUMMED, first + 2, None),
    ]
    assert low[-1]["run"] == run and low[-1]["rows"] == 1
    assert [(r["level"], r["list"]) for r in high] == [
        (FINE, first + 4),
        (FINE, first + 5),
        (SUMMED, first + 6),
    ]
    assert [(r["level"], r["shard"], r["ns_id"]) for r in covered] == [
        (COVERED, SHARD, NS),
        (COVERED, SHARD, OTHER_NS),
    ]
    # A later run finds both summed past the first range, as the records say: it reads the
    # second range alone.
    read.clear()
    state = OrgState(
        ORG,
        {("m", 1): replace(g, summed={(SHARD, NS): first + 4, (SHARD, OTHER_NS): first + 2})},
        {},
    )
    assert await app.sum_relisted(CLIENT, SHARD, {ORG: "o"}) == 1
    assert read == [([NS, OTHER_NS], first + 4)]


async def test_the_masking_run_reads_its_versions_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_relist_page_rows", 2)
    pages = [[_version(1, rows=1), _version(2, rows=1)], [_version(3, rows=1)]]
    asked: list[Any] = []
    handed: list[tuple[str, int, int]] = []

    async def summed_versions(c: Any, run: int, states: Any, dropping: bool, **kw: Any) -> Any:
        asked.append((list(states), dropping, kw["after"]))
        return pages[len(asked) - 1]

    async def subtract(c: Any, shard: int, names: Any, page: Any, **kw: Any) -> int:
        handed.append((kw["step"], kw["batch"], len(page)))
        return len(page)

    monkeypatch.setattr(content_passes, "summed_versions", summed_versions)
    monkeypatch.setattr(app, "subtract", subtract)
    done = await content_masking._subtract(CLIENT, SHARD, 5, {ORG: "o"}, ["erased"], False)
    assert done == 3 and handed == [("ended", 0, 2), ("ended", 1, 1)]
    assert asked == [(["erased"], False, None), (["erased"], False, pages[0][-1])]
    # A run that staged only deleted versions, which keep their org rows, reads nothing.
    asked.clear()
    assert await content_masking._subtract(CLIENT, SHARD, 5, {}, ["deleted"], False) == 0
    assert asked == []


def test_the_masking_runs_read_of_summed_versions_names_what_its_delete_names() -> None:
    states = ["superseded", "erased"]
    sql = content_passes._SUMMED_VERSIONS.replace(
        "{named}", content_passes.named_sql("vector_codes_org", states, True)
    )
    delete = content_passes.mask_sql("vector_codes_org", states, True)
    assert delete.split(" WHERE ", 1)[1] in sql
    assert "summed = 1" in sql and content_passes.DROPPING in sql
    # The table's key leads with the org list: the versions get a term the set index reads.
    assert "(content_version IN (SELECT content_version FROM pass_sets WHERE" in delete
    assert "content_version IN" not in content_passes.mask_sql("vector_codes", states, False)
    # A deleted version keeps its org rows, so a restore never lands between the
    # subtraction and the delete.
    assert content_passes.DELETED not in content_passes.MASKED["vector_codes_org"]
    assert set(content_passes.MASKED["vector_codes_org"]) == set(domain.GONE)
    assert content_passes.DELETED in content_passes.MASKED["vector_codes"]


def _entry(ns_id: int, models: tuple[str, ...], retired: tuple[str, ...] = ()) -> Entry:
    return Entry(
        "o",
        f"ns{ns_id}",
        ORG,
        ns_id,
        (ShardRange(0, 0, SHARD),),
        "active",
        generation=1,
        writer_buckets=1,
        models=models,
        retired=retired,
    )


async def test_the_masking_pass_takes_a_namespace_out_of_a_model_it_no_longer_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace re-listed under `m` that now serves `n`, or switches to `m` while its old
    space of `m` is deleted, loses its members, rows and records of `m` on the shard; one
    that serves `m` keeps them. The two leaving namespaces' versions are read together, a
    page of vectors at a time until a page is short, and their rows and their records each
    go in one delete."""
    state = OrgState(
        ORG,
        {
            ("m", 1): _generation(
                relisted={(SHARD, NS): 4, (SHARD, OTHER_NS): 4, (SHARD, NS + 5): 4}
            )
        },
        {},
    )
    pages = [([_version(1), _version(2)], True), ([_version(3, ns=NS + 5)], False)]
    asked: list[tuple[list[int], Any]] = []
    subtracted: list[tuple[int, int, str]] = []
    dropped: list[tuple[list[int], str]] = []
    forgotten: list[tuple[int, list[int], str]] = []

    async def holders(org_ids: Any) -> set[int]:
        return {ORG}

    async def read_state(org_id: int) -> OrgState:
        return state

    async def namespace_versions(
        c: Any, org_id: int, model: str, ns_ids: Any, *, limit: int, after: Any, keys: Any
    ) -> Any:
        assert keys is None  # the namespace's every document
        asked.append((list(ns_ids), after))
        return pages.pop(0)

    async def subtract(c: Any, shard: int, names: Any, page: Any, **kw: Any) -> int:
        subtracted.extend((v.ns_id, kw["batch"], kw["step"]) for v in page)
        return len(page)

    async def drop_namespace_model(c: Any, org_id: int, ns_ids: Any, model: str) -> None:
        dropped.append((list(ns_ids), model))

    async def forget_namespaces(org: str, org_id: int, model: str, shard: int, ns_ids: Any) -> None:
        forgotten.append((shard, list(ns_ids), model))

    monkeypatch.setattr(settings, "content_relist_page_rows", 2)
    monkeypatch.setattr(store, "holders", holders)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "namespace_versions", namespace_versions)
    monkeypatch.setattr(app, "subtract", subtract)
    monkeypatch.setattr(store, "drop_namespace_model", drop_namespace_model)
    monkeypatch.setattr(store, "forget_namespaces", forget_namespaces)
    entries = [
        _entry(NS, ("n",), retired=("m",)),
        _entry(OTHER_NS, ("m",)),
        _entry(NS + 5, ("n", "m"), retired=("m",)),
    ]
    assert await app.retire(CLIENT, SHARD, entries) == 3
    assert asked == [([NS, NS + 5], None), ([NS, NS + 5], _version(2))]
    assert subtracted == [(NS, 0, "retired"), (NS, 0, "retired"), (NS + 5, 1, "retired")]
    assert dropped == [([NS, NS + 5], "m")]
    assert forgotten == [(SHARD, [NS, NS + 5], "m")]


async def test_a_splits_drop_takes_its_documents_out_of_each_model_that_holds_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The members of the moved documents alone, under each model whose sets hold the
    namespace on the source; its rows and records of the model stay, as its other buckets
    still serve there."""
    state = OrgState(
        ORG,
        {
            ("m", 1): _generation(relisted={(SHARD, NS): 4}),
            ("n", 1): _generation(model="n", relisted={(SHARD, NS): 4, (SHARD, OTHER_NS): 4}),
            ("x", 1): _generation(model="x", relisted={(SHARD, OTHER_NS): 4}),
        },
        {},
    )
    holding = {ORG}
    asked: list[tuple[str, list[int], Any]] = []
    subtracted: list[tuple[int, str]] = []

    async def holders(org_ids: Any) -> set[int]:
        return holding & set(org_ids)

    async def read_state(org_id: int) -> OrgState:
        return state

    async def namespace_versions(
        c: Any, org_id: int, model: str, ns_ids: Any, *, limit: int, after: Any, keys: Any
    ) -> Any:
        asked.append((model, list(ns_ids), keys))
        return [_version(1)], False

    async def subtract(c: Any, shard: int, names: Any, page: Any, **kw: Any) -> int:
        subtracted.extend((v.ns_id, kw["step"]) for v in page)
        return len(page)

    monkeypatch.setattr(store, "holders", holders)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "namespace_versions", namespace_versions)
    monkeypatch.setattr(app, "subtract", subtract)
    keys = (1 << 63, (1 << 64) - 1)
    assert await app.take_out(CLIENT, SHARD, _entry(NS, ("m", "n")), keys) == 2
    assert asked == [("m", [NS], keys), ("n", [NS], keys)]
    assert subtracted == [(NS, "moved"), (NS, "moved")]
    # An org whose namespaces no set holds has nothing to take out.
    holding.clear()
    asked.clear()
    assert await app.take_out(CLIENT, SHARD, _entry(NS, ("m",)), keys) == 0
    assert asked == []


async def test_a_change_of_model_deletes_the_old_space_once_no_set_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = OrgState(ORG, {("m", 1): _generation()}, {})

    async def read_state(org_id: int) -> OrgState:
        return state

    monkeypatch.setattr(store, "state", read_state)
    assert await app.holds(_entry(NS, ("n",), retired=("m",)), "m")
    assert not await app.holds(_entry(OTHER_NS, ("n",), retired=("m",)), "m")
    assert not await app.holds(_entry(NS, ("m",), retired=("n",)), "n")


async def test_a_masking_run_with_nothing_to_stage_still_sums_and_retires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def writer_client(shard: int) -> Any:
        return object()

    async def nothing(*_: Any, **__: Any) -> Any:
        return []

    async def no_marks(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def placements(c: Any, _shard_id: int, *, pooled: bool) -> content_masking.Placements:
        return content_masking.Placements([_entry(NS, ("m",))], [])

    async def get_shard(shard_id: int) -> content_directory.Shard:
        return content_directory.Shard(shard_id, "dedicated", "o", "w", "db", "active", 1)

    async def now(c: Any) -> datetime:
        return datetime(2026, 6, 1, tzinfo=UTC)

    async def retire(c: Any, shard: int, entries: Any) -> int:
        calls.append(f"retire {[e.ns_id for e in entries]}")
        return 0

    async def sum_relisted(c: Any, shard: int, orgs: Any) -> int:
        calls.append(f"sum {sorted(orgs)}")
        return 0

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(content_passes, "dropped_below", nothing)
    monkeypatch.setattr(content_passes, "marks", no_marks)
    monkeypatch.setattr(content_passes, "now", now)
    monkeypatch.setattr(content_passes, "stage", nothing)
    monkeypatch.setattr(content_passes, "staged", no_marks)
    monkeypatch.setattr(content_passes, "drop_run", nothing)
    monkeypatch.setattr(content_passes, "write_marks", nothing)
    monkeypatch.setattr(content_masking, "placements", placements)
    monkeypatch.setattr(app, "retire", retire)
    monkeypatch.setattr(app, "sum_relisted", sum_relisted)
    result = content_masking.Result()
    # The shard's one namespace has no version to mask: nothing is staged.
    await content_masking.mask_shard(SHARD, result)
    assert calls == [f"retire {[NS]}", f"sum {[ORG]}"]
    assert result.staged == 0 and result.namespaces == 1


# -- the check and the re-list on fakes ----------------------------------------------------


async def test_a_relist_starts_again_when_the_slices_training_replaces_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One read finds what earlier attempts left of the shard's namespaces to re-list, and
    one delete takes it. The slice's newest complete generation changes under the first
    attempt's second page: its rows are deleted and the re-list reads the new generation
    from its start."""
    g = _generation(complete=False, relisted={}, covered=set(), summed={})
    sources = iter([1, 1, 2, 2, 2, 2])
    pages: dict[int, list[Any]] = {1: [_page(0, 3), _page(3, 3)], 2: [_page(0, 4)]}
    read: list[tuple[int, Any]] = []
    asked_left: list[list[int]] = []
    dropped_relisted: list[list[int]] = []
    inserted_codes: list[int] = []
    gone_dropped: list[Any] = []

    async def writer_client(shard: int) -> Any:
        return _Codes(inserted_codes)

    async def slice_generation(c: Any, org_id: int, ns_id: int, model: str) -> int:
        return next(sources)

    async def code_page(c: Any, org_id: int, ns_id: int, model: str, gen: int, **kw: Any) -> Any:
        read.append((gen, kw["after"]))
        left = pages[gen]
        return left.pop(0) if left else None

    async def relisted_left(c: Any, org_id: int, model: str, generation: int, ns: Any) -> Any:
        asked_left.append(list(ns))
        return {NS}

    async def drop_relisted(c: Any, org_id: int, model: str, generation: int, ns: Any) -> None:
        dropped_relisted.append(sorted(ns))

    async def assign(org_id: int, model: str, g: Any, values: Any, **_: Any) -> list[int]:
        return [domain.list_id(1, 0)] * len(values)

    async def heads_in(c: Any, org_id: int, ns_id: int, keys: Any, states: Any) -> set[Any]:
        assert tuple(states) == domain.GONE
        return {k for k in keys if k[0] == _doc(2)}

    async def drop_versions(c: Any, *a: Any, summed: bool) -> None:
        gone_dropped.append((sorted(a[-1]), summed))

    inserted = Inserted()
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(app, "_slice_generation", slice_generation)
    monkeypatch.setattr(code_store, "code_page", code_page)
    monkeypatch.setattr(store, "relisted_left", relisted_left)
    monkeypatch.setattr(store, "drop_relisted", drop_relisted)
    monkeypatch.setattr(app, "assign", assign)
    monkeypatch.setattr(store, "heads_in", heads_in)
    monkeypatch.setattr(store, "drop_versions", drop_versions)
    monkeypatch.setattr(store, "insert", inserted)
    await app.relist("o", ORG, "m", g, SHARD, [_entry(NS, ("m",))], lambda: None)
    assert asked_left == [[NS]]
    assert dropped_relisted == [[NS], [NS]]
    assert [gen for gen, _ in read] == [1, 1, 2, 2]
    assert inserted_codes == [3, 4]
    assert gone_dropped == [([(_doc(2), 102)], True), ([(_doc(2), 102)], True)]
    ((rows, _),) = inserted.calls
    assert [(r["level"], r["shard"], r["ns_id"], r["rows"]) for r in rows] == [
        (RELISTED, SHARD, NS, 4)
    ]


async def test_a_generation_waits_only_for_the_namespaces_its_sweep_re_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first check that leaves no namespace to re-list records the serving ones
    (`SWEPT`) and completes nothing, even with every one covered. A later check completes
    the generation once the swept namespaces still serving are covered, whatever OTHER_NS's
    state, placed after the sweep. NS + 7 serves the model now and is re-listed by the
    check, with no other namespace of its shard. Once no swept namespace serves the model,
    every serving one is awaited."""
    relisted: list[tuple[int, list[int]]] = []

    async def relist(
        org: str, org_id: int, model: str, g: Any, shard: int, todo: Any, _: Any
    ) -> None:
        relisted.append((shard, [e.ns_id for e in todo]))

    inserted = Inserted()
    monkeypatch.setattr(app, "relist", relist)
    monkeypatch.setattr(store, "insert", inserted)
    slices = {SHARD: [_entry(NS, ("m",)), _entry(OTHER_NS, ("m",)), _entry(NS + 7, ("m",))]}
    pairs = {(SHARD, NS): 40, (SHARD, OTHER_NS): 4}

    async def advance(**over: Any) -> list[tuple[int, int]]:
        inserted.calls.clear()
        g = _generation(complete=False, relisted=pairs, **over)
        await app._advance("o", ORG, "m", g, slices, lambda: None)
        return [(r["level"], r.get("ns_id", 0)) for rows, _ in inserted.calls for r in rows]

    every = {(SHARD, NS), (SHARD, OTHER_NS), (SHARD, NS + 7)}
    swept = [(SWEPT, NS), (SWEPT, OTHER_NS), (SWEPT, NS + 7)]
    assert await advance(covered=every, awaited=set()) == swept
    assert relisted == [(SHARD, [NS + 7])]
    assert await advance(covered={(SHARD, NS)}, awaited={(SHARD, NS)}) == [(COMPLETE, 0)]
    # The swept namespace is not covered yet: not complete.
    assert await advance(covered={(SHARD, OTHER_NS)}, awaited={(SHARD, NS)}) == []
    # A swept namespace that no longer serves the model waits for nothing.
    gone = {(SHARD, NS), (SHARD + 1, NS)}
    assert await advance(covered={(SHARD, NS)}, awaited=gone) == [(COMPLETE, 0)]
    # Once no swept namespace serves it, the generation waits for every one that does.
    left = {(SHARD + 1, NS)}
    assert await advance(covered={(SHARD, NS), (SHARD, OTHER_NS)}, awaited=left) == []
    assert await advance(covered=every, awaited=left) == [(COMPLETE, 0)]


@needs_ch
async def test_a_cover_during_the_trainings_re_list_does_not_complete_the_generation(
    cell: Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The training re-lists shard 1, the masking pass covers it, then the training re-lists
    shard 2: the generation, read back from the cell, waits for both, and completes once
    shard 2 is covered too."""
    _, rows = _tree()
    await store.insert(rows, client=cell)
    rec = functools.partial(store.record_row, "o", ORG, "m", 1)
    put = store.insert

    async def insert(rows: Any, *, token: str = "") -> None:
        await put(rows, token=token, client=cell)

    async def relist(
        org: str, org_id: int, model: str, g: Any, shard: int, todo: Any, _: Any
    ) -> None:
        await insert([rec(RELISTED, shard=shard, ns_id=e.ns_id, rows=50) for e in todo])
        if shard == 1:
            await insert([rec(COVERED, shard=1, ns_id=NS)])

    monkeypatch.setattr(app, "relist", relist)
    monkeypatch.setattr(store, "insert", insert)
    slices = {1: [_entry(NS, ("m",))], 2: [_entry(OTHER_NS, ("m",))]}

    async def check() -> GenerationState:
        g = (await store.state(ORG, client=cell)).generations[("m", 1)]
        await app._advance("o", ORG, "m", g, slices, lambda: None)
        return (await store.state(ORG, client=cell)).generations[("m", 1)]

    g = await check()
    assert set(g.relisted) == {(1, NS), (2, OTHER_NS)} and g.covered == {(1, NS)}
    assert g.awaited == {(1, NS), (2, OTHER_NS)} and not g.complete
    assert not (await check()).complete
    await insert([rec(COVERED, shard=2, ns_id=OTHER_NS)])
    assert (await check()).complete


class _Sent:
    """A shard or cell client that records each statement and answers with no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        self.sent.append((sql, dict(params or {}), kw))
        return []

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        self.sent.append((sql, dict(params or {}), kw))
        return 0

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: Any = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {}), kw))

        async def nothing() -> Any:
            for chunk in ():
                yield chunk

        yield nothing()


def _bound(params: Mapping[str, Any], name: str) -> list[Any]:
    """Every value the parameters `name`, `name_1`, ... carry."""
    named = [n for n in params if n == name or n.removeprefix(f"{name}_").isdigit()]
    return [v for n in named for v in params[n]]


async def test_a_default_page_of_keys_is_bound_one_form_fields_worth_a_parameter() -> None:
    """A page of 10,000 versions, a generation's 20,000 lists and 8,000 namespaces or orgs:
    each statement binds them in parameters that each fit one form field, and a delete sends
    them as form fields; together the parameters carry every value once."""
    c = _Sent()
    docs = [(_doc(i), 1_000_000 + i) for i in range(10_000)]
    keys = [(NS, d, cv) for d, cv in docs]
    lists = [domain.list_id(1, i) for i in range(20_000)]
    many = list(range(1, 8_001))
    moved = [(lists[i], NS, d, cv, 0) for i, (d, cv) in enumerate(docs)]
    await store.heads_in(c, ORG, NS, docs, domain.GONE)
    await store.drop_versions(c, ORG, "m", 1, NS, docs, summed=True)
    await store.summed_rows(c, ORG, "m", keys, dim=DIM)
    await store.subtracted(ORG, "m", SHARD, [1], keys, client=c)
    await store.drop_moved(c, ORG, "m", moved)
    await store.leaves(ORG, "m", 1, lists, from_sums=True, client=c)
    await store.list_rows(c, ORG, "m", lists, dim=DIM)
    await store.holders(many, client=c)
    await store.relisted_left(c, ORG, "m", 1, many)
    await store.drop_relisted(c, ORG, "m", 1, many)
    await store.ranges(c, ORG, "m", 1, many, 4)
    await store.range_rows(c, ORG, "m", many, lists[0], 4, dim=DIM)
    await store.namespace_versions(c, ORG, "m", many, limit=10, after=None)
    await store.drop_namespace_model(c, ORG, many, "m")
    await store.forget_namespaces("o", ORG, "m", SHARD, many, client=c)
    await store.drop_restored(c, many)
    await store.drop_restored_namespaces(c, ORG, many)
    for sql, params, kw in c.sent:
        for name, value in params.items():
            if isinstance(value, list):
                assert ch_params.fits(value) and f"{{{name}:Array(" in sql, (sql[:40], name)
        if " DELETE FROM " in sql:
            assert kw == {"form_params": True}
    by_comment = {sql.split(" */")[0].removeprefix("/* content:"): p for sql, p, _ in c.sent}
    assert sorted(_bound(by_comment["org_relist_heads"], "keys")) == docs
    assert sorted(_bound(by_comment["org_summed_rows"], "keys")) == keys
    assert sorted(_bound(by_comment["org_summed_rows"], "versions")) == [cv for _, cv in docs]
    assert sorted(_bound(by_comment["org_lists_subtracted"], "keys")) == keys
    assert sorted(_bound(by_comment["org_list_move"], "keys")) == moved
    assert sorted(_bound(by_comment["org_lists_leaves"], "lists")) == lists
    assert sorted(_bound(by_comment["org_lists_holders"], "org_ids")) == many
    assert sorted(_bound(by_comment["org_ranges"], "ns")) == many
    assert sorted(_bound(by_comment["org_namespace_versions"], "ns")) == many
    assert sorted(_bound(by_comment["org_lists_drop"], "ns")) == many
    assert sorted(_bound(by_comment["org_restore_delete"], "org_ids")) == many
    assert sorted(_bound(by_comment["org_restore_ns_delete"], "ns")) == many
    assert len(c.sent) == 17


class _Codes:
    def __init__(self, sizes: list[int]) -> None:
        self.sizes = sizes

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any) -> None:
        assert table == store.SHARD_TABLE and all(r["summed"] == 1 for r in rows)
        self.sizes.append(len(rows))


def _page(start: int, n: int) -> code_store.CodePage:
    keys = [_doc(start + i) for i in range(n)]
    return code_store.CodePage(
        np.ones(n, dtype=np.int64),
        keys,
        np.asarray([100 + start + i for i in range(n)]),
        np.zeros(n, dtype=np.int64),
        np.ones(n, dtype=np.int64),
        np.zeros(n, dtype=np.int64),
        np.ones(n, dtype=bool),
        np.ones((n, DIM), dtype=np.int8),
    )


async def test_a_check_deletes_what_a_cut_deletion_left_and_counts_a_shard_left_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation 1 is complete, 2 is a stopped training's with its own row, and 3 lost its
    own row to a deletion cut short: 2 and 3 go. The org left shard 4, whose count is
    written as zero."""
    state = OrgState(
        ORG,
        {
            ("m", 1): _generation(),
            ("m", 2): _generation(generation=2, complete=False, ins_ms=1),
            ("m", 4): _generation(generation=4, complete=False, ins_ms=2),
        },
        {SHARD: 10, SHARD + 1: 5},
    )
    done: list[Any] = []

    async def org_entries(org: str) -> list[Entry]:
        return [_entry(NS, ("m",))]

    async def read_state(org_id: int) -> OrgState:
        return state

    async def present(org_id: int) -> set[tuple[str, int]]:
        return {("m", 1), ("m", 2), ("m", 3), ("m", 4)}

    async def writer_client(shard: int) -> Any:
        return object()

    async def org_rows_by_ns(c: Any, org_id: int, ns_ids: Any) -> dict[int, int]:
        return {NS: 12}

    async def drop_levels(org: str, org_id: int, model: str, n: int, levels: Any) -> None:
        done.append(("levels", n, sorted(levels)))

    async def drop_other(c: Any, org_id: int, model: str, keep: Any) -> None:
        done.append(("shard", sorted(keep)))

    async def drop_generation(org: str, org_id: int, model: str, n: int) -> None:
        done.append(("generation", n))

    inserted = Inserted()
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "present", present)
    monkeypatch.setattr(store, "org_rows_by_ns", org_rows_by_ns)
    monkeypatch.setattr(store, "drop_levels", drop_levels)
    monkeypatch.setattr(store, "drop_other", drop_other)
    monkeypatch.setattr(store, "drop_generation", drop_generation)
    monkeypatch.setattr(store, "insert", inserted)
    monkeypatch.setattr(app, "_wait_s", lambda: 0.0)
    await app.check("o", ORG)
    ((counts, _),) = inserted.calls
    assert sorted((r["level"], r["shard"], r["rows"]) for r in counts) == [
        (COUNT, SHARD, 12),
        (COUNT, SHARD + 1, 0),
    ]
    # The newest of 2 and 4 is the one being built: 2 and 3 go, 1 and 4 stay.
    assert done == [
        ("levels", 2, sorted([GENERATION, COMPLETE])),
        ("shard", [1, 4]),
        ("generation", 2),
        ("generation", 3),
    ]


@pytest.mark.parametrize("served_again", [False, True])
async def test_a_model_drop_cut_short_by_a_failed_shard_delete_is_finished_by_the_next_check(
    monkeypatch: pytest.MonkeyPatch, served_again: bool
) -> None:
    """No namespace serves model 'a' any more. A shard that fails its delete cuts the drop
    short once the generation's own and complete rows went: its other rows stay on the cell,
    so the next check finds the model again, deletes its rows on every shard of the org and
    then the rest. That holds when another namespace, on another shard, serves 'a' by the
    next check: the rows left are on the first namespace's shard."""
    # The levels of the org's rows on the cell, by (model, generation).
    cell: dict[tuple[str, int], set[int]] = {("a", 1): {GENERATION, COMPLETE, CENTRE}}
    entries = [_entry(NS, ("m",))]
    done: list[tuple[Any, ...]] = []
    failing = [True]

    async def org_entries(org: str) -> list[Entry]:
        return entries

    async def read_state(org_id: int) -> OrgState:
        own = [k for k, levels in cell.items() if GENERATION in levels]
        return OrgState(ORG, {k: _generation(model=k[0], generation=k[1]) for k in own}, {})

    async def present(org_id: int) -> set[tuple[str, int]]:
        return set(cell)

    async def writer_client(shard: int) -> Any:
        return shard

    async def org_rows_by_ns(c: Any, org_id: int, ns_ids: Any) -> dict[int, int]:
        return {}

    async def slice_rows(c: Any, org_id: int, ns_ids: Any, model: str) -> dict[int, int]:
        return {}  # no code row under 'm': nothing trains

    async def drop_levels(org: str, org_id: int, model: str, n: int, levels: Any) -> None:
        done.append(("levels", model, n, sorted(levels)))
        cell[(model, n)] -= set(levels)

    async def drop_other(shard: int, org_id: int, model: str, keep: Any) -> None:
        if failing[0]:
            failing[0] = False
            raise OperationalError("the shard did not answer")
        done.append(("shard", shard, model, sorted(keep)))

    async def drop_generation(org: str, org_id: int, model: str, n: int) -> None:
        done.append(("generation", model, n))
        del cell[(model, n)]

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "present", present)
    monkeypatch.setattr(store, "org_rows_by_ns", org_rows_by_ns)
    monkeypatch.setattr(store, "slice_rows", slice_rows)
    monkeypatch.setattr(store, "drop_levels", drop_levels)
    monkeypatch.setattr(store, "drop_other", drop_other)
    monkeypatch.setattr(store, "drop_generation", drop_generation)
    monkeypatch.setattr(store, "insert", Inserted())
    monkeypatch.setattr(app, "_wait_s", lambda: 0.0)
    with pytest.raises(OperationalError):
        await app.check("o", ORG)
    assert done == [("levels", "a", 1, sorted([GENERATION, COMPLETE]))]
    assert cell == {("a", 1): {CENTRE}}
    shards = [SHARD]
    if served_again:
        other = _entry(OTHER_NS, ("a",))
        entries.append(replace(other, shards=(ShardRange(0, 0, SHARD + 1),)))
        shards.append(SHARD + 1)
    await app.check("o", ORG)
    assert done[1:] == [("shard", s, "a", []) for s in shards] + [("generation", "a", 1)]
    assert cell == {}


async def test_a_move_never_lands_in_an_emptied_list_and_deletes_only_what_it_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = domain.list_id(1, 0)
    emptied, filled = first, first + 1
    g = _generation()
    rows = store.ListRows(
        np.asarray([emptied, emptied]),
        np.asarray([NS, NS]),
        [_doc(1), _doc(2)],
        np.asarray([101, 102]),
        np.asarray([0, 0]),
        np.asarray([1, 1]),
        np.asarray([0, 0]),
        np.ones((2, DIM), dtype=np.int8),
    )
    moved_out: list[Any] = []
    put: list[int] = []
    excluded: list[Any] = []

    async def held_lists(c: Any, org_id: int, model: str, generation: int) -> set[int]:
        return {emptied, filled}

    async def filled_lists(org_id: int, model: str, generation: int) -> set[int]:
        return {filled}

    async def list_rows(c: Any, org_id: int, model: str, lists: Any, *, dim: int) -> Any:
        assert lists == [emptied]
        return rows

    async def assign(org_id: int, model: str, g: Any, values: Any, *, exclude: Any) -> Any:
        excluded.append(set(exclude))
        # The second row's middle nodes hold no other list: it stays.
        return [filled, emptied]

    async def drop_moved(c: Any, org_id: int, model: str, keys: Any) -> None:
        moved_out.extend(keys)

    async def heads_in(*_: Any) -> set[Any]:
        return set()

    async def drop_versions(*_: Any, **__: Any) -> None:
        return None

    class Shard:
        async def insert(self, table: str, out: list[dict[str, Any]], *_: Any) -> None:
            put.extend(r["list"] for r in out)

    monkeypatch.setattr(store, "held_lists", held_lists)
    monkeypatch.setattr(store, "filled_lists", filled_lists)
    monkeypatch.setattr(store, "list_rows", list_rows)
    monkeypatch.setattr(app, "assign", assign)
    monkeypatch.setattr(store, "drop_moved", drop_moved)
    monkeypatch.setattr(store, "heads_in", heads_in)
    monkeypatch.setattr(store, "drop_versions", drop_versions)
    client: Any = Shard()
    assert await app._move_lists(client, ORG, "m", g) == 1
    assert excluded == [{emptied}] and put == [filled]
    assert moved_out == [(emptied, NS, _doc(1), 101, 0)]


# -- the writer and the search on fakes ----------------------------------------------------


async def test_a_writer_codes_into_the_complete_and_the_building_generation_and_no_set_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunk = vl.ChunkVector(_doc(1), 9, 0, "m", np.ones(DIM, dtype=np.int8))
    coded = [ToCode(chunk, 2)]
    states = {
        ORG: OrgState(
            ORG,
            {
                ("m", 1): _generation(),
                ("m", 2): _generation(generation=2, complete=False, relisted={}, covered=set()),
                ("m", 5): _generation(generation=5, complete=False),
            },
            {},
        ),
        ORG + 1: OrgState(ORG + 1, {}, {}),
    }

    async def cached(org_id: int) -> OrgState:
        return states[org_id]

    assigned: list[int] = []

    async def assign(org_id: int, model: str, g: GenerationState, values: Any, **_: Any) -> Any:
        assigned.append(g.generation)
        return [domain.list_id(g.generation, 0)] * len(values)

    monkeypatch.setattr(app, "cached_state", cached)
    monkeypatch.setattr(app, "assign", assign)
    rows = await app.code_rows(ORG, NS, coded)
    # Generation 2 is a stopped training's, older than the one being built: the next check
    # deletes it, and no writer codes into it.
    assert sorted(r["list"] >> GENERATION_SHIFT for r in rows) == [1, 5]
    assert all(r["summed"] == 0 and r["group_index"] == 2 for r in rows)
    assigned.clear()
    assert await app.code_rows(ORG + 1, NS, coded) == [] and assigned == []
    assert await app.code_rows(ORG, NS, []) == []


async def test_a_writer_starts_its_orgs_check_at_most_once_an_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[tuple[str, int]] = []

    async def run(org: str, org_id: int) -> None:
        started.append((org, org_id))

    monkeypatch.setattr(app, "run", run)
    monkeypatch.setattr(settings, "content_training_check_seconds", 600)
    team = Entry("o", "team", ORG, NS, (), "active", generation=1, writer_buckets=1)
    for entry in (team, team, replace(team, namespace="ops"), replace(team, org_id=ORG + 1)):
        app.start_check(entry)
    await asyncio.sleep(0)
    assert started == [("o", ORG), ("o", ORG + 1)]


async def test_an_orgs_check_runs_as_the_orgs_own_and_not_the_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check belongs to no batch, so its statements carry their own tag and the org's
    tenant key, and the batch that started it keeps its own. They send no quota key: a
    content shard meters a select with one as that org's search CPU. Fails when the
    check counts under the `-` tenant key: the checks of every org would then share the
    slots the tenant reserve leaves one key."""
    from server.core import tenant_pool

    seen: list[tuple[str, str, str]] = []
    checked = asyncio.Event()

    async def take(name: str, **_kw: Any) -> None:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        checked.set()

    monkeypatch.setattr(app.leases, "take", take)
    team = Entry("o", "team", ORG, NS, (), "active", generation=1, writer_buckets=1)

    async def batch() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.write req-1")
        ch.set_quota_key("o:alice")
        app.start_check(team)
        await checked.wait()
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(batch()) == ("knowledge.write req-1", "o:alice", "-")
    assert seen == [("content_org_lists", "", "o")]


def _shards() -> dict[int, content_search._Shard]:
    out = {}
    for shard, ns in ((1, NS), (2, OTHER_NS)):
        s = content_search._Shard(shard, [])
        s.stats = {ns: SliceStats(ns, "m", 64, 1000, 600)}
        s.planned = vector_leg.Plan([Slice(ns, "m", 8)], 4)
        out[shard] = s
    return out


async def test_a_whole_org_search_reads_the_org_lists_where_they_cover_every_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def search_lists(org_id: int, model: str, query: Any, **kw: Any) -> Any:
        asked.append({"model": model, **kw})
        return (5, 9), frozenset({(1, NS), (2, NS)})

    monkeypatch.setattr(app, "search_lists", search_lists)
    shards = _shards()
    vectors = {"m": code_store.leg_query(np.ones(8, dtype=np.float32))}
    await content_search._org_arm(ORG, shards, vectors, float("inf"))
    assert asked == [{"model": "m", "readable_rows": 1200, "share": 0.6}]
    assert shards[1].planned.org_lists == (5, 9) and shards[1].planned.slices
    # Shard 2's namespace joined after the generation was complete and is not covered yet.
    assert shards[2].planned.org_lists is None
    # A shard with one covered namespace and one not reads its slices' own lists.
    shards = _shards()
    shards[1].stats[NS + 1] = SliceStats(NS + 1, "m", 64, 1000, 600)
    await content_search._org_arm(ORG, shards, vectors, float("inf"))
    assert all(s.planned.org_lists is None for s in shards.values())


async def test_a_whole_org_search_reads_its_own_lists_across_models_or_when_the_org_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the cell did not answer")

    monkeypatch.setattr(app, "search_lists", failing)
    shards = _shards()
    vectors = {"m": code_store.leg_query(np.ones(8, dtype=np.float32))}
    await content_search._org_arm(ORG, shards, vectors, float("inf"))
    assert all(s.planned.org_lists is None for s in shards.values())
    shards[2].stats = {OTHER_NS: SliceStats(OTHER_NS, "n", 64, 1000, 600)}
    called: list[Any] = []

    async def search_lists(*a: Any, **kw: Any) -> Any:
        called.append(a)
        return (1,), frozenset({(1, NS), (2, OTHER_NS)})

    monkeypatch.setattr(app, "search_lists", search_lists)
    await content_search._org_arm(ORG, shards, vectors, float("inf"))
    assert called == [] and all(s.planned.org_lists is None for s in shards.values())


async def test_search_lists_takes_the_org_arm_only_from_a_complete_set_and_the_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = np.random.default_rng(6)
    tree = domain.build_tree(_clustered(rng, 8, 30), 16, min_rows=4, seed=2)
    rows = store.tree_rows("o", ORG, "m", tree, generation=1, rows=240)
    tops = [TopNode(r["list"], r["centre"], r["scale"]) for r in rows if r["level"] == domain.TOP]
    mids = [
        MidNode(r["list"], r["parent"], r["first"], r["lists"], r["centre"], r["scale"])
        for r in rows
        if r["level"] == domain.MID
    ]
    g = _generation(lists=len(tree.leaves), top=tops, mid=mids)
    state = OrgState(ORG, {("m", 1): g}, {SHARD: 1000})

    async def cached(org_id: int) -> OrgState:
        return state

    async def leaves(org_id: int, model: str, generation: int, ranges: Any, **_: Any) -> Any:
        ids = [domain.list_id(1, i) for i in range(len(tree.leaves))]
        return domain.Leaves(np.asarray(ids), tree.leaves.astype(np.float64))

    monkeypatch.setattr(app, "cached_state", cached)
    monkeypatch.setattr(store, "leaves", leaves)
    app._LEAVES.clear()
    query = tree.leaves[0]
    found = await app.search_lists(ORG, "m", query, readable_rows=200, share=0.2)
    assert found is not None
    lists, covered = found
    assert covered == frozenset({(SHARD, NS)}) and domain.list_id(1, 0) in lists
    assert await app.search_lists(ORG, "m", query, readable_rows=100, share=0.1) is None
    assert await app.search_lists(ORG, "n", query, readable_rows=200, share=0.2) is None
    state = OrgState(ORG, {("m", 1): _generation(complete=False)}, {SHARD: 1000})
    assert await app.search_lists(ORG, "m", query, readable_rows=900, share=0.9) is None


def _forked(monkeypatch: pytest.MonkeyPatch) -> tuple[GenerationState, int, list[list[int]]]:
    """A complete generation on the cell's fakes, of two top nodes with one middle node
    each: the first holds one list, the second the next two, its centre between theirs. A
    row or a query at the second list's centre is nearer the first top node than the second.
    The generation, its first list, and the lists each read of the cell's leaves asks for."""
    first = domain.list_id(1, 0)
    tops = [TopNode(0, [100, 0], 0.01), TopNode(1, [14, 99], 0.01)]
    mids = [MidNode(0, 0, first, 1, [100, 0], 0.01), MidNode(1, 1, first + 1, 2, [14, 99], 0.01)]
    g = _generation(lists=3, dim=2, top=tops, mid=mids)
    state = OrgState(ORG, {("m", 1): g}, {SHARD: 1000})
    centres = np.asarray([[1.0, 0.0], [0.8, 0.6], [-0.6, 0.8]])
    asked: list[list[int]] = []

    async def cached(org_id: int) -> OrgState:
        return state

    async def leaves(org_id: int, model: str, generation: int, wanted: Any, **_: Any) -> Any:
        asked.append(list(wanted))
        return domain.Leaves(np.asarray([first, first + 1, first + 2]), centres)

    monkeypatch.setattr(app, "cached_state", cached)
    monkeypatch.setattr(store, "leaves", leaves)
    return g, first, asked


async def test_a_writer_looks_a_row_up_under_as_many_nodes_as_the_trees_beam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`content_org_tree_beam` is how many top nodes, then middle nodes under them, a row is
    looked up under: a beam of one reads the lists of the nearest top node and joins one of
    them, a beam of two reads both nodes' lists and joins the nearest of all."""
    g, first, asked = _forked(monkeypatch)
    row = np.asarray([[80, 60]], dtype=np.int8)
    monkeypatch.setattr(settings, "content_org_tree_beam", 1)
    assert await app.assign(ORG, "m", g, row) == [first]
    app._LEAVES.clear()
    monkeypatch.setattr(settings, "content_org_tree_beam", 2)
    assert await app.assign(ORG, "m", g, row) == [first + 1]
    assert asked == [[first], [first, first + 1, first + 2]]


async def test_a_search_reads_the_lists_under_as_many_top_nodes_as_the_trees_beam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole-org search probes only lists under the `content_org_tree_beam` top nodes
    nearest its query: a beam of one never reaches the nearest list, under the other node."""
    _, first, asked = _forked(monkeypatch)
    query = np.asarray([0.8, 0.6])
    monkeypatch.setattr(settings, "content_org_tree_beam", 1)
    found = await app.search_lists(ORG, "m", query, readable_rows=1000, share=1.0)
    assert found is not None and found[0] == (first,)
    app._LEAVES.clear()
    monkeypatch.setattr(settings, "content_org_tree_beam", 2)
    found = await app.search_lists(ORG, "m", query, readable_rows=1000, share=1.0)
    assert found is not None and first + 1 in found[0]
    assert asked == [[first], [first, first + 1, first + 2]]


async def test_search_lists_takes_the_org_arm_at_the_share_its_setting_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that reads a fifth of the org's rows reads the org's lists while
    `knowledge_content_org_lists_min_share` is below that share, and the namespaces' own
    lists once it is above."""
    _forked(monkeypatch)
    query = np.asarray([0.8, 0.6])
    monkeypatch.setattr(settings, "knowledge_content_org_lists_min_share", 0.1)
    assert await app.search_lists(ORG, "m", query, readable_rows=200, share=0.2) is not None
    monkeypatch.setattr(settings, "knowledge_content_org_lists_min_share", 0.3)
    assert await app.search_lists(ORG, "m", query, readable_rows=200, share=0.2) is None


# -- a restore -----------------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [False, True])
def test_a_clickhouse_restore_drops_every_set_under_the_postgres_authority_alone(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    dropped: list[bool] = []

    async def after_restore() -> None:
        dropped.append(True)

    monkeypatch.setattr(pg, "enabled", lambda: enabled)
    monkeypatch.setattr(app, "after_restore", after_restore)
    steps: list[cli_restore.StepTime] = []
    assert asyncio.run(cli_restore._org_lists_reset(steps)) == 0
    assert dropped == ([True] if enabled else [])
    assert [s.step for s in steps] == (["org_lists_reset"] if enabled else [])


@needs_ch
async def test_a_shard_restore_drops_the_sets_of_the_orgs_it_names_that_hold_one(
    cell: Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ORG holds a set and a count, ORG + 1 holds none and ORG + 2 is not restored: a
    restore of ORG's and ORG + 1's rows on a shard drops ORG's own rows, forgets its cached
    state, waits once for the readers and then drops the rest, and keeps ORG + 2's; one of
    ORG + 1's alone drops and waits for nothing."""
    tree, rows = _tree()
    other = store.tree_rows("p", ORG + 2, "m", tree, generation=1, rows=240)
    await store.insert(
        [*rows, store.record_row("o", ORG, "", 0, COUNT, shard=3, rows=300), *other],
        client=cell,
    )
    waits: list[float] = []

    def wait_s() -> float:
        waits.append(0.0)
        return 0.0

    monkeypatch.setattr(ch, "get_client", lambda: cell)
    monkeypatch.setattr(app, "_wait_s", wait_s)
    before = await store.state(ORG, client=cell)
    chunk = vl.ChunkVector(_doc(1), 9, 0, "m", np.ones(DIM, dtype=np.int8))
    drop_orgs = store.drop_orgs
    steps: list[Sequence[int]] = []

    async def dropped(orgs: Mapping[int, str], levels: Sequence[int] = ()) -> None:
        if not levels:
            # Once the readers have waited: no read finds the set, and a writer that read
            # it before still finds the lists it codes into.
            assert waits == [0.0] and app._STATES.get(ORG) is None
            assert (await store.state(ORG, client=cell)).generations == {}
            app._STATES.put(ORG, before)
            app._LEAVES.clear()
            assert len(await app.code_rows(ORG, NS, [ToCode(chunk, 0)])) == 1
            app._STATES.pop(ORG)
        steps.append(levels)
        await drop_orgs(orgs, levels)

    monkeypatch.setattr(store, "drop_orgs", dropped)
    await app.after_shard_restore({ORG + 1: "q"}, _Sent(), SHARD, [])
    assert waits == [] and await store.holders([ORG, ORG + 2], client=cell) == {ORG, ORG + 2}
    app._STATES.put(ORG, before)
    await app.after_shard_restore({ORG: "o", ORG + 1: "q"}, _Sent(), SHARD, [])
    assert waits == [0.0] and steps == [[GENERATION, COMPLETE], ()]
    assert await store.holders([ORG, ORG + 2], client=cell) == {ORG + 2}
    left = await cell.query_all("SELECT DISTINCT org_id FROM loom.content_org_lists")
    assert {int(r["org_id"]) for r in left} == {ORG + 2}


async def test_a_shard_restore_deletes_the_restored_orgs_rows_after_their_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ORG holds a set and ORG + 1 none. Once both deletes of ORG's set ran, the restored
    shard's `vector_codes_org` rows of both orgs go in one statement, then the restored
    namespaces' rows on their other shards, one statement an org and shard. With no set
    held the rows go at once."""
    steps: list[str] = []

    class Restored(_Sent):
        def __init__(self, shard: int) -> None:
            super().__init__()
            self.shard = shard

        async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
            steps.append(f"{sql.split(' */')[0].removeprefix('/* content:')} {self.shard}")
            return await super().execute(sql, params, **kw)

    others = {s: Restored(s) for s in (SHARD + 1, SHARD + 2)}

    async def writer_client(shard: int) -> Any:
        return others[shard]

    async def holders(org_ids: Any, **_kw: Any) -> set[int]:
        return {ORG} & set(org_ids)

    async def drop_orgs(orgs: Mapping[int, str], levels: Sequence[int] = ()) -> None:
        assert orgs == {ORG: "o"}
        steps.append(f"drop_orgs {list(levels)}")

    def restoring(org_id: int, ns_id: int, *shards: int) -> Entry:
        ranges = tuple(ShardRange(b, b, s) for b, s in enumerate(shards))
        return Entry("o", f"ns{ns_id}", org_id, ns_id, ranges, "restoring", 1, len(shards))

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "holders", holders)
    monkeypatch.setattr(store, "drop_orgs", drop_orgs)
    monkeypatch.setattr(app, "_wait_s", lambda: 0.0)
    restored = [
        restoring(ORG, NS, SHARD, SHARD + 1),
        restoring(ORG, NS + 1, SHARD),
        restoring(ORG + 1, NS + 2, SHARD + 2, SHARD, SHARD + 1),
        restoring(ORG, NS + 3, SHARD + 1, SHARD),
    ]
    c = Restored(SHARD)
    await app.after_shard_restore({ORG: "o", ORG + 1: "q"}, c, SHARD, restored)
    assert steps == [
        f"drop_orgs {[GENERATION, COMPLETE]}",
        "drop_orgs []",
        f"org_restore_delete {SHARD}",
        f"org_restore_ns_delete {SHARD + 1}",
        f"org_restore_ns_delete {SHARD + 1}",
        f"org_restore_ns_delete {SHARD + 2}",
    ]
    [(sql, params, kw)] = c.sent
    assert sql.startswith("/* content:org_restore_delete */ DELETE FROM vector_codes_org WHERE ")
    assert sorted(_bound(params, "org_ids")) == [ORG, ORG + 1] and kw == {"form_params": True}
    deleted = [
        (shard, p["org_id"], sorted(_bound(p, "ns")))
        for shard, client in sorted(others.items())
        for sql, p, _ in client.sent
    ]
    assert deleted == [
        (SHARD + 1, ORG, [NS, NS + 3]),
        (SHARD + 1, ORG + 1, [NS + 2]),
        (SHARD + 2, ORG + 1, [NS + 2]),
    ]
    steps.clear()
    await app.after_shard_restore({ORG + 1: "q"}, Restored(SHARD), SHARD, [])
    assert steps == [f"org_restore_delete {SHARD}"]


def test_the_cells_rows_are_the_levels_the_state_reads() -> None:
    assert {GENERATION, COMPLETE, RELISTED, SUMMED, COVERED, COUNT} <= set(store._STATE_LEVELS)
    assert FINE not in store._STATE_LEVELS and SUBTRACTED not in store._STATE_LEVELS
    assert CENTRE not in store._STATE_LEVELS


@pytest.mark.parametrize("stop", ["", "fenced", "gate shut"])
async def test_a_check_stops_once_a_move_fences_its_org_or_the_cell_gate_shuts(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    # Both cells of a move between them reach the org's shards: only the one that serves the
    # org checks its lists, and a process whose gate is shut may not have read the fence.
    class _Lease:
        held = True

        async def release(self) -> None:
            return None

    async def take(*_a: Any, **_k: Any) -> _Lease:
        return _Lease()

    seen: list[bool] = []

    async def check(org: str, org_id: int, *, held: Any) -> None:
        seen.append(held())

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(org_registry, "fenced", lambda org: stop == "fenced" and org == "o")
    monkeypatch.setattr(org_registry, "gate_shut", lambda: stop == "gate shut")
    monkeypatch.setattr(app, "check", check)
    await app.run("o", ORG)
    assert seen == [not stop]


async def test_a_check_stopped_before_it_begins_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The counts and a dropped model's deletes come before the first model's step.
    async def org_entries(org: str) -> list[Entry]:
        raise AssertionError("a stopped check reads no namespace")

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    with pytest.raises(app.Stopped):
        await app.check("o", ORG, held=lambda: False)


async def test_a_check_stopped_during_a_dropped_model_finishes_it_and_drops_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The check asks for a stop between models only: a move that fences the org during a
    # model's drop lets that drop finish, and the stop lands before the next model's.
    done: list[tuple[Any, ...]] = []
    holding = [True]

    async def org_entries(org: str) -> list[Entry]:
        return [_entry(NS, ("m",))]

    async def read_state(org_id: int) -> OrgState:
        return OrgState(ORG, {}, {})

    async def present(org_id: int) -> set[tuple[str, int]]:
        return {("a", 1), ("b", 1)}

    async def writer_client(shard: int) -> Any:
        return CLIENT

    async def org_rows_by_ns(c: Any, org_id: int, ns_ids: Any) -> dict[int, int]:
        return {NS: 1}

    async def drop_other(c: Any, org_id: int, model: str, keep: Any) -> None:
        done.append(("shard", model))
        holding[0] = False  # a move fences the org while the drop runs

    async def drop_generation(org: str, org_id: int, model: str, n: int) -> None:
        done.append(("generation", model, n))

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "state", read_state)
    monkeypatch.setattr(store, "present", present)
    monkeypatch.setattr(store, "org_rows_by_ns", org_rows_by_ns)
    monkeypatch.setattr(store, "drop_other", drop_other)
    monkeypatch.setattr(store, "drop_generation", drop_generation)
    monkeypatch.setattr(store, "insert", Inserted())
    monkeypatch.setattr(app, "_wait_s", lambda: 0.0)
    with pytest.raises(app.Stopped):
        await app.check("o", ORG, held=lambda: holding[0])
    assert done == [("shard", "a"), ("generation", "a", 1)]

"""The copy fill (`server/knowledge/app/vector_copy_fill.py`): the walk along a cursor, the
settle, the catch-up and `ready`, over a fake copy store and state row, and a batch's
statements on clickhouse-local against the tables of schemas/schema.sql.

A defect these fail on: a walk that skips or repeats an address, one that writes
`ready` before a write that read the gate shut could have ended, a catch-up that misses
a row such a write left out, a batch past the address bound, a clustered batch that
stores its rows in the fresh tier, reads an address's rows whole past its row bound or
leaves the rest of them behind, a batch or a write of the state row that follows no
batch going on after its `before` refused it, a clustered batch that inserts after its
fill limit, a copy row without its chunk row's label columns, and a copy insert that
names other columns than a chunk write's.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf
from server.knowledge.app import vector_copy_fill as fill
from server.knowledge.domain.vector_copy import COPY_COLUMNS
from server.knowledge.store import vector_copy as copy_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS, MODEL = "acme", "docs", "m1"
local = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
SETTLE_MS = 60_000


class _World:
    """The chunk rows of each address, the addresses the copy holds, and the namespace's
    `copy/documents` row."""

    def __init__(self, chunks: dict[str, int]) -> None:
        self.chunks = dict(chunks)
        self.copied: dict[str, int] = {}  # address -> cluster id of its rows
        self.rows_copied: set[tuple[str, int]] = set()  # (address, chunk)
        self.state: dict[str, Any] | None = None
        self.age_ms = 0
        self.batches: list[list[str]] = []
        self.inserted: list[dict[str, Any]] = []
        self.asked: list[int] = []

    # copy store
    async def fill_uris(self, org, namespace, *, model, after, uris):
        self.asked.append(uris)
        found = sorted(u for u in self.chunks if u > after)[:uris]
        return [(u, self.chunks[u]) for u in found]

    async def fill_copy(self, org, namespace, *, model, uris):
        self.batches.append(list(uris))
        for u in uris:
            self.copied.setdefault(u, 0)
            self.rows_copied.update((u, i) for i in range(self.chunks[u]))

    async def missing_copy(self, org, namespace, *, model, uris):
        return sum(self.chunks[u] for u in uris if u not in self.copied)

    async def fill_rows(self, org, namespace, *, model, uris, rows):
        self.batches.append(list(uris))
        lacking = [(u, i) for u in uris for i in range(self.chunks[u])]
        return [_chunk(u, i, model) for u, i in lacking if (u, i) not in self.rows_copied][:rows]

    async def insert_copy_rows(self, rows):
        self.inserted.extend(rows)
        for r in rows:
            self.copied[r["source_uri"]] = r["cid"]
            self.rows_copied.add((r["source_uri"], r["chunk_idx"]))

    async def cluster_sizes(self, org, namespace, *, model):
        return {0: sum(self.chunks[u] for u in self.copied)}

    # state
    async def copy_state(self, org, namespace):
        if self.state is None:
            return "", {}, 0
        return self.state["value"], dict(self.state["detail"]), self.age_ms

    async def write(self, org, namespace, value, detail, *, actor, start=False):
        self.state = {"value": value, "detail": dict(detail)}
        if start or value != vi.BACKFILLING or detail.get("phase") == fill.PHASE_SETTLE:
            self.age_ms = 0


def _chunk(uri: str, idx: int, model: str) -> dict[str, Any]:
    # the vector points at the cluster its address names: `x` rows near the first axis
    vector = [1.0, 0.1, 0.0, 0.0] if uri.startswith("x") else [0.1, 1.0, 0.0, 0.0]
    return {
        "org": ORG,
        "namespace": NS,
        "embedding_model": model,
        "source_uri": uri,
        "chunk_idx": idx,
        "doc_version": 1,
        "hidden": 0,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "embed_input_sha256": "",
        "embedding": vector,
        "embedding_dim": 4,
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    def _install(chunks: dict[str, int]) -> _World:
        w = _World(chunks)
        for name in ("fill_uris", "fill_copy", "missing_copy", "fill_rows", "cluster_sizes"):
            monkeypatch.setattr(copy_repo, name, getattr(w, name))
        monkeypatch.setattr(copy_repo, "insert_copy_rows", w.insert_copy_rows)
        monkeypatch.setattr(fill, "copy_state", w.copy_state)
        monkeypatch.setattr(fill, "_write", w.write)
        monkeypatch.setattr(fill, "settle_ms", lambda: SETTLE_MS)
        return w

    return _install


async def _always() -> bool:
    return True


async def _walk(cents: ivf.Centroids | None = None, **over: Any) -> str:
    kwargs: dict[str, Any] = {
        "model": MODEL,
        "cents": cents,
        "spent": lambda: False,
        "before": _always,
        "actor": "process:test",
    }
    return await fill.walk(ORG, NS, **(kwargs | over))


async def test_the_walk_follows_the_cursor_settles_catches_up_and_writes_ready(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fill, "FILL_URIS_MAX", 2)
    w = world({"a": 1, "b": 2, "c": 1, "d": 3, "e": 1})

    assert await _walk() == vi.BACKFILLING
    assert w.batches == [["a", "b"], ["c", "d"], ["e"]]
    assert w.state["detail"] == {
        "phase": fill.PHASE_SETTLE,
        "cursor": "",
        "copied": 8,
        "model": MODEL,
    }

    # a write that read the gate shut may still be running
    w.age_ms = SETTLE_MS - 1
    assert await _walk() == "waiting"
    assert len(w.batches) == 3

    # it left one address out: the catch-up copies it and walks again
    w.chunks["bb"] = 2
    w.age_ms = SETTLE_MS
    assert await _walk() == vi.BACKFILLING
    assert w.state["detail"]["phase"] == fill.PHASE_CATCH_UP
    assert w.state["detail"]["cursor"] == "" and w.state["detail"]["caught"] == 0
    assert "bb" in w.copied

    # a catch-up that copies nothing is the last
    assert await _walk() == vi.READY
    assert w.state == {"value": vi.READY, "detail": {"model": MODEL, "copied": 10, "total": 10}}
    batches = len(w.batches)
    assert await _walk() == vi.READY
    assert len(w.batches) == batches


async def test_a_walk_of_another_model_starts_again_and_a_spent_pass_stops_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fill, "FILL_URIS_MAX", 1)
    w = world({"a": 1, "b": 1})
    w.state = {"value": vi.READY, "detail": {"model": "m0", "total": 9}}
    turns = iter([False, True])

    assert await _walk(spent=lambda: next(turns)) == vi.BACKFILLING
    assert w.batches == [["a"]]
    assert w.state["detail"] == {
        "phase": fill.PHASE_WALK,
        "cursor": "a",
        "copied": 1,
        "model": MODEL,
    }

    # another process continues where the row says
    assert await _walk() == vi.BACKFILLING
    assert w.batches == [["a"], ["b"]]


async def test_a_batch_reads_at_most_the_address_bound(world: Any) -> None:
    w = world({f"u{i:04d}": 1 for i in range(1_500)})
    await _walk()
    assert set(w.asked) == {fill.FILL_URIS_MAX} == {1_000}
    assert [len(b) for b in w.batches] == [1_000, 500]


async def test_a_clustered_batch_carries_each_rows_cluster_and_band(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world({"xa": 2, "yb": 1, "yc": 3})
    threaded: list[Any] = []
    real = asyncio.to_thread

    async def to_thread(fn: Any, *args: Any) -> Any:
        threaded.append(fn)
        return await real(fn, *args)

    monkeypatch.setattr(fill.asyncio, "to_thread", to_thread)
    cents = ivf.Centroids(
        generation=3,
        matrix=ivf.unit_rows(np.asarray([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float32)),
        ids=np.asarray([7, 9], dtype=np.uint32),
        sizes={7: 10, 9: 10},
        band=72,
    )

    assert await _walk(cents) == vi.BACKFILLING

    assert threaded == [ivf.assign_rows]
    assert {(r["source_uri"], r["cid"], r["band"]) for r in w.inserted} == {
        ("xa", 7, 72),
        ("yb", 9, 72),
        ("yc", 9, 72),
    }
    assert len(w.inserted) == 6
    assert w.state["detail"]["copied"] == 6


def test_a_clustered_batch_holds_about_its_row_bound_and_one_address_at_least() -> None:
    bound = fill.FILL_ROWS_CLUSTERED
    found = [("a", bound - 10), ("b", 10), ("c", 1), ("d", 1)]
    assert fill._batch_uris(found, rows=bound) == ["a", "b"]
    assert fill._batch_uris([("big", bound * 3), ("b", 1)], rows=bound) == ["big"]
    assert fill._batch_uris(found, rows=0) == ["a", "b", "c", "d"]


async def test_an_address_of_more_rows_than_a_batch_is_read_a_batch_at_a_time(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clustered batch reads at most its row bound: the cursor stays on the address
    until a read comes back short, so each of its rows is copied once."""
    monkeypatch.setattr(fill, "FILL_ROWS_CLUSTERED", 4)
    w = world({"xa": 10, "yb": 1})
    cents = ivf.Centroids(
        generation=1,
        matrix=ivf.unit_rows(np.asarray([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float32)),
        ids=np.asarray([1, 2], dtype=np.uint32),
        sizes={1: 1, 2: 1},
        band=0,
    )
    cursors: list[str] = []
    write = w.write

    async def written(*args: Any, **kwargs: Any) -> None:
        await write(*args, **kwargs)
        cursors.append(w.state["detail"]["cursor"])

    monkeypatch.setattr(fill, "_write", written)

    assert await _walk(cents) == vi.BACKFILLING

    assert w.batches == [["xa"], ["xa"], ["xa"], ["yb"]]
    assert cursors == ["", "", "", "xa", "yb", ""]  # the start, each batch, the settle
    keys = [(r["source_uri"], r["chunk_idx"]) for r in w.inserted]
    assert len(keys) == len(set(keys)) == 11
    assert w.state["detail"]["copied"] == 11


def test_a_batch_of_wide_vectors_holds_fewer_rows() -> None:
    """A batch's vectors are Python floats until its insert: past 1,024 values a
    vector, a batch holds as many values as 4,096 rows of 1,024."""
    assert fill.batch_rows(256) == fill.batch_rows(1_024) == fill.FILL_ROWS_CLUSTERED
    assert fill.batch_rows(3_072) == 1_365
    assert fill.batch_rows(3_072) * 3_072 <= fill.BATCH_VALUES
    assert fill.batch_rows(10**7) == 1


async def test_a_batch_its_before_refuses_copies_nothing(world: Any) -> None:
    w = world({"a": 1})

    async def refuse() -> bool:
        return False

    assert await _walk(before=refuse) == "waiting"
    assert w.batches == [] and w.copied == {} and w.state is None

    # a walk under way: its batch copies nothing and moves no cursor
    w.state = {"value": vi.BACKFILLING, "detail": {"phase": fill.PHASE_WALK, "model": MODEL}}
    assert await _walk(before=refuse) == "waiting"
    assert w.batches == [] and w.copied == {} and "cursor" not in w.state["detail"]


async def test_the_walks_last_write_waits_for_its_before(world: Any) -> None:
    """The write that ends a walk follows no batch: it begins as a batch does, so a
    reset since leaves the row as it was, never `ready` after an erasure deleted it."""
    w = world({"a": 1})
    w.state = {
        "value": vi.BACKFILLING,
        "detail": {"phase": fill.PHASE_CATCH_UP, "cursor": "a", "caught": 0, "model": MODEL},
    }
    asked: list[str] = []

    async def refuse() -> bool:
        asked.append("before")
        return False

    held = dict(w.state)
    assert await _walk(before=refuse) == "waiting"
    assert asked == ["before"] and w.state == held and w.batches == []

    assert await _walk() == vi.READY


async def test_a_clustered_batch_past_its_insert_bound_inserts_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world({"xa": 1})
    monkeypatch.setattr(fill, "INSERT_BY_SECONDS", -1.0)
    cents = ivf.Centroids(
        generation=1,
        matrix=np.asarray([[1, 0, 0, 0]], dtype=np.float32),
        ids=np.asarray([1], dtype=np.uint32),
        sizes={1: 1},
        band=0,
    )
    assert await _walk(cents) == vi.BACKFILLING
    assert w.inserted == []
    assert w.state["detail"]["cursor"] == ""
    assert fill.INSERT_BY_SECONDS < copy_repo.FILL_SECONDS


def _select_list(sql: str) -> list[str]:
    """The values of an `INSERT ... SELECT`'s select list, split at its top-level commas."""
    body = sql.split(") SELECT ", 1)[1].split(" FROM ", 1)[0]
    values, depth, at = [], 0, 0
    for i, c in enumerate(body):
        depth += c in "([{"
        depth -= c in ")]}"
        if c == "," and not depth:
            values.append(body[at:i].strip())
            at = i + 1
    return [*values, body[at:].strip()]


def _copy_inserts() -> list[str]:
    """Every statement of the copy store that inserts into the copy."""
    revisions = [
        copy_repo.copy_revision_sql(from_copy=c, in_place=p, flagged=f)
        for c in (False, True)
        for p in (False, True)
        for f in (False, True)
    ]
    found = [
        v
        for v in vars(copy_repo).values()
        if isinstance(v, str) and v.startswith("INSERT INTO loom.chunk_ivf") and ") SELECT " in v
    ]
    assert len(found) >= 3  # the fill's and the revisions'
    return [*found, *revisions]


def test_every_copy_insert_names_the_write_columns_and_the_stamps() -> None:
    """Each copy insert names the columns a chunk write sets, in order, and the
    stamps; its select list holds one value for each, and none places the partition."""
    columns = (*COPY_COLUMNS, *STAMP_COLUMNS)
    for sql in _copy_inserts():
        named = re.search(r"INSERT INTO loom\.chunk_ivf \(([^)]*)\)", sql)
        assert named is not None
        assert tuple(c.strip() for c in named.group(1).split(",")) == columns, sql
        assert len(_select_list(sql)) == len(columns), sql
        assert "part_key" not in sql


_TABLES = (
    "SET enable_quantized_codec = 1",
    ddl("chunks"),
    ddl("chunk_ivf"),
    ddl("chunk_supersessions"),
)
DIM = 3072


def _stored_chunk(uri: str, idx: int, *, labelled: bool) -> dict[str, Any]:
    """A chunk row as a write stores it: an `x` address's vector near the first axis,
    any other's near the second; a labelled one carries a label set and a removed
    reach."""
    vector = [0.0] * DIM
    vector[0 if uri.startswith("x") else 1] = 1.0
    return {
        "org": ORG,
        "namespace": NS,
        "embedding_model": MODEL,
        "source_uri": uri,
        "chunk_idx": idx,
        "doc_version": 1,
        "content": "text",
        "tags": [],
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "embedding_dim": DIM,
        "embedding": vector,
        "label_set_id": 7 if labelled else 0,
        "reach_removed": ["ns-b"] if labelled else [],
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }


@pytest.fixture
async def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """A walk over clickhouse-local holding a labelled and an unlabelled address."""
    kept = KeptCH(tmp_path, *_TABLES)
    await kept.insert(
        "loom.chunks",
        [
            _stored_chunk("xa", 0, labelled=True),
            _stored_chunk("xa", 1, labelled=True),
            _stored_chunk("yb", 0, labelled=False),
        ],
    )
    monkeypatch.setattr(copy_repo, "_default_client", lambda: kept)
    w = _World({})
    monkeypatch.setattr(fill, "copy_state", w.copy_state)
    monkeypatch.setattr(fill, "_write", w.write)
    return kept


_COPIED = (
    "SELECT source_uri, chunk_idx, set_id, cid, band, agent, user_id, session_id, "
    "label_set_id, reach_removed FROM loom.chunk_ivf ORDER BY source_uri, chunk_idx"
)


def _copied(placed: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
    """The copy rows of `stored`, each address under its (cluster, band)."""
    return [
        {
            "source_uri": uri,
            "chunk_idx": idx,
            "set_id": 0,
            "cid": placed[uri][0],
            "band": placed[uri][1],
            "agent": "writer",
            "user_id": "alice",
            "session_id": "s1",
            "label_set_id": 7 if uri == "xa" else 0,
            "reach_removed": ["ns-b"] if uri == "xa" else [],
        }
        for uri, idx in (("xa", 0), ("xa", 1), ("yb", 0))
    ]


@local
async def test_an_unclustered_fill_keeps_each_rows_identity_and_label_columns(
    stored: KeptCH,
) -> None:
    assert await _walk() == vi.BACKFILLING

    assert await stored.query_all(_COPIED) == _copied({"xa": (0, 0), "yb": (0, 0)})


@local
async def test_a_clustered_fill_keeps_each_rows_identity_and_label_columns(
    stored: KeptCH,
) -> None:
    axes = np.zeros((2, DIM), dtype=np.float32)
    axes[0, 0] = axes[1, 1] = 1.0
    cents = ivf.Centroids(
        generation=3,
        matrix=axes,
        ids=np.asarray([7, 9], dtype=np.uint32),
        sizes={7: 10, 9: 10},
        band=72,
    )

    assert await _walk(cents) == vi.BACKFILLING

    assert await stored.query_all(_COPIED) == _copied({"xa": (7, 72), "yb": (9, 72)})

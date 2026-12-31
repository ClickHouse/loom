"""The key-diff of each ingest stage takes the rows a file should hold: records that
carry the attributes a diff reads and no other, against the live rows an in-memory
repository returns."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import ingest_reconcile as reconcile
from server.code.app.index import pass_commit
from server.code.app.index.ingest_chunks import ChunkDiff, chunk_row, diff_chunks, rewritten_chunks
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.unit_risk import CallerMove
from server.code.domain.extract.lang_reference import UNEMBEDDED_BY_DESIGN
from server.code.store.index import ScipSite, build_row, version_above, version_now, versions_after
from server.core.numbers import float32
from tests.unit.test_code_ingest_stage_scope import _Repo

ORG, NS, PATH, MODEL = "o", "code-ns", "src/a.cpp", "m"
FILE = (ORG, NS, PATH)
_OLD, _NEW = "a" * 40, "b" * 40
# What every write stamps on a row, whatever the row holds.
_STAMPS = ("version", "created_at", "tombstoned_at")


def _columns(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _STAMPS}


def _row_of(table: str, commit: str, **columns: Any) -> dict[str, Any]:
    """The columns of the row of this file that holds `columns`, written at `commit`."""
    held = {"path": PATH} | columns
    return _columns(build_row(table, org=ORG, namespace=NS, indexed_commit=commit, **held))


def _rows(repo: _Repo, table: str) -> list[dict[str, Any]]:
    return [r for t, rows in repo.inserts if t == table for r in rows]


def _stats() -> FileIngestStats:
    return FileIngestStats(path=PATH)


def _symbol(name: str, start: int, end: int) -> SimpleNamespace:
    named = {"qualified_name": f"DB::{name}", "id": f"id-{name}", "name": name}
    shape = {"kind": "function", "signature": "()", "return_type": "", "doc_comment": ""}
    return SimpleNamespace(**named, **shape, start_line=start, end_line=end)


@pytest.mark.asyncio
async def test_write_symbol_diff_keeps_rewrites_and_tombstones() -> None:
    kept = _symbol("kept", 1, 3)
    symbols = [kept, _symbol("moved", 5, 8), _symbol("gone", 10, 12)]
    first, stats = _Repo(), _stats()
    assert await reconcile.write_symbol_diff(first, *FILE, symbols, _OLD, stats)
    live = {r["symbol_id"]: r for r in _rows(first, "code_symbols")}
    assert list(live) == ["id-kept", "id-moved", "id-gone"]
    held = {k: v for k, v in vars(kept).items() if k != "id"}
    assert _columns(live["id-kept"]) == _row_of("code_symbols", _OLD, symbol_id="id-kept", **held)
    assert (stats.symbols_new, stats.symbols_moved, stats.symbols_tombstoned) == (3, 0, 0)
    assert stats.symbol_names_added == ["kept", "moved", "gone"]

    # an edit above `moved` shifted it one line down, and `gone` left the file
    symbols = [kept, _symbol("moved", 6, 9)]
    repo, stats = _Repo({"code_symbols": list(live.values())}), _stats()
    assert await reconcile.write_symbol_diff(repo, *FILE, symbols, _NEW, stats)
    rewritten, tombstone = _rows(repo, "code_symbols")
    span = {"start_line": 6, "end_line": 9, "indexed_commit": _NEW}
    assert rewritten["tombstoned_at"] is None
    assert _columns(rewritten) == _columns(live["id-moved"] | span)
    assert tombstone["tombstoned_at"] is not None
    assert _columns(tombstone) == _columns(live["id-gone"])
    assert (stats.symbols_new, stats.symbols_moved, stats.symbols_tombstoned) == (1, 1, 1)
    assert stats.symbol_names_added == [] and stats.symbol_names_removed == ["gone"]
    assert stats.symbols_tombstoned_ids == ["id-gone"]
    assert [s["symbol_id"] for s in stats.symbol_summaries] == ["id-kept", "id-moved"]
    # the keys the pack lists a kept file's live symbols with
    assert {frozenset(s) for s in stats.symbol_summaries} == {
        frozenset(pass_commit._PACK_SYMBOL_KEYS)
    }

    # the same symbols over the rows just written: every key is kept
    settled = _Repo({"code_symbols": [live["id-kept"], rewritten]})
    assert not await reconcile.write_symbol_diff(settled, *FILE, symbols, _NEW, _stats())
    assert settled.written() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("before,after", [("", "Gross."), ("Gross.", "Net."), ("Net.", "")])
async def test_a_doc_edit_rewrites_only_its_symbol(before: str, after: str, snapshot: bool) -> None:
    price, kept = _symbol("price", 1, 4), _symbol("kept", 6, 8)
    price.doc_comment = before
    first = _Repo()
    await reconcile.write_symbol_diff(first, *FILE, [price, kept], _OLD, _stats())
    old, sibling = _rows(first, "code_symbols")

    price.doc_comment = after
    price.indexed_commit = kept.indexed_commit = _OLD
    repo, stats = _Repo({"code_symbols": [old, sibling]}), _stats()
    assert await reconcile.write_symbol_diff(
        repo, *FILE, [price, kept], _NEW, stats, snapshot=snapshot
    )
    (updated,) = _rows(repo, "code_symbols")
    revision = _OLD if snapshot else _NEW
    assert _columns(updated) == _columns(old | {"doc_comment": after, "indexed_commit": revision})
    assert updated["tombstoned_at"] is None
    assert not stats.symbol_names_added and not stats.symbol_names_removed

    settled = _Repo({"code_symbols": [updated, sibling]})
    assert not await reconcile.write_symbol_diff(
        settled, *FILE, [price, kept], _NEW, _stats(), snapshot=snapshot
    )
    assert settled.written() == {}


def _edge(callee: str, line: int) -> SimpleNamespace:
    ends = {"from_symbol_id": "id-caller", "to_symbol_id": f"id-{callee}"}
    names = {"from_qualified_name": "DB::caller", "to_qualified_name": f"DB::{callee}"}
    return SimpleNamespace(edge_kind="calls", path=PATH, line=line, confidence=0.9, **ends, **names)


@pytest.mark.asyncio
async def test_write_edge_diff_inserts_new_keys_and_tombstones_gone_ones() -> None:
    kept, gone, new = _edge("kept", 2), _edge("gone", 3), _edge("new", 4)
    first = _Repo()
    await reconcile.write_edge_diff(first, *FILE, [kept, gone], _OLD, _stats())
    was_kept, was_gone = _rows(first, "code_edges")
    assert _columns(was_kept) == _row_of("code_edges", _OLD, **vars(kept))
    assert _columns(was_gone) == _row_of("code_edges", _OLD, **vars(gone))

    repo, stats = _Repo({"code_edges": [was_kept, was_gone]}), _stats()
    await reconcile.write_edge_diff(repo, *FILE, [kept, new], _NEW, stats)
    # the existing key is not written again: one insert and one tombstone
    inserted, tombstone = _rows(repo, "code_edges")
    assert inserted["tombstoned_at"] is None
    assert _columns(inserted) == _row_of("code_edges", _NEW, **vars(new))
    assert tombstone["tombstoned_at"] is not None
    assert _columns(tombstone) == _columns(was_gone)
    assert (stats.edges_new, stats.edges_tombstoned) == (1, 1)
    # the risk refresh's inputs: per caller and target the diff touched, the sites of its
    # rows before and after (the kept call is not touched), and the callers whose calls moved
    assert stats.caller_moves == [
        CallerMove("id-gone", (ScipSite("calls", "caller", "gone", PATH, 3),), ()),
        CallerMove("id-new", (), (ScipSite("calls", "caller", "new", PATH, 4),)),
    ]
    assert stats.call_sources == ["id-caller"]


@pytest.mark.asyncio
async def test_a_call_moved_down_keeps_its_caller_pair() -> None:
    """An edit above a call moves its row to another line: the row is written again and the
    old one retired, but no target gained or lost a caller name. Both sites go to the risk
    refresh, which counts the target only when one side's rows are all paired with compiler
    rows and the other's are not. A row of another kind than a caller's moves no amp."""
    read, used = _edge("read", 2), _edge("Type", 3)
    used.edge_kind = "uses_type"
    first = _Repo()
    await reconcile.write_edge_diff(first, *FILE, [read, used], _OLD, _stats())
    repo, stats = _Repo({"code_edges": _rows(first, "code_edges")}), _stats()
    read.line, used.line = 5, 6
    await reconcile.write_edge_diff(repo, *FILE, [read, used], _NEW, stats)
    assert (stats.edges_new, stats.edges_tombstoned) == (2, 2)
    assert stats.caller_moves == [
        CallerMove(
            "id-read",
            (ScipSite("calls", "caller", "read", PATH, 2),),
            (ScipSite("calls", "caller", "read", PATH, 5),),
        )
    ]
    assert stats.call_sources == ["id-caller"]


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("ranges", [[], [(11, 19)]])
async def test_edge_confidence_changes_at_the_same_site(
    snapshot: bool, ranges: list[tuple[int, int]]
) -> None:
    edge = _edge("read", 2)
    edge.site_ranges = ranges
    edge.indexed_commit = _OLD
    edge.confidence = 0.8
    first = _Repo()
    await reconcile.write_edge_diff(first, *FILE, [edge], _OLD, _stats(), snapshot=snapshot)
    (live,) = _rows(first, "code_edges")
    live["confidence"] = float32(edge.confidence)

    # A replay of a stored score keeps the row and its original commit.
    replay = _Repo({"code_edges": [live]})
    await reconcile.write_edge_diff(replay, *FILE, [edge], _NEW, _stats(), snapshot=snapshot)
    assert replay.written() == {}

    # Even the small increase changes the stored score. The key and ranges stay put.
    for confidence in (0.8000001, 1.0, 0.8):
        edge.confidence = confidence
        repo, stats = _Repo({"code_edges": [live]}), _stats()
        await reconcile.write_edge_diff(repo, *FILE, [edge], _NEW, stats, snapshot=snapshot)
        (updated,) = _rows(repo, "code_edges")
        change = {"confidence": confidence, "indexed_commit": _OLD if snapshot else _NEW}
        assert updated["tombstoned_at"] is None
        assert _columns(updated) == _columns(live | change)
        assert (stats.edges_new, stats.edges_tombstoned) == (1, 0)
        # the same caller pair at the same site: its sites match on both sides
        site = ScipSite("calls", "caller", "read", PATH, 2)
        assert stats.caller_moves == [CallerMove("id-read", (site,), (site,))]
        assert stats.call_sources == ["id-caller"]
        live = updated | {"confidence": float32(confidence)}


def _miss(disposition: str, candidates: int) -> SimpleNamespace:
    site = {"callee_name": "helper", "path": PATH, "line": 7, "call_text": "obj.helper"}
    caller = {"from_symbol_id": "id-caller", "from_qualified_name": "DB::caller"}
    return SimpleNamespace(**site, **caller, disposition=disposition, candidates=candidates)


@pytest.mark.asyncio
async def test_write_miss_diff_refreshes_a_changed_verdict_in_place() -> None:
    table = "code_call_sites_unresolved"
    first, stats = _Repo(), _stats()
    unresolved = [_miss("unresolved", 0)]
    await reconcile.write_miss_diff(first, *FILE, unresolved, _OLD, stats, known_empty=True)
    assert first.reads == [], "a path known to hold no live row is not read"
    (live,) = _rows(first, table)
    assert _columns(live) == _row_of(table, _OLD, **vars(unresolved[0]))
    assert (stats.misses_new, stats.misses_refreshed, stats.misses_tombstoned) == (1, 0, 0)

    # two definitions of the name appeared in another file: the same site, another verdict
    repo, stats = _Repo({table: [live]}), _stats()
    await reconcile.write_miss_diff(repo, *FILE, [_miss("ambiguous", 2)], _NEW, stats)
    assert repo.reads == [table]
    (refreshed,) = _rows(repo, table)
    verdict = {"disposition": "ambiguous", "candidates": 2, "indexed_commit": _NEW}
    assert refreshed["tombstoned_at"] is None
    assert _columns(refreshed) == _columns(live | verdict)
    assert (stats.misses_new, stats.misses_refreshed, stats.misses_tombstoned) == (0, 1, 0)

    # the candidate count alone moved: refreshed again
    again, stats = _Repo({table: [refreshed]}), _stats()
    await reconcile.write_miss_diff(again, *FILE, [_miss("ambiguous", 3)], _NEW, stats)
    assert [r["candidates"] for r in _rows(again, table)] == [3]
    assert stats.misses_refreshed == 1

    settled, stats = _Repo({table: [refreshed]}), _stats()
    await reconcile.write_miss_diff(settled, *FILE, [_miss("ambiguous", 2)], _NEW, stats)
    assert settled.written() == {} and stats.misses_refreshed == 0


def _guards(site: int) -> SimpleNamespace:
    conditions = {"guards": ("x > 0",), "guard_kinds": ("if",)}
    sites = {"sites": (site,), "site_callees": (7,), "site_guards": ((0,),)}
    return SimpleNamespace(from_symbol_id="id-caller", path=PATH, **conditions, **sites)


@pytest.mark.asyncio
async def test_write_guard_diff_re_emits_a_changed_record_under_its_key() -> None:
    table = "code_caller_guards"
    first = _Repo()
    await reconcile.write_guard_diff(first, *FILE, [_guards(4)], _OLD, _stats())
    (live,) = _rows(first, table)
    lists = {"guards": ["x > 0"], "guard_kinds": ["if"], "sites": [4], "site_callees": [7]}
    held = lists | {"site_guards": [[0]], "from_symbol_id": "id-caller"}
    assert _columns(live) == _row_of(table, _OLD, **held)

    # the guarded call moved one line down
    repo, stats = _Repo({table: [live]}), _stats()
    await reconcile.write_guard_diff(repo, *FILE, [_guards(5)], _NEW, stats)
    (emitted,) = _rows(repo, table)
    assert emitted["tombstoned_at"] is None
    assert _columns(emitted) == _columns(live | {"sites": [5], "indexed_commit": _NEW})
    assert (stats.guards_new, stats.guards_tombstoned) == (1, 0)

    settled, stats = _Repo({table: [emitted]}), _stats()
    await reconcile.write_guard_diff(settled, *FILE, [_guards(5)], _NEW, stats)
    assert settled.written() == {} and (stats.guards_new, stats.guards_tombstoned) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["edges", "misses", "guards"])
@pytest.mark.parametrize("gone", [False, True])
async def test_a_replaced_or_retired_row_beats_one_a_faster_clock_wrote(
    stage: str, gone: bool
) -> None:
    """The reads return a key's newest version as `max_version`: the write goes above it."""
    table, write, old, new = {
        "edges": ("code_edges", reconcile.write_edge_diff, _edge("a", 2), _edge("a", 2)),
        "misses": (
            "code_call_sites_unresolved",
            reconcile.write_miss_diff,
            _miss("unresolved", 0),
            _miss("ambiguous", 2),
        ),
        "guards": ("code_caller_guards", reconcile.write_guard_diff, _guards(2), _guards(3)),
    }[stage]
    new.confidence = 0.6
    first = _Repo()
    await write(first, ORG, NS, PATH, [old], _OLD, _stats())
    (live,) = _rows(first, table)
    ahead = live.pop("version") + 3600 * 10**9
    repo = _Repo({table: [live | {"max_version": ahead}]})
    await write(repo, ORG, NS, PATH, [] if gone else [new], _NEW, _stats())
    (row,) = _rows(repo, table)
    assert (row["tombstoned_at"] is not None) is gone
    assert row["version"] > ahead


def test_versions_after_a_stored_one_rise_with_a_clock_that_is_behind() -> None:
    ahead = version_now() + 3600 * 10**9
    with versions_after(ahead):
        given = [version_now() for _ in range(3)]
        assert given == [ahead + 1, ahead + 2, ahead + 3]
        # a row another writer stored meanwhile: what follows its replacement is above both
        assert version_above({"max_version": ahead + 50}) == ahead + 51
        assert version_now() == ahead + 52
    assert version_now() < ahead


def _span(start: int, end: int, doc: tuple[int, ...] = ()) -> dict[str, Any]:
    """The columns a moved chunk takes at `_NEW`."""
    return {
        "start_line": start,
        "end_line": end,
        "kind": "function",
        "doc_lines": list(doc),
        "indexed_commit": _NEW,
    }


def test_diff_chunks_names_new_moved_and_gone() -> None:
    def live(chunk_id: str, start: int, end: int, **kind: str) -> dict[str, Any]:
        return {"chunk_id": chunk_id, "start_line": start, "end_line": end, "version": 1, **kind}

    existing = [
        live("kept", 1, 4, kind="function"),
        live("shifted", 6, 9, kind="function"),
        live("refiled", 11, 20, kind="other"),
        live("unkinded", 22, 23),
        live("gone", 25, 30, kind="function"),
    ]
    spans = [
        ("kept", 1, 4, "function", (), ()),
        ("fresh", 5, 5, "comment_block", (), ()),
        ("shifted", 7, 10, "function", (), ()),
        ("refiled", 11, 20, "function", (), ()),
        ("unkinded", 22, 23, "other", (), ()),
    ]
    # `refiled` keeps its span and changes kind; a live row read without a kind takes
    # the chunk's own, so `unkinded` is kept
    assert diff_chunks(existing, spans, _NEW) == ChunkDiff(
        new=[1], moved={"shifted": _span(7, 10), "refiled": _span(11, 20)}, gone=["gone"]
    )
    assert diff_chunks([], spans, _NEW) == ChunkDiff(new=[0, 1, 2, 3, 4], moved={}, gone=[])
    every = ["kept", "shifted", "refiled", "unkinded", "gone"]
    assert diff_chunks(existing, [], _NEW) == ChunkDiff(new=[], moved={}, gone=every)


def test_diff_chunks_re_versions_a_kept_chunk_whose_doc_rows_the_report_adds() -> None:
    # A row written before `doc_lines` existed reads as no doc rows. The parser now
    # reports them for the same bytes, so the row is moved with them -- embedding
    # carried over, nothing re-embedded -- instead of being kept with an empty column.
    existing = [
        {"chunk_id": "doc", "start_line": 2, "end_line": 4, "kind": "function", "version": 1},
        {
            "chunk_id": "same",
            "start_line": 6,
            "end_line": 8,
            "kind": "function",
            "doc_lines": [1, 2],
            "version": 1,
        },
        {
            "chunk_id": "plain",
            "start_line": 10,
            "end_line": 11,
            "kind": "function",
            "version": 1,
        },
    ]
    spans = [
        ("doc", 2, 4, "function", [1, 2], ()),
        ("same", 6, 8, "function", [1, 2], ()),
        ("plain", 10, 11, "function", (), ()),
    ]
    assert diff_chunks(existing, spans, _NEW) == ChunkDiff(
        new=[], moved={"doc": _span(2, 4, (1, 2))}, gone=[]
    )


_UNIT = {"scope": "DB::f", "kind": "function", "start_line": 3, "end_line": 6}
_TEXT = {"content": "int f() { return 1; }", "content_hash": "h", "lexemes": "f return"}
_CONTEXT = {"context_text": "src/a.cpp DB::f", "context_description": "Returns one."}
_CHUNK = (
    _UNIT
    | _TEXT
    | _CONTEXT
    | {
        "context_source": "llm",
        "symbol_ids": ["id-f"],
        "doc_lines": [1, 2],
    }
)


def _chunk_row(
    chunk_id: str, vector: list[float], error: str = "", unembedded: bool = False
) -> dict[str, Any]:
    embed = {"vector": vector, "embed_error": error, "unembedded": unembedded}
    row = {"chunk_id": chunk_id, "indexed_commit": _OLD}
    return chunk_row(ORG, NS, MODEL, PATH, **row, **_CHUNK, **embed)


class _ChunkRepo(_Repo):
    """The full-row read returns the seeded chunks it is asked for."""

    async def chunks_full_by_ids(self, *args: Any) -> list[dict[str, Any]]:
        self.reads.append("code_chunks:full")
        return [r for r in self.live.get("code_chunks", []) if r["chunk_id"] in args[-1]]


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", [["b", "a"], []])
async def test_a_retag_supersedes_a_faster_writer(
    monkeypatch: pytest.MonkeyPatch, tags: list[str]
) -> None:
    from server.code.store.index import rows

    live = _chunk_row("same", [0.25, 0.5]) | {"version": 500, "symbol_ids": ["a", "b"]}
    repo = _ChunkRepo({"code_chunks": [live]})
    spans = [("same", 3, 6, "function", [1, 2], tags)]
    diff = diff_chunks([live], spans, _NEW)
    monkeypatch.setattr(rows, "version_now", lambda: 499)
    updated, gone = await rewritten_chunks(repo, *FILE, MODEL, diff)
    assert not gone and not diff.new
    assert updated == [live | {"version": 501, "symbol_ids": tags, "indexed_commit": _NEW}]


@pytest.mark.asyncio
async def test_rewritten_chunks_mirror_the_full_row() -> None:
    moved, gone = _chunk_row("moved", [0.25, 0.5]), _chunk_row("gone", [1.0, 0.0])
    repo = _ChunkRepo({"code_chunks": [moved, gone]})
    # `raced` lost its live row between the index read and this one: it is left out
    diff = ChunkDiff(new=[], moved={"moved": _span(4, 7), "raced": _span(9, 9)}, gone=["gone"])
    moved_rows, tombstones = await rewritten_chunks(repo, *FILE, MODEL, diff)
    assert repo.reads == ["code_chunks:full"]
    (row,) = moved_rows
    assert row["tombstoned_at"] is None and _columns(row) == _columns(moved | _span(4, 7))
    # nothing is embedded or described again
    kept = (row["embedding"], row["context_description"], row["context_text"])
    assert kept == ([0.25, 0.5], "Returns one.", "src/a.cpp DB::f")
    (tombstone,) = tombstones
    assert tombstone["tombstoned_at"] is not None and _columns(tombstone) == _columns(gone)

    idle = _ChunkRepo({"code_chunks": [moved]})
    nothing = ChunkDiff(new=[0], moved={}, gone=[])
    assert await rewritten_chunks(idle, *FILE, MODEL, nothing) == ([], [])
    assert idle.reads == [], "nothing moved or went: no read"


def test_chunk_row_marks_a_failed_embedding_and_a_row_unembedded_by_design() -> None:
    embedded = _chunk_row("c", [0.5, 0.25])
    key = {"org": ORG, "namespace": NS, "embedding_model": MODEL, "path": PATH, "chunk_id": "c"}
    embed = {"embedding": [0.5, 0.25], "embedding_dim": 2, "embed_attempts": 0}
    rest = {"embed_last_error": "", "embed_failed_at": None, "indexed_commit": _OLD}
    assert embedded["tombstoned_at"] is None
    assert _columns(embedded) == key | _CHUNK | embed | rest

    def attempts(row: dict[str, Any]) -> tuple[int, int, str]:
        return row["embedding_dim"], row["embed_attempts"], row["embed_last_error"]

    assert attempts(_chunk_row("c", [], "provider down")) == (0, 1, "provider down")
    by_design = _chunk_row("c", [], UNEMBEDDED_BY_DESIGN, unembedded=True)
    assert attempts(by_design) == (0, 0, UNEMBEDDED_BY_DESIGN)
    # no embedder: a stub, with no attempt made
    assert attempts(_chunk_row("c", [])) == (0, 0, "")

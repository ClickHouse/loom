"""A stale mark retires on the apply's own record that it published the file, and on
nothing else.

`retire_published_marks` used to read the file's rows: a compiler-tier symbol row stamped
with the watermark's commit, and — when the store held any edge row of the file — an edge
row stamped with that same commit. A count of rows cannot say that an apply finished. An
apply that rewrites a symbol row and leaves the edge set unchanged writes no edge row at
all (`_apply_round` skips an empty edge insert, `_diff_edges` restamps no row it keeps),
so `held > 0, stamped = 0` — a whole apply — is the shape a failed edge insert leaves,
which is the one state the mark exists to catch. `held` was `count()` with no `FINAL` and
no tombstone filter and `tombstone_of` copies the old `indexed_commit`, so a file whose
edges were legitimately removed was held to the strict limb forever; neither aggregation
carried `FINAL`, so a superseded symbol version could answer for the live one.

Now the apply writes one row per marked file it carried, last of the round's writes —
`scip_applied:<tier>:<path>` = the commit — so its presence is the record that both
inserts of the round landed. The predicate reads that row: `FINAL`, non-empty, naming the
watermark's commit, and newer than the mark. Real SQL on clickhouse-local, and the writes
are real too: a kept database holds what `apply_delta` inserted, so each case is an apply
and then a retirement over the rows it left.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import gitrepo, scip_delta
from server.code.app.index.scip_delta import (
    ScipDelta,
    ScipEdge,
    ScipFile,
    ScipSymbol,
    apply_delta,
    retire_published_marks,
)
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS = "o", "n"
C0 = "a" * 40
C1 = "b" * 40
C2 = "c" * 40
C3 = "d" * 40
PATH = "src/a.cc"
DDL = (
    "SET enable_quantized_codec = 1",
    clickhouse_local.ddl("code_chunks"),
    clickhouse_local.ddl("code_index_state"),
    clickhouse_local.ddl("code_symbols"),
    clickhouse_local.ddl("code_edges"),
)


def _world(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, blobs: dict[tuple[str, str], bytes]):
    """A kept database with the tables an apply writes and a retirement reads, the repo
    over it, and a mirror holding `blobs` at `(commit, path)` whose commits all exist."""
    ch = clickhouse_local.KeptCH(tmp_path / "ch", *DDL)

    async def has_commit(_git_dir: str, _commit: str) -> bool:
        return True

    async def blob_ids(_git_dir: str, pairs: list[tuple[str, str]]) -> list[bytes | None]:
        return [blobs.get((commit, path)) for commit, path in pairs]

    async def blob_paths_at(_git_dir: str, commit: str, paths: Any) -> set[str]:
        return {p for p in paths if (commit, p) in blobs}

    monkeypatch.setattr(gitrepo, "has_commit", has_commit)
    monkeypatch.setattr(gitrepo, "blob_ids", blob_ids)
    monkeypatch.setattr(gitrepo, "blob_paths_at", blob_paths_at)
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda org, ns: SimpleNamespace(git_dir="/mirror")
    )
    return ch, CodeRepo(ch)


def _file(
    commit: str, *, path: str = PATH, doc: str = "", edges: int = 1, edge_line: int = 2
) -> ScipFile:
    return ScipFile(
        path=path,
        symbols=[ScipSymbol(qualified_name="a::f", line_start=1, line_end=3, doc=doc)],
        edges=[
            ScipEdge(
                from_qualified_name="a::f",
                to_qualified_name=f"a::callee{i}",
                line=edge_line,
            )
            for i in range(edges)
        ],
    )


def _previous_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """The previous build's apply: it writes rows and moves the watermark, and writes no
    marks (it knows none), so the mark a newer build left survives it."""

    async def no_marks(*a: Any) -> None:
        return None

    monkeypatch.setattr(scip_delta, "_mark_stale", no_marks)


async def _apply(
    repo: CodeRepo,
    delta: ScipDelta,
    *,
    tier: str = "clang",
    watermark: str | None = None,
    previous: bool = False,
) -> None:
    """One apply, and the tier's watermark after it. `previous` runs it as the previous
    build does: rows and watermark, no marks (`_previous_build`)."""
    with pytest.MonkeyPatch.context() as ctx:
        if previous:
            _previous_build(ctx)
        await apply_delta(repo, ORG, NS, delta, tier=tier)
    if watermark is not None:
        await repo.set_state(ORG, NS, watermark, delta.commit)


async def _retire(
    repo: CodeRepo, *, tier: str = "clang", watermark: str = "scip_commit"
) -> set[str]:
    return await retire_published_marks(repo, ORG, NS, tier, watermark)


def _state(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    return list(rows)


def _row(key: str, value: str, *, version: int) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "state_key": key,
        "state_value": value,
        "detail": "",
        "version": version,
    }


# ---------------------------------------------------------------- red-then-green
# (a) a doc-only apply retires its mark


async def test_a_doc_only_apply_retires_its_mark(monkeypatch: pytest.MonkeyPatch, tmp_path: Any):
    """The file holds one edge; the apply rewrites one symbol row (its doc comment) and
    leaves the edge set alone, so it writes no edge row. At the old predicate that is
    `held = 1, stamped = 0` — the shape of an edge insert that raised — and the mark is
    kept for good. The apply's record says both inserts landed, and the mark goes."""
    _, repo = _world(
        tmp_path, monkeypatch, {(C1, PATH): b"one", (C2, PATH): b"two", (C3, PATH): b"three"}
    )
    await _apply(repo, ScipDelta(commit=C1, files=[_file(C1)]))
    await _apply(repo, ScipDelta(commit=C2, skipped_files=[PATH]), watermark="scip_commit")
    assert await repo.scip_stale_marks(ORG, NS, "clang") == {PATH}

    await _apply(
        repo,
        ScipDelta(commit=C3, files=[_file(C3, doc="changed")]),
        watermark="scip_commit",
        previous=True,
    )
    live = await repo.live_edges_for_paths(ORG, NS, [PATH], "scip")
    assert len(live[PATH]) == 1  # the edge is still there, restamped by nobody
    assert [r["indexed_commit"] for r in live[PATH]] == [C1]

    assert await _retire(repo) == {PATH}
    assert await repo.scip_stale_marks(ORG, NS, "clang") == set()
    assert await repo.get_state(ORG, NS, f"scip_applied:clang:{PATH}") == ""


# (b) an apply that leaves the edge set unchanged retires


async def test_an_apply_that_rewrites_no_row_retires_its_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """The same file, byte for byte: the apply writes no row of either table — nothing
    changed, which is what a function body alone does — and the old predicate has no
    stamp to read at all. The record is written whatever the diff wrote."""
    ch, repo = _world(
        tmp_path, monkeypatch, {(C1, PATH): b"one", (C2, PATH): b"two", (C3, PATH): b"three"}
    )
    await _apply(repo, ScipDelta(commit=C1, files=[_file(C1)]))
    await _apply(repo, ScipDelta(commit=C2, skipped_files=[PATH]), watermark="scip_commit")
    before = (
        await repo.live_symbols_for_paths(ORG, NS, [PATH], "scip"),
        await repo.live_edges_for_paths(ORG, NS, [PATH], "scip"),
    )
    await _apply(
        repo,
        ScipDelta(commit=C3, files=[_file(C3)]),
        watermark="scip_commit",
        previous=True,
    )
    after = (
        await repo.live_symbols_for_paths(ORG, NS, [PATH], "scip"),
        await repo.live_edges_for_paths(ORG, NS, [PATH], "scip"),
    )
    assert after == before  # no row of the file carries C3

    assert await _retire(repo) == {PATH}
    assert await repo.get_state(ORG, NS, f"scip_applied:clang:{PATH}") == ""


# (c) a file whose edges are all tombstoned is not held


async def test_a_file_whose_edges_are_all_tombstoned_is_not_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """The apply drops both edges: its tombstones copy the old `indexed_commit`, so at the
    old predicate `count()` sees two rows and `stamped` sees none — `held` meant "ever had
    an edge". The file holds no live edge now, and its apply's record says the insert of
    the empty set landed."""
    ch, repo = _world(
        tmp_path, monkeypatch, {(C1, PATH): b"one", (C2, PATH): b"two", (C3, PATH): b"three"}
    )
    await _apply(repo, ScipDelta(commit=C1, files=[_file(C1, edges=2)]))
    await _apply(repo, ScipDelta(commit=C2, skipped_files=[PATH]), watermark="scip_commit")
    await _apply(
        repo,
        ScipDelta(commit=C3, files=[_file(C3, doc="changed", edges=0)]),
        watermark="scip_commit",
        previous=True,
    )
    live = await repo.live_edges_for_paths(ORG, NS, [PATH], "scip")
    assert live.get(PATH, []) == []
    every = await ch.query_all(
        "SELECT count() AS n, countIf(indexed_commit = {c:String}) AS at_c3 "
        "FROM loom.code_edges WHERE org = {o:String} AND namespace = {n:String}",
        {"c": C3, "o": ORG, "n": NS},
    )
    # four rows: two live at C1 and the two tombstones that replaced them, each copying
    # the commit it tombstones — so a count of rows at C3 is none, and `held` was 4
    assert every == [{"n": 4, "at_c3": 0}]

    assert await _retire(repo) == {PATH}


# (d) a superseded version does not answer


async def test_a_superseded_record_version_does_not_retire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """An apply of the watermark's commit wrote the record, and a later apply emptied it
    (the mark it answered was replaced). The superseded row still names the commit, and a
    read that does not take `FINAL` joins it: the mark goes on a record that is no longer
    live. `FINAL` reads the emptied row and the mark stays."""
    ch, repo = _world(
        tmp_path,
        monkeypatch,
        {(C1, PATH): b"old", (C2, PATH): b"new"},
    )
    await ch.insert(
        "loom.code_index_state",
        _state(
            _row(f"scip_stale:clang:{PATH}", C1, version=1500),
            _row(f"scip_applied:clang:{PATH}", C2, version=3000),
            _row(f"scip_applied:clang:{PATH}", "", version=3100),
            _row("scip_commit", C2, version=2000),
        ),
    )
    # the rows the old predicate read: both of the apply's inserts stamped, so it retires
    await ch.insert(
        "loom.code_symbols",
        [
            {
                "org": ORG,
                "namespace": NS,
                "tier": "scip",
                "qualified_name": f"f::{PATH}",
                "symbol_id": f"s::{PATH}",
                "path": PATH,
                "indexed_commit": C2,
                "version": 3200,
            }
        ],
    )
    await ch.insert(
        "loom.code_edges",
        [
            {
                "org": ORG,
                "namespace": NS,
                "tier": "scip",
                "edge_kind": "calls",
                "to_symbol_id": "s::callee",
                "from_symbol_id": f"s::{PATH}",
                "path": PATH,
                "indexed_commit": C2,
                "version": 3200,
            }
        ],
    )

    assert await _retire(repo) == set()
    assert await repo.scip_stale_marks(ORG, NS, "clang") == {PATH}


# (d') the record must be newer than the mark, not merely name the same commit


@pytest.mark.parametrize(
    ("mark_version", "record_version", "retires"),
    [(2500, 3000, True), (3000, 2500, False)],
    ids=["record-newer", "mark-newer"],
)
async def test_only_a_record_written_after_the_mark_answers_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    mark_version: int,
    record_version: int,
    retires: bool,
) -> None:
    """The same two rows, one version flipped: the mark is at C1, the record names the
    watermark's C2, and the blobs differ, so `applied_at > marked` alone decides. A record
    older than the mark is an apply of C2 that ran before a delta skipped the file at C1:
    it says nothing about the skip, and the mark stays."""
    ch, repo = _world(tmp_path, monkeypatch, {(C1, PATH): b"old", (C2, PATH): b"new"})
    await ch.insert(
        "loom.code_index_state",
        _state(
            _row(f"scip_stale:clang:{PATH}", C1, version=mark_version),
            _row(f"scip_applied:clang:{PATH}", C2, version=record_version),
            _row("scip_commit", C2, version=2000),
        ),
    )

    assert await _retire(repo) == ({PATH} if retires else set())
    assert await repo.scip_stale_marks(ORG, NS, "clang") == (set() if retires else {PATH})


# (e) the Go freeze names modules


async def test_a_go_file_outside_an_unfetched_module_retires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """`mod_a` is a module this host cannot fetch; `mod_b` built. The health record notes
    the entry unavailable, its text masked and clipped — the old read froze every Go mark
    of the entry on it. The gate key names `mod_a`, so only its files keep their marks."""
    ch, repo = _world(
        tmp_path,
        monkeypatch,
        {
            (C1, "mod_a/x.go"): b"old",
            (C2, "mod_a/x.go"): b"new",
            (C1, "mod_b/y.go"): b"old",
            (C2, "mod_b/y.go"): b"new",
        },
    )
    await ch.insert(
        "loom.code_index_state",
        _state(
            _row("scip_stale:go:mod_a/x.go", C1, version=1500),
            _row("scip_stale:go:mod_b/y.go", C1, version=1500),
            _row("scip_applied:go:mod_a/x.go", C2, version=3000),
            _row("scip_applied:go:mod_b/y.go", C2, version=3000),
            _row("scip_commit_go", C2, version=2000),
            _row("scip_unavailable:go", json.dumps(["mod_a"]), version=2500),
            _row(
                "tier_health:go",
                json.dumps(
                    {
                        "state": "unavailable",
                        "kind": "dependency_unavailable",
                        "error": "mod_a: cannot fetch …",
                        "fix": "",
                        "failing_since": "",
                        "last_failed_at": "",
                        "failed_passes": 0,
                        "last_ok_at": "",
                    }
                ),
                version=2100,
            ),
        ),
    )

    assert await _retire(repo, tier="go", watermark="scip_commit_go") == {"mod_b/y.go"}
    assert await repo.scip_stale_marks(ORG, NS, "go") == {"mod_a/x.go"}


async def test_a_retried_module_freezes_only_its_own_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """A module that failed to build is in the retry map: its files keep their marks, and
    the entry's other modules' files retire on their records. One module's retry is no
    reason to keep every mark of the entry."""
    ch, repo = _world(
        tmp_path,
        monkeypatch,
        {
            (C1, "mod_a/x.go"): b"old",
            (C2, "mod_a/x.go"): b"new",
            (C1, "mod_b/y.go"): b"old",
            (C2, "mod_b/y.go"): b"new",
        },
    )
    await ch.insert(
        "loom.code_index_state",
        _state(
            _row("scip_stale:go:mod_a/x.go", C1, version=1500),
            _row("scip_stale:go:mod_b/y.go", C1, version=1500),
            _row("scip_applied:go:mod_a/x.go", C2, version=3000),
            _row("scip_applied:go:mod_b/y.go", C2, version=3000),
            _row("scip_commit_go", C2, version=2000),
            _row("scip_commit_go_retry", json.dumps({"mod_a": ""}), version=2400),
        ),
    )

    assert await _retire(repo, tier="go", watermark="scip_commit_go") == {"mod_b/y.go"}


# the guarantee the record exists for
async def test_an_edge_insert_that_raised_leaves_no_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """The round's symbol insert lands and its edge insert raises. The record is written
    after both, so the raise leaves none, and the mark stays however new the symbol row
    is — the state a count of rows cannot tell from an unchanged file."""
    ch, repo = _world(
        tmp_path, monkeypatch, {(C1, PATH): b"old", (C2, PATH): b"two", (C3, PATH): b"new"}
    )
    await _apply(repo, ScipDelta(commit=C1, files=[_file(C1)]))
    await _apply(repo, ScipDelta(commit=C2, skipped_files=[PATH]))

    insert_rows = CodeRepo.insert_rows

    async def edges_fail(self: CodeRepo, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges":
            raise ConnectionError("edge insert failed")
        await insert_rows(self, table, rows)

    with monkeypatch.context() as failing:
        failing.setattr(CodeRepo, "insert_rows", edges_fail)
        with pytest.raises(ConnectionError):
            # a moved edge line: the round does write an edge row, and the insert of it raises
            await apply_delta(
                repo,
                ORG,
                NS,
                ScipDelta(commit=C3, files=[_file(C3, doc="new", edge_line=3)]),
                tier="clang",
            )

    symbols = await repo.live_symbols_for_paths(ORG, NS, [PATH], "scip")
    assert [r["indexed_commit"] for r in symbols[PATH]] == [C3]  # the symbol insert landed
    assert await repo.get_state(ORG, NS, f"scip_applied:clang:{PATH}") == ""

    await repo.set_state(ORG, NS, "scip_commit", C3)
    assert await _retire(repo) == set()
    assert await repo.scip_stale_marks(ORG, NS, "clang") == {PATH}


async def test_the_round_leaves_a_record_the_next_pass_retires_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """The row the round writes, read back rather than inferred from a call order: a live
    `scip_applied:clang:<path>` holding the apply's commit, newer than the mark it answers,
    and the mark it retires on the next pass. That the write follows both of the round's
    inserts is what `test_an_edge_insert_that_raised_leaves_no_record` pins, by making the
    second one raise: a write before it would record a round that never landed."""
    ch, repo = _world(tmp_path, monkeypatch, {(C1, PATH): b"old", (C2, PATH): b"new"})
    await _apply(repo, ScipDelta(commit=C1, skipped_files=[PATH]))
    assert await repo.scip_stale_marks(ORG, NS, "clang") == {PATH}
    # the previous build applies the file: rows and watermark, no marks it knows of
    await _apply(
        repo, ScipDelta(commit=C2, files=[_file(C2)]), watermark="scip_commit", previous=True
    )

    def row(rows: list[dict[str, Any]]) -> dict[str, Any]:
        assert len(rows) == 1, rows
        return rows[0]

    record = row(
        await ch.query_all(
            "SELECT state_value AS value, version AS at FROM loom.code_index_state FINAL "
            "WHERE org = {o:String} AND namespace = {n:String} AND state_key = {k:String}",
            {"o": ORG, "n": NS, "k": f"scip_applied:clang:{PATH}"},
        )
    )
    mark = row(
        await ch.query_all(
            "SELECT version AS at FROM loom.code_index_state FINAL "
            "WHERE org = {o:String} AND namespace = {n:String} AND state_key = {k:String}",
            {"o": ORG, "n": NS, "k": f"scip_stale:clang:{PATH}"},
        )
    )
    assert record["value"] == C2  # live, and naming the apply's own commit
    assert record["at"] > mark["at"]  # written after the mark it answers
    assert await _retire(repo) == {PATH}
    assert await repo.get_state(ORG, NS, f"scip_applied:clang:{PATH}") == ""

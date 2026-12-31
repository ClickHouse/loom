"""Every round loop writes the rows its round buffered.

`RoundReads.insert_rows` buffers a round's writes until a read could see them or the round's owner flushes. A loop that drops
its `RoundReads` without flushing loses whatever the round wrote after its last
incidental flush — the last file's `code_files` row at least — so reconcile re-finds
those paths every pass and a bootstrap cursor moves past files it never wrote."""

from __future__ import annotations

import argparse
import asyncio
import types
import uuid
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.app.index import bootstrap, gitrepo, ingest, pass_commit, reconcile
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.index.round_reads import RoundReads
from server.code.domain.index import tier_health
from server.code.store.index import build_row
from server.core.errors import BackendTimeoutError
from server.llm import customer
from server.settings import settings
from tests.unit import code_paths_kit as kit
from tests.unit.code_fixtures import deadline_error, repo_config


class _Repo:
    def __init__(self) -> None:
        self.written: list[tuple[str, str]] = []

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.written += [(table, str(r["path"])) for r in rows]

    async def live_edges_for_paths(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def live_symbols_for_paths(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def live_call_misses_for_paths(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def live_call_guards_for_paths(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def name_candidates(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def set_state(self, *a: Any, **k: Any) -> None:
        return None

    async def repair_clock(self) -> int:
        return 1

    async def set_repair_done(self, *a: Any, **k: Any) -> None:
        return None


class _TimesOutOnce(_Repo):
    """The first `code_edges` INSERT runs past the write limit."""

    timed_out = False

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges" and not self.timed_out:
            self.timed_out = True
            raise deadline_error("write")
        await super().insert_rows(table, rows)


PATHS = ["a.py", "b.py", "c.py"]
WANT = sorted(("code_files", p) for p in PATHS)


@pytest.fixture(autouse=True)
def _buffered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)


async def _write_one(reads: Any, path: str, source: bytes) -> None:
    await reads.insert_rows("code_files", [{"path": path}])


async def _source(path: str) -> tuple[str, bytes]:
    return path, b"x = 1\n"


@pytest.mark.asyncio
async def test_reconcile_heal_writes_every_round() -> None:
    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        await reads.insert_rows("code_files", [{"path": path}])
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"x = 1\n"

    repo = _Repo()
    cfg = repo_config(org="o", namespace="n", git_dir="/x")
    out = await reconcile.heal(
        repo,
        cfg,
        "h" * 40,
        PATHS,
        embedder=types.SimpleNamespace(model_name="m"),
        ingest_file=ingest_file,
        show_file=show_file,
    )
    assert out.files == 3 and out.rounds == 2
    assert sorted(repo.written) == WANT


@pytest.mark.asyncio
async def test_bootstrap_slice_rounds_write_every_round() -> None:
    repo = _Repo()
    attempted, partial = await bootstrap._slice_rounds(
        repo, "o", "n", PATHS, source=_source, one=_write_one, denylist=None, stop_after=None
    )
    assert (attempted, partial) == (3, False)
    assert sorted(repo.written) == WANT


@pytest.mark.asyncio
async def test_cli_backfill_rounds_write_every_round() -> None:
    repo = _Repo()
    await code_backfill._backfill_batch_rounds(
        repo,
        "o",
        "n",
        PATHS,
        source=_source,
        one=_write_one,
        denylist=None,
        git_dir="repo.git",
        head="a" * 40,
        counters={},
    )
    assert sorted(repo.written) == WANT


@pytest.mark.asyncio
async def test_a_failed_round_still_writes_what_it_buffered() -> None:
    async def one(reads: Any, path: str, source: bytes) -> None:
        await reads.insert_rows("code_files", [{"path": path}])
        if path == "b.py":
            raise RuntimeError("boom")

    repo = _Repo()
    with pytest.raises(RuntimeError):
        await bootstrap._slice_rounds(
            repo, "o", "n", PATHS, source=_source, one=one, denylist=None, stop_after=None
        )
    assert sorted(repo.written) == [("code_files", "a.py"), ("code_files", "b.py")]


@pytest.mark.asyncio
async def test_a_failed_write_is_counted_with_the_tables_behind_it_and_ends_the_batch() -> None:
    """The write fails when b.py's stage needs the buffer written, and that stage logs
    the failure: no file fails, and the rows of both files are gone. c.py is in the
    next round, which never starts."""

    async def one(reads: Any, path: str, source: bytes) -> None:
        await reads.insert_rows("code_symbols", [{"path": path}])
        await reads.insert_rows("code_edges", [{"path": path}, {"path": path}])
        await reads.insert_rows("code_files", [{"path": path}])
        if path == "b.py":
            with pytest.raises(BackendTimeoutError):
                await reads.flush()

    repo = _TimesOutOnce()
    counters: dict[str, int] = {}
    await code_backfill._backfill_batch_rounds(
        repo,
        "o",
        "n",
        PATHS,
        source=_source,
        one=one,
        denylist=None,
        git_dir="repo.git",
        head="a" * 40,
        counters=counters,
    )
    assert code_backfill.unwritten(counters) == {"code_edges": 4, "code_files": 2}
    assert sorted(repo.written) == [("code_symbols", "a.py"), ("code_symbols", "b.py")]


@pytest.mark.asyncio
async def test_a_held_batch_keeps_the_rows_a_failed_write_left_out() -> None:
    """a.py's write fails inside a stage that logs it, then b.py's model call is held:
    the batch is held, and its counters still say what the write dropped."""

    async def one(reads: Any, path: str, source: bytes) -> None:
        await reads.insert_rows("code_edges", [{"path": path}])
        if path == "b.py":
            raise customer.ModelCallsDisabled("o's model calls are switched off")
        with pytest.raises(BackendTimeoutError):
            await reads.flush()

    repo = _TimesOutOnce()
    counters: dict[str, int] = {}
    held = await code_backfill._held_batch(
        repo,
        "o",
        "n",
        PATHS,
        source=_source,
        one=one,
        denylist=None,
        git_dir="repo.git",
        head="a" * 40,
        counters=counters,
        embedding_model="",
        reuse_from="",
    )
    assert "switched off" in held
    assert code_backfill.unwritten(counters) == {"code_edges": 1}
    assert repo.written == [("code_edges", "b.py")]  # what the held round buffered


@pytest.mark.asyncio
async def test_a_failed_write_stops_either_pass_with_its_rows_counted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command's own batches. In the index phase the write fails in b.py's ingest,
    so b.py is one error; in the edge pass it fails as the round ends, where no file
    fails. Each pass's counters hold the rows of both files of the round, the batch
    says why the run stops, and c.py, in the next round or batch, is never read."""

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"x = 1\n"

    async def ingest_file(
        reads: Any, org: str, ns: str, *, path: str, edges_only: bool = False, **kw: Any
    ) -> FileIngestStats:
        await reads.insert_rows("code_edges", [{"path": path}, {"path": path}])
        if not edges_only:
            await reads.insert_rows("code_files", [{"path": path}])
            if path == "b.py":
                await reads.flush()  # as a read that could see the buffered rows does
        return FileIngestStats(path=path)

    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    repo = _TimesOutOnce()
    run = code_backfill._Run(
        repo=repo,
        cfg=types.SimpleNamespace(git_dir="repo.git", embed_reuse_from=""),
        args=argparse.Namespace(),
        org="o",
        ns="n",
        head="a" * 40,
        model_name="m",
        embedder=None,
        denylist=None,
        sem=asyncio.Semaphore(1),
    )
    assert await run.batch(PATHS) == "a write failed"
    assert run.counters == {
        "files": 1,
        "chunks": 0,
        "symbols": 0,
        "edges": 0,
        "errors": 1,
        "moved": 0,
        "embed_reused": 0,
        "unwritten:code_edges": 4,
        "unwritten:code_files": 2,
    }
    assert repo.written == []
    assert capsys.readouterr().err == (
        "  ! b.py: BackendTimeoutError: ClickHouse write statement exceeded 60 s\n"
    )

    repo.timed_out = False
    monkeypatch.setattr(code_backfill, "_cursor_batches", lambda p, size: [(0, p[:2]), (2, p[2:])])
    second = await code_backfill._second_edge_pass(run, PATHS, None, size=2)
    assert second == {"files": 2, "edges": 0, "errors": 0, "unwritten:code_edges": 4}
    assert repo.written == []
    said = capsys.readouterr()
    assert said.err == (
        "  ! write as the round of a.py ended: "
        "BackendTimeoutError: ClickHouse write statement exceeded 60 s\n"
    )
    assert "second edge pass stopped: a write failed: files=2 edges=+0 errors=0" in said.out


# -- a write a step swallowed -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_round_names_the_error_of_a_write_a_step_swallowed() -> None:
    """A step that logs its own failure (a disclosure table's rows) swallows a flush it
    started too. The round's later flushes land, and the round still says it lost rows."""
    reads = RoundReads(_TimesOutOnce(), "o", "n")
    await reads.insert_rows("code_edges", [{"path": "a.py"}])
    with pytest.raises(BackendTimeoutError):
        await reads.flush()  # as a best-effort step's read starts it, and logs it
    await reads.insert_rows("code_edges", [{"path": "b.py"}])
    await reads.flush()
    assert reads.unwritten == {"code_edges": 1}
    with pytest.raises(BackendTimeoutError, match="exceeded 60 s"):
        reads.check_landed()

    landed = RoundReads(_Repo(), "o", "n")
    await landed.insert_rows("code_edges", [{"path": "a.py"}])
    await landed.flush()
    landed.check_landed()


# -- a file row lands behind its path's other rows --------------------------------------


@pytest.mark.asyncio
async def test_a_file_row_is_written_behind_the_rows_buffered_before_it() -> None:
    """a.py's file row is buffered before b.py's edge row. Fails when the flush writes the
    file row first: the edge INSERT then fails behind a file row that already landed."""
    repo = _TimesOutOnce()
    reads = RoundReads(repo, "o", "n")
    await reads.insert_rows("code_files", [{"path": "a.py"}])
    await reads.insert_rows("code_edges", [{"path": "b.py"}])
    with pytest.raises(BackendTimeoutError):
        await reads.flush()
    assert repo.written == []
    assert reads.unwritten == {"code_edges": 1, "code_files": 1}


@pytest.mark.asyncio
async def test_no_file_row_is_written_once_a_flush_of_the_round_lost_rows() -> None:
    """A best-effort step swallows a flush that dropped a.py's edge row. b.py's rows flush
    next: its symbol row lands and its file row does not, since a landed file row tells the
    reconcile the path is indexed. Fails when b.py's file row is written."""
    repo = _TimesOutOnce()
    reads = RoundReads(repo, "o", "n")
    await reads.insert_rows("code_edges", [{"path": "a.py"}])
    with pytest.raises(BackendTimeoutError):
        await reads.flush()
    await reads.insert_rows("code_symbols", [{"path": "b.py"}])
    await reads.insert_rows("code_files", [{"path": "b.py"}])
    await reads.flush()
    assert repo.written == [("code_symbols", "b.py")]
    assert reads.unwritten == {"code_edges": 1, "code_files": 1}
    with pytest.raises(BackendTimeoutError):
        reads.check_landed()


@pytest.mark.asyncio
async def test_a_heal_round_that_lost_a_write_leaves_its_paths_for_the_next_measure() -> None:
    """One round of three files. c.py's read flushes the round's rows, the edge INSERT
    fails, and c.py's ingest counts it. Fails when a.py's or b.py's file row lands: the next
    measure finds the path at head's blob and never sends it again, while b.py's edge row,
    or a contract tombstone in its place, was never written."""

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        if path == "a.py":
            await reads.insert_rows("code_symbols", [{"path": path}])
        if path == "b.py":
            await reads.insert_rows("code_edges", [{"path": path}])
        if path == "c.py":
            await reads.flush()  # as a read of its own pending path does
        else:
            await reads.insert_rows("code_files", [{"path": path}])
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"x = 1\n"

    repo = _TimesOutOnce()
    out = await reconcile.heal(
        repo,
        repo_config(org="o", namespace="n", git_dir="/x"),
        "h" * 40,
        PATHS,
        embedder=types.SimpleNamespace(model_name="m"),
        ingest_file=ingest_file,
        show_file=show_file,
        round_files=3,
    )
    assert out.errors == 2 and out.lost_rounds == 1  # c.py, and the round's lost write
    assert out.lost_error == "BACKEND_TIMEOUT: ClickHouse write statement exceeded 60 s"
    assert tier_health.classify(out.lost_error) == "timeout"
    assert repo.written == [("code_symbols", "a.py")]


class _HangsInFlight(_Repo):
    """The `code_symbols` INSERT does not return until it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = asyncio.Event()

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_symbols":
            self.in_flight.set()
            await asyncio.Event().wait()
        await super().insert_rows(table, rows)


@pytest.mark.asyncio
async def test_no_file_row_is_written_after_a_flush_cancelled_mid_insert() -> None:
    """b.py's read flushes a.py's symbol rows, and while that INSERT is in flight a.py
    buffers its file row. c.py's model call is held, which cancels b.py in the middle of
    the flush. Fails when the round's last flush writes a.py's file row: the next measure
    finds a.py at head's blob, and its symbols are never written."""
    repo = _HangsInFlight()
    buffered = asyncio.Event()

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        if path == "a.py":
            await reads.insert_rows("code_symbols", [{"path": path}])
            await repo.in_flight.wait()
            await reads.insert_rows("code_files", [{"path": path}])
            buffered.set()
        elif path == "b.py":
            await reads.flush()  # as a read of a.py's buffered rows does
        else:
            await buffered.wait()
            raise customer.ModelCallsDisabled("o's model calls are switched off")
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"x = 1\n"

    with pytest.raises(customer.ModelCallsDisabled):
        await reconcile.heal(
            repo,
            repo_config(org="o", namespace="n", git_dir="/x"),
            "h" * 40,
            PATHS,
            embedder=types.SimpleNamespace(model_name="m"),
            ingest_file=ingest_file,
            show_file=show_file,
            round_files=3,
        )
    assert repo.written == []


@pytest.mark.asyncio
async def test_a_dependents_batch_whose_round_lost_a_write_fails() -> None:
    """b.py's re-extraction needs the buffer written, and that write, which holds a.py's
    edge rows too, does not land. b.py is one failed path and the batch goes on. Fails when
    the batch counts a.py re-derived anyway: its edges are never written. The batch raises
    instead, before its caller settles the paths."""
    from server.code.app.index import dependents

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"x = 1\n"

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        await reads.insert_rows("code_edges", [{"path": path}])
        if path == "b.py":
            await reads.flush()  # as a read that could see the buffered rows does
        return FileIngestStats(path=path)

    async def batch(repo: Any) -> Any:
        return await dependents.reextract_paths(
            repo,
            "o",
            "n",
            ["a.py", "b.py"],
            commit_sha="a" * 40,
            git_dir="repo.git",
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )

    repo = _TimesOutOnce()
    with pytest.raises(BackendTimeoutError):
        await batch(repo)
    assert repo.written == []

    out = await batch(repo)
    assert out.reingested == 2 and out.errors == 0
    assert sorted(repo.written) == [("code_edges", "a.py"), ("code_edges", "b.py")]


@pytest.mark.asyncio
async def test_a_commit_whose_delete_lost_its_edge_tombstones_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted path is not prefetched, so each read `tombstone_file` makes of it writes
    the path's buffered rows first: the caller-guard read writes its edge tombstones. That
    write fails, and the guard step logs it as its own. Fails when the commit lands anyway:
    the file row goes at the round's end, the edge row stays live with no file row, and no
    later pass deletes the path again. The next pass ingests the commit and retires it."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)  # one round, no prefetch
    store = kit.MemoryStore()
    path = "web/orders.ts"
    held = {
        "code_chunks": {"chunk_id": str(uuid.uuid4()), "embedding_model": "m"},
        "code_symbols": {"tier": "treesitter", "qualified_name": "orders", "symbol_id": "s1"},
        "code_edges": {
            "tier": "treesitter",
            "edge_kind": "calls",
            "from_symbol_id": "s1",
            "to_symbol_id": "s9",
            "line": 3,
        },
        "code_contract_facets": {"facet_kind": "http_call", "name": "GET /v1/orders"},
        "code_files": {},
    }
    for table, columns in held.items():
        row = build_row(table, org=kit.ORG, namespace=kit.NS, path=path, **columns)
        await store.insert_rows(table, [row])

    async def newer_paths(*a: Any, **k: Any) -> set[str]:
        return set()

    monkeypatch.setattr(pass_commit, "newer_paths", newer_paths)

    async def commit() -> Any:
        return await pass_commit._ingest_commit_files(
            store,
            kit.ORG,
            kit.NS,
            "repo.git",
            "a" * 40,
            [types.SimpleNamespace(path=path, status="D")],
            embedder=types.SimpleNamespace(model_name="m"),
            llm=None,
            describe=False,
            embed_reuse_from="",
            denylist=None,
            result=CodeIngestResult(),
            gitrepo=types.SimpleNamespace(show_file=None, is_ancestor=None),
            ingest_file=None,
            tombstone_file=ingest.tombstone_file,
        )

    store.fail_inserts_into = "code_edges"
    with pytest.raises(ConnectionError):
        await commit()
    assert len(store.live("code_edges", kit.ORG, kit.NS)) == 1

    files = await commit()
    assert files.done == 1
    for table in held:
        assert store.live(table, kit.ORG, kit.NS) == [], table

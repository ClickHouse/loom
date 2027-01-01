"""The fast tier stamps a live file row, and inserts it, inside its namespace's file-rows
fence, which each watermark move takes and gives up after it chose its stamp and before it
reads the rows to mark, and a Go upload's batch holds from its watermark's second until it
writes the watermark: the row lands before the move reads which files to mark, or reads
newer than that watermark, however long ago it was built."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

import server.core.ch as ch_mod
from server.code.app.index import entry_lock
from server.code.store.index import CodeRepo
from server.code.store.index import base as store_base
from server.code.store.index.rows import build_row
from server.core import rmt_carry
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.core.lease_writes import FenceUnavailableError
from server.core.leases import LeaseUnavailable
from tests.unit.claims_fake import HeldLease

BUILT, NOW = datetime(2026, 12, 1, 11, 0, 0), datetime(2026, 12, 1, 12, 0, 0)


class _CH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], tuple[bool, bool]]] = []
        self.fences: list[list[tuple[str, str]]] = []
        self.fenced = self.uncertain = False
        self.answers = True  # ClickHouse answers the probe a failed insert sends

    async def query_one(self, sql: str, *a: Any, **kw: Any) -> dict[str, Any]:
        assert sql == "SELECT 1 AS ok"
        if not self.answers:
            raise OperationalError("Network Error: connection refused")
        return {"ok": 1}

    @asynccontextmanager
    async def fence(
        self, namespaces: list[tuple[str, str]], *, ch: Any = None
    ) -> AsyncIterator[Callable[[bool], None]]:
        assert ch is self
        self.fences.append(namespaces)
        self.fenced = True

        def mark(value: bool) -> None:
            self.uncertain = value

        try:
            yield mark
        finally:
            self.fenced = False

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        """Sent and answered, as `ch.insert` notes a send under a fence."""
        rmt_carry.note_send("q1")
        self.inserts.append((table, rows, (self.fenced, rmt_carry.unanswered_claim_writes())))
        rmt_carry.note_ended("q1")


def _row(path: str, ns: str = "n") -> dict[str, Any]:
    return build_row("code_files", org="o", namespace=ns, path=path, created_at=BUILT)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH()
    monkeypatch.setattr(store_base, "file_rows_fence", client.fence)
    monkeypatch.setattr(store_base, "_now", lambda: NOW)
    return client


@pytest.mark.asyncio
async def test_a_live_file_row_is_stamped_and_inserted_inside_its_namespaces_fence(
    ch: _CH,
) -> None:
    """Every file reads current or stale by its row's stamp against the watermark of the
    tier that owns it, the C++ one for a file no tier owns (`scip_stale_paths`)."""
    paths = ["a/x.GO", "lib/run.py", "lib/api.pyi", "web/app.TSX", "src/core.cc", "src/k.cu"]
    gone = CodeRepo.tombstone_of("code_files", _row("a/gone.go"))
    rows = [*(_row(p) for p in paths), gone]
    await CodeRepo(ch).insert_rows("code_files", rows)  # type: ignore[arg-type]
    assert ch.fences == [[("o", "n")]]
    [(table, sent, state)] = ch.inserts
    assert (table, state) == ("loom.code_files", (True, True))  # a claimed send
    assert [r["created_at"] for r in sent] == [NOW] * 6 + [BUILT]  # not the tombstone
    assert rows[0]["created_at"] == BUILT  # the caller's row is left as it was
    assert not ch.uncertain  # the server answered


@pytest.mark.asyncio
async def test_a_repair_records_a_tombstone_sent_with_a_live_file_row_in_its_fence(
    ch: _CH,
) -> None:
    """A round that indexes one file and retires another sends both rows in one insert,
    through the fence: a repair run records the tombstone as it does any other
    (`capture_repair`)."""
    from server.code.store.index.repair_evidence import RetiredRow, capture_repair

    gone = CodeRepo.tombstone_of("code_files", _row("a/gone.go"))
    with capture_repair("o", "n") as retired:
        await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go"), gone])  # type: ignore[arg-type]
    assert ch.fences == [[("o", "n")]]
    assert retired == {RetiredRow("a/gone.go", "code_files", "", "", "", int(gone["version"]))}


@pytest.mark.asyncio
async def test_rows_of_two_namespaces_take_the_fence_of_each_with_a_live_row(ch: _CH) -> None:
    gone = CodeRepo.tombstone_of("code_files", _row("docs/a.md", ns="p"))
    rows = [_row("a/x.go"), _row("b/y.md", ns="m"), gone]
    await CodeRepo(ch).insert_rows("code_files", rows)  # type: ignore[arg-type]
    assert ch.fences == [[("o", "m"), ("o", "n")]]


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["code_files", "code_symbols"])
async def test_rows_without_a_live_file_row_take_no_fence(ch: _CH, table: str) -> None:
    """A tombstone never reads current, so its insert needs no fence, nor a new stamp."""
    rows = [build_row(table, org="o", namespace="n", path=p) for p in ("a.py", "b.go")]
    if table == "code_files":
        rows = [CodeRepo.tombstone_of("code_files", {**r, "created_at": BUILT}) for r in rows]
    await CodeRepo(ch).insert_rows(table, rows)  # type: ignore[arg-type]
    assert ch.fences == []
    assert [state for *_, state in ch.inserts] == [(False, False)]
    if table == "code_files":
        assert ch.inserts[0][1][1]["created_at"] == BUILT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "answered", "uncertain"),
    [
        (True, False, True),  # cut off: the server may still run it
        (True, True, False),  # the server refused it, and the query is over
        (False, False, False),  # it failed before it was sent
    ],
)
async def test_a_failed_insert_leaves_the_fence_uncertain_only_while_its_send_may_land(
    ch: _CH, sent: bool, answered: bool, uncertain: bool
) -> None:
    """`lease_writes` lets an uncertain fence expire instead of releasing it, so no batch
    stamps its watermark while the insert could still land; any other failure releases
    it, and the namespace's next insert or batch takes it at once."""

    async def failing(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if sent:
            rmt_carry.note_send("q1")
        if answered:
            rmt_carry.note_ended("q1")
        raise TimeoutError("insert failed")

    ch.insert = failing  # type: ignore[method-assign]
    with pytest.raises(store_base.FileRowsHeld):
        await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    assert ch.uncertain is uncertain


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_off", [False, True], ids=["before-the-insert", "in-flight"])
async def test_a_lost_entry_lease_raises_as_it_is_and_takes_no_fence_it_need_not(
    ch: _CH, cut_off: bool
) -> None:
    """A pass that lost its entry lease writes nothing more (`entry_lock.fenced`): lost
    before the insert, it takes no file-rows fence and sends nothing; lost while an attempt
    the server did not answer was out, the client's retry is refused and the fence is left
    to expire. Either is the lease's error, not a held write."""
    lease = HeldLease("code_refresh:o/n")

    async def refused_retry(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        rmt_carry.note_send("q1")  # the server has not answered it
        lease.lost = True
        ch_mod._check_attempt()  # what the client runs before its retry

    if cut_off:
        ch.insert = refused_retry  # type: ignore[method-assign]
    else:
        lease.lost = True
    with entry_lock.fenced(lease), pytest.raises(entry_lock.EntryLockLost):
        await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    if cut_off:
        assert ch.fences == [[("o", "n")]]
    else:
        assert (ch.fences, ch.inserts) == ([], [])
    assert ch.uncertain is cut_off


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["fence-wait", "fence-admitted", "send"])
async def test_a_lease_lost_while_the_write_waited_is_the_leases_error_not_a_hold(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    """The entry lease is lost while the insert waits for its fence or its send: whether
    the wait fails or admits, or the send fails as a held write does, the insert raises
    the lease's error, which fails the entry for this pass instead of holding it, and an
    admitted fence sends nothing and is released."""
    lease = HeldLease("code_refresh:o/n")

    @asynccontextmanager
    async def refused(namespaces: list[tuple[str, str]], *, ch: Any = None) -> AsyncIterator[Any]:
        lease.lost = True
        raise FenceUnavailableError("write fence admission exceeded its deadline")
        yield  # pragma: no cover

    @asynccontextmanager
    async def admitted(namespaces: list[tuple[str, str]], *, ch: Any = None) -> AsyncIterator[Any]:
        async with fence(namespaces, ch=ch) as mark:
            lease.lost = True
            yield mark

    async def timed_out(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        lease.lost = True
        raise TimeoutError("insert failed")

    fence = ch.fence
    if during == "send":
        ch.insert = timed_out  # type: ignore[method-assign]
    else:
        monkeypatch.setattr(
            store_base, "file_rows_fence", refused if during == "fence-wait" else admitted
        )
    with entry_lock.fenced(lease), pytest.raises(entry_lock.EntryLockLost):
        await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    if during == "fence-admitted":
        assert (ch.fences, ch.inserts, ch.uncertain) == ([[("o", "n")]], [], False)


@pytest.mark.asyncio
async def test_an_insert_that_lands_on_its_retry_releases_the_fence(ch: _CH) -> None:
    """The client's first attempt dropped and its retry landed: the rows are in, and a late
    copy of the first carries the same rows and stamp, so the next batch need not wait."""

    async def retried(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        rmt_carry.note_send("q0")  # dropped: no answer
        rmt_carry.note_send("q1")
        rmt_carry.note_ended("q1")

    ch.insert = retried  # type: ignore[method-assign]
    await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    assert ch.uncertain is False


_DEADLINE = BackendUnavailableError(
    "the fenced write exceeded its deadline; retry shortly",
    operation="leased_write",
    outcome_unknown=True,
)


_DROPPED = OperationalError("Network Error: peer closed")
# `CHClient` reconnected once and the second attempt dropped too
_GAVE_UP = BackendUnavailableError("ClickHouse is unavailable", operation="insert")
_GAVE_UP.__cause__ = OperationalError("Network Error: connection reset by peer")
_PROXY_503 = OperationalError("HTTP driver received HTTP status 503, server response: ")
_PROXY_502 = DatabaseError("HTTP driver received HTTP status 502, server response: ")
_PROXY_413 = DatabaseError("HTTP driver received HTTP status 413, server response: ")
_REFUSED = DatabaseError("Code: 53. DB::Exception: Type mismatch in column created_at.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "answers", "held"),
    [
        (_DEADLINE, True, True),
        (TimeoutError(), True, True),
        (BackendTimeoutError("write deadline", statement_class="write", timeout_s=60), True, True),
        (DatabaseError("Code: 252. DB::Exception: Too many parts (300)."), True, True),
        (_DROPPED, False, True),
        (_DROPPED, True, False),
        (_GAVE_UP, False, True),
        (_GAVE_UP, True, False),
        (_PROXY_503, False, True),
        (_PROXY_502, False, True),
        (_PROXY_413, True, False),
        (_REFUSED, False, False),
    ],
    ids=[
        "fence-deadline",
        "timeout",
        "statement-deadline",
        "merge-backlog",
        "dropped-no-answer",
        "dropped",
        "reconnect-gave-up-no-answer",
        "reconnect-gave-up",
        "proxy-503-no-answer",
        "proxy-502-no-answer",
        "proxy-status",
        "refused",
    ],
)
async def test_an_admitted_file_row_insert_that_a_later_one_may_land_is_held(
    ch: _CH, error: Exception, answers: bool, held: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The round that sent it does not land, and its caller keeps its cursor. ClickHouse
    refusing the rows is the rows' error, which a retry would meet again, whether or not
    it answers now; a failure that is not ClickHouse's answer is held only while
    ClickHouse does not answer a probe, as the request may otherwise be its cause."""

    async def failing(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        raise error

    ch.insert = failing  # type: ignore[method-assign]
    ch.answers = answers
    with pytest.raises(store_base.FileRowsHeld if held else type(error)) as raised:
        await CodeRepo(ch).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    if held:
        assert "o/n" in str(raised.value) and raised.value.__cause__ is error
        assert "the file-row insert of 'o/n' is held" in caplog.text
    else:
        assert raised.value is error


@pytest.mark.asyncio
async def test_a_bootstrap_slice_whose_file_row_insert_fails_in_its_fence_keeps_its_cursor(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file's own read flushes its row, and the insert fails at the fence's
    deadline: the file's handler takes the hold, so the slice is indexed again on the next
    pass instead of moving its cursor past the dropped row."""
    from types import SimpleNamespace

    from server.code.app.index import bootstrap as bs
    from server.settings import settings

    async def past_deadline(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        raise _DEADLINE

    class _Repo(CodeRepo):
        def __init__(self) -> None:
            super().__init__(ch)  # type: ignore[arg-type]
            self.state: dict[str, str] = {}

        async def get_state(self, org: str, ns: str, key: str) -> str:
            return ""

        async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
            return dict.fromkeys(keys, "")

        async def set_state(self, org: str, ns: str, key: str, value: str, **k: Any) -> None:
            self.state[key] = value

        async def live_path_set(self, org: str, ns: str) -> set[str]:
            return set()

    async def ingest(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> None:
        await reads.insert_rows("code_files", [_row(path, ns=ns)])
        await reads.live_path_set(org, ns)  # a namespace-wide read writes the round first

    async def tree(*a: Any, **k: Any) -> list[str]:
        return ["a/x.go", "b/y.go"]

    async def show(*a: Any, **k: Any) -> bytes:
        return b"package a\n"

    async def no_denylist(*a: Any, **k: Any) -> None:
        return None

    ch.insert = past_deadline  # type: ignore[method-assign]
    monkeypatch.setattr("server.code.app.index.gitrepo.ls_tree", tree)
    monkeypatch.setattr("server.code.app.index.gitrepo.show_file", show)
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", no_denylist)
    monkeypatch.setattr("server.code.app.index.ingest_headers.headers_first", lambda p: p)
    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", ingest)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    monkeypatch.setattr(bs, "bootstrap_embedder", lambda: object())
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    cfg = SimpleNamespace(
        org="o", namespace="n", git_dir="/g", path_prefixes=[], label="r", embed_reuse_from=""
    )
    repo = _Repo()
    with pytest.raises(store_base.FileRowsHeld):
        await bs.index_slice(cfg, repo, "sha", max_files=1)
    assert bs.CURSOR_KEY not in repo.state


@pytest.mark.file_rows_fence
def test_the_fence_is_a_lease_writes_fence_per_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import lease_writes

    taken: list[tuple[list[str], float]] = []

    def fenced_many(names: list[str], *, ch: Any = None, wait_s: float = 0.0) -> Any:
        taken.append((names, wait_s))
        return None

    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    store_base.file_rows_fence([("o/x", "n s"), ("o", "n")])
    assert taken == [
        (["code_file_rows:o%2Fx/n%20s", "code_file_rows:o/n"], store_base.FILE_ROWS_FENCE_WAIT_S)
    ]


@pytest.mark.asyncio
async def test_a_file_row_insert_that_cannot_take_its_fence_is_held(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An insert the server did not answer leaves the fence to expire: the next file row's
    insert is held, sending nothing, instead of failing the fast tier, and the log names
    the namespace."""
    from server.core.lease_writes import FenceUnavailableError

    client = _CH()

    @asynccontextmanager
    async def busy(namespaces: list[tuple[str, str]], *, ch: Any = None) -> AsyncIterator[Any]:
        raise FenceUnavailableError("write fence admission exceeded its deadline")
        yield  # pragma: no cover

    monkeypatch.setattr(store_base, "file_rows_fence", busy)
    with pytest.raises(store_base.FileRowsHeld):
        await CodeRepo(client).insert_rows("code_files", [_row("a/x.go")])  # type: ignore[arg-type]
    assert client.inserts == []
    assert "the file-rows fence of 'o/n' is held" in caplog.text


def test_the_ingest_pass_holds_an_entry_whose_file_rows_fence_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit whose round meets a held fence ends the entry's pass with no error and its
    watermark unmoved, and a leg (the heal, the bootstrap) leaves the tier unjudged."""
    import contextlib
    from types import SimpleNamespace

    from server.code.app.index import ingest_pass as ip
    from server.code.app.index import pass_stream as ps

    held = store_base.FileRowsHeld("the file-rows fence is held")

    async def raising(*a: Any, **k: Any) -> Any:
        raise held

    @contextlib.contextmanager
    def no_source(*a: Any) -> Any:
        yield

    async def zero(*a: Any) -> int:
        return 0

    monkeypatch.setattr(ps, "_slice_done", zero)
    monkeypatch.setattr(ps, "git_text_source", no_source)
    monkeypatch.setattr(ps, "_ingest_commit", raising)
    monkeypatch.setattr("server.workers.cost_event.emit_worker_cost_event_for", lambda **k: None)
    result = ps.CodeIngestResult()
    cfg = SimpleNamespace(org="acme", namespace="code-a", git_dir="/x", label="a")
    # the commit's marker is set before its first round (`commit_slice`)
    repo = SimpleNamespace(set_state=AsyncMock())
    stream = ps.CommitStream(cfg, repo, "h", "w", ["c1", "c2"], result)
    stream._ctx = {}
    assert asyncio.run(stream.step(clock=None)) is False
    assert not result.errors and stream.remaining == 0  # the watermark stays at "w"
    budget = SimpleNamespace(exhausted=lambda: False)
    asyncio.run(ip._run_leg(result, budget, [SimpleNamespace(cfg=cfg)], "walk", raising))
    assert not result.errors and not result.tier_outcomes
    assert ("acme", "code-a") in result.unserved


class _HeldRepo:
    """Inserts a row the fence covers only once `held` is off: a file-rows fence is held."""

    def __init__(self) -> None:
        self.held = True
        self.written: list[str] = []

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if self.held and any(store_base._is_fenced(r) for r in rows):
            raise store_base.FileRowsHeld("the file-rows fence is held")
        self.written += [str(r["path"]) for r in rows]

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        return set()

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        return {}


async def _a_later_file_takes_the_hold(reads: Any) -> None:
    """`p.py`'s chunk stage reads the live paths, which flushes `a/x.go`'s row while the
    fence is held, and its own handler catches what the read raises."""
    await reads.insert_rows("code_files", [_row("a/x.go")])
    try:
        await reads.live_path_set("o", "n")
    except Exception:  # noqa: BLE001 — the file's own handler
        pass


@pytest.mark.asyncio
async def test_a_round_whose_flush_was_held_does_not_land() -> None:
    """The round's end raises the hold again, so the commit does not land without the Go
    file's row, though the fence was free again for the round's last write: a held round
    writes nothing more."""
    from server.code.app.index.round_reads import RoundReads

    repo = _HeldRepo()
    with pytest.raises(store_base.FileRowsHeld):
        async with RoundReads(repo, "o", "n") as reads:
            await _a_later_file_takes_the_hold(reads)
            repo.held = False  # the fence expired before the round ended
            await reads.insert_rows("code_files", [_row("lib/p.py")])
    assert repo.written == []
    assert reads.unwritten == {"code_files": 2}


@pytest.mark.asyncio
async def test_a_round_that_raises_after_a_held_write_raises_its_own_error() -> None:
    """A cancellation (a pass's deadline, a shutdown) goes on through the round's end, not
    turned into a hold the pass would take as no failure."""
    from server.code.app.index.round_reads import RoundReads

    with pytest.raises(asyncio.CancelledError):
        async with RoundReads(_HeldRepo(), "o", "n") as reads:
            await _a_later_file_takes_the_hold(reads)
            raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_a_cli_backfill_batch_a_held_write_ended_is_held() -> None:
    """The command stops at the batch, its cursor kept, as for a held model call."""
    from server.cli import code_backfill

    async def one(reads: Any, path: str, source: bytes) -> None:
        await _a_later_file_takes_the_hold(reads)

    async def source(path: str) -> tuple[str, bytes]:
        return path, b"package a\n"

    counters: dict[str, int] = {}
    held = await code_backfill._held_batch(
        _HeldRepo(),
        "o",
        "n",
        ["a/x.go"],
        source=source,
        one=one,
        denylist=None,
        git_dir="repo.git",
        head="a" * 40,
        counters=counters,
        embedding_model="",
        reuse_from="",
    )
    assert "file-rows fence is held" in held
    assert code_backfill.unwritten(counters) == {"code_files": 1}


@pytest.mark.asyncio
async def test_an_oversize_go_file_whose_row_is_held_holds_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`read_capped` keeps going past a file whose oversize record failed, but a held
    fence is the entry's, not the file's: the hold goes through."""
    from server.code.app.index import ingest
    from server.code.app.index.gitrepo import BlobTooLarge

    async def too_large(*a: Any, **k: Any) -> bytes:
        raise BlobTooLarge("a/big.go", 10, "b" * 40, 5, b"pack")

    async def held(*a: Any, **k: Any) -> Any:
        raise store_base.FileRowsHeld("the file-rows fence is held")

    monkeypatch.setattr(ingest, "record_oversize", held)
    with pytest.raises(store_base.FileRowsHeld):
        await ingest.read_capped(
            too_large,
            CodeRepo(_CH()),  # type: ignore[arg-type]
            "o",
            "n",
            git_dir="repo.git",
            path="a/big.go",
            commit_sha="a" * 40,
            embedding_model="",
            denylist=None,
        )


@pytest.mark.asyncio
async def test_a_round_cancelled_with_a_file_row_pending_raises_its_cancellation() -> None:
    """The round's last write meets the held fence while the round is cancelled: the
    cancellation goes on through, and the row is counted unwritten."""
    from server.code.app.index.round_reads import RoundReads

    with pytest.raises(asyncio.CancelledError):
        async with RoundReads(_HeldRepo(), "o", "n") as reads:
            await reads.insert_rows("code_files", [_row("a/x.go")])
            raise asyncio.CancelledError
    assert reads.unwritten == {"code_files": 1}


@pytest.mark.asyncio
async def test_a_commit_round_a_held_write_ended_does_not_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the stream's commit, a file's handler takes the hold its read met: the round
    ends raising it, before the slice cursor records the round as durable."""
    from types import SimpleNamespace

    from server.code.app.index import pass_commit, round_reads
    from server.code.app.index.pass_budget import CodeIngestResult

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    async def round_files(reads: Any, *a: Any, **k: Any) -> None:
        await _a_later_file_takes_the_hold(reads)

    async def show_file(*a: Any, **k: Any) -> bytes:
        return b"package a\n"

    monkeypatch.setattr(round_reads, "round_size", lambda: 1)
    monkeypatch.setattr(round_reads.RoundReads, "prefetch", nothing)
    monkeypatch.setattr(pass_commit, "_prefetch_round_models", nothing)
    monkeypatch.setattr(pass_commit, "_ingest_round_files", round_files)
    saved: list[int] = []

    async def on_round(done: int) -> None:
        saved.append(done)

    entries = [SimpleNamespace(path=p, status="M") for p in ("a/x.go", "lib/p.py")]
    with pytest.raises(store_base.FileRowsHeld):
        await pass_commit._ingest_commit_files(
            _HeldRepo(),
            "o",
            "n",
            "repo.git",
            "a" * 40,
            entries,
            embedder=SimpleNamespace(model_name="m"),
            llm=None,
            describe=False,
            embed_reuse_from="",
            denylist=None,
            result=CodeIngestResult(),
            gitrepo=SimpleNamespace(show_file=show_file, is_ancestor=None),
            ingest_file=nothing,
            tombstone_file=nothing,
            on_round=on_round,
        )
    assert saved == []


class _Moves:
    """A repository whose watermark moves record their order: the reads of the rows to
    mark (`mark_uncovered`), the watermark's write, and each fence taken."""

    def __init__(self, held: Exception | None = None) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.held = held

    @asynccontextmanager
    async def fence(self, namespaces: list[tuple[str, str]], **kw: Any) -> AsyncIterator[Any]:
        if self.held is not None:
            raise self.held
        self.calls.append(("fence", namespaces))
        yield lambda _: None

    async def set_state(self, org: str, ns: str, key: str, value: str, **kw: Any) -> None:
        self.calls.append((f"write {key}", kw.get("updated_at")))


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["clang", "python", "typescript"])
async def test_a_move_takes_the_fence_after_it_chose_its_stamp_and_before_its_reads(
    monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    """Every file row stamped before the move's stamp has landed when it reads the rows to
    tie (`settle_file_rows`), and one inserted after is stamped after the watermark."""
    from server.code.app.index import scip_delta
    from server.code.domain.index.compiler_tiers import CLOCK_MARGIN
    from server.core import datetimes

    repo, now = _Moves(), [NOW]

    def clock() -> datetime:
        repo.calls.append(("clock", now[0]))
        return now[0]

    async def read(*args: Any, until: datetime, **kw: Any) -> None:
        now[0] += timedelta(seconds=5)  # the reads take a while
        repo.calls.append(("read", until))

    monkeypatch.setattr(store_base, "file_rows_fence", repo.fence)
    monkeypatch.setattr(datetimes, "naive_utc_now_seconds", clock)
    monkeypatch.setattr(scip_delta, "mark_uncovered", read)
    await scip_delta.move_watermark(repo, "o", "n", tier, "c" * 40)  # type: ignore[arg-type]
    key, stamp = scip_delta._WATERMARKS[tier], NOW - CLOCK_MARGIN
    assert repo.calls == [
        ("clock", NOW),
        ("fence", [("o", "n")]),
        ("read", stamp),
        (f"write {key}", stamp),
    ]


@pytest.mark.asyncio
async def test_a_move_given_its_stamp_leaves_the_fence_to_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native TypeScript pass chose its stamp and took the fence before it read its
    target, so its move reads the rows at once."""
    from server.code.app.index import scip_delta

    repo = _Moves()

    async def read(*args: Any, until: datetime, **kw: Any) -> None:
        repo.calls.append(("read", until))

    monkeypatch.setattr(store_base, "file_rows_fence", repo.fence)
    monkeypatch.setattr(scip_delta, "mark_uncovered", read)
    await scip_delta.move_watermark(repo, "o", "n", "typescript", "c" * 40, stamp=BUILT)  # type: ignore[arg-type]
    assert repo.calls == [("read", BUILT), ("write scip_commit_ts", BUILT)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        FenceUnavailableError("a previous leased write is still settling", kind="busy"),
        LeaseUnavailable("the lease store did not answer"),
    ],
    ids=["busy", "no-lease-store"],
)
async def test_a_move_that_cannot_take_the_fence_is_held_with_its_watermark_unmoved(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, refusal: Exception
) -> None:
    from server.code.app.index import scip_delta

    repo = _Moves(held=refusal)
    monkeypatch.setattr(store_base, "file_rows_fence", repo.fence)
    with pytest.raises(store_base.FileRowsHeld, match="the file-rows fence of 'o/n' is held"):
        await scip_delta.move_watermark(repo, "o", "n", "python", "c" * 40)  # type: ignore[arg-type]
    assert repo.calls == []
    assert "n waits for its file-rows fence" in caplog.text

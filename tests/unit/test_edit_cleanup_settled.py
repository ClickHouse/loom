"""A failed store of an edit's or a move's document row (`writes.cleanup_unlanded`): what
the write put in before its row goes only for a row known not to have landed, one that
may have is settled first, and the cleanup runs to its end however often the request is
cancelled. The paths: a metadata edit's re-flagged chunks and a declassification's
relabelled ones (`writes._store_edit`), the datasets an ingested document's edit carried
(the same), a namespace's retagged chunks (`writes.store_edits`), and a move's copy
(`move._copy`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import anyio
import pytest

from server.core import ch, pg, rmt_carry, shielded
from server.core.errors import HoldsUnreadableError
from server.knowledge.app import datasets, move, writes
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_writes_screening import _attempt, _denied

ORG, NS, DST = "acme", "support", "archive"
URI = "docs/a.md"
PATHS = ["reflag", "relabel", "carry", "retag", "move"]
_FLAGS = chunks_repo.ChunkFlags((0,), ("secret",), ("p",), (1,))


def _live(*, ingested: bool) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        doc_id="d1",
        title="A",
        content="text",
        content_sha256="a" * 64,
        tags=["source:decks"],
        version=10,
        revision=2,
        ingestion_id="job" if ingested else "",
        ingested_at=datetime(2026, 1, 1),
    )


class _Path:
    """One store whose document insert raises `refusal` as an attempt `attempt` ends it
    (`_attempt`), and what it records in `seen`: the settle's wait for its unanswered
    sends and its read of the live versions (which answers the row's own version when
    `live` is "found", an older one when "absent", or raises when "unread"), then its
    cleanup: the chunks dropped, the datasets forgotten or the copy taken back, each at
    the row's version. A move's copy kept reads the erasure ledger (which answers
    `erasing`) and, taken back for an erasure, resets the index where it went. `gate`,
    when set, holds the cleanup until it is set, and `settle_gate` the settle's wait.
    `hangs` holds the insert until it is cancelled: "unsent" before its row is sent,
    "sent" once its send is noted, a cancel then marked in flight as
    `documents.insert_many` marks it."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        refusal: BaseException,
        *,
        attempt: str = "none",
        live: str = "found",
    ) -> None:
        self.seen: list[tuple[str, Any]] = []
        self.version = 0
        self.inserting = asyncio.Event()
        self.cleaning = asyncio.Event()
        self.settling = asyncio.Event()
        self.gate: asyncio.Event | None = None
        self.settle_gate: asyncio.Event | None = None
        self.hangs = ""
        self.erasing: bool | BaseException = False

        async def insert(rows: Any, **_: Any) -> None:
            self.version = int((rows[0] if isinstance(rows, list) else rows)["version"])
            self.inserting.set()
            if self.hangs == "unsent":
                await asyncio.Event().wait()  # cancelled here, before the row is sent
            if self.hangs == "sent":
                ch._count_attempt("write")
                rmt_carry.note_send("loom-carry/a-send")
                try:
                    await asyncio.Event().wait()  # cancelled here, the send unanswered
                except asyncio.CancelledError as cut:
                    pg.mark_commit_in_flight(cut)
                    raise
            _attempt(refusal, attempt)

        async def over(_ch: Any, ids: list[str], _at: float, **_: Any) -> bool:
            self.seen.append(("wait", ids))
            self.settling.set()
            if self.settle_gate is not None:
                await self.settle_gate.wait()
            return True

        async def live_versions(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, int]:
            self.seen.append(("read", (ns, uris)))
            if live == "unread":
                raise RuntimeError("the read failed")
            return {URI: self.version if live == "found" else 3}

        def cleanup(name: str, at: Callable[..., int]) -> Callable[..., Awaitable[None]]:
            async def step(*args: Any, **kw: Any) -> None:
                self.cleaning.set()
                if self.gate is not None:
                    await self.gate.wait()
                self.seen.append((name, at(*args, **kw)))

            return step

        async def erasing(doc: DocumentRow, arrived: int, dst: str, started: int) -> bool:
            self.seen.append(("ledger", dst))
            if isinstance(self.erasing, BaseException):
                raise self.erasing
            return self.erasing

        async def reset(org: str, ns: str) -> None:
            self.seen.append(("reset", ns))

        async def true(*_: Any, **__: Any) -> bool:
            return True

        async def nothing(*_: Any, **__: Any) -> Any:
            return None

        async def models(*_: Any) -> list[str]:
            return ["m"]

        async def no_tables(*_: Any) -> list[Any]:
            return []

        async def no_held(*_: Any) -> Any:
            return writes.screening.NO_HELD

        drop = cleanup("drop", lambda org, ns, own, *_: own)
        monkeypatch.setattr(writes, "_drop_own_chunks", drop)
        forget = cleanup("forget", lambda org, ns, uris, *, only: [(uris[0], only)])
        monkeypatch.setattr(writes.datasets_repo, "forget", forget)
        take_back = cleanup("take back", lambda copy: [(copy.doc.source_uri, copy.version)])
        monkeypatch.setattr(move, "_remove_copy", take_back)
        monkeypatch.setattr(documents_repo, "insert_one", insert)
        monkeypatch.setattr(documents_repo, "insert_many", insert)
        monkeypatch.setattr(documents_repo, "live_versions", live_versions)
        monkeypatch.setattr(rmt_carry, "unanswered_over", over)
        monkeypatch.setattr(writes.chunk_writes, "copy_revision", true)
        monkeypatch.setattr(writes.chunk_writes, "copy_revisions", true)
        monkeypatch.setattr(datasets, "carry", nothing)
        monkeypatch.setattr(move.datasets_repo, "at_version", no_tables)
        monkeypatch.setattr(move.datasets_repo, "insert_catalog", nothing)
        monkeypatch.setattr(move.chunks_repo, "embedding_models", models)
        monkeypatch.setattr(move, "_copy_held", no_held)
        monkeypatch.setattr(move, "_erasing", erasing)
        monkeypatch.setattr(writes.chunk_writes, "reset_after_erasure", reset)

    async def store(self, path: str) -> None:
        live = _live(ingested=path == "carry")
        admission = DocumentAdmission(ORG, NS)
        if path == "move":
            await move._copy(live, DST, None, {}, admission, arrived=0, started=0)
            return
        row = documents_repo.build_document_row(live, version=11, title="B")
        if path == "retag":
            await writes.store_edits([live], [row], admission, route="r", actor="a")
        else:
            flags = _FLAGS if path == "reflag" else None
            labels = (7, []) if path == "relabel" else None
            await writes._store_edit(live, row, admission, flags, labels=labels)

    async def cancel_at_send(self, path: str) -> None:
        """`store` in an anyio cancel scope, cancelled once its insert is sent (`hangs`):
        the scope cancels the store again at each of its awaits, many times while the
        settle waits (`settle_gate`), and absorbs the cancel at its end."""
        self.hangs, self.settle_gate = "sent", asyncio.Event()
        scopes: list[anyio.CancelScope] = []

        async def cancelled() -> None:
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await self.store(path)

        task = asyncio.create_task(cancelled())
        await asyncio.wait_for(self.inserting.wait(), 5)
        scopes[0].cancel()
        await asyncio.wait_for(self.settling.wait(), 5)
        for _ in range(50):
            await asyncio.sleep(0)
        self.settle_gate.set()
        await asyncio.wait_for(task, 5)

    def cleanup(self, path: str) -> tuple[str, Any]:
        """What the path's cleanup records for the row's own version."""
        name = {"carry": "forget", "move": "take back"}.get(path, "drop")
        return (name, [(URI, self.version)])

    def read(self, path: str) -> tuple[str, Any]:
        return ("read", (DST if path == "move" else NS, [URI]))

    def kept(self, path: str) -> list[tuple[str, Any]]:
        """What follows a row kept: a move's copy reads the erasure ledger."""
        return [("ledger", DST)] if path == "move" else []


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("live", ["found", "absent", "unread"])
async def test_a_store_that_may_have_landed_cleans_up_only_once_its_row_is_read_absent(
    monkeypatch: pytest.MonkeyPatch, path: str, live: str
) -> None:
    """Fails when a store whose insert was sent and then failed (its answer lost, which
    may have landed it) drops the re-flagged, relabelled or retagged chunks, forgets the
    carried datasets or takes back the copy of a row that is in, so the edited document
    serves none of them, or does so while the send may still land. The settle waits for
    the send, reads the row at its version, and cleans up only for a row read absent; a
    read that fails keeps everything."""
    p = _Path(monkeypatch, RuntimeError("the answer was lost"), attempt="sent", live=live)
    with pytest.raises(RuntimeError, match="answer was lost"):
        await p.store(path)
    settled = [("wait", ["loom-carry/a-send"]), p.read(path)]
    assert p.seen == [*settled, *([p.cleanup(path)] if live == "absent" else p.kept(path))]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("refusal", "attempt"),
    [
        pytest.param(lambda: HeadMoved(URI), "none", id="moved head"),
        pytest.param(_denied, "refused", id="grant refused"),
        pytest.param(asyncio.CancelledError, "none", id="cancelled before the send"),
    ],
)
async def test_a_store_known_not_to_have_landed_cleans_up_unread(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    refusal: Callable[[], BaseException],
    attempt: str,
) -> None:
    """Fails when a store whose row is known not to have landed keeps what it put in
    before the row, or reads the row first: a moved head, a grant ClickHouse refused
    before the statement ran, a cancel before the send."""
    error = refusal()
    p = _Path(monkeypatch, error, attempt=attempt)
    with pytest.raises(type(error)):
        await p.store(path)
    assert p.seen == [p.cleanup(path)]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("live", ["found", "absent"])
async def test_a_store_cancelled_as_its_insert_was_sent_is_settled(
    monkeypatch: pytest.MonkeyPatch, path: str, live: str
) -> None:
    """Fails when a store cancelled as its insert was sent (a client gone, which the
    store marks in flight) keeps what it put in before its row unread under the
    ClickHouse authority, though its row may not have landed: re-flagged chunks at a
    version no document has, carried datasets, or a move's copy with no row. It is
    settled as any send left unanswered, however often the cancel comes again (an anyio
    cancel scope), and a move's copy found is read against the erasure ledger then."""
    p = _Path(monkeypatch, RuntimeError("unused"), live=live)
    await p.cancel_at_send(path)
    settled = [("wait", ["loom-carry/a-send"]), p.read(path)]
    assert p.seen == [*settled, *([p.cleanup(path)] if live == "absent" else p.kept(path))]


async def test_a_copy_kept_after_a_cancel_at_its_send_goes_for_an_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a move's copy whose row the settle finds, after a cancel that came as
    its insert was sent and again at each await (an anyio cancel scope), stays where it
    went with no read of the erasure ledger: the cancel, raised once the settle ended,
    skipped the read, and an erasure registered since the read before the copy would
    leave its text there. The settle and the read run as one task: the copy is taken
    back and the index where it went reset."""
    p = _Path(monkeypatch, RuntimeError("unused"), live="found")
    p.erasing = True
    await p.cancel_at_send("move")
    settled = [("wait", ["loom-carry/a-send"]), p.read("move")]
    assert p.seen == [*settled, ("ledger", DST), p.cleanup("move"), ("reset", DST)]


@pytest.mark.parametrize("path", PATHS)
async def test_a_row_in_whose_older_chunks_stay_keeps_what_it_wrote_unread(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a store whose row is in, with only the retirement of older chunks
    failed, reads it back or cleans up after it."""
    refusal = documents_repo.OlderNotRetired(RuntimeError("the retirement failed"))
    p = _Path(monkeypatch, refusal, attempt="sent")
    with pytest.raises(documents_repo.OlderNotRetired):
        await p.store(path)
    assert p.seen == p.kept(path)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("committed", ["lost", "refused"])
async def test_under_postgres_only_a_refused_commit_cleans_up_and_nothing_is_read(
    monkeypatch: pytest.MonkeyPatch, path: str, committed: str
) -> None:
    """Fails when a store under the Postgres authority reads ClickHouse to settle its
    row, which it sends nothing before the commit, or cleans up after a commit whose
    answer was lost, which may have committed. A commit a moved head refused cleans up."""
    lost = pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)
    refusal = lost if committed == "lost" else HeadMoved(URI)
    p = _Path(monkeypatch, refusal)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with pytest.raises(type(refusal)):
        await p.store(path)
    assert p.seen == (p.kept(path) if committed == "lost" else [p.cleanup(path)])


@pytest.mark.parametrize("path", PATHS)
async def test_a_cleanup_cancelled_again_and_again_runs_to_its_end(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a store whose row did not land, cancelled again at each await of its
    cleanup (an anyio cancel scope), stops waiting for it: the store unwinds while the
    cleanup runs with no one waiting for it, past the source claim and the drain. The
    store unwinds only once the cleanup is done, and the drain waits for it."""
    p = _Path(monkeypatch, asyncio.CancelledError())
    p.hangs, p.gate = "unsent", asyncio.Event()
    scopes: list[anyio.CancelScope] = []

    async def cancelled() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await p.store(path)

    task = asyncio.create_task(cancelled())
    await asyncio.wait_for(p.inserting.wait(), 5)
    scopes[0].cancel()
    await asyncio.wait_for(p.cleaning.wait(), 5)
    for _ in range(50):  # the scope cancels the store again at each of its awaits
        await asyncio.sleep(0)
    draining = asyncio.create_task(shielded.drain())
    await asyncio.sleep(0)
    early = (task.done(), draining.done())
    p.gate.set()
    await asyncio.wait_for(task, 5)
    assert (early, await draining, p.seen) == ((False, False), [], [p.cleanup(path)])


@pytest.mark.parametrize(
    "kept",
    ["found", "row in", "lost commit"],
)
@pytest.mark.parametrize("ledger", ["erasing", "unread holds", "unread"])
async def test_a_copy_kept_that_an_erasure_may_reach_is_taken_back(
    monkeypatch: pytest.MonkeyPatch, kept: str, ledger: str
) -> None:
    """Fails when a move's copy that its failed row insert kept (its row found, in with
    its older chunks unretired, or committed with the answer lost under the Postgres
    authority) stays where it went with no read of the erasure ledger after the read
    before the copy: an erasure registered since may have passed it, and the erased text
    would stay there. The ledger is read again; a copy an erasure may reach is taken back
    and the index where it went reset. One whose ledger cannot be read is taken back too,
    the index reset only for waiting erasures that could not be read, and that error is
    answered."""
    lost = pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)
    refusal: BaseException = {
        "found": RuntimeError("the answer was lost"),
        "row in": documents_repo.OlderNotRetired(RuntimeError("the retirement failed")),
        "lost commit": lost,
    }[kept]
    p = _Path(monkeypatch, refusal, attempt="none" if kept == "lost commit" else "sent")
    if kept == "lost commit":
        monkeypatch.setattr(pg, "enabled", lambda: True)
    p.erasing = {
        "erasing": True,
        "unread holds": HoldsUnreadableError("the waiting erasures were not read"),
        "unread": RuntimeError("the ledger was not read"),
    }[ledger]
    answered = refusal if ledger == "erasing" else p.erasing
    with pytest.raises(type(answered)):
        await p.store("move")
    settled = [("wait", ["loom-carry/a-send"]), p.read("move")] if kept == "found" else []
    reset = [] if ledger == "unread" else [("reset", DST)]
    assert p.seen == [*settled, ("ledger", DST), p.cleanup("move"), *reset]


_REAL_OVER = rmt_carry.unanswered_over
_REAL_ERASING = move._erasing
_AT = 1000.0  # when the copy's insert starts, on the test's clock


@pytest.mark.asyncio(loop_scope="function")  # its clock drives the loop
@pytest.mark.parametrize("when", ["cut off at the block's end", "found just in time"])
async def test_a_copy_kept_near_its_claims_end_still_starts_its_take_back_in_time(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Fails when a move's copy that the settle keeps under the source claim, then the
    erasure ledger says an erasure may reach, starts its take-back past the latest a send
    under the claim can start (the lease's end plus the transit allowance, less the clock
    reading's error), where the take-back's guard refuses it and the copy stays: each
    read takes the statement's bound (the listing, the row's and each of the ledger's).
    A copy cut off at the block's end is kept at once, nothing read for its settle; one
    whose sends are found ended a second before the settle's deadline is read and found.
    Either way the ledger's three reads run at once, and the take-back starts before the
    claim's last start."""
    clock = ManualClock(t=_AT)
    cut = when == "cut off at the block's end"
    p = _Path(monkeypatch, RuntimeError("the answer was lost"), attempt="sent")
    p.hangs = "sent" if cut else ""
    bound = 9.0  # the source claim's statement bound
    monkeypatch.setattr(rmt_carry, "unanswered_over", _REAL_OVER)
    monkeypatch.setattr(rmt_carry, "time", clock)
    monkeypatch.setattr(writes, "time", clock)
    monkeypatch.setattr(move, "_erasing", _REAL_ERASING)
    told = iter([1, 0])

    async def still_running(_ch: Any, ids: list[str]) -> int | None:
        return next(told)

    async def listing(_ch: Any) -> None:
        await asyncio.sleep(bound)

    read = documents_repo.live_versions

    async def slow_read(*args: Any, **kw: Any) -> dict[str, int]:
        await asyncio.sleep(bound)
        return await read(*args, **kw)

    asked: list[tuple[str, float]] = []

    async def reaching(org: str, ns: str, *_: Any) -> list[dict[str, Any]]:
        asked.append((ns, clock.t))
        await asyncio.sleep(bound)
        return []

    async def owed(org: str, nss: list[str], uris: list[str]) -> dict[str, str]:
        asked.append(("waits", clock.t))
        await asyncio.sleep(bound)
        return {URI: "E-1"}  # an erasure waits on the document

    take_back = move._remove_copy
    taken: list[float] = []

    async def timed_take_back(copy: Any) -> None:
        taken.append(clock.t)
        await take_back(copy)

    monkeypatch.setattr(rmt_carry, "_still_running", still_running)
    monkeypatch.setattr(writes.unconfirmed, "listing", listing)
    monkeypatch.setattr(documents_repo, "live_versions", slow_read)
    monkeypatch.setattr(move.ledger_reads, "unfinished_reaching", reaching)
    monkeypatch.setattr(move.legal_holds, "erasure_owed", owed)
    monkeypatch.setattr(move, "_remove_copy", timed_take_back)
    # The block's end: the settle's deadline, two bounds before the claim's last start,
    # falls before it when cut off, and 17 s after the failed insert when found.
    end = _AT + (24.0 if cut else 25.0)
    with (
        idle_time(asyncio.get_running_loop(), clock),
        ch.statement_timeout(bound),
        rmt_carry.claim_writes(end),
    ):
        last = rmt_carry.lease_last_start()
        assert (last, ch.write_limit_s()) == (end + 10.0, bound)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(end - clock.t):  # the claim's block (`_claim_block`)
                await p.store("move")
    # Found at 16 s, read for a bound: the ledger is read at 25 s.
    checked = end if cut else _AT + 16.0 + bound
    assert asked == [(NS, checked), (DST, checked), ("waits", checked)]
    settled = [] if cut else [p.read("move")]
    assert p.seen == [*settled, p.cleanup("move"), ("reset", DST)]
    assert taken == [checked + bound] and taken[0] < last


async def test_a_copy_whose_row_answered_is_taken_back_unread_when_a_later_step_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a move's copy whose row insert answered, then whose turn map failed, is
    settled (a wait for its sends, a read of its row) rather than taken back whole: the
    row is in, and the copy must not serve where the source stays live."""
    p = _Path(monkeypatch, RuntimeError("unused"))

    async def answered(row: Any, **_: Any) -> None:
        p.version = int(row["version"])

    async def map_refused(*_: Any, **__: Any) -> None:
        raise RuntimeError("the turn map was refused")

    monkeypatch.setattr(documents_repo, "insert_one", answered)
    monkeypatch.setattr(move.discussion_writes, "record_turn_map", map_refused)
    with pytest.raises(RuntimeError, match="turn map"):
        await p.store("move")
    assert p.seen == [p.cleanup("move")]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("carry", ["failed partway", "cancelled at a commit"])
async def test_an_edit_that_failed_at_its_carry_forgets_what_it_carried_unread(
    monkeypatch: pytest.MonkeyPatch, authority: str, carry: str
) -> None:
    """Fails when an edit of an ingested document whose carry of its datasets failed
    after carrying some keeps them, at a version no row has, or when one whose carry was
    cancelled as a commit of it was sent (marked in flight) reads its row or keeps what
    it carried: its insert never started, so its row cannot have landed."""
    p = _Path(monkeypatch, RuntimeError("unused"))
    if authority == "postgres":
        monkeypatch.setattr(pg, "enabled", lambda: True)

    async def carry_fails(*_: Any) -> None:
        if carry == "failed partway":
            raise RuntimeError("the carry of the second table failed")
        cancelled = asyncio.CancelledError()
        pg.mark_commit_in_flight(cancelled)
        raise cancelled

    monkeypatch.setattr(datasets, "carry", carry_fails)
    with pytest.raises(RuntimeError if carry == "failed partway" else asyncio.CancelledError):
        await p.store("carry")
    assert p.seen == [("forget", [(URI, 11)])]

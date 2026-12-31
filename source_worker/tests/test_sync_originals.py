"""A turn over rows that each name a file in a store, against the scripted server of
`test_sync_engine`: the put that names the file, the read the server asks for, the
upload under the claim and the put that names the upload.

The turn's clock is the running loop's, as the worker's is, ahead of it by the time a
scripted fetch or read stands for. A read the turn cuts is cut by the loop's own timer:
each test that waits for that cut waits CUT_S at most."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import pytest
from loom_source_worker.loom_client import LoomError, ToolCallerLoom
from loom_source_worker.sync import (
    COMMIT_RESERVE_S,
    CONSECUTIVE_TRANSIENT_MAX,
    ORIGINALS,
    PUT_BATCH,
    SyncLimits,
    TurnReport,
    run_turn,
)
from loom_source_worker.sync_types import (
    ORIGINAL_MIN_BYTES_PER_S,
    ORIGINAL_RESERVE_S,
    ObjectMismatch,
    ObjectMissing,
    ObjectRefused,
    OriginalRow,
    Page,
    ReaderError,
    SignatureRefused,
    StepSpent,
    SyncAccess,
    SyncDocument,
    ToolResult,
)
from test_sync_engine import (
    _NO_COUNTS,
    HOLD_PASSES,
    _Backend,
    _Clock,
    _ok,
    _refused,
    _Server,
    _Upstream,
)

# The seconds a read has left before the turn cuts it, in the tests that cut one: a turn
# of COMMIT_RESERVE_S, ORIGINAL_RESERVE_S and one second, whose fetches took the rest.
CUT_S = 0.25


class _LoopClock(_Clock):
    """The running loop's clock, `t` seconds ahead of it."""

    def __call__(self) -> float:
        return asyncio.get_running_loop().time() + self.t


class _FileServer(_Server):
    """The scripted server with the originals feature. A put of a file without an upload
    answers `probe`, or `queued` while the same bytes wait for their transcription; an
    upload under the claim is held until a put names it. The put that names it stores a
    document's copy, and queues an audio or video file for its transcription, whose copy
    is written after the turn."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.features = [ORIGINALS]
        self.probe = "upload_required"
        self.held_uploads: dict[str, bytes] = {}
        self.uploads: list[dict[str, Any]] = []
        # Errors an upload raises instead of running, first in first out.
        self.upload_fails: list[LoomError] = []
        # The SHA-256 of each file queued for its transcription, by document id.
        self.transcribing: dict[str, str] = {}
        # What the put that names an upload answers in place of its copy, by document id.
        self.upload_answers: dict[str, str] = {}

    def _put(self, arguments: dict[str, Any]) -> ToolResult:
        if arguments.get("payload_kind") != "original":
            return super()._put(arguments)
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        key, sha = arguments["document_id"], arguments["content_sha256"]
        upload_id = arguments.get("upload_id")
        if upload_id is None:
            return _ok({"status": "queued" if self.transcribing.get(key) == sha else self.probe})
        body = self.held_uploads.pop(upload_id, None)
        if body is None:
            return _ok({"status": "upload_required"})
        assert hashlib.sha256(body).hexdigest() == sha
        assert len(body) == arguments["size_bytes"]
        if key in self.upload_answers:
            return _ok({"status": self.upload_answers[key]})
        if arguments["media_type"].startswith(("audio/", "video/")):
            self.transcribing[key] = sha
            return _ok({"status": "queued", "source_uri": "source://" + key})
        revision = arguments["revision"]
        self.copies[key] = {
            "revision": revision,
            "sha": sha,
            "searchable": True,
            "checked_at": "",
            "partition": "",
        }
        self.writes[key, revision] += 1
        return _ok({"status": "stored", "source_uri": "source://" + key})

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        body = b"".join([chunk async for chunk in chunks])
        self.uploads.append(
            {"filename": filename, "content_type": content_type, "sha256": sha256, "size": size}
        )
        if self.upload_fails:
            raise self.upload_fails.pop(0)
        if (namespace, source, claim) != ("team", "wiki", self.claim):
            raise LoomError("CLAIM_LOST")
        if hashlib.sha256(body).hexdigest() != sha256 or len(body) != size:
            raise LoomError("CHECKSUM_MISMATCH")
        upload_id = f"{len(self.uploads):08x}-0000-4000-8000-000000000000"
        self.held_uploads[upload_id] = body
        return {"upload_id": upload_id}


class _Uploading(ToolCallerLoom):
    """The generic op tool's channel, with the upload the HTTP channel sends."""

    def __init__(self, server: _FileServer) -> None:
        super().__init__(server.call_tool, org="acme", sleep=server.sleep)
        self._server = server

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        return await self._server.upload(
            namespace=namespace,
            source=source,
            claim=claim,
            filename=filename,
            content_type=content_type,
            sha256=sha256,
            size=size,
            chunks=chunks,
        )


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class _Files(_Upstream):
    """A scripted reader of rows that each name a file: what a row states of its file
    (`rows`) and its media type (`media`, a PDF's when not named), what the store holds
    (`store`), and the error opening a file raises."""

    reads_files = True

    def __init__(self, rows: dict[str, bytes], *, media: dict[str, str] | None = None) -> None:
        super().__init__(dict.fromkeys(rows, ""))
        self.rows = dict(rows)
        self.store = dict(rows)
        self.media = media or {}
        # The size a row states instead of its bytes' length.
        self.sizes: dict[str, int] = {}
        # What a row states of its recording, by `OriginalRow` field.
        self.recordings: dict[str, dict[str, Any]] = {}
        self.open_fails: dict[str, Exception] = {}
        # The rows whose body stops after its first chunk until the read is cut, by the
        # turn's own bound (`turn`) or by the reader's timeout at its deadline (`reader`).
        self.stalls: dict[str, Literal["turn", "reader"]] = {}
        # Whether a read compares the bytes with the row, as the bucket reader does.
        self.checks = True
        self.opened: list[str] = []
        # What a row's fetch costs on the clock besides `fetch_s`, and what its read costs.
        self.fetch_costs: dict[str, float] = {}
        self.read_costs: dict[str, float] = {}
        # The rows whose fetch the reader's pace leaves no time for (`StepSpent`).
        self.paced_out: set[str] = set()
        # Whether each listed row names the checkpoint after it.
        self.checkpoints = True

    def revision(self, document_id: str) -> str:
        return "r-" + _sha(self.rows[document_id])[:12]

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        """The scripted listing, each row with the checkpoint after it: its place in the
        listing's order, as a page's checkpoint is."""
        after = {key: str(place) for place, key in enumerate(sorted(self.documents), start=1)}
        async for page in super().list_since(checkpoint, full=full, deadline=deadline):
            if not self.checkpoints:
                yield page
                continue
            items = [dataclasses.replace(item, checkpoint=after[item.id]) for item in page.items]
            yield dataclasses.replace(page, items=items)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        if document_id in self.paced_out:
            raise StepSpent(1.0, 1.0)
        if self.clock is not None:
            self.clock.t += self.fetch_costs.get(document_id, 0.0)
        document = await super().fetch(document_id, deadline=deadline)
        stated = self.rows[document_id]
        original = OriginalRow(
            bucket="files",
            key=f"calls/{document_id}.bin",
            filename=f"{document_id}.bin",
            media_type=self.media.get(document_id, "application/pdf"),
            size_bytes=self.sizes.get(document_id, len(stated)),
            content_sha256=_sha(stated),
            **self.recordings.get(document_id, {}),
        )
        return dataclasses.replace(document, original=original)

    @asynccontextmanager
    async def open_original(
        self, original: OriginalRow, *, deadline: float
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        document_id = original.key.removeprefix("calls/").removesuffix(".bin")
        self.opened.append(document_id)
        if document_id in self.open_fails:
            raise self.open_fails[document_id]
        if self.clock is not None:
            self.clock.t += self.read_costs.get(document_id, 0.0)
        body = self.store[document_id]
        if self.checks and len(body) != original.size_bytes:
            raise ObjectMismatch("size")
        yield self._read(body, original, self.stalls.get(document_id), deadline)

    async def _read(
        self,
        body: bytes,
        original: OriginalRow,
        stall: Literal["turn", "reader"] | None,
        deadline: float,
    ) -> AsyncIterator[bytes]:
        half = len(body) // 2
        yield body[:half]
        if stall == "turn":
            await asyncio.Event().wait()
        elif stall == "reader":
            # The request timed out at the deadline it was given, on the turn's clock,
            # before the loop's reached the turn's own bound there.
            assert self.clock is not None
            self.clock.t += deadline - asyncio.get_running_loop().time() + 0.001
            raise ReaderError("timeout")
        if self.checks and _sha(body) != original.content_sha256:
            raise ObjectMismatch("sha256")
        yield body[half:]


async def _file_turn(
    server: _FileServer,
    files: _Files,
    *,
    clock: _Clock | None = None,
    limits: SyncLimits | None = None,
) -> TurnReport:
    return await run_turn(
        _Uploading(server),
        _Backend(files),
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=limits or SyncLimits(),
        now=clock or _LoopClock(),
        wall=_Clock(),
    )


def _cut_turn(server: _FileServer, files: _Files, document_id: str) -> _LoopClock:
    """Leave CUT_S before the cut of the read of `document_id`: a turn one second longer
    than its reserves, whose fetch of the row takes the rest of that second. The clock
    `files` moves, which the turn reads."""
    server.turn_ends_in_s = COMMIT_RESERVE_S + ORIGINAL_RESERVE_S + 1
    files.clock = clock = _LoopClock()
    files.fetch_costs[document_id] = 1 - CUT_S
    return clock


def _upload_ids(server: _FileServer) -> list[str | None]:
    return [put.get("upload_id") for put in server.sent("put")]


async def test_a_file_the_server_asks_for_is_read_once_uploaded_and_put() -> None:
    """Fails when a file the put answers `upload_required` for is not read from the store
    once, uploaded under the claim and put again with the upload's id, when the put leaves
    out what the row states of its recording or sends it outside the op's schema, or when
    a later turn over the same row, still in transcription, reads the store at all."""
    server, files = _FileServer(), _Files({"a": b"the bytes of a"}, media={"a": "audio/mp4"})
    files.recordings["a"] = {
        "started_at": "2026-01-04T23:00:00+00:00",
        "recording_link": "https://media.example.com/watch/a",
        "participants": (("Ana Example", "ana@example.com"), ("Bo", "")),
    }

    report = await _file_turn(server, files)

    probe, put = server.sent("put")
    assert "upload_id" not in probe and put["upload_id"] == "00000001-0000-4000-8000-000000000000"
    assert {key: value for key, value in put.items() if key != "upload_id"} == probe
    assert {key: probe[key] for key in ("payload_kind", "filename", "media_type")} == {
        "payload_kind": "original",
        "filename": "a.bin",
        "media_type": "audio/mp4",
    }
    assert {key: probe[key] for key in ("started_at", "recording_link", "participants")} == {
        "started_at": "2026-01-04T23:00:00+00:00",
        "recording_link": "https://media.example.com/watch/a",
        "participants": [
            {"name": "Ana Example", "email": "ana@example.com"},
            {"name": "Bo", "email": ""},
        ],
    }
    assert (probe["content_sha256"], probe["size_bytes"]) == (_sha(b"the bytes of a"), 14)
    assert "payload" not in probe and "text_sha256" not in probe
    assert files.opened == ["a"]
    assert server.uploads == [
        {
            "filename": "a.bin",
            "content_type": "audio/mp4",
            "sha256": _sha(b"the bytes of a"),
            "size": 14,
        }
    ]
    assert report.counts == {**_NO_COUNTS, "listed": 1, "queued": 1, "objects_audio": 1}
    assert server.transcribing == {"a": _sha(b"the bytes of a")}

    report = await _file_turn(server, files)

    # The file waits for its transcription: its put is answered without a read.
    assert files.opened == ["a"] and _upload_ids(server)[2:] == [None]
    assert report.counts == {**_NO_COUNTS, "listed": 1, "queued": 1, "objects_audio": 1}


async def test_a_files_puts_go_alone_to_a_server_that_takes_batches() -> None:
    """Fails when a put of a file waits in a batch, whose answer would come only after the
    turn needed it to decide whether to read the file."""
    server = _FileServer()
    server.features = [ORIGINALS, PUT_BATCH]
    files = _Files({"a": b"the bytes of a", "b": b"the bytes of b"})

    report = await _file_turn(server, files)

    assert (report.error, report.counts["uploaded"]) == ("", 2)
    assert server.sent("put_batch") == []
    assert _upload_ids(server) == [
        None,
        "00000001-0000-4000-8000-000000000000",
        None,
        "00000002-0000-4000-8000-000000000000",
    ]


async def test_a_short_turn_plans_a_file_on_its_whole_length_beside_a_server_of_batches() -> None:
    """Fails when a turn against a server that takes batches keeps time for a last batch
    it never sends, as a file's puts go in none: a turn one second longer than its
    reserves would count a file of a few bytes `too_large`, and a turn at the shortest
    length a source may have would store no file."""
    server, files = _FileServer(), _Files({"a": b"the bytes of a"})
    server.features = [ORIGINALS, PUT_BATCH]
    server.turn_ends_in_s = COMMIT_RESERVE_S + ORIGINAL_RESERVE_S + 1

    report = await _file_turn(server, files)

    assert files.opened == ["a"] and server.sent("put_batch") == []
    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1, "objects_document": 1}


async def test_a_server_without_originals_is_sent_no_file() -> None:
    """Fails when a turn against a server that names no `originals` puts, reads or
    uploads a file, or counts its rows other than `withheld_n1`."""
    server, files = _FileServer(), _Files({"a": b"one", "b": b"two"})
    server.features = None

    report = await _file_turn(server, files)

    assert server.sent("put") == [] and server.uploads == [] and files.opened == []
    assert report.counts == {**_NO_COUNTS, "listed": 2, "withheld_n1": 2}


@pytest.mark.parametrize(("originals", "missing"), [(True, False), (True, True), (False, False)])
async def test_each_row_a_turn_reaches_is_counted_by_its_media_type(
    originals: bool, missing: bool
) -> None:
    """Fails when a row is not counted by its media type whatever its outcome, or when a
    turn without originals counts any."""
    media = {"a": "audio/mp4", "b": "audio/mp4", "c": "video/mp4", "d": "application/pdf"}
    server, files = _FileServer(), _Files({key: key.encode() for key in media}, media=media)
    if not originals:
        server.features = None
    if missing:
        files.open_fails["c"] = ObjectMissing()

    report = await _file_turn(server, files)

    by_type = {"objects_audio": 2, "objects_video": 1, "objects_document": 1}
    if not originals:
        assert report.counts == {**_NO_COUNTS, "listed": 4, "withheld_n1": 4}
    elif missing:
        assert report.counts == {
            **_NO_COUNTS,
            **by_type,
            "listed": 4,
            "uploaded": 1,
            "queued": 2,
            "object_missing": 1,
        }
    else:
        assert report.counts == {**_NO_COUNTS, **by_type, "listed": 4, "uploaded": 1, "queued": 3}


async def test_a_held_copy_at_the_rows_revision_is_neither_put_nor_read() -> None:
    server, files = _FileServer(), _Files({"a": b"one"})
    server.hold("a", files.revision("a"), "a copy")

    report = await _file_turn(server, files)

    assert server.sent("put") == [] and files.opened == [] and files.fetched == []
    assert report.counts == {**_NO_COUNTS, "listed": 1, "unchanged": 1}


async def test_a_file_fetched_before_the_item_floor_with_no_copy_is_neither_put_nor_read() -> None:
    """Fails when a file with no copy that its listing names with no time is put, read or
    counted by its media type once its fetch answers a time before the claim's floor: the
    server stores nothing of it, so its put would be answered `unchanged` at every turn.
    Fails too when a file that holds a copy is not put."""
    server, files = _FileServer(), _Files({"a": b"the bytes of a", "b": b"the bytes of b"})
    server.item_floor = "2026-06-01T00:00:00.000Z"  # after the time every fetch answers
    server.hold("b", "r-before", "an earlier copy of b")

    report = await _file_turn(server, files)

    assert files.fetched == ["a", "b"] and files.opened == ["b"]
    assert [put["document_id"] for put in server.sent("put")] == ["b", "b"]
    assert report.kept_out == 1
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 1, "objects_document": 1}


@pytest.mark.parametrize(
    ("status", "counted"),
    [
        ("unchanged", "unchanged"),
        ("queued", "queued"),
        ("no_extractor", "no_extractor"),
        ("extraction_failed", "extraction_failed"),
        ("too_large", "too_large"),
    ],
)
async def test_a_put_the_server_answers_without_asking_for_the_file_reads_nothing(
    status: str, counted: str
) -> None:
    """Fails when a put of a file that the server answers with anything but
    `upload_required` is followed by a read from the store or an upload, or is not
    counted under its answer."""
    server, files = _FileServer(), _Files({"a": b"one"})
    server.hold("a", "r-before", "a copy")
    server.probe = status

    report = await _file_turn(server, files)

    assert _upload_ids(server) == [None] and files.opened == [] and server.uploads == []
    assert report.counts == {**_NO_COUNTS, "listed": 1, counted: 1, "objects_document": 1}
    assert server.copies["a"]["revision"] == "r-before"


@pytest.mark.parametrize(
    ("refusal", "counted"),
    [(ObjectMissing(), "object_missing"), (ObjectRefused(), "object_refused")],
)
async def test_a_file_the_store_does_not_serve_retires_nothing_and_is_read_again(
    refusal: Exception, counted: str
) -> None:
    """Fails when a file missing from its store, or refused by it, retires its copy,
    reports an observation, ends the turn, or is not read again by a later turn."""
    server, files = _FileServer(), _Files({"a": b"new a", "b": b"b"})
    server.hold("a", "r-before", "old a")
    files.open_fails["a"] = refusal

    report = await _file_turn(server, files)

    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "uploaded": 1,
        counted: 1,
        "objects_document": 2,
    }
    assert (report.outcome, report.listing, report.retired) == ("done", "complete", 0)
    assert server.observed() == [] and server.copies["a"]["revision"] == "r-before"
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "b"]

    del files.open_fails["a"]
    report = await _file_turn(server, files)

    assert files.opened == ["a", "b", "a"]
    assert server.copies["a"]["revision"] == files.revision("a")
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "uploaded": 1,
        "unchanged": 1,
        "objects_document": 1,
    }


@pytest.mark.parametrize("case", ["size", "sha256", "server"])
async def test_a_file_that_differs_from_its_row_is_counted_and_put_no_second_time(
    case: str,
) -> None:
    """Fails when a file whose size or SHA-256 differs from its row, by the reader's
    check or the server's, is put with an upload or is not counted `object_mismatch`."""
    server, files = _FileServer(), _Files({"a": b"one"})
    server.hold("a", "r-before", "old a")
    files.store["a"] = b"longer bytes" if case == "size" else b"ONE"
    files.checks = case != "server"

    report = await _file_turn(server, files)

    assert report.counts == {**_NO_COUNTS, "listed": 1, "object_mismatch": 1, "objects_document": 1}
    assert _upload_ids(server) == [None] and server.held_uploads == {}
    assert server.observed() == [] and server.copies["a"]["revision"] == "r-before"


async def test_a_deleted_row_is_gone_and_a_row_a_complete_listing_left_out_is_absent() -> None:
    server, files = _FileServer(), _Files({"a": b"a"})
    server.hold("deleted", "r-1", "a copy")
    server.hold("left-out", "r-1", "a copy")
    files.listed_gone = ["deleted"]

    report = await _file_turn(server, files)

    assert sorted(server.observed()) == [("deleted", "gone"), ("left-out", "absent")]
    assert report.retired == 2 and sorted(server.copies) == ["a"]


async def test_a_turn_without_time_for_a_file_ends_before_reading_it() -> None:
    """Fails when a file the rest of the turn cannot carry at the least rate is read, when
    a turn that finished a row before it gives the file up rather than ending there, or
    when the cursor it commits is not the position right before the file, where the next
    turn starts with the whole of its time and puts the file first."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    # The fetch of `a` leaves the time to carry it; the fetch of `b` does not.
    files.clock = clock
    window = server.turn_ends_in_s - COMMIT_RESERVE_S
    files.fetch_s = (window - ORIGINAL_RESERVE_S + 1) / 2

    report = await _file_turn(server, files, clock=clock)

    assert (report.outcome, report.listing) == ("done", "partial")
    assert files.opened == ["a"] and server.checkpoint == "1"
    assert [put["document_id"] for put in server.sent("put")] == ["a", "a", "b"]
    assert (report.counts["uploaded"], report.counts["too_large"]) == (1, 0)

    server.requests.clear()
    files.fetch_s = 0.0
    report = await _file_turn(server, files, clock=clock)

    assert files.started[-1] == "1" and files.opened == ["a", "b"]
    assert [put["document_id"] for put in server.sent("put")] == ["b", "b"]
    assert sorted(server.copies) == ["a", "b"] and report.counts["uploaded"] == 1


async def test_a_turns_first_row_reached_short_of_time_is_too_large() -> None:
    """Fails when a turn whose first row is a file it has too little time left to carry
    ends there: every turn would reach it as late, and no row listed after it would be
    synced again. The listing's position after the file is committed before the turn
    goes on."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    files.clock, files.fetch_s = clock, 10.0
    # The whole of a turn carries it, but not what is left once its fetch took its time.
    window = server.turn_ends_in_s - COMMIT_RESERVE_S
    files.sizes["a"] = (window - ORIGINAL_RESERVE_S - 5) * ORIGINAL_MIN_BYTES_PER_S

    report = await _file_turn(server, files, clock=clock)

    assert (report.outcome, report.listing) == ("done", "complete")
    assert files.opened == ["b"]
    # The commit that passes the file counts the rows up to it, the page's the rest.
    assert [
        (c["checkpoint"], c["counts"]["pages"], c["counts"]["passed"])
        for c in server.sent("commit")
    ] == [("1", 0, 1), ("2", 1, 2), ("2", 1, 2)]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "uploaded": 1,
        "too_large": 1,
        "objects_document": 2,
    }

    report = await _file_turn(server, files, clock=clock)

    assert (report.listing, files.opened) == ("complete", ["b"])
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "unchanged": 1,
        "too_large": 1,
        "objects_document": 1,
    }


async def test_a_file_given_up_moves_the_cursor_past_it_and_a_later_one_ends_the_turn() -> None:
    """Fails when a turn that gave up the first row it reached also gives up a later file
    it has no time left for, which the next turn would reach in time, when the next turn
    does not start past the file given up, or when the rows the turn passed on a page it
    did not finish are not counted, nor those the next turn lists after them."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b", "c": b"c"})
    files.clock, files.page_size = clock, 3
    window = server.turn_ends_in_s - COMMIT_RESERVE_S
    # `a` fits a whole turn but not what its fetch leaves. `b` fits a turn that starts
    # at it, but not one that fetched `a` first.
    files.sizes["a"] = (window - ORIGINAL_RESERVE_S - 5) * ORIGINAL_MIN_BYTES_PER_S
    files.fetch_costs = {"a": 10.0, "b": window - ORIGINAL_RESERVE_S - 5}

    report = await _file_turn(server, files, clock=clock)

    assert (report.outcome, report.listing) == ("done", "partial")
    assert files.opened == [] and server.checkpoint == "1"
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b"]
    assert report.counts == {**_NO_COUNTS, "listed": 3, "too_large": 1, "objects_document": 2}

    report = await _file_turn(server, files, clock=clock)

    assert files.started[-1] == "1" and files.opened == ["b", "c"]
    assert (report.listing, server.checkpoint) == ("complete", "3")
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 2, "objects_document": 2}
    # Each turn's commits count its own rows: the first turn's up to the file it passed.
    assert [c["counts"]["passed"] for c in server.commits] == [1, 1, 2, 2]


async def test_a_turn_that_ends_at_a_file_commits_the_position_past_an_excluded_row() -> None:
    """Fails when a turn that ends at a file it gave up commits the position before an
    excluded row listed ahead of the file while it counts that row passed: the next turn
    would list the row again and count it a second time in the listing's progress. The
    commit at the file passes the rows up to it, the excluded one included, and the next
    turn's commits pass the rest."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abcd"})
    files.page_size, server.excluded = 4, ["b"]
    server.upload_answers["c"] = "extractor_unavailable"

    report = await _file_turn(server, files)

    assert (report.error, server.checkpoint, files.opened) == ("internal", "2", ["a", "c"])

    server.upload_answers.clear()
    report = await _file_turn(server, files)

    assert files.started[-1] == "2" and sorted(server.copies) == ["a", "c", "d"]
    assert [c["counts"]["passed"] for c in server.commits] == [2, 2, 2, 2]


@pytest.mark.parametrize("cut", ["turn", "reader"])
async def test_a_file_read_too_slowly_as_a_turns_first_row_is_too_large(
    cut: Literal["turn", "reader"],
) -> None:
    """Fails when a turn whose first row is a file ends at the cut of its read without
    passing it: every turn would read the file again at once, be cut at the same point,
    and sync no row listed after it. The cut is the turn's own bound, or the reader's
    timeout at the deadline the turn gave it. Fails too when the rows after the file are
    given up in that turn, which has no time left for them, rather than read by the next
    turn, which starts past the file."""
    server, files = _FileServer(), _Files({"a": b"a slow file", "b": b"b", "c": b"c"})
    _cut_turn(server, files, "a")
    files.pages_per_call = 1
    files.stalls["a"] = cut

    report = await _file_turn(server, files, clock=files.clock)

    assert (report.outcome, report.error, report.listing) == ("done", "", "partial")
    assert files.opened == ["a"] and server.checkpoint == "1" and server.uploads == []
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b"]
    assert report.counts == {**_NO_COUNTS, "listed": 2, "too_large": 1, "objects_document": 2}

    report = await _file_turn(server, files)

    assert files.opened == ["a", "b", "c"] and "a" not in server.copies
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 2, "objects_document": 2}


async def test_a_file_cut_after_the_turn_stored_another_ends_the_turn_there() -> None:
    """Fails when a turn that stored a file before the one whose read was cut does not
    end there with the cursor right before it, or when the next turn does not start at
    the file and read it first."""
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b slow"})
    _cut_turn(server, files, "b")
    files.stalls["b"] = "turn"

    report = await _file_turn(server, files, clock=files.clock)

    assert (report.outcome, report.error, report.listing) == ("done", "", "partial")
    assert files.opened == ["a", "b"] and server.checkpoint == "1"
    assert (report.counts["uploaded"], report.counts["too_large"]) == (1, 0)

    del files.stalls["b"]
    report = await _file_turn(server, files)

    assert files.started[-1] == "1" and files.opened == ["a", "b", "b"]
    assert report.counts["uploaded"] == 1
    assert server.copies["b"]["revision"] == files.revision("b")


async def test_a_file_after_a_row_that_took_the_turn_is_read_by_the_next_turn() -> None:
    """Fails when a turn gives up as `too_large` a file a whole turn carries because a row
    before it on the same page took the turn's time and spent none of its uploads: an
    object read whole and then refused for its SHA-256. The turn commits the position
    right after that row and ends, and the next turn starts at the file and stores it."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    files.clock, files.store["a"] = clock, b"A"
    window = server.turn_ends_in_s - COMMIT_RESERVE_S
    # Reading `a` takes the turn but for the time `b` needs, and fetching `b` takes more.
    files.read_costs["a"] = window - ORIGINAL_RESERVE_S - 5
    files.fetch_costs["b"] = 10.0

    report = await _file_turn(server, files, clock=clock)

    assert (report.outcome, report.error, report.listing) == ("done", "", "partial")
    assert files.opened == ["a"] and server.checkpoint == "1" and server.copies == {}
    assert [
        (c["checkpoint"], c["counts"]["pages"], c["counts"]["passed"]) for c in server.commits
    ] == [("1", 0, 1), ("1", 0, 1)]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "object_mismatch": 1,
        "objects_document": 2,
    }

    report = await _file_turn(server, files, clock=clock)

    assert files.started[-1] == "1" and files.opened == ["a", "b"]
    assert sorted(server.copies) == ["b"]
    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1, "objects_document": 1}


@pytest.mark.parametrize(
    "refusal", [ReaderError("rate_limited"), ReaderError("reconnect_required")]
)
async def test_a_store_every_read_would_fail_at_fails_the_turn_before_the_row(
    refusal: ReaderError,
) -> None:
    """Fails when the store's rate limit or its refusal of the credential, which every
    read of the turn would get, is counted against the file instead of failing the turn
    with the cursor before its row, so its source backs off or waits for its
    credential."""
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    files.open_fails["a"] = refusal

    report = await _file_turn(server, files)

    assert (report.outcome, report.error) == ("done", refusal.code)
    assert files.opened == ["a"] and report.counts["too_large"] == 0
    assert server.checkpoint == ""


@pytest.mark.parametrize("code", ["upstream_unavailable", "timeout"])
async def test_a_read_the_store_fails_for_now_costs_its_row_until_reads_in_a_row_fail(
    code: Literal["upstream_unavailable", "timeout"],
) -> None:
    """Fails when a read the store failed for now, such as a 5xx it answers for one object
    at every read or a request past its own timeout before the turn's cut, ends the turn
    at its row: the source would stall there. The read costs its row `failed` under its
    code, as a fetch that fails so does, the page keeps its cursor and the turn goes on.
    CONSECUTIVE_TRANSIENT_MAX such reads in a row end the turn with the page uncommitted,
    rows whose copy is current, which read nothing, between them; a read the store
    answered between them starts the count again."""
    rows = {key: key.encode() for key in "abcdefg"}
    server, files = _FileServer(), _Files(rows)
    server.hold_left, files.page_size = HOLD_PASSES, len(rows)
    files.open_fails["b"] = ReaderError(code)

    report = await _file_turn(server, files)

    assert (report.error, report.listing, report.held) == ("", "partial", True)
    assert report.failed_reasons == {code: 1} and server.checkpoint == ""
    assert sorted(server.copies) == list("acdefg")

    server, files = _FileServer(), _Files(rows)
    files.page_size = len(rows)
    files.open_fails = {key: ReaderError(code) for key in "bdf"}
    for key in "ce":
        server.hold(key, files.revision(key), key)

    report = await _file_turn(server, files)

    assert (report.error, report.failed_reasons) == (code, {code: CONSECUTIVE_TRANSIENT_MAX})
    assert files.opened == list("abdf") and server.checkpoint == ""

    server, files = _FileServer(), _Files(rows)
    files.page_size = len(rows)
    files.open_fails = {key: ReaderError(code) for key in "bde"}
    files.open_fails["c"] = ObjectMissing()

    report = await _file_turn(server, files)

    assert (report.error, report.listing) == ("", "complete")
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 7,
        "uploaded": 3,
        "failed": 3,
        "object_missing": 1,
        "objects_document": 7,
    }


async def test_a_file_no_turn_can_carry_is_too_large_and_never_read() -> None:
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    longest = server.turn_ends_in_s - COMMIT_RESERVE_S - ORIGINAL_RESERVE_S
    files.sizes["a"] = (longest + 1) * ORIGINAL_MIN_BYTES_PER_S

    report = await _file_turn(server, files)

    assert files.opened == ["b"]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "uploaded": 1,
        "too_large": 1,
        "objects_document": 2,
    }


async def test_a_row_outside_the_profiles_buckets_is_not_read_and_its_copy_stays() -> None:
    server, files = _FileServer(), _Files({"a": b"new a"})
    server.hold("a", "r-before", "old a")
    files.fails["a"] = "object_outside"

    report = await _file_turn(server, files)

    assert server.sent("put") == [] and files.opened == [] and server.observed() == []
    assert report.counts == {**_NO_COUNTS, "listed": 1, "object_outside": 1}
    assert server.copies["a"]["revision"] == "r-before"


@pytest.mark.parametrize("refusal", ["upload", "put", "extractor"])
async def test_a_file_the_server_cannot_take_for_now_ends_the_turn_before_its_row(
    refusal: str,
) -> None:
    """Fails when a turn goes on past a file the server cannot take for now, busy
    (`OVERLOADED`) on its upload or its put, or with no extractor answering the put that
    names no upload: the cursor would pass that row and the rows after it, which an
    incremental listing names again only at the next full listing. The turn ends
    `internal` at the row, so the source waits, and the next turn lists that row and the
    rows after it and sends them."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abcd"})
    for key in "ab":
        server.hold(key, files.revision(key), key)
    if refusal == "upload":
        server.upload_fails = [LoomError("OVERLOADED")]
    elif refusal == "put":
        server.scripted["put"] = [_refused("OVERLOADED")]
    else:
        server.probe = "extractor_unavailable"

    report = await _file_turn(server, files)

    assert (report.outcome, report.error, report.listing) == ("done", "internal", "partial")
    assert server.checkpoint == "2" and server.commits[-1]["checkpoint"] == "2"
    assert [put["document_id"] for put in server.sent("put")] == ["c"]
    assert files.opened == (["c"] if refusal == "upload" else [])
    assert report.counts == {**_NO_COUNTS, "listed": 4, "unchanged": 2, "objects_document": 1}

    server.probe = "upload_required"
    report = await _file_turn(server, files)

    assert files.started[-1] == "2" and report.error == ""
    assert [put["document_id"] for put in server.sent("put")[1:]] == ["c", "c", "d", "d"]
    assert sorted(server.copies) == list("abcd")
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 2, "objects_document": 2}


@pytest.mark.parametrize("moved", ["unchanged", "passed"])
async def test_a_turn_that_moved_a_file_on_is_not_held_back_by_the_readers_pace(
    moved: str,
) -> None:
    """Fails when a turn the reader's pace cut is judged to have moved nothing on after
    the server wrote a held copy at its row's revision, answering `unchanged` to the put
    that names no upload, or after the turn passed a file: the report would leave the
    profile out of the claims until the pace lets the next request start, as for a turn
    that stalled."""
    server, files = _FileServer(), _Files({"a": b"a", "b": b"b"})
    if moved == "unchanged":
        server.hold("a", "r-before", "a")
        server.probe = "unchanged"
    else:
        server.upload_answers["a"] = "extractor_unavailable"
    files.paced_out.add("b")

    report = await _file_turn(server, files)

    assert (report.error, report.listing, report.paced_until) == ("", "partial", None)
    assert report.counts[moved if moved == "unchanged" else "failed"] == 1


@pytest.mark.parametrize("refusal", [ObjectMissing(), ObjectRefused()])
async def test_files_that_store_nothing_spend_none_of_the_turns_uploads(
    refusal: Exception,
) -> None:
    """Fails when a file the turn stored nothing of spends one of the turn's uploads: a
    page that lists more such files than a turn uploads would stop every turn short of
    the rows after them. A stored file still spends one."""
    rows = {key: key.encode() for key in "abcdef"}
    server, files = _FileServer(), _Files(rows)
    files.page_size = len(rows)
    files.open_fails = dict.fromkeys("abc", refusal)
    counted = "object_missing" if isinstance(refusal, ObjectMissing) else "object_refused"
    limits = SyncLimits(documents_per_turn=2)

    report = await _file_turn(server, files, limits=limits)

    assert (report.listing, files.opened) == ("partial", list("abcde"))
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 6,
        "uploaded": 2,
        counted: 3,
        "objects_document": 5,
    }

    report = await _file_turn(server, files, limits=limits)

    assert (report.listing, files.opened[5:]) == ("complete", list("abcf"))
    assert sorted(server.copies) == list("def")
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 6,
        "uploaded": 1,
        "unchanged": 2,
        counted: 3,
        "objects_document": 4,
    }


async def test_a_file_sent_to_its_transcription_spends_one_of_the_turns_uploads() -> None:
    """Fails when a file the put that names its upload queues for transcription spends
    none of the turn's uploads, so `documents_per_turn` would not bound the recordings a
    turn sends, or when a put answered `queued` without an upload spends one, which
    would stop the next turn short of the files after those it sent."""
    rows = {key: key.encode() for key in "abcd"}
    server, files = _FileServer(), _Files(rows, media=dict.fromkeys(rows, "audio/mp4"))
    files.page_size = len(rows)
    limits = SyncLimits(documents_per_turn=2)

    report = await _file_turn(server, files, limits=limits)

    assert (report.listing, files.opened) == ("partial", ["a", "b"])
    assert report.counts == {**_NO_COUNTS, "listed": 4, "queued": 2, "objects_audio": 2}

    report = await _file_turn(server, files, limits=limits)

    assert (report.listing, files.opened[2:]) == ("complete", ["c", "d"])
    assert sorted(server.transcribing) == list("abcd")
    assert report.counts == {**_NO_COUNTS, "listed": 4, "queued": 4, "objects_audio": 4}


async def test_a_file_the_extractor_fails_on_costs_its_row_alone_at_each_turn() -> None:
    """Fails when an uploaded file the extractor does not finish, which it may do again
    at each turn, ends the turn that reached it first: the cursor would never pass it,
    and no row after it would be synced again. The file counts `failed`, the listing's
    position after it is committed, and the turn goes on."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abc"})
    server.upload_answers["a"] = "extractor_unavailable"

    report = await _file_turn(server, files)

    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")
    assert [commit["checkpoint"] for commit in server.sent("commit")] == ["1", "2", "3", "3"]
    assert sorted(server.copies) == ["b", "c"]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 3,
        "uploaded": 2,
        "failed": 1,
        "objects_document": 3,
    }

    report = await _file_turn(server, files)

    assert (report.error, report.listing, files.opened) == ("", "complete", list("abca"))
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 3,
        "unchanged": 2,
        "failed": 1,
        "objects_document": 1,
    }


async def test_an_extractor_that_finishes_no_file_ends_the_turn_after_passing_one() -> None:
    """Fails when a turn goes on past a second file whose put naming its upload answers
    `extractor_unavailable`: a busy or unreachable extractor answers so for every file,
    and a turn that went on would read and upload each of them for nothing and commit
    the cursor past rows an incremental listing names again only at the next full
    listing. The first file, the turn's first row, is passed as one the extractor never
    finishes; the second ends the turn `internal` with the cursor right after the first,
    and the next turn starts there."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abc"})
    server.upload_answers = dict.fromkeys("abc", "extractor_unavailable")

    report = await _file_turn(server, files)

    assert (report.outcome, report.error, report.listing) == ("done", "internal", "partial")
    assert files.opened == ["a", "b"] and server.checkpoint == "1" and server.copies == {}
    assert report.counts == {**_NO_COUNTS, "listed": 2, "failed": 1, "objects_document": 2}

    server.upload_answers.clear()
    report = await _file_turn(server, files)

    assert files.started[-1] == "1" and report.error == ""
    assert files.opened[2:] == ["b", "c"] and sorted(server.copies) == ["b", "c"]
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 2, "objects_document": 2}


@pytest.mark.parametrize(
    ("refusal", "error", "passed"),
    [
        ("extractor", "internal", "failed"),
        ("signature", "reconnect_required", "object_refused"),
    ],
)
async def test_a_file_on_a_page_that_keeps_its_cursor_is_passed_once_no_hold_is_left(
    refusal: str, error: str, passed: str
) -> None:
    """Fails when a turn commits a position past a row that failed for now while the
    claim lets the turn keep the cursor on its page, at a file it gives up after that
    row: the position would pass the row, which no turn would then read again before the
    next full listing. Each such turn ends `partial` at the file and says it kept the
    cursor, with no error that would wait for a person or a back-off, such as the
    `reconnect_required` of a refused signature. The turn that may keep it no more
    commits the position after the failed row and ends as the file's refusal does, and
    the next turn, whose first row is the file, passes it and stores the rows after it."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abc"})
    server.hold_left, files.page_size = HOLD_PASSES, 3
    files.fails["a"] = "timeout"
    if refusal == "extractor":
        server.upload_answers["b"] = "extractor_unavailable"
    else:
        files.open_fails["b"] = SignatureRefused()

    reports = [await _file_turn(server, files) for _ in range(HOLD_PASSES + 2)]

    assert [(report.error, report.listing, report.held) for report in reports] == [
        *[("", "partial", True)] * HOLD_PASSES,
        (error, "partial", False),
        ("", "complete", False),
    ]
    assert files.started == [None] * (HOLD_PASSES + 1) + ["1"]
    assert files.fetched == ["a", "b"] * (HOLD_PASSES + 1) + ["b", "c"]
    assert server.checkpoint == "3" and sorted(server.copies) == ["c"]
    assert reports[-2].counts == {**_NO_COUNTS, "listed": 3, "failed": 1, "objects_document": 1}
    assert reports[-1].counts == {
        **_NO_COUNTS,
        passed: 1,
        "listed": 2,
        "uploaded": 1,
        "objects_document": 2,
    }


async def test_a_signature_refused_before_any_read_passes_the_first_row_alone() -> None:
    """Fails when a turn that reached it first ends at a file whose signature the store
    refused before it served any read, which a store that writes one key's path otherwise
    than the signer answers for that key at each turn: the cursor would never pass it.
    That turn counts it `object_refused`, commits the position after it and goes on. A
    later such refusal, as a wrong secret gets for every read, ends the turn
    `reconnect_required` with the cursor right after the first, and the next turn starts
    there."""
    server, files = _FileServer(), _Files({key: key.encode() for key in "abc"})
    files.open_fails = dict.fromkeys("ab", SignatureRefused())

    report = await _file_turn(server, files)

    assert (report.outcome, report.error) == ("done", "reconnect_required")
    assert files.opened == ["a", "b"] and server.checkpoint == "1" and server.copies == {}
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 2,
        "object_refused": 1,
        "objects_document": 2,
    }

    del files.open_fails["b"]
    report = await _file_turn(server, files)

    assert files.started[-1] == "1" and report.error == ""
    assert files.opened[2:] == ["b", "c"] and sorted(server.copies) == ["b", "c"]


@pytest.mark.parametrize(
    ("refusal", "error", "passed"),
    [
        ("extractor", "internal", "failed"),
        ("signature", "reconnect_required", "object_refused"),
        ("time", "", "too_large"),
    ],
)
async def test_a_turn_passes_one_file_it_gives_up_though_each_heads_its_page(
    refusal: str, error: str, passed: str
) -> None:
    """Fails when a turn passes every file it gives up that heads a page: with a row a
    page, a turn would pass each file until its deadline, and none would be read again
    before the next listing that names it. The turn passes the first, ends at the second
    with the cursor right after the first, and the next turn starts there."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({key: key.encode() for key in "abcd"})
    files.page_size = 1
    if refusal == "extractor":
        server.upload_answers = dict.fromkeys("abc", "extractor_unavailable")
    elif refusal == "signature":
        files.open_fails = dict.fromkeys("abc", SignatureRefused())
    else:
        # Each fits a whole turn but not what is left once its fetch took its time.
        files.clock, files.fetch_costs = clock, dict.fromkeys("abc", 10.0)
        window = server.turn_ends_in_s - COMMIT_RESERVE_S
        size = (window - ORIGINAL_RESERVE_S - 5) * ORIGINAL_MIN_BYTES_PER_S
        files.sizes = dict.fromkeys("abc", size)

    report = await _file_turn(server, files, clock=clock)

    assert (report.error, report.listing) == (error, "partial")
    assert files.fetched == ["a", "b"] and server.checkpoint == "1" and server.copies == {}
    assert report.counts == {**_NO_COUNTS, "listed": 2, passed: 1, "objects_document": 2}

    server.upload_answers, files.open_fails, files.sizes = {}, {}, {}
    report = await _file_turn(server, files, clock=clock)

    assert files.started[-1] == "1" and report.error == ""
    assert sorted(server.copies) == ["b", "c", "d"]


@pytest.mark.parametrize(
    ("refusal", "passed"),
    [("extractor", "failed"), ("signature", "object_refused"), ("time", "too_large")],
)
async def test_a_file_after_rows_the_turn_found_current_is_passed_at_once(
    refusal: str, passed: str
) -> None:
    """Fails when a turn ends at a file it gives up after rows it fetched none of, as
    their copies were current: the next turn would reach the file past the same rows, as
    late, and ending there would gain it nothing. The file is passed, and the row after
    it is stored."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({key: key.encode() for key in "abc"})
    server.hold("a", files.revision("a"), "a")
    if refusal == "extractor":
        server.upload_answers["b"] = "extractor_unavailable"
    elif refusal == "signature":
        files.open_fails["b"] = SignatureRefused()
    else:
        # The whole of a turn carries it, but not what is left once its fetch took its time.
        files.clock, files.fetch_costs["b"] = clock, 10.0
        window = server.turn_ends_in_s - COMMIT_RESERVE_S
        files.sizes["b"] = (window - ORIGINAL_RESERVE_S - 5) * ORIGINAL_MIN_BYTES_PER_S

    report = await _file_turn(server, files, clock=clock)

    assert (report.error, report.listing) == ("", "complete")
    assert files.fetched == ["b", "c"] and sorted(server.copies) == ["a", "c"]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 3,
        "unchanged": 1,
        "uploaded": 1,
        passed: 1,
        "objects_document": 2,
    }


@pytest.mark.parametrize(
    ("refusal", "error"),
    [("extractor", "internal"), ("signature", "reconnect_required"), ("time", "")],
)
async def test_a_file_listed_without_the_position_after_it_is_never_passed(
    refusal: str, error: str
) -> None:
    """Fails when a turn passes a file the reader listed without the position after it:
    committing that empty position would start the listing over, and every later turn
    would reach the file and pass it again. The turn ends at the file as one that
    already stored a file does, and commits no position."""
    clock = _LoopClock()
    server, files = _FileServer(), _Files({key: key.encode() for key in "ab"})
    files.checkpoints, files.clock = False, clock
    if refusal == "extractor":
        server.upload_answers["a"] = "extractor_unavailable"
    elif refusal == "signature":
        files.open_fails["a"] = SignatureRefused()
    else:
        # The whole of a turn carries it, but not what is left once its fetch took its time.
        files.fetch_s = 10.0
        window = server.turn_ends_in_s - COMMIT_RESERVE_S
        files.sizes["a"] = (window - ORIGINAL_RESERVE_S - 5) * ORIGINAL_MIN_BYTES_PER_S

    report = await _file_turn(server, files, clock=clock)

    assert (report.listing, report.error) == ("partial", error)
    assert files.fetched == ["a"] and server.copies == {} and server.checkpoint == ""
    assert report.counts["failed"] == report.counts["object_refused"] == 0
    assert report.counts["too_large"] == 0


async def test_an_upload_gone_before_its_put_counts_failed() -> None:
    server, files = _FileServer(), _Files({"a": b"a"})
    original_upload = server.upload

    async def upload_then_forget(**named: Any) -> dict[str, Any]:
        answer = await original_upload(**named)
        server.held_uploads.clear()
        return answer

    server.upload = upload_then_forget  # type: ignore[method-assign]

    report = await _file_turn(server, files)

    assert len(_upload_ids(server)) == 2 and "a" not in server.copies
    assert report.counts == {**_NO_COUNTS, "listed": 1, "failed": 1, "objects_document": 1}


@pytest.mark.parametrize("lists", [False, True], ids=["no-lists", "lists"])
async def test_a_file_with_an_access_list_reaches_only_a_server_that_stores_lists(
    lists: bool,
) -> None:
    """Fails when a file whose row carries an access list is put to a server that stores
    no list, which would keep its copy for every reader of the namespace, or is put
    without its list to one that stores lists."""
    server, files = _FileServer(), _Files({"a": b"a"})
    server.access, server.lag_bound_s = "mirrored", 3600
    if lists:
        server.features = [ORIGINALS, "access_lists"]
    access = SyncAccess(emails=("pat@example.com",), checked_at="2026-01-05T00:00:00+00:00")
    files.access["a"] = access

    report = await _file_turn(server, files)

    if not lists:
        assert server.sent("put") == [] and files.opened == [] and server.uploads == []
        assert report.counts == {**_NO_COUNTS, "listed": 1, "withheld_n1": 1}
        return
    probe, put = server.sent("put")
    for sent in (probe, put):
        assert sent["access"]["emails"] == ["pat@example.com"]
        assert sent["access"]["checked_at"] == access.checked_at
    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1, "objects_document": 1}

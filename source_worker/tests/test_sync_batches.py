"""The sync engine sends a turn's uploads in batches to a server that serves put_batch.

A claim answer lists `put_batch` among its `server_features` when the server takes up to
500 uploads a call. The engine sends the batch before each commit, so no checkpoint
passes an upload that was not answered, counts each entry's answer as a put's, and keys
each call with a digest of the claim and the batch's number. The turn's first upload to
an id with no copy, and its first past the room the claim names, are answered before the
turn fetches more, and the batch a deadline cuts, in a claim that keeps the op's whole
bound for it, is answered before the last commit's reserve. A server that answers the op
as unknown, or lists no such word, takes every upload by put.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

import pytest
from loom_source_worker import issue_thread
from loom_source_worker.loom_client import BATCH_TIMEOUT_S, MAX_RATE_WAIT_S
from loom_source_worker.readers.table_contract import content_revision, revision_with_access
from loom_source_worker.sync import (
    BATCH_THREADS,
    COMMIT_RESERVE_S,
    CONSECUTIVE_TRANSIENT_MAX,
    PUT_BATCH,
    SyncLimits,
    TurnReport,
)
from loom_source_worker.sync_types import ReaderError, SyncAccess, SyncDocument, ToolResult
from test_sync_engine import (
    _NO_COUNTS,
    _Clock,
    _Crash,
    _four,
    _refused,
    _Reporting,
    _Server,
    _turn,
    _Upstream,
)

_LIST = SyncAccess(emails=("ana@example.com",), checked_at="2026-06-01T12:00:00+00:00")


def _batching(**options: Any) -> _Server:
    server = _Server(**options)
    server.features = [PUT_BATCH]
    return server


def _batches(server: _Server) -> list[list[str]]:
    """The document ids of each put_batch call, in order."""
    return [
        [entry["document_id"] for entry in sent["entries"]] for sent in server.sent("put_batch")
    ]


def _ids(n: int) -> _Upstream:
    """`n` documents, `doc-00` on, listed on one page."""
    return _Upstream({f"doc-{i:02d}": f"text {i}" for i in range(n)}, page_size=n)


def _held(server: _Server, upstream: _Upstream) -> _Server:
    """`server` holding each of `upstream`'s documents at an older revision: every upload
    replaces a copy, so none is the turn's first to an id with no copy, which goes at
    once (`test_a_capped_source_fetches_no_more_new_documents_by_batch_than_by_put`)."""
    for key in upstream.documents:
        server.hold(key, "r-before", "text before")
    return server


def _current(server: _Server, upstream: _Upstream) -> list[str]:
    """The documents whose copy is at the upstream's revision."""
    return sorted(
        key
        for key, copy in server.copies.items()
        if key in upstream.documents and copy["revision"] == upstream.revision(key)
    )


def _key_prefix(server: _Server) -> str:
    return hashlib.sha256(server.sent("put_batch")[0]["claim"].encode()).hexdigest()[:32]


def _keys(server: _Server) -> list[str]:
    """Each put_batch call's key, its prefix replaced by `k`."""
    prefix = _key_prefix(server)
    return [str(key).replace(prefix, "k") for key in server.keyed("put_batch")]


def _failing(document_id: str, **result: Any) -> Callable[..., Any]:
    """An `entry_result` that answers `document_id`'s entry `failed` with `result`."""

    def answer(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        return {"status": "failed", **result} if entry["document_id"] == document_id else None

    return answer


async def test_a_turn_sends_a_batch_a_page_under_keys_that_name_no_claim() -> None:
    """Fails when a turn of a server that takes batches sends a put, sends a page's
    commit before its batch, or keys a batch other than by the claim's digest and the
    batch's number from 1, or with the claim itself."""
    upstream = _four()
    server = _held(_batching(), upstream)

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 4}
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert _batches(server) == [["a", "b"], ["c", "d"]] and server.sent("put") == []
    ops = [name for name, _ in server.requests if name in ("put_batch", "commit")]
    assert ops == ["put_batch", "commit", "put_batch", "commit", "commit"]
    claim = server.sent("put_batch")[0]["claim"]
    assert _keys(server) == ["k:1", "k:2"]
    assert all(claim not in str(key) for key in server.keyed("put_batch"))
    assert all(key is None for key in server.keyed("commit") + server.keyed("stored"))
    assert _current(server, upstream) == ["a", "b", "c", "d"]


async def test_a_batch_carries_at_most_its_bound_of_issue_threads() -> None:
    """Fails when a batch carries more issue threads than the server takes in a call,
    which it writes one by one, or one is left unsent."""
    record = json.dumps({"title": "Export fails", "opened_at": "2026-03-01T09:00:00+00:00"})
    many = BATCH_THREADS + 1
    upstream = _Upstream({f"doc-{i:02d}": record for i in range(many)}, page_size=many)
    upstream.mime_type = issue_thread.MEDIA_TYPE
    server = _held(_batching(), upstream)
    server.features = [PUT_BATCH, issue_thread.FEATURE]

    report = await _turn(server, upstream)

    assert [len(batch) for batch in _batches(server)] == [BATCH_THREADS, 1]
    assert report.counts == {**_NO_COUNTS, "listed": many, "uploaded": many}


@pytest.mark.parametrize("bound", [4, 40])
async def test_no_commit_carries_a_checkpoint_past_an_unanswered_entry(bound: int) -> None:
    """Fails when a commit moves the checkpoint past a listed document whose upload no
    batch answered yet, also when the turn's document bound cuts it mid-page."""
    upstream = _Upstream({f"doc-{i:02d}": f"text {i}" for i in range(7)}, page_size=3)
    server = _held(_batching(), upstream)
    names = sorted(upstream.documents)

    def answered(op: str, arguments: dict[str, Any]) -> None:
        if op == "commit":
            through = int(arguments["checkpoint"] or 0)
            assert set(names[:through]) <= set(_current(server, upstream)), through

    server.seam = answered
    limits = SyncLimits(documents_per_turn=bound, batch_entries=2)

    report = await _turn(server, upstream, limits=limits)

    assert report.counts["uploaded"] == min(bound, 7)
    if bound == 4:
        # The bound cut the second page: its one upload was sent before the last commit,
        # which keeps the first page's checkpoint.
        assert _batches(server) == [["doc-00", "doc-01"], ["doc-02"], ["doc-03"]]
        assert (report.listing, server.checkpoint) == ("partial", "3")
    else:
        assert report.listing == "complete" and _current(server, upstream) == names


async def test_a_crash_after_a_batch_loses_and_repeats_nothing() -> None:
    """Fails when a worker that dies after a batch was stored and before the page's
    commit makes a later turn skip a document, store one twice or fetch one again."""
    upstream = _Upstream({f"doc-{n:03d}": f"text {n}" for n in range(60)}, page_size=10)
    server = _batching()
    batches = 0

    def die(op: str, arguments: dict[str, Any]) -> None:
        nonlocal batches
        if op == "put_batch":
            batches += 1
            if batches == 3:
                raise _Crash

    server.seam = die
    with pytest.raises(_Crash):
        await _turn(server, upstream, limits=SyncLimits(batch_entries=4))
    server.seam = None
    report = await _turn(server, upstream, limits=SyncLimits(batch_entries=4))

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert sorted(server.copies) == sorted(upstream.documents)
    assert set(server.writes.values()) == {1}
    assert len(upstream.fetched) == len(set(upstream.fetched)) == 60


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("VALIDATION_FAILED", "secret_refused"),
        ("VALIDATION_FAILED", "derivation_required"),
        ("VALIDATION_FAILED", "derived_from_mirror"),
        ("SOURCE_ADDRESS_TAKEN", ""),
        ("CHECKS_REQUIRED", ""),
    ],
)
async def test_an_entry_failed_for_itself_is_counted_and_the_rest_go_in_the_next_batch(
    code: str, reason: str
) -> None:
    """Fails when an entry answered `failed` for its own document (a secret the policy
    refuses, a derived document with no label, one drawn from restricted documents or from a
    run that lost reads of them, an address another writer holds, a suite that holds it)
    ends the turn, is not counted failed, is sent again in the turn, or when the entries
    after it are not sent again whole under the next key."""
    upstream = _ids(5)
    server = _held(_batching(), upstream)
    server.entry_result = _failing("doc-02", error_code=code, reason=reason)

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "failed": 1}
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert _batches(server) == [[f"doc-{i:02d}" for i in range(5)], ["doc-03", "doc-04"]]
    assert _keys(server) == ["k:1", "k:2"]
    assert _current(server, upstream) == ["doc-00", "doc-01", "doc-03", "doc-04"]


def _refusing(refused: set[str]) -> Callable[..., Any]:
    """An `entry_result` that answers each entry of `refused` `failed` for itself, as a
    label a source's copy cannot carry refuses it (422 `label_too_wide`)."""

    def answer(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        if entry["document_id"] in refused:
            return {
                "status": "failed",
                "error_code": "VALIDATION_FAILED",
                "reason": "label_too_wide",
            }
        return None

    return answer


async def test_a_run_of_entries_failed_for_themselves_is_not_sent_again_whole_for_each() -> None:
    """Forty uploads in one batch, each answered `failed` for its own document. The server
    decides every entry a call carries before it answers the first that fails, so each
    entry a call carries is one it plans. Fails when the rest go whole again after each
    failed entry, which plans n(n+1)/2 entries for n of them (820 here) where a few times
    n do (163), or when an entry is not counted failed once."""
    n = 40
    upstream = _ids(n)
    server = _held(_batching(), upstream)
    server.entry_result = _refusing(set(upstream.documents))

    report = await _turn(server, upstream)

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": n, "failed": n}
    assert report.failed_reasons == {"validation_failed": n}
    assert len(server.sent("put_batch")) == n
    assert sum(len(batch) for batch in _batches(server)) <= 5 * n
    assert _current(server, upstream) == []


# Runs and single entries of 24 uploads that a server refuses each for itself.
_MIXED = frozenset(f"doc-{i:02d}" for i in (*range(2, 9), 11, 15, 22, 23))


async def test_entries_failed_for_themselves_are_answered_as_each_put_answers_them() -> None:
    """Runs and single entries answered `failed` for themselves among stored ones by a
    server that ends a call at each: the rest go whole after the first, and after each
    later one at half of what its call left, each call answered whole, one whose last
    entry was refused among them, letting the next take twice as many. Fails when an entry
    is counted other than its put would be, is written twice, is not sent at all, when a
    call reuses a key, or when the calls do not take those sizes."""
    upstream = _ids(24)
    refused = set(_MIXED)
    server = _held(_batching(), upstream)
    server.entry_result = _refusing(refused)

    report = await _turn(server, upstream)

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": 24, "uploaded": 13, "failed": 11}
    assert report.failed_reasons == {"validation_failed": 11}
    assert _current(server, upstream) == sorted(set(upstream.documents) - refused)
    assert set(server.writes.values()) == {1}
    assert set(server.uploaded()) == set(upstream.documents)
    assert len(set(_keys(server))) == len(server.sent("put_batch"))
    assert [len(batch) for batch in _batches(server)] == [
        24,
        21,
        10,
        4,
        1,
        2,
        1,
        2,
        4,
        1,
        2,
        4,
        1,
        2,
        4,
        1,
    ]


async def test_a_server_that_answers_past_refusals_takes_them_in_one_call() -> None:
    """The uploads of the test above, at a server that goes on past an entry refused for
    its own document, as one does for a turn whose claim listed `batch_past_refusals`.
    Fails when the claim does not list the word, when the flush takes more than one call,
    or when an entry is counted, written or sent otherwise than at a server that ends the
    call at each."""
    upstream = _ids(24)
    server = _held(_batching(), upstream)
    server.answers_past = True
    server.entry_result = _refusing(set(_MIXED))

    report = await _turn(server, upstream)

    assert "batch_past_refusals" in server.claim_features
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": 24, "uploaded": 13, "failed": 11}
    assert report.failed_reasons == {"validation_failed": 11}
    assert _batches(server) == [sorted(upstream.documents)]
    assert _current(server, upstream) == sorted(set(upstream.documents) - _MIXED)
    assert set(server.writes.values()) == {1}


async def test_calls_answered_whole_past_refusals_keep_the_size_that_fit() -> None:
    """Twenty-four uploads, each refused for its own document by a server that answers
    past such entries and refuses any call of more than six entries for its size. Fails
    when a call answered whole whose last entry was refused counts as one the server
    stopped at, so the calls after it shrink to one entry each where each takes the six
    that fit, or when an entry is not counted failed once."""
    upstream = _ids(24)
    server = _held(_batching(), upstream)
    server.answers_past = True
    server.entry_result = _refusing(set(upstream.documents))

    def cap(entries: list[dict[str, Any]]) -> Any:
        return _refused("PAYLOAD_TOO_LARGE") if len(entries) > 6 else None

    server.batch_refusal = cap

    report = await _turn(server, upstream)

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": 24, "failed": 24}
    assert report.failed_reasons == {"validation_failed": 24}
    assert [len(batch) for batch in _batches(server)] == [24, 12, 6, 6, 6, 6]


def _deferring(document_id: str) -> Callable[..., Any]:
    """An `entry_result` that defers `document_id`'s entry in the first call that carries
    it, as a server does whose unfurl deadline for the call ends before that entry's
    fetches could: it and every later entry answer `not_attempted`, and the entries before
    it are written. A call sent again unfurls under a deadline of its own."""
    deferred = False

    def answer(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        nonlocal deferred
        if deferred or entry["document_id"] != document_id:
            return None
        deferred = True
        return {"status": "not_attempted"}

    return answer


@pytest.mark.parametrize("at", [2, 0])
async def test_entries_a_call_deferred_go_in_the_next_call(at: int) -> None:
    """Five uploads in one call, which the server answers up to the entry at `at` and
    defers from it on: the call's unfurl deadline ended before that entry's pages could be
    fetched, or, at the first entry, before an email thread's later part, whose earlier
    parts it keeps. Fails when the deferral ends the turn as an answer the worker cannot
    read, when the deferred entries are not sent again in the next call under the next
    key, or when an entry is counted or written other than once."""
    upstream = _ids(5)
    server = _held(_batching(), upstream)
    server.entry_result = _deferring(f"doc-{at:02d}")

    report = await _turn(server, upstream)

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 5}
    names = sorted(upstream.documents)
    assert _batches(server) == [names, names[at:]]
    assert _keys(server) == ["k:1", "k:2"]
    assert _current(server, upstream) == names
    assert set(server.writes.values()) == {1}


async def test_a_deferral_after_a_split_keeps_the_size_that_fit() -> None:
    """Eight uploads whose call a `BATCH_SPLIT` at its fifth entry halves, and whose next
    call the server defers from its second entry on. Fails when the deferred entries go
    in a call larger than the part that fit, when they are not sent again, or when an
    entry is counted or written other than once."""
    upstream = _ids(8)
    server = _held(_batching(), upstream)
    split, defer = _failing("doc-04", error_code="BATCH_SPLIT"), _deferring("doc-05")

    def answer(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        if len(batch) == 8:
            return split(entry, batch)
        return defer(entry, batch)

    server.entry_result = answer

    report = await _turn(server, upstream)

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert report.counts == {**_NO_COUNTS, "listed": 8, "uploaded": 8}
    names = sorted(upstream.documents)
    assert _batches(server) == [names, names[4:6], names[5:7], names[7:]]
    assert _current(server, upstream) == names
    assert set(server.writes.values()) == {1}


@pytest.mark.parametrize(
    ("case", "stored"),
    [("split", 5), ("too_large", 0), ("invalid", 0), ("wait", 5), ("deferred", 5)],
)
async def test_no_call_after_a_flushs_first_starts_past_the_deadline(
    case: str, stored: int
) -> None:
    """Twelve uploads of a 600 s turn, which a batching turn's deadline cuts at 390 s, and
    a first call answered at 400 s that asks for another: a split at its sixth entry, the
    call refused whole for its size or as invalid input, the rest deferred from its sixth
    entry, or, answered at 385 s, a 5 s wait for its sixth entry. Fails when the call
    that answer asks for starts past the deadline, in the time the last commit needs,
    where the claim lapses and the turn ends lost, or when the page's checkpoint is
    committed over the uploads not sent."""
    upstream, clock = _ids(12), _Clock()
    server = _held(_batching(), upstream)
    call_s = 385.0 if case == "wait" else 400.0
    if case == "split":
        server.entry_result = _failing("doc-05", error_code="BATCH_SPLIT")
    elif case == "deferred":
        server.entry_result = _deferring("doc-05")
    elif case == "wait":
        server.entry_result = _failing("doc-05", error_code="PROVIDER_UNAVAILABLE", retry_after_s=5)
    else:
        code = "PAYLOAD_TOO_LARGE" if case == "too_large" else "VALIDATION_FAILED"
        server.batch_refusal = lambda entries: _refused(code)

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "put_batch":
            clock.t += call_s
            if clock.t >= server.turn_ends_in_s:
                server.claim = ""

    async def sleep(seconds: float) -> None:
        server.waits.append(seconds)
        clock.t += seconds

    server.seam, server.sleep = slow, sleep  # type: ignore[method-assign]

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert len(server.sent("put_batch")) == 1
    assert (server.waits, len(_current(server, upstream))) == ([5] * (case == "wait"), stored)
    assert clock.t == 390 + 10 * (case != "wait")
    assert server.checkpoint == "" and server.commits[-1]["done"]


async def test_no_batch_goes_past_the_deadline_once_a_call_answered_past_it() -> None:
    """Three uploads of a 600 s turn, which a batching turn's deadline cuts at 390 s, two
    of which pass a batch's byte bound, so the second sends the first alone, in a call
    answered at 400 s. Fails when the cut sends the batch that waits after that call:
    past the deadline the time kept for one call is spent, so its write would outlast the
    claim and the turn end lost; or when the page's checkpoint is committed over the
    uploads not sent."""
    upstream = _Upstream({f"doc-{i:02d}": "y" * 900 for i in range(3)}, page_size=3)
    server, clock = _held(_batching(), upstream), _Clock()

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "put_batch":
            clock.t += 400.0
            if clock.t >= server.turn_ends_in_s:
                server.claim = ""

    server.seam = slow

    report = await _turn(server, upstream, clock=clock, limits=SyncLimits(max_put_bytes=1_500))

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert _batches(server) == [["doc-00"]] and _current(server, upstream) == ["doc-00"]
    assert clock.t == 400 and server.checkpoint == "" and server.commits[-1]["done"]


async def test_calls_sent_again_after_an_entry_failed_for_itself_stop_at_the_deadline() -> None:
    """Twelve uploads of a 600 s turn, which a batching turn's deadline cuts at 390 s, each
    answered `failed` for itself by calls that take 100 s. Fails when the calls sent again
    after a failed entry go on past the deadline into the time the last commit needs,
    where the claim lapses and the turn ends lost, or when the page's checkpoint is
    committed over the uploads not sent."""
    upstream, clock = _ids(12), _Clock()
    server = _held(_batching(), upstream)
    server.entry_result = _refusing(set(upstream.documents))

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "put_batch":
            clock.t += 100
            if clock.t >= server.turn_ends_in_s:
                server.claim = ""

    server.seam = slow

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.counts == {**_NO_COUNTS, "listed": 12, "failed": 4}
    assert [len(batch) for batch in _batches(server)] == [12, 11, 5, 2]
    assert clock.t == 400 and server.checkpoint == "" and server.commits[-1]["done"]


async def test_calls_a_server_keeps_deferring_stop_at_the_deadline() -> None:
    """Twelve uploads of a 600 s turn, which a batching turn's deadline cuts at 390 s, at a
    server that defers every call from its first entry, as it does an email thread it
    defers at a later part in each call, in calls that take 100 s. Fails when the calls
    sent again after a deferral go on past the deadline into the time the last commit
    needs, where the claim lapses and the turn ends lost, or when the page's checkpoint is
    committed over the uploads not sent."""
    upstream, clock = _ids(12), _Clock()
    server = _held(_batching(), upstream)
    server.entry_result = lambda entry, batch: {"status": "not_attempted"}

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "put_batch":
            clock.t += 100
            if clock.t >= server.turn_ends_in_s:
                server.claim = ""

    server.seam = slow

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.counts == {**_NO_COUNTS, "listed": 12}
    assert _batches(server) == [sorted(upstream.documents)] * 4
    assert _current(server, upstream) == []
    assert clock.t == 400 and server.checkpoint == "" and server.commits[-1]["done"]


async def test_failed_entries_resend_under_new_seq() -> None:
    """Fails when an entry answered `failed` with a wait is not waited for, when it and
    the entries after it are sent again under the key that answered (the server would
    answer its first answer again), or when a second wait in the batch does not end the
    turn as a rate limit does, with its checkpoint unmoved."""
    upstream = _ids(5)
    server = _held(_batching(), upstream)
    waits = iter([30])

    def unavailable(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        if entry["document_id"] == "doc-02" and (wait := next(waits, None)) is not None:
            return {"status": "failed", "error_code": "PROVIDER_UNAVAILABLE", "retry_after_s": wait}
        return None

    server.entry_result = unavailable

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 5}
    assert server.waits == [30]
    assert _batches(server) == [[f"doc-{i:02d}" for i in range(5)], ["doc-02", "doc-03", "doc-04"]]
    assert _keys(server) == ["k:1", "k:2"]

    again = _ids(5)
    still = _held(_batching(), again)
    still.entry_result = _failing("doc-02", error_code="EXTRACTOR_UNAVAILABLE", retry_after_s=30)
    paced = await _turn(still, again)

    assert (paced.outcome, paced.error, paced.listing) == ("done", "", "partial")
    assert paced.retry_after_s == 30 and still.waits == [30]
    assert _current(still, again) == ["doc-00", "doc-01"] and still.checkpoint == ""
    assert _keys(still) == ["k:1", "k:2"]


async def test_an_entry_held_past_the_longest_wait_ends_the_turn_paced() -> None:
    """Fails when an entry answered `failed` BACKEND_UNAVAILABLE with a wait past
    MAX_RATE_WAIT_S (an upload held until its writer's lost reads leave the window) is
    waited for, counted or passed over, or when the turn does not end done, paced by that
    wait, with its checkpoint unmoved: each later turn sends the entry again."""
    upstream = _ids(5)
    server = _held(_batching(), upstream)
    wait = MAX_RATE_WAIT_S + 1
    server.entry_result = _failing("doc-02", error_code="BACKEND_UNAVAILABLE", retry_after_s=wait)

    report = await _turn(server, upstream)

    assert (report.outcome, report.error, report.listing) == ("done", "", "partial")
    assert report.retry_after_s == wait and server.waits == []
    assert report.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 2}
    assert _current(server, upstream) == ["doc-00", "doc-01"] and server.checkpoint == ""
    assert _batches(server) == [[f"doc-{i:02d}" for i in range(5)]]


async def test_a_lost_answer_and_a_batch_in_flight_are_sent_again_under_the_same_key() -> None:
    """Fails when a batch whose answer was lost, or whose key the server still runs, is
    sent again under another key (it would be written twice), or more than once."""
    upstream = _ids(3)
    server = _held(_batching(), upstream)
    lost = iter([True])

    def drop_the_answer(op: str, arguments: dict[str, Any]) -> None:
        if op == "put_batch" and next(lost, False):
            raise ReaderError("upstream_unavailable")

    server.seam = drop_the_answer

    report = await _turn(server, upstream)

    assert report.counts["uploaded"] == 3 and set(server.writes.values()) == {1}
    assert _keys(server) == ["k:1", "k:1"] and server.waits == [1.0]

    again = _ids(3)
    running = _held(_batching(), again)
    running.scripted["put_batch"] = [_refused("IDEMPOTENT_IN_PROGRESS", retry_after_s=1)]
    report = await _turn(running, again)

    assert report.counts["uploaded"] == 3 and running.waits == [1]
    assert _keys(running) == ["k:1", "k:1"]


async def test_a_batch_over_the_request_cap_is_halved_and_a_document_alone_counted() -> None:
    """Fails when a batch refused for its size ends the turn instead of being sent in
    halves, when the halves do not follow one another at the size that fit, or when a
    document refused alone is not counted `too_large` as its put would be."""
    upstream = _ids(6)
    upstream.documents["doc-04"] = "x" * 3_000
    server = _held(_batching(), upstream)

    def cap(entries: list[dict[str, Any]]) -> Any:
        too_large = len(entries) > 2 or any(len(entry["payload"]) > 2_000 for entry in entries)
        return _refused("PAYLOAD_TOO_LARGE") if too_large else None

    server.batch_refusal = cap

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 6, "uploaded": 5, "too_large": 1}
    assert [len(batch) for batch in _batches(server)] == [6, 3, 2, 2, 2, 1, 1]
    assert _batches(server)[-2:] == [["doc-04"], ["doc-05"]]
    assert len(set(server.keyed("put_batch"))) == 7


async def test_a_batch_the_input_refuses_finds_the_entry_and_goes_on() -> None:
    """Fails when a batch refused whole as invalid input ends the turn, so a document
    every turn sends would stop its source, or when the entry at fault is not counted
    failed once it goes alone."""
    upstream = _ids(5)
    server = _held(_batching(), upstream)

    def invalid(entries: list[dict[str, Any]]) -> Any:
        named = {entry["document_id"] for entry in entries}
        return _refused("VALIDATION_FAILED") if "doc-02" in named else None

    server.batch_refusal = invalid

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "failed": 1}
    assert (report.outcome, report.error) == ("done", "")
    assert [len(batch) for batch in _batches(server)] == [5, 3, 2, 2, 1, 2]


async def test_batch_split_answer_halves() -> None:
    """Fails when `BATCH_SPLIT` halves more than what the answer left, reuses a key, or
    does not find the entry the embedder refuses in two calls per halving: 16 entries,
    the seventh refused alone as invalid, take 8 calls."""
    upstream = _ids(16)
    server = _held(_batching(), upstream)

    def split(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        named = [one["document_id"] for one in batch]
        if "doc-06" not in named:
            return None
        if len(named) == 1:
            return {"status": "failed", "error_code": "VALIDATION_FAILED"}
        return {"status": "failed", "error_code": "BATCH_SPLIT"} if entry is batch[0] else None

    server.entry_result = split

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 16, "uploaded": 15, "failed": 1}
    assert [len(batch) for batch in _batches(server)] == [16, 8, 4, 4, 2, 2, 1, 9]
    assert _keys(server) == [f"k:{n}" for n in range(1, 9)]
    assert "doc-06" not in _current(server, upstream) and len(_current(server, upstream)) == 15


async def test_a_split_answered_for_one_entry_ends_the_turn() -> None:
    """Fails when an answer that asks to split a batch of one entry is sent again: no
    smaller batch exists, so the engine would never end."""
    upstream, server = _ids(1), _batching()
    server.entry_result = _failing("doc-00", error_code="BATCH_SPLIT")

    report = await _turn(server, upstream)

    assert (report.outcome, report.error) == ("done", "internal")
    assert len(server.sent("put_batch")) == 1


async def test_a_split_answered_for_the_last_entry_of_a_call_sends_it_alone() -> None:
    """The texts of a call's entries pass the call's bound at its last entry. Fails when
    that entry's `BATCH_SPLIT` ends the turn: every turn would send the same batch, and
    its source would never get past it."""
    upstream = _ids(4)
    server = _held(_batching(), upstream)

    def texts_bound(entry: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
        last = len(batch) > 1 and entry is batch[-1]
        return {"status": "failed", "error_code": "BATCH_SPLIT"} if last else None

    server.entry_result = texts_bound

    report = await _turn(server, upstream)

    assert (report.outcome, report.error) == ("done", "")
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 4}
    assert _batches(server) == [["doc-00", "doc-01", "doc-02", "doc-03"], ["doc-03"]]


@pytest.mark.parametrize("features", [None, ["budget_reservations", "put_dates"]])
async def test_falls_back_to_put_without_feature(features: list[str] | None) -> None:
    """Fails when a turn of a server whose claim lists no `put_batch` sends one."""
    upstream, server = _four(), _Server()
    server.features = features

    report = await _turn(server, upstream)

    assert report.counts["uploaded"] == 4 and server.sent("put_batch") == []
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "c", "d"]


async def test_falls_back_to_put_on_404() -> None:
    """Fails when a turn whose claim lists `put_batch` but whose server answers it as an
    unknown op, a replica of an older build, stops, sends put_batch again, or loses the
    uploads of that batch."""
    upstream = _four()
    server = _held(_batching(), upstream)
    server.serves_batches = False

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 4}
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert _batches(server) == [["a", "b"]]
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "c", "d"]


async def test_a_batch_holds_at_most_its_entries_and_its_bytes() -> None:
    """Fails when a batch carries more than `batch_entries` uploads, or a request longer
    than the channel's cap, or names a document twice when a moved document lands on an
    id the batch holds."""
    upstream = _Upstream({f"doc-{i:02d}": "y" * 900 for i in range(7)}, page_size=7)
    server = _held(_batching(), upstream)

    await _turn(server, upstream, limits=SyncLimits(batch_entries=3))
    assert [len(batch) for batch in _batches(server)] == [3, 3, 1]

    capped, cap = _held(_batching(), upstream), 3_000
    report = await _turn(capped, upstream, limits=SyncLimits(max_put_bytes=cap))
    sent = capped.sent("put_batch")
    scope = {key: value for key, value in sent[0].items() if key not in ("org", "entries")}
    put = len(json.dumps({**scope, **sent[0]["entries"][0]}))
    assert 2 * put <= cap < 3 * put  # two puts' worth fit a batch, three do not
    assert report.counts["uploaded"] == 7
    assert [len(batch) for batch in _batches(capped)] == [2, 2, 2, 1]
    assert all(len(json.dumps(one)) <= cap for one in sent)

    moved, landing = _Reporting({"new": "text new", "old": "text moved"}), _batching()
    moved.moved = {"old": "new"}
    report = await _turn(landing, moved)
    assert _batches(landing) == [["new"], ["new"]]
    assert landing.copies["new"]["revision"] == moved.revision("old")


def _moves() -> tuple[_Server, _Upstream]:
    upstream = _Reporting({"a": "text a", "gone": "text g", "held": "text h", "old": "text o"})
    upstream.moved = {"held": "kept", "old": "new", "gone": "there"}
    server = _Server()
    server.hold("held", "r-before", "before")
    server.hold("kept", upstream.revision("held"), "text h")
    server.hold("old", "r-before", "before")
    return server, upstream


def _capped_moves() -> tuple[_Server, _Upstream]:
    upstream = _Reporting({"a": "text a", "b": "text b", "old": "text o"})
    upstream.moved = {"old": "new"}
    server = _Server()
    server.hold("old", "r-before", "before")
    server.cap = 2
    return server, upstream


def _over_budget() -> tuple[_Server, _Upstream]:
    server, upstream = _Server(), _four()
    server.hold("c", "r-old", "old text")
    server.over_budget = True
    return server, upstream


def _mirrored() -> tuple[_Server, _Upstream]:
    upstream = _four()
    upstream.access = {"a": _LIST, "c": _LIST}
    server = _Server()
    server.features, server.access, server.lag_bound_s = ["access_lists"], "mirrored", 3600
    return server, upstream


def _unchanged() -> tuple[_Server, _Upstream]:
    upstream, server = _four(), _Server()
    server.hold("b", "r-elsewhere", "text b, edited")
    server.hold("d", upstream.revision("d"), "text d")
    server.hold("stale", "r-1", "text")
    return server, upstream


@pytest.mark.parametrize(
    "scene", [_moves, _capped_moves, _over_budget, _mirrored, _unchanged], ids=lambda f: f.__name__
)
async def test_a_batching_turn_counts_and_reports_as_a_put_turn(
    scene: Callable[[], tuple[_Server, _Upstream]],
) -> None:
    """Fails when a turn that sends batches ends with other counts, retirements,
    observations or copies than the same turn sending puts: moves held, kept out by the
    cap or not stored, a gateway that refuses embedding, a mirrored source's documents
    without a list, and copies already current."""

    async def run(batching: bool) -> tuple[TurnReport, _Server]:
        server, upstream = scene()
        if batching:
            server.features = [*(server.features or []), PUT_BATCH]
        return await _turn(server, upstream), server

    (by_put, put_server), (by_batch, batch_server) = await run(False), await run(True)

    assert batch_server.sent("put") == [] and put_server.sent("put_batch") == []
    assert (by_batch.counts, by_batch.retired) == (by_put.counts, by_put.retired)
    assert (by_batch.listing, by_batch.error) == (by_put.listing, by_put.error)
    assert batch_server.observed() == put_server.observed()
    revisions = {key: copy["revision"] for key, copy in put_server.copies.items()}
    assert {key: copy["revision"] for key, copy in batch_server.copies.items()} == revisions


async def _both_lanes(
    scene: Callable[[], tuple[_Server, _Upstream]], limits: SyncLimits | None = None
) -> tuple[tuple[TurnReport, _Server, _Upstream], tuple[TurnReport, _Server, _Upstream]]:
    """One turn of `scene` sending puts, then one of a fresh `scene` sending batches."""

    async def run(batching: bool) -> tuple[TurnReport, _Server, _Upstream]:
        server, upstream = scene()
        if batching:
            server.features = [*(server.features or []), PUT_BATCH]
        return await _turn(server, upstream, limits=limits), server, upstream

    return await run(False), await run(True)


def _lists_due() -> tuple[_Server, _Upstream]:
    """Five copies at the listed revision whose lists hold no time they were read, so
    each is sent again, and three documents with no copy."""
    upstream = _Upstream({key: "text " + key for key in "abcdefgh"}, page_size=8)
    upstream.access = dict.fromkeys("abcdefgh", _LIST)
    server = _Server()
    server.features, server.access, server.lag_bound_s = ["access_lists"], "mirrored", 3600
    for key in "abcde":
        server.hold(key, upstream.revision(key), "text " + key)
    return server, upstream


async def test_a_mirrored_turns_refreshes_spend_no_upload_in_a_batch() -> None:
    """A turn that may send two uploads reads five lists again and stores two of three
    new documents. A put writes each list to its copy alone and answers `unchanged`, a
    batch writes the copy whole and answers `stored`. Fails when a batching turn counts
    the refreshes against the bound, before or after the server answered them, and stops
    sooner than a turn of puts: the lists would be read again only turns later, past
    what readers trust."""
    (by_put, put_server, _), (by_batch, batch_server, _) = await _both_lanes(
        _lists_due, SyncLimits(documents_per_turn=2)
    )

    assert by_put.counts == {**_NO_COUNTS, "listed": 8, "unchanged": 5, "uploaded": 2}
    assert by_batch.counts == {**_NO_COUNTS, "listed": 8, "uploaded": 7}
    assert by_batch.listing == by_put.listing == "partial"
    assert batch_server.uploaded() == put_server.uploaded() == list("abcdefg")
    assert batch_server.checkpoint == put_server.checkpoint == ""


class _ListsInRevision(_Upstream):
    """A reader whose listed revision names when each document's list was read, as a
    per-document table's does (`RevisionCarriesAccess`): at `read_at`, for each one."""

    revision_carries_access = True

    def __init__(self, documents: dict[str, str], *, page_size: int) -> None:
        super().__init__(documents, page_size=page_size)
        self.read_at = 2

    def revision(self, document_id: str) -> str:
        return revision_with_access(super().revision(document_id), self.read_at)

    def content_revision(self, revision: str) -> str:
        return content_revision(revision)


def _lists_read_again() -> tuple[_Server, _Upstream]:
    """Five copies whose lists the upstream read again since they were stored, each
    listed at a new revision of the content it holds, and three documents with no copy."""
    upstream = _ListsInRevision({key: "text " + key for key in "abcdefgh"}, page_size=8)
    upstream.access = dict.fromkeys("abcdefgh", _LIST)
    server = _Server()
    server.features, server.access, server.lag_bound_s = ["access_lists"], "mirrored", 3600
    upstream.read_at = 1
    for key in "abcde":
        server.hold(key, upstream.revision(key), "text " + key)
    upstream.read_at = 2
    return server, upstream


async def test_a_list_read_again_into_a_new_revision_spends_no_upload() -> None:
    """A turn that may send two uploads, of a reader whose revision names when each list
    was read, reads five lists again and stores two of three new documents, the server
    answering each copy written again `stored`, as a batch does. Fails when a document
    listed at a new revision of its copy's content counts against the bound in either
    lane: its list would be read again only turns later, past what readers trust."""
    (by_put, put_server, _), (by_batch, batch_server, _) = await _both_lanes(
        _lists_read_again, SyncLimits(documents_per_turn=2)
    )

    assert by_batch.counts == by_put.counts == {**_NO_COUNTS, "listed": 8, "uploaded": 7}
    assert by_batch.listing == by_put.listing == "partial"
    assert batch_server.uploaded() == put_server.uploaded() == list("abcdefg")


def _at_no_revision(*, changed: bool, checked_at: str) -> Callable[[], tuple[_Server, _Upstream]]:
    """Five copies of a mirrored source stored at no revision, of documents listed at
    none: each holding an older text when `changed`, else the document's own, with its
    list read at `checked_at` ('' for no time, a list due)."""

    def scene() -> tuple[_Server, _Upstream]:
        upstream = _Upstream({key: "text " + key for key in "abcde"}, page_size=5)
        upstream.revisions = upstream.fetched_revisions = False
        upstream.access = dict.fromkeys("abcde", _LIST)
        server = _Server()
        server.features, server.access, server.lag_bound_s = ["access_lists"], "mirrored", 3600
        for key in "abcde":
            text = "text before" if changed else "text " + key
            server.hold(key, "", text, checked_at=checked_at)
        return server, upstream

    return scene


async def test_a_changed_text_at_no_revision_spends_an_upload() -> None:
    """A mirrored turn that may send two uploads, of five documents whose copies hold no
    revision, older text and a list read when the upstream read it. Fails when a copy
    written again at no revision spends none of the bound, as a list sent again at its
    copy's revision does in either lane: no revision names the text a copy holds, so the
    turn would upload every changed document past its bound."""
    (by_put, put_server, _), (by_batch, batch_server, _) = await _both_lanes(
        _at_no_revision(changed=True, checked_at=_LIST.checked_at),
        SyncLimits(documents_per_turn=2),
    )

    assert by_batch.counts == by_put.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 2}
    assert by_batch.listing == by_put.listing == "partial"
    assert batch_server.uploaded() == put_server.uploaded() == ["a", "b"]


async def test_a_list_due_at_no_revision_spends_no_upload_in_either_lane() -> None:
    """A mirrored turn that may send two uploads, of five documents whose copies hold no
    revision, the same text and a list due. A put writes each list to its copy alone and
    answers `unchanged`, a batch writes the copy whole and answers `stored`. Fails when
    the batching turn counts those against the bound: it would read at most two lists a
    turn, and a large source's lists would age past what readers trust."""
    (by_put, put_server, _), (by_batch, batch_server, _) = await _both_lanes(
        _at_no_revision(changed=False, checked_at=""), SyncLimits(documents_per_turn=2)
    )

    assert by_put.counts == {**_NO_COUNTS, "listed": 5, "unchanged": 5}
    assert by_batch.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 5}
    assert by_batch.listing == by_put.listing == "complete"
    assert batch_server.uploaded() == put_server.uploaded() == list("abcde")


async def test_a_changed_text_at_no_revision_whose_list_is_due_spends_no_upload() -> None:
    """A mirrored turn that may send two uploads, of five documents whose copies hold no
    revision, older text and a list due. With no revision the worker cannot tell a list
    sent again from a changed text, so it takes each upload for its list and both lanes
    store all five. Fails when either lane counts them against the bound: their lists
    would be read again only turns later, past what readers trust."""
    (by_put, put_server, _), (by_batch, batch_server, _) = await _both_lanes(
        _at_no_revision(changed=True, checked_at=""), SyncLimits(documents_per_turn=2)
    )

    assert by_batch.counts == by_put.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 5}
    assert by_batch.listing == by_put.listing == "complete"
    assert batch_server.uploaded() == put_server.uploaded() == list("abcde")


@pytest.mark.parametrize("stop", ["over_cap", "over_budget"])
async def test_a_capped_source_fetches_no_more_new_documents_by_batch_than_by_put(
    stop: str,
) -> None:
    """Six documents with no copy, at a source at its cap or in a namespace over its
    budget. Fails when a batching turn fetches more of them than the first, as a turn of
    puts does, before the answer that stops them: every turn while the stop lasts would
    spend a page of upstream fetches and uploads the server refuses."""

    def stopped() -> tuple[_Server, _Upstream]:
        server = _Server()
        server.cap, server.over_budget = (0, False) if stop == "over_cap" else (10, True)
        return server, _ids(6)

    (by_put, _, put_upstream), (by_batch, _, batch_upstream) = await _both_lanes(stopped)

    assert batch_upstream.fetched == put_upstream.fetched == ["doc-00"]
    assert by_batch.counts == by_put.counts == {**_NO_COUNTS, "listed": 6, stop: 6}


async def test_a_source_that_reaches_its_cap_fetches_no_more_by_batch_than_by_put() -> None:
    """Six documents with no copy at a source with room for three more. Fails when a
    batching turn queues the documents past that room, each fetched from the upstream
    and uploaded only to be answered `over_cap`, where a turn of puts stops fetching at
    the first one the server refuses."""

    def filling() -> tuple[_Server, _Upstream]:
        server = _Server()
        server.cap = 3
        return server, _ids(6)

    (by_put, _, put_upstream), (by_batch, batch_server, batch_upstream) = await _both_lanes(filling)

    assert batch_upstream.fetched == put_upstream.fetched == [f"doc-{i:02d}" for i in range(4)]
    assert (
        by_batch.counts
        == by_put.counts
        == {**_NO_COUNTS, "listed": 6, "uploaded": 3, "over_cap": 3}
    )
    assert _batches(batch_server) == [["doc-00"], ["doc-01", "doc-02", "doc-03"]]


def _outage(upstream: _Upstream) -> _Upstream:
    """`upstream` with its last CONSECUTIVE_TRANSIENT_MAX documents failing with its
    outage: the fetches in a row that end the turn."""
    failing = sorted(upstream.documents)[-CONSECUTIVE_TRANSIENT_MAX:]
    upstream.fails = dict.fromkeys(failing, "upstream_unavailable")
    return upstream


@pytest.mark.parametrize("batching", [False, True], ids=["puts", "batches"])
async def test_a_reader_failure_keeps_what_the_turn_read(batching: bool) -> None:
    """The fetches of the last three of six documents on one page fail with the
    upstream's outage, which ends the turn. Fails when the three read before them are not
    stored, so the next turn fetches them again (an upstream that allows fewer fetches
    than a page holds would hold the source at that page), or when the checkpoint passes
    the page."""
    upstream = _outage(_ids(6))
    server = _batching() if batching else _Server()

    report = await _turn(server, upstream)

    assert (report.outcome, report.error, report.listing) == (
        "done",
        "upstream_unavailable",
        "partial",
    )
    assert report.counts == {**_NO_COUNTS, "listed": 6, "uploaded": 3, "failed": 3}
    assert _current(server, upstream) == ["doc-00", "doc-01", "doc-02"]
    assert server.checkpoint == ""

    upstream.fails, upstream.fetched = {}, []
    report = await _turn(server, upstream)

    assert upstream.fetched == ["doc-03", "doc-04", "doc-05"]
    assert _current(server, upstream) == sorted(upstream.documents)


@pytest.mark.parametrize(
    ("refusal", "outcome", "paced"),
    [
        (_refused("INTERNAL_ERROR"), "done", 0),
        (_refused("RATE_LIMITED", retry_after_s=90), "done", 90),
        (_refused("CLAIM_LOST"), "lost", 0),
    ],
    ids=["refused", "paced", "lost"],
)
async def test_a_batch_a_reader_failure_sends_that_fails_keeps_the_readers_error(
    refusal: ToolResult, outcome: str, paced: int
) -> None:
    """The fetches of the last three of six documents on one page fail with the
    upstream's outage, and the batch of the three read before them is refused whole,
    answered with a wait over the client's bound, or answered `CLAIM_LOST`. Fails when
    the last commit reports `internal` in place of the reader's code, which the source's
    status and its backoff read, when it moves the checkpoint past the page, or when a
    lost claim is sent a commit."""
    upstream = _outage(_ids(6))
    server = _held(_batching(), upstream)
    server.scripted["put_batch"] = [refusal]

    report = await _turn(server, upstream)

    assert _batches(server) == [["doc-00", "doc-01", "doc-02"]]
    assert _current(server, upstream) == [] and server.checkpoint == ""
    if outcome == "lost":
        assert report.outcome == "lost" and server.commits == []
        return
    assert (report.outcome, report.error, report.listing, report.retry_after_s) == (
        "done",
        "upstream_unavailable",
        "partial",
        paced,
    )
    last = server.commits[-1]
    assert (last["done"], last["error"], last["listing"]) == (
        True,
        "upstream_unavailable",
        "partial",
    )


@pytest.mark.parametrize("code", ["reconnect_required", "access_revoked"])
async def test_a_binding_gone_or_revoked_sends_none_of_the_batch(code: str) -> None:
    """Fails when the uploads a batch holds are sent after the reader said the binding
    must be connected again, or that the upstream revoked its access: they were read
    under a binding that no longer holds, and a revoked one's last commit retires every
    copy of the source, so the batch would be embedded and stored to be retired."""
    upstream = _ids(6)
    upstream.fails = {"doc-03": code}
    server = _held(_batching(), upstream)

    report = await _turn(server, upstream)

    assert (report.outcome, report.error) == ("done", code)
    assert server.sent("put_batch") == [] and _current(server, upstream) == []


async def test_puts_after_a_404_stop_at_the_deadline() -> None:
    """A page of six uploads, a replica of an older build that answers put_batch 404, and
    puts that take 100 s each of a turn 270 s from its deadline, which a batching turn
    sets 210 s before its claim ends. Fails when the puts go on past the deadline into
    the seconds the last commit needs, where the claim lapses and the turn ends lost, or
    when the page's checkpoint is committed over the uploads that were not sent."""
    upstream, clock = _ids(6), _Clock()
    server = _held(_batching(), upstream)
    server.serves_batches, server.turn_ends_in_s = False, 480

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "put":
            clock.t += 100

    server.seam = slow

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert [put["document_id"] for put in server.sent("put")] == ["doc-00", "doc-01", "doc-02"]
    assert _current(server, upstream) == ["doc-00", "doc-01", "doc-02"]
    assert server.checkpoint == "" and server.commits[-1]["done"]


class _CutAtDeadline(_Upstream):
    """A reader whose fetch the turn's deadline cuts with `timeout`, at the deadline."""

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        assert self.clock is not None
        if self.clock.t + self.fetch_s > deadline:
            self.clock.t = deadline
            raise ReaderError("timeout")
        return await super().fetch(document_id, deadline=deadline)


@pytest.mark.parametrize(
    ("fetch_s", "error", "stored"),
    [(30.0, "", 13), (40.0, "timeout", 9)],
    ids=["deadline", "reader-timeout"],
)
async def test_the_batch_a_deadline_cuts_is_answered_before_the_last_commit(
    fetch_s: float, error: str, stored: int
) -> None:
    """Thirty documents on one page of a 600 s turn, every fetch queued, and a batch whose
    write lands at the end of the 180 s the client waits for its answer. The turn's
    deadline cuts the page, or a fetch's timeout at the deadline before any commit ends
    the turn. Fails when the turn reads until 30 s before its claim ends and sends the
    batch there: the claim lapses before the batch's write, nothing is stored, the turn
    ends lost, and every turn fetches the same documents again."""
    clock = _Clock()
    upstream = _CutAtDeadline({f"doc-{i:02d}": f"text {i}" for i in range(30)}, page_size=30)
    upstream.clock, upstream.fetch_s = clock, fetch_s
    server = _held(_batching(), upstream)

    def embed(entries: list[dict[str, Any]]) -> None:
        # The batch writes when its embedding ends, which a claim lapsed by then refuses.
        clock.t += BATCH_TIMEOUT_S
        if clock.t >= server.turn_ends_in_s:
            server.claim = ""

    server.batch_refusal = embed

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", error)
    assert len(server.sent("put_batch")) == 1 and server.commits[-1]["done"]
    assert len(_current(server, upstream)) == stored and server.checkpoint == ""
    assert clock.t == server.turn_ends_in_s - COMMIT_RESERVE_S


async def test_a_wait_the_cut_batch_asks_ends_the_turn_paced() -> None:
    """Thirteen documents fetched by the deadline of a 600 s turn, and the batch the cut
    sends answered with a 30 s wait for its sixth entry. Fails when the turn sleeps and
    sends the rest again: past the deadline only the time kept for one call is left, so
    the call after the wait could outlast the claim, be refused at its write and end the
    turn lost."""
    upstream, clock = _ids(20), _Clock()
    upstream.clock, upstream.fetch_s = clock, 30.0
    server = _held(_batching(), upstream)
    server.entry_result = _failing("doc-05", error_code="PROVIDER_UNAVAILABLE", retry_after_s=30)

    report = await _turn(server, upstream, clock=clock)

    assert (report.outcome, report.listing, report.error, report.retry_after_s) == (
        "done",
        "partial",
        "",
        30,
    )
    assert server.waits == [] and _batches(server) == [[f"doc-{i:02d}" for i in range(13)]]
    assert _current(server, upstream) == [f"doc-{i:02d}" for i in range(5)]
    assert server.checkpoint == "" and server.commits[-1]["done"]


async def test_a_batching_turns_absence_check_has_the_time_of_a_turn_of_puts() -> None:
    """A full listing of current copies whose last page ends 400 s into a 600 s turn,
    past the time a batching turn lists and fetches until. Fails when the absence check
    still keeps the time kept for a last batch, which a listing that completed leaves
    none of: the check would be cut where a turn of puts runs it, on every pass, and the
    copy no page lists would never be retired."""
    upstream, server, clock = _four(), _batching(), _Clock()
    for key, text in upstream.documents.items():
        server.hold(key, upstream.revision(key), text)
    server.hold("delisted", "r-1", "text delisted")

    def slow(op: str, arguments: dict[str, Any]) -> None:
        if op == "stored" and "document_ids" in arguments:
            clock.t += 200.0

    server.seam = slow

    report = await _turn(server, upstream, clock=clock)

    assert clock.t == 400.0 and server.sent("put_batch") == []
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert server.commits[-1].get("absence_checked") is True
    assert "absence_cut" not in server.commits[-1]
    assert server.observed() == [("delisted", "absent")]

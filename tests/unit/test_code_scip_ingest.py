"""code.scip_ingest: one part of a chunked SCIP delta upload. Size, count and
sequence bounds refuse before any write; a part lands with its sha256; the batch
row is created pending, and written again only for a part that replaces one
stored, once applied or failed too; a part of another upload than the batch's is
refused; completion counts distinct parts received. Where MCP serves the upload
ops, a part is accepted only for a namespace with a repository entry."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError as InputValidationError

from server.code.api.models_ingest import CodeScipIngestInput
from server.code.app import ingest as h
from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol
from server.code.store.index.scip_staging import StoredPart
from server.core import leases, rmt_carry
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.settings import settings
from tests.unit.claims_fake import FakeLockTable, memory_claims

BATCH = str(uuid.UUID(int=7))
SHA = "a" * 40


class _Repo:
    def __init__(self, batch: dict[str, Any] | None = None) -> None:
        self.parts: dict[int, tuple[str, str]] = {}
        self.copies: dict[int, frozenset[str]] = {}
        self.batch = batch
        self.upserts: list[dict[str, Any]] = []

    async def insert_scip_part(
        self,
        org: str,
        ns: str,
        batch_id: str,
        seq: int,
        payload: str,
        payload_hash: str,
    ) -> None:
        self.parts[seq] = (payload, payload_hash)
        self.copies[seq] = self.copies.get(seq, frozenset()) | {payload_hash}

    async def stored_scip_part(self, org: str, ns: str, batch_id: str, seq: int) -> StoredPart:
        return StoredPart(self.copies.get(seq, frozenset()), datetime(1970, 1, 1))

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, Any] | None:
        return self.batch

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: Any) -> None:
        self.upserts.append(kw)
        self.batch = {**kw, "created_at": kw["created_at"] or "t0"}

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        return len(self.parts)

    async def scip_part_hashes(self, batches: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        return [{"seq": seq, "payload_hash": h} for seq, (_, h) in self.parts.items()]


def _symbol(name: str) -> ScipSymbol:
    return ScipSymbol(qualified_name=name, line_start=1, line_end=2)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    memory_claims(monkeypatch)  # the claim on the batch's ID
    fake = _Repo()
    monkeypatch.setattr(h, "CodeRepo", lambda: fake)
    return fake


def _ingest(**kw: Any) -> Any:
    args: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "batch_id": BATCH,
        "seq": 0,
        "total_parts": 2,
        "commit_sha": SHA,
        "payload": '{"part": 0}',
        **kw,
    }
    return asyncio.run(h.handle_code_scip_ingest(CodeScipIngestInput(**args)))


def test_parts_land_with_their_hash_and_the_batch_completes_on_the_last(repo: _Repo) -> None:
    first = _ingest(seq=0, payload='{"part": 0}')
    assert (first.parts_received, first.total_parts, first.complete) == (1, 2, False)
    assert repo.parts[0] == ('{"part": 0}', hashlib.sha256(b'{"part": 0}').hexdigest())
    (created,) = repo.upserts
    assert created["status"] == "pending" and created["commit_sha"] == SHA
    assert created["created_at"] is None  # a new batch: the repository stamps it

    last = _ingest(seq=1, payload='{"part": 1}')
    assert (last.parts_received, last.complete) == (2, True)
    # a part that changes nothing of a pending batch writes no record
    assert repo.upserts == [created]


def test_a_re_uploaded_part_counts_once(repo: _Repo) -> None:
    _ingest(seq=0)
    again = _ingest(seq=0)
    assert again.parts_received == 1 and again.complete is False
    assert len(repo.upserts) == 1


@pytest.mark.parametrize("status", ["pending", "applied", "failed"])
@pytest.mark.parametrize(
    "other",
    [{"total_parts": 3}, {"commit_sha": "b" * 40}, {"base_sha": "b" * 40}],
    ids=["count", "commit", "base"],
)
def test_a_part_of_another_upload_is_refused_before_any_write(
    repo: _Repo, other: dict[str, Any], status: str
) -> None:
    """A batch's parts name neither their commit nor their base: a part of another upload
    under its ID would complete with those the first one left."""
    for seq in (0, 1):
        _ingest(seq=seq, payload=f'{{"old": {seq}}}')
    assert repo.batch is not None
    repo.batch["status"] = status
    stored, record = dict(repo.parts), dict(repo.batch)
    repo.upserts.clear()
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=0, payload='{"new": 0}', **other)
    assert (repo.parts, repo.batch, repo.upserts) == (stored, record, [])


def _two_files(commit: str, tag: str) -> list[str]:
    """A delta of two files in two parts, cut before the second path: each part reads as a
    whole delta beside the other one of any such delta."""
    files = [ScipFile(path=p, symbols=[_symbol(f"{p}.{tag}")]) for p in ("a.ts", "b.ts")]
    whole = ScipDelta(commit=commit, files=files).model_dump_json()
    at = whole.index('"b.ts"')
    return [whole[:at], whole[at:]]


def test_a_fresh_commit_inherits_no_part_of_an_applied_batch(repo: _Repo) -> None:
    """A delta in two parts was applied. The first part of another commit's, under the same
    ID, would read as a whole delta beside the second part of the one applied."""
    for seq, payload in enumerate(old := _two_files(SHA, "old")):
        _ingest(seq=seq, payload=payload)
    assert repo.batch is not None
    repo.batch["status"] = "applied"
    newer = "b" * 40
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=0, payload=_two_files(newer, "new")[0], commit_sha=newer)
    assert [repo.parts[seq][0] for seq in (0, 1)] == old
    assert repo.batch["status"] == "applied" and repo.batch["commit_sha"] == SHA


@pytest.mark.parametrize("seq", [0, 1], ids=["the-other-part", "the-part-left"])
def test_an_id_whose_record_expired_before_a_part_of_it_takes_no_new_upload(
    repo: _Repo, seq: int
) -> None:
    """A batch's record is kept 30 days from its first part, and each part 7 days from its
    own insert, so a part sent again late in the record's life outlives it. A new upload
    under the ID, of another commit or the same, would complete with that part."""
    for n in (0, 1):
        _ingest(seq=n, payload=f'{{"old": {n}}}')
    repo.batch = None
    del repo.parts[0], repo.copies[0]
    repo.upserts.clear()
    for commit in ("b" * 40, SHA):
        with pytest.raises(ValidationError, match="takes a batch_id of its own"):
            _ingest(seq=seq, payload='{"new": 0}', commit_sha=commit)
    assert (repo.batch, repo.upserts, set(repo.parts)) == (None, [], {1})


def test_a_late_retry_supplies_no_part_of_another_upload(repo: _Repo) -> None:
    """A batch's parts expired, and its uploader sends the second again. Held up between the
    read of the batch's record and the part's insert, it lands after the record expired, as
    another commit's upload sends its first part under the ID. That upload waits for the
    part, and is refused for it: the two would read as its whole delta."""
    old, newer = _two_files(SHA, "old"), "b" * 40
    for seq, payload in enumerate(old):
        _ingest(seq=seq, payload=payload, producer="scip-typescript")
    repo.parts.clear()
    repo.copies.clear()
    checked, resume = asyncio.Event(), asyncio.Event()
    insert = repo.insert_scip_part

    async def held_up(*args: Any, **kw: Any) -> None:
        if args[4] == old[1]:
            checked.set()
            await resume.wait()
        await insert(*args, **kw)

    repo.insert_scip_part = held_up  # type: ignore[method-assign]

    def part(seq: int, payload: str, commit: str) -> CodeScipIngestInput:
        ids = {"org": "o", "namespace": "n", "batch_id": BATCH, "producer": "scip-typescript"}
        return CodeScipIngestInput(
            **ids, seq=seq, total_parts=2, commit_sha=commit, payload=payload
        )

    async def race() -> None:
        retry = asyncio.create_task(h.handle_code_scip_ingest(part(1, old[1], SHA)))
        await checked.wait()
        repo.batch = None
        first = part(0, _two_files(newer, "new")[0], newer)
        other = asyncio.create_task(h.handle_code_scip_ingest(first))
        await asyncio.sleep(0.05)
        resume.set()
        with pytest.raises(ValidationError, match="takes a batch_id of its own"):
            await other
        assert (await retry).parts_received == 1

    asyncio.run(race())
    assert {seq: payload for seq, (payload, _) in repo.parts.items()} == {1: old[1]}
    assert repo.batch is not None and repo.batch["commit_sha"] == SHA


def test_a_part_whose_batch_another_upload_took_as_it_landed_is_refused(repo: _Repo) -> None:
    """An ingest pod of the release before gives the batch's record to another commit's
    upload between this part's read of the record and its landing: the part does not take
    the record back, which would leave its batch the other upload's parts."""
    _ingest(seq=0)
    repo.upserts.clear()
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        assert repo.batch is not None
        repo.batch["commit_sha"] = "b" * 40

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=1)
    assert repo.upserts == []


def test_a_pending_batch_is_recorded_again_for_a_part_of_other_bytes(repo: _Repo) -> None:
    """The batch keeps the time it was created at, and its record is the newest again, so an
    apply that read it before settles nothing."""
    _ingest(seq=0)
    _ingest(seq=0, payload="{}")
    created, again = repo.upserts
    assert again == {**created, "created_at": "t0"}


@pytest.mark.parametrize("status", ["applied", "failed"])
def test_a_late_part_never_resets_a_settled_batch_to_pending(repo: _Repo, status: str) -> None:
    repo.batch = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    _ingest(seq=1)
    assert repo.upserts == []
    assert repo.batch["status"] == status


@pytest.mark.parametrize("status", ["applied", "failed"])
@pytest.mark.parametrize("settled", ["before", "while-it-lands"])
@pytest.mark.parametrize("sent", ["other-bytes", "the-same"])
def test_a_settled_batch_is_pending_again_only_for_a_part_that_replaces_its_own(
    repo: _Repo, sent: str, settled: str, status: str
) -> None:
    """The apply settles the batch before the upload reads its record, or between that read
    and the part's landing. A part of other bytes than the one stored is not what the apply
    read: the batch is pending again. A part that repeats the one stored, as a request sent
    again does, leaves it settled."""
    _ingest(seq=1, payload="{}")
    repo.upserts.clear()
    done = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    repo.batch = done if settled == "before" else {**done, "status": "pending"}
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        if settled == "while-it-lands":
            repo.batch = done

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    _ingest(seq=1, payload='{"new": 1}' if sent == "other-bytes" else "{}")
    if sent == "the-same":
        assert repo.batch == done and repo.upserts == []
        return
    assert repo.batch is not None and repo.batch["status"] == "pending"
    assert {u["created_at"] for u in repo.upserts} == {"t0"}


@pytest.mark.parametrize("status", ["applied", "failed"])
@pytest.mark.parametrize("held", ["pending", "settled"])
@pytest.mark.parametrize("replaces", [True, False])
def test_a_part_sent_again_after_its_insert_got_no_answer_counts_as_the_one_it_was(
    repo: _Repo, replaces: bool, held: str, status: str
) -> None:
    """A part lands, but its insert gets no answer, so the upload records nothing, and the
    apply settles the batch on the parts it read before. Sent again, the part repeats the
    newest copy stored: where that copy replaced another, the batch is pending again, and
    where it was the first, as the apply read it or no apply did, the batch stays settled."""
    if replaces:
        _ingest(seq=1, payload="{}")
    done = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    repo.batch = done if held == "settled" else {**done, "status": "pending"}
    repo.upserts.clear()
    insert = repo.insert_scip_part

    async def unanswered(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        raise BackendUnavailableError("no answer")

    repo.insert_scip_part = unanswered  # type: ignore[method-assign]
    with pytest.raises(BackendUnavailableError):
        _ingest(seq=1, payload='{"new": 1}')
    repo.insert_scip_part = insert  # type: ignore[method-assign]
    repo.batch = done
    _ingest(seq=1, payload='{"new": 1}')
    assert repo.batch["status"] == ("pending" if replaces else status)


@pytest.mark.parametrize("status", ["pending", "applied"])
@pytest.mark.parametrize(("held", "sent"), [("scip-typescript", "scip-python"), ("", "scip-go")])
def test_a_part_of_another_tier_is_refused_before_any_write(
    repo: _Repo, status: str, held: str, sent: str
) -> None:
    """A batch's parts name no producer, so the apply reads them as the tier its record
    names: a part of another tier under its ID is refused."""
    repo.batch = {
        "status": status,
        "created_at": "t0",
        "total_parts": 2,
        "commit_sha": SHA,
        "producer": held,
    }
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(producer=sent)
    assert repo.parts == {} and repo.upserts == []


def test_a_part_of_the_same_tier_under_another_name_lands(repo: _Repo) -> None:
    repo.batch = {
        "status": "pending",
        "created_at": "t0",
        "total_parts": 2,
        "commit_sha": SHA,
        "producer": "typescript",
    }
    assert _ingest(producer="scip-typescript").parts_received == 1
    assert repo.upserts == [] and repo.batch["producer"] == "typescript"


def test_a_part_that_lands_after_another_s_was_applied_makes_the_batch_pending(
    repo: _Repo,
) -> None:
    """An ingest pod of the release before takes no claim on the batch's ID: its part of other
    bytes lands beside this one's, and is applied before this one lands."""
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        await insert("o", "n", BATCH, 0, '{"first": 1}', "1" * 64)
        assert repo.batch is not None
        repo.batch["status"] = "applied"
        await insert(*args, **kw)

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    assert _ingest(total_parts=1, payload='{"second": 1}').complete is True
    assert repo.batch is not None and repo.batch["status"] == "pending"


@pytest.mark.parametrize("held_at", ["its-record", "its-part"])
def test_two_first_uploads_of_one_batch_id_keep_the_tier_of_the_first(
    repo: _Repo, held_at: str
) -> None:
    """Two first uploads of one batch ID, of two tiers. The first is paused under the claim on
    the ID, as it writes the batch's record or as it stores its part. The second waits for that
    claim, reads the first's record under it, and is refused before any write. Unclaimed, its
    part would replace the first's under that record, and the apply would read it as the
    first's tier."""
    writing, resume = asyncio.Event(), asyncio.Event()
    name = "upsert_scip_batch" if held_at == "its-record" else "insert_scip_part"
    write = getattr(repo, name)

    async def paused(*args: Any, **kw: Any) -> None:
        writing.set()
        await resume.wait()
        await write(*args, **kw)

    setattr(repo, name, paused)

    def part(producer: str, payload: str) -> CodeScipIngestInput:
        return CodeScipIngestInput(
            org="o",
            namespace="n",
            batch_id=BATCH,
            seq=0,
            total_parts=1,
            commit_sha=SHA,
            payload=payload,
            producer=producer,
        )

    async def race() -> None:
        first = asyncio.create_task(h.handle_code_scip_ingest(part("scip-typescript", '{"ts": 0}')))
        await writing.wait()
        second = asyncio.create_task(h.handle_code_scip_ingest(part("scip-python", '{"py": 0}')))
        await asyncio.sleep(0.05)
        assert not second.done()
        resume.set()
        with pytest.raises(ValidationError, match="takes a batch_id of its own"):
            await second
        assert (await first).complete is True

    asyncio.run(race())
    assert repo.parts == {0: ('{"ts": 0}', hashlib.sha256(b'{"ts": 0}').hexdigest())}
    assert repo.batch is not None and repo.batch["producer"] == "scip-typescript"
    assert {u["producer"] for u in repo.upserts} == {"scip-typescript"}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"seq": 2, "total_parts": 2}, "seq 2 outside"),
        ({"total_parts": 513}, "exceeds max 512"),
    ],
)
def test_out_of_range_parts_are_refused_before_any_write(
    repo: _Repo, override: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _ingest(**override)
    assert repo.parts == {} and repo.upserts == []


def test_an_oversized_part_is_refused_before_any_write(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_scip_max_part_bytes", 8)
    with pytest.raises(ValidationError, match="max 8"):
        _ingest(payload="é" * 5)  # 10 bytes in UTF-8, 5 characters
    assert repo.parts == {}


@pytest.mark.parametrize("sha", ["--output=/tmp/x", "abc", "g" * 40])
def test_a_commit_that_is_not_a_sha_is_refused_at_the_input(sha: str) -> None:
    with pytest.raises(InputValidationError):
        CodeScipIngestInput(batch_id=BATCH, seq=0, total_parts=1, payload="{}", commit_sha=sha)


@pytest.mark.parametrize("batch_id", ["not-a-uuid-at-all", "g" * 32, "12345678"])
def test_a_batch_id_that_is_not_a_uuid_is_refused_at_the_input(batch_id: str) -> None:
    # the staging tables key on a UUID column: a bad id is the caller's 422, not a failed insert
    with pytest.raises(InputValidationError, match="must be a UUID"):
        CodeScipIngestInput(batch_id=batch_id, seq=0, total_parts=1, payload="{}")


def test_the_input_schema_says_the_batch_id_is_a_uuid() -> None:
    schema = CodeScipIngestInput.model_json_schema()
    assert schema["properties"]["batch_id"]["format"] == "uuid"


@pytest.mark.parametrize("spelling", ["hex", "dashed"])
def test_both_uuid_spellings_are_accepted_as_sent(repo: _Repo, spelling: str) -> None:
    # scip_to_delta.py sends uuid4().hex, without dashes
    batch_id = uuid.UUID(int=9).hex if spelling == "hex" else str(uuid.UUID(int=9))
    out = _ingest(batch_id=batch_id, total_parts=1)
    assert out.complete is True and out.batch_id == batch_id


# -- an upload a pass hands off is fenced by that pass's entry lease -------------


@pytest.fixture
def lock_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


_LEASE = "scip_entry:o/n"


def test_a_part_from_a_pass_that_lost_its_entry_lease_is_refused(
    repo: _Repo, lock_table: Any
) -> None:
    """Another host took the entry over: the old pass's upload must not complete a batch."""
    lock_table.seed(_LEASE, "other-host:7:zz")
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(entry_lease_holder="this-host:1:aa")
    assert repo.parts == {} and repo.upserts == []
    lock_table.keys.clear()  # released: the pass is over, its upload no longer fenced in
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(entry_lease_holder="this-host:1:aa")
    assert repo.parts == {}


def test_a_part_from_the_holder_lands(repo: _Repo, lock_table: Any) -> None:
    lock_table.seed(_LEASE, "this-host:1:aa")
    assert _ingest(entry_lease_holder="this-host:1:aa").parts_received == 1
    lock_table.seed(_LEASE, "this-host:1:aa", stale=True)  # expired: takeable by another host
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(seq=1, entry_lease_holder="this-host:1:aa")
    assert set(repo.parts) == {0}


def test_an_unfenced_upload_reads_no_lease(repo: _Repo, lock_table: Any) -> None:
    """CI pushes name no holder: no lease is read and the part lands."""
    lock_table.seed(_LEASE, "other-host:7:zz")
    assert _ingest().parts_received == 1
    assert lock_table.sql == []


# -- the claim on a batch's ID, in the lock table ---------------------------------

_CLAIM = f"code.scip_batch/o/n/{uuid.UUID(BATCH)}"


@pytest.fixture
def claimed(monkeypatch: pytest.MonkeyPatch) -> tuple[_Repo, FakeLockTable]:
    """The store and a lock table whose clock only a test moves, with a wait of 50 ms."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(h, "_PART_CLAIM_WAIT_S", 0.05)
    fake, table = _Repo(), FakeLockTable(clock=lambda: 1000.0)
    monkeypatch.setattr(h, "CodeRepo", lambda: fake)
    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    return fake, table


def test_a_part_with_no_answer_keeps_its_batch_to_itself_until_its_claim_expires(
    claimed: tuple[_Repo, FakeLockTable],
) -> None:
    """The insert may still land until the claim's TTL, so no part, of this upload or of
    another, is stored before it; the refusal says how long that is."""
    repo, table = claimed
    insert = repo.insert_scip_part

    async def unanswered(*_: Any, **__: Any) -> None:
        rmt_carry.note_send("the part")
        raise ConnectionError("no answer")

    repo.insert_scip_part = unanswered  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        _ingest(seq=0)
    repo.insert_scip_part = insert  # type: ignore[method-assign]
    table.advance(20)
    with pytest.raises(OverloadedError) as busy:
        _ingest(seq=0)
    assert (busy.value.extra["retry_after_s"], repo.parts) == (40, {})
    table.advance(40.1)
    assert _ingest(seq=0).parts_received == 1
    assert table.keys == {}, "an answered part gives the claim up"


@pytest.mark.parametrize(("held_s", "retry_after_s"), [(0.0, 1), (20.0, 40), (59.5, 1)])
def test_a_part_refused_for_its_batchs_claim_waits_out_one_older_than_its_own_wait(
    claimed: tuple[_Repo, FakeLockTable], held_s: float, retry_after_s: int
) -> None:
    """A claim taken while the part waited is of another part, and frees within moments."""
    repo, table = claimed
    table.seed(_CLAIM, "another-part", idle_s=held_s)
    with pytest.raises(OverloadedError, match="send the part again") as busy:
        _ingest()
    assert busy.value.extra["retry_after_s"] == retry_after_s
    assert (repo.parts, repo.batch, table.holder(_CLAIM)) == ({}, None, "another-part")


def test_a_part_refused_as_its_batchs_claim_frees_is_sent_again_in_a_second(
    claimed: tuple[_Repo, FakeLockTable], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder gives the claim up between the refused take and the read of its time left."""
    repo, table = claimed
    table.seed(_CLAIM, "another-part", idle_s=20)
    seconds_left = leases.seconds_left

    async def freed(name: str) -> float:
        table.keys.clear()
        return await seconds_left(name)

    monkeypatch.setattr(leases, "seconds_left", freed)
    with pytest.raises(OverloadedError) as busy:
        _ingest()
    assert (busy.value.extra["retry_after_s"], repo.parts) == (1, {})


# -- where MCP serves the upload ops, an upload needs a repository entry ----------


def test_an_upload_needs_a_repository_entry_only_where_mcp_serves_the_upload_ops(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over MCP every writer of some namespace reaches the op, so such a deployment
    takes uploads for its repositories only; elsewhere the op is as open as before."""
    assert _ingest().parts_received == 1  # off: `o/n` has no entry and the part lands
    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    with pytest.raises(NotFoundError, match="o/n is not a repository index") as refused:
        _ingest(seq=1)
    assert "LOOM_MCP_CODE_UPLOAD_TOOLS" in refused.value.message
    assert set(repo.parts) == {0} and len(repo.upserts) == 1


@pytest.mark.parametrize("source", ["config", "registry"])
def test_an_operators_entry_and_one_added_through_the_api_both_take_uploads(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from server.code.domain.index import repos

    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    if source == "config":
        entry = '[{"org": "o", "namespace": "n", "repo": "acme/widgets"}]'
        monkeypatch.setattr(settings, "code_repos_json", entry)
    else:
        monkeypatch.setattr(settings, "code_self_service_enabled", True)
        for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces"):
            monkeypatch.setattr(repos, name, getattr(repos, name))  # put back afterwards
        added = repos.RepoConfig(
            org="o",
            namespace="n",
            repo="acme/widgets",
            git_dir="",
            git_remote="",
            git_branch="main",
            path_prefixes=(),
            github_token="",
            source="registry",
            row_kind="page",
        )
        repos.set_registry_repos([added], frozenset({("o", "n")}))
    assert _ingest().parts_received == 1


def test_an_upload_waits_for_the_registry_read_where_mcp_serves_the_upload_ops(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until the self-service registry is read, which namespaces have an entry is not
    known: the op answers 503 and stores nothing."""
    from server.code.domain.index import repos

    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    with pytest.raises(repos.RegistryUnread):
        _ingest()
    assert repo.parts == {} and repo.upserts == []


def test_clickhouse_only_keeps_parts_in_clickhouse_with_a_bucket_configured(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """The bucket holds compiler-tier parts only under the Postgres authority."""
    from server.core import object_store
    from tests.unit.s3_fake import FakeS3

    bucket = FakeS3()
    monkeypatch.setattr(object_store, "_client", lambda: bucket)
    settings_override(
        storage_authority="clickhouse", document_s3_bucket="b", document_object_store="s3"
    )
    _ingest(seq=0, payload='{"part": 0}')
    assert repo.parts[0][0] == '{"part": 0}' and bucket.objects == {}

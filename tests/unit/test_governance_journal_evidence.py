"""Evidence records in the governance outbox: a sealed checkpoint, an evidence pack's
manifest and an erasure's completion, each written in its order against the row it backs,
under a record id every attempt shares (`governance_journal.EVIDENCE_KINDS`). CH-free."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import governance_journal
from server.core.datetimes import iso_utc_ms
from server.core.errors import GovernanceOutboxUnavailable
from server.core.store import governance_outbox
from server.erasure.store import ledger as erasure_ledger
from server.insights.app import compliance as pack
from server.insights.domain import audit_verify as verify
from server.insights.domain.audit_checkpoints import Checkpoint
from server.insights.store import audit as audit_repo
from server.insights.workers import audit_verifier as mod
from server.settings import settings
from server.workers import pass_context
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import capture, hold_of, plan_of, stream
from tests.unit.erasure_saga_stub import saga_runner

T0 = datetime(2026, 9, 11, 10, 0, 0)


def _id(key: str) -> str:
    return str(uuid.uuid5(governance_journal.OUTBOX_NS, key))


class Outbox:
    """The ClickHouse outbox's inserts in order, beside the writes they precede."""

    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log = log
        self.refuse: set[str] = set()  # kinds whose insert fails

    async def insert_ch(self, rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        if {r["kind"] for r in rows} & self.refuse:
            raise RuntimeError("outbox down")
        self.log.extend(("outbox", dict(r)) for r in rows)

    def records(self, kind: str) -> list[dict[str, Any]]:
        return [r for what, r in self.log if what == "outbox" and r["kind"] == kind]

    def evidence(self, kind: str) -> list[dict[str, Any]]:
        """The records of an evidence kind, each restrictive."""
        assert kind in governance_journal.EVIDENCE_KINDS
        found = self.records(kind)
        assert {r["effect"] for r in found} <= {"restrictive"}
        return found


@pytest.fixture
def log() -> list[tuple[str, Any]]:
    return []


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]]) -> Outbox:
    """A bucket journal store under the ClickHouse authority: the outbox is ClickHouse's,
    and the journal holds no genesis yet, so notes are signed under the audit key table's
    history."""
    from server.core import governance_journal_store as journal_store
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: MemoryJournalStore())
    fake = Outbox(log)
    monkeypatch.setattr(governance_outbox, "insert_ch", fake.insert_ch)
    return fake


def _cp(hour: int, *, h: str = "", note: str = "") -> Checkpoint:
    return Checkpoint(
        window_start=T0 + timedelta(hours=hour),
        window_end=T0 + timedelta(hours=hour + 1),
        row_count=hour,
        rows_digest="d" * 64,
        prev_checkpoint_hash="p" * 64,
        checkpoint_hash=h or f"{hour:064d}",
        receipt_count=2,
        receipts_digest="r" * 64,
        note=note,
        key_id="ak-1" if note else "",
        receipts_chain="c" * 64,
    )


def _epoch(hour: int) -> int:
    return int((T0 + timedelta(hours=hour)).replace(tzinfo=UTC).timestamp())


class Sealed:
    """The checkpoint table as the verifier reads it: the windows starting in [start, end),
    oldest first. `walks` holds the start of each read with no end, `checks` of each
    bounded one."""

    def __init__(self) -> None:
        self.rows: list[Checkpoint] = []
        self.walks: list[datetime] = []
        self.checks: list[datetime] = []

    async def between(
        self, start: datetime, end: datetime | None, *, limit: int | None = None, ch: Any = None
    ) -> list[Checkpoint]:
        (self.walks if end is None else self.checks).append(start)
        found = [c for c in self.rows if c.window_start >= start]
        found = [c for c in found if end is None or c.window_start < end]
        return sorted(found, key=_start)[:limit]


def _start(cp: Checkpoint) -> datetime:
    return cp.window_start


@pytest.fixture
def sealed(monkeypatch: pytest.MonkeyPatch) -> Sealed:
    table = Sealed()
    monkeypatch.setattr(audit_repo, "checkpoints_between", table.between)
    return table


def _starts(outbox: Outbox) -> list[int]:
    return [json.loads(r["body"])["window_start"] for r in outbox.evidence("audit.checkpoint")]


def _record_id(body: dict[str, Any]) -> str:
    """A checkpoint record's id: its window and the digest of its whole body as stored."""
    stored = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(stored.encode()).hexdigest()
    return _id(f"audit.checkpoint:{body['window_start']}:{digest}")


def _after(cp: Checkpoint) -> verify.Progress:
    """The progress of a walk that last handed `cp`."""
    return verify.Progress(
        through=0,
        journalled_through=int(cp.window_start.replace(tzinfo=UTC).timestamp()),
        journalled_record=mod.checkpoint_change(cp).record_id,
    )


EPOCH = datetime(1970, 1, 1)


def test_an_evidence_record_is_restrictive_under_its_stable_id() -> None:
    change = governance_journal.evidence_change(
        "restore.reconciled", "r-1", body={"run_id": "r-1"}, actor="a", filed_on="deployment"
    )
    assert (change.effect, change.org, change.namespace, change.record_id) == (
        "restrictive",
        "",
        "",
        _id("restore.reconciled:r-1"),
    )
    with pytest.raises(ValueError, match="not an evidence kind"):
        governance_journal.evidence_change(
            "erasure.request", "e-1", body={}, actor="a", filed_on="org"
        )


def _speaker_scope(documents: int, address: int) -> str:
    """A speaker scope's stored form (`hash_speaker_scope`) whose selection keeps one label
    in each of `documents` documents, each address `address` characters long."""
    from server.erasure.domain.scopes import hash_speaker_scope, parse_speaker_scope

    selected = {
        f"https://docs.example.com/{n:05d}/" + "p" * (address - 31): ["Ana"]
        for n in range(documents)
    }
    request = {
        "namespaces": ["team"],
        "identifiers": {"emails": ["ana@example.com"]},
        "selection": {"team": selected},
    }
    scope = parse_speaker_scope(json.dumps(request))
    stored = hash_speaker_scope(
        "acme", scope, preview_sha256="0" * 64, narrowed={}, decisions_reach="scope"
    )
    assert parse_speaker_scope(stored).hashed
    return stored


def _request_body(scope_value: str) -> dict[str, Any]:
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga

    request = ErasureRequestInput.model_construct(
        org="acme", scope_type="speaker", scope_value=scope_value, requester="ops"
    )
    return dict(saga._erasure_change(request, "e-1", "human:ana@example.com").body)


def test_an_erasure_request_names_its_requester_sealed_and_its_urgency() -> None:
    """Both are fixed for the erasure, so a request the recovery worker resumes after a
    restore runs under them; the requester is sealed once the journal takes it."""
    body = _request_body("ada")
    assert (body["requester"], body["urgency"]) == ("ops", "normal")
    assert "requester" in governance_journal.SEALED_KEYS


def test_an_erasure_request_keeps_a_scope_within_its_bound_whole() -> None:
    """A speaker scope selecting one label in each of the 5,000 documents its contract
    allows, at addresses of 130 characters, is far over the bound of other records: the
    request keeps it whole, so a replay after a restore can run it, and only its own kind
    may carry such a body."""
    from server.erasure.domain.scopes import MAX_SELECTED_DOCUMENTS

    scope = _speaker_scope(MAX_SELECTED_DOCUMENTS, 130)
    body = _request_body(scope)
    assert body["scope_value"] == scope
    text = governance_journal.canonical(body, "erasure.request")
    assert len(text.encode()) > governance_journal.BODY_MAX_BYTES
    with pytest.raises(ValueError):
        governance_journal.canonical(body)
    with pytest.raises(ValueError):
        governance_journal.canonical(body, "memory.delete")


def test_an_erasure_scope_past_its_kinds_bound_is_named_by_its_digest() -> None:
    """One more character an address, and the same selection is past the bound."""
    from server.erasure.domain.scopes import MAX_SELECTED_DOCUMENTS

    scope = _speaker_scope(MAX_SELECTED_DOCUMENTS, 131)
    body = _request_body(scope)
    assert "scope_value" not in body
    assert body["scope_value_sha256"] == hashlib.sha256(scope.encode()).hexdigest()
    assert body["scope_value_length"] == len(scope)
    governance_journal.canonical(body, "erasure.request")
    # Other free text keeps its own bound.
    assert "pattern_sha256" in governance_journal.text_field("pattern", "p" * 5000)


def test_an_erasure_request_body_past_its_kinds_bound_is_refused() -> None:
    """The kind's bound holds for the whole body, as BODY_MAX_BYTES does for others."""
    bound = governance_journal.BODY_BOUNDS["erasure.request"]
    body = {"erasure_id": "e-1", "scope_type": "speaker", "scope_value": "x" * (bound - 100)}
    governance_journal.canonical(body, "erasure.request")
    body["scope_value"] += "x" * 100
    with pytest.raises(ValueError, match=f"over {bound} bytes"):
        governance_journal.canonical(body, "erasure.request")


# -- checkpoints ---------------------------------------------------------------------


async def test_the_first_walk_hands_every_checkpoint_oldest_first_with_its_row(
    outbox: Outbox, sealed: Sealed
) -> None:
    """With no record handed yet the walk starts at the oldest checkpoint, unsigned ones
    included, each record holds its row as sealed, and the progress names the last one."""
    sealed.rows += [_cp(1, note="signed note\n\n— loom k1\n"), _cp(0)]
    p = verify.Progress(through=0)
    assert await mod.journal_checkpoints(p) == 2
    assert sealed.walks == [EPOCH]
    records = outbox.evidence("audit.checkpoint")
    assert _starts(outbox) == [_epoch(0), _epoch(1)]
    body = json.loads(records[1]["body"])
    assert body == {
        "window_start": _epoch(1),
        "window_end": _epoch(2),
        "row_count": 1,
        "rows_digest": "d" * 64,
        "prev_checkpoint_hash": "p" * 64,
        "checkpoint_hash": f"{1:064d}",
        "receipt_count": 2,
        "receipts_digest": "r" * 64,
        "note": "signed note\n\n— loom k1\n",
        "key_id": "ak-1",
        "receipts_chain": "c" * 64,
    }
    assert records[1]["record_id"] == _record_id(body)
    assert (p.journalled_through, p.journalled_record) == (_epoch(1), _record_id(body))
    assert {(r["org"], r["namespace"], r["filed_on"], r["actor"]) for r in records} == {
        ("", "", "deployment", mod.ACTOR)
    }


async def test_a_record_id_covers_the_whole_row(outbox: Outbox, sealed: Sealed) -> None:
    """A pass that stopped before its progress row hands the same record again; a window
    sealed again with other contents is a record of its own, also when only its note or
    its receipts differ, which `checkpoint_hash` leaves out."""
    sealed.rows.append(_cp(0))
    await mod.journal_checkpoints(verify.Progress(through=0))
    await mod.journal_checkpoints(verify.Progress(through=0))
    first, again = (r["record_id"] for r in outbox.evidence("audit.checkpoint"))
    assert first == again
    others = [
        _cp(0, h="f" * 64),
        _cp(0, note="signed note\n"),
        replace(_cp(0), receipt_count=3),
        replace(_cp(0), receipts_chain="e" * 64),
    ]
    assert len({first, *(mod.checkpoint_change(cp).record_id for cp in others)}) == 5


async def test_the_walk_resumes_after_the_last_window_handed(
    outbox: Outbox, sealed: Sealed
) -> None:
    sealed.rows += [_cp(0), _cp(1), _cp(2)]
    p = _after(_cp(1))
    assert await mod.journal_checkpoints(p) == 1
    assert sealed.walks == [T0 + timedelta(hours=1, seconds=1)]
    assert p == _after(_cp(2))
    assert await mod.journal_checkpoints(p) == 0
    assert p == _after(_cp(2)) and _starts(outbox) == [_epoch(2)]


async def test_a_full_page_leaves_its_last_window_to_the_next_pass(
    outbox: Outbox, sealed: Sealed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window sealed twice across the page's end is read whole by the next pass."""
    monkeypatch.setattr(mod, "JOURNAL_PER_PASS", 3)
    sealed.rows += [_cp(0), _cp(1), _cp(2), _cp(2, h="f" * 64), _cp(3)]
    p = verify.Progress(through=0)
    assert await mod.journal_checkpoints(p) == 2 and p == _after(_cp(1))
    assert await mod.journal_checkpoints(p) == 2 and p == _after(_cp(2, h="f" * 64))
    assert await mod.journal_checkpoints(p) == 1 and p == _after(_cp(3))
    assert _starts(outbox) == [_epoch(h) for h in (0, 1, 2, 2, 3)]


async def test_a_refused_outbox_moves_nothing_and_notes_the_pass(
    outbox: Outbox, sealed: Sealed
) -> None:
    sealed.rows += [_cp(-1), _cp(0)]
    outbox.refuse.add("audit.checkpoint")
    p = _after(_cp(-1))
    with pytest.raises(GovernanceOutboxUnavailable):
        await mod.journal_checkpoints(p)
    assert p == _after(_cp(-1))
    result = mod.AuditVerifierResult()
    with pass_context.ensure_pass("audit_verifier") as ctx:
        await mod._journal(p, result)
    assert (p, result.checkpoints_journalled, ctx.count) == (_after(_cp(-1)), 0, 1)


async def test_with_no_store_the_walk_reads_nothing_and_starts_over_later(
    monkeypatch: pytest.MonkeyPatch, sealed: Sealed
) -> None:
    """A store configured later walks from the oldest checkpoint again."""
    monkeypatch.setattr(settings, "document_object_store", "clickhouse")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    sealed.rows.append(_cp(0))
    p = _after(_cp(0))
    await mod._journal(p, mod.AuditVerifierResult())
    assert (p.journalled_through, p.journalled_record) == (None, None)
    assert sealed.walks == sealed.checks == []


async def test_a_leg_that_sealed_a_window_the_cursor_passed_walks_from_the_oldest(
    outbox: Outbox, sealed: Sealed
) -> None:
    """A restore brought back a progress row newer than its checkpoint table, so windows
    the cursor passed seal again: the walk starts at the oldest checkpoint, even where the
    window at the cursor sealed again the same, and a refused outbox leaves the cursor
    cleared for the next leg."""
    sealed.rows += [_cp(0), _cp(1, h="f" * 64), _cp(2, h="e" * 64)]
    p = _after(sealed.rows[2])
    outbox.refuse.add("audit.checkpoint")
    with pass_context.ensure_pass("audit_verifier"):
        await mod._journal(p, mod.AuditVerifierResult(first_sealed=_epoch(1)))
    assert (p.journalled_through, p.journalled_record) == (None, None)
    outbox.refuse.clear()
    result = mod.AuditVerifierResult()
    await mod._journal(p, result)
    assert result.checkpoints_journalled == 3 and p == _after(sealed.rows[2])
    assert _starts(outbox) == [_epoch(0), _epoch(1), _epoch(2)]
    assert sealed.walks == [EPOCH, EPOCH]


async def test_a_cursor_the_table_no_longer_holds_walks_from_the_oldest(
    outbox: Outbox, sealed: Sealed
) -> None:
    """A leg that sealed windows the cursor passed again, then lost both its outbox write
    and its progress row, leaves the cursor where it was: a later leg finds the table
    without the checkpoint it names, or with another one in its window, and walks from
    the oldest. A cursor the table holds goes on after it."""
    sealed.rows += [_cp(0), _cp(1), _cp(2)]
    for cursor in (_cp(4), _cp(2, note="signed note\n")):
        p, result = _after(cursor), mod.AuditVerifierResult()
        await mod._journal(p, result)
        assert result.checkpoints_journalled == 3 and p == _after(_cp(2))
    p, result = _after(_cp(1)), mod.AuditVerifierResult()
    await mod._journal(p, result)
    assert result.checkpoints_journalled == 1 and p == _after(_cp(2))
    assert sealed.walks == [EPOCH, EPOCH, T0 + timedelta(hours=1, seconds=1)]
    assert sealed.checks == [T0 + timedelta(hours=h) for h in (4, 2, 1)]


def test_the_progress_row_keeps_the_walk_and_an_older_row_starts_it_over() -> None:
    """An older build's progress row has neither field: the next walk starts at the oldest
    checkpoint, and hands records the journal holds again under their ids. A field held
    as another JSON type decodes to its own."""
    p = verify.Progress(through=7200, journalled_through=3600, journalled_record="r-1")
    assert verify.decode(json.dumps(verify.encode(p))) == p
    cursor = {"journalled_through", "journalled_record"}
    older = {k: v for k, v in verify.encode(p).items() if k not in cursor}
    decoded = verify.decode(json.dumps(older))
    assert (decoded.journalled_through, decoded.journalled_record) == (None, None)
    typed = verify.decode(
        json.dumps({**older, "journalled_through": "3600", "journalled_record": 7})
    )
    assert (typed.journalled_through, typed.journalled_record) == (3600, "7")


# -- erasure receipts ----------------------------------------------------------------


@pytest.fixture
def erasure(monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]], outbox: Outbox) -> Any:
    """A whole saga over the stub store, its ledger checkpoints logged beside the outbox
    and kept whole in `rows`."""
    run = saga_runner(monkeypatch)
    run.rows = []

    async def checkpoint_row(row: Any) -> None:
        log.append(("checkpoint", row["status"]))
        run.rows.append(dict(row))

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    return run


def _order(log: list[tuple[str, Any]]) -> list[str]:
    return [r["kind"] if what == "outbox" else f"{what}:{r}" for what, r in log]


async def test_a_completed_erasure_records_its_receipt_before_its_completed_row(
    erasure: Any, outbox: Outbox, log: list[tuple[str, Any]]
) -> None:
    await erasure("namespace", "A")
    out = erasure.last["out"]
    order = _order(log)
    assert order.index("erasure.receipt") == order.index("checkpoint:completed") - 1
    (receipt,) = outbox.evidence("erasure.receipt")
    completed = erasure.rows[-1]
    assert completed["status"] == "completed"
    assert receipt["record_id"] == _id("erasure.receipt:" + out.erasure_id)
    assert (receipt["org"], receipt["namespace"], receipt["filed_on"], receipt["actor"]) == (
        "o",
        "A",
        "namespace",
        completed["actor"],
    )
    # The requester, which the journal seals under its month key; the reference's free
    # text stays in the ledger row. The stores reached are the completed row's, as ids and
    # counts.
    reached = json.loads(completed["detail"])["copies_reached"]
    assert json.loads(receipt["body"]) == {
        "erasure_id": out.erasure_id,
        "scope_type": "namespace",
        "requester": "ops",
        "urgency": "normal",
        "requested_at": iso_utc_ms(out.requested_at),
        "completed_at": iso_utc_ms(completed["completed_at"]),
        "steps_completed": sorted(out.steps_completed),
        "residue": 0,
        "mirror_marked": False,
        "copies_reached": [[r["store"], r["rows"], r["residue"]] for r in reached],
    }
    # The journal seals the requester, as the actor, under the month key of its append.
    from server.core import governance_journal_store as journal_store

    record = {**receipt, "body": json.loads(receipt["body"])}
    key = bytes(range(32))
    sealed = journal_store.seal_record(record, key=key, period="2026-09")
    assert sealed["body"]["requester"].startswith("s1:2026-09:")
    assert sealed["actor"].startswith("s1:2026-09:")
    assert journal_store.open_record(sealed, {"2026-09": key}) == record


# Fails when a requester the wire leaves unbounded fails the receipt's body bound after
# every step ran, so the recovery worker runs the erasure again until it is abandoned.
async def test_a_long_requester_is_recorded_by_its_digest_and_the_saga_completes(
    erasure: Any, outbox: Outbox
) -> None:
    """Over TEXT_RECORD_MAX, the request's record and the receipt name the requester by
    its SHA-256 and length, sealed as the requester is; a replay from them runs under the
    reconcile's actor, as for an earlier build's record."""
    from server.core import governance_journal_store as journal_store
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import replay, saga

    requester = "r" * 17_000
    request = ErasureRequestInput(
        org="o", scope_type="namespace", scope_value="B", requester=requester
    )
    request, row, erasure_id, now = await saga.begin_erasure(request)
    out = await saga.run_saga(
        input=request, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )
    assert out.status == "completed" and erasure.rows[-1]["status"] == "completed"
    digest = {
        "requester_sha256": hashlib.sha256(requester.encode()).hexdigest(),
        "requester_length": len(requester),
    }
    (asked,) = outbox.records("erasure.request")
    (receipt,) = outbox.evidence("erasure.receipt")
    bodies = [json.loads(r["body"]) for r in (asked, receipt)]
    for body in bodies:
        assert "requester" not in body and digest.items() <= body.items()
    key = bytes(range(32))
    record = {**receipt, "body": bodies[1]}
    sealed = journal_store.seal_record(record, key=key, period="2026-09")
    assert sealed["body"]["requester_sha256"].startswith("s1:2026-09:")
    opened = {"org": "o", "committed_at": iso_utc_ms(now), "body": bodies[0]}
    assert replay.entry_from_journal(opened, {"body": bodies[1]})["requester"] is None


def test_a_receipt_naming_every_census_table_fits_a_record_body() -> None:
    """A namespace scope's census counts the most tables: with every one of them reached,
    every step completed and counts of thirteen digits, the receipt is within the bound a
    record body is refused past."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga, saga_steps
    from server.erasure.domain import receipts
    from server.erasure.store import census as erasure_census
    from server.erasure.store.provider_copies import fold_census

    big = 10**12
    census = fold_census(dict.fromkeys(erasure_census.census_tables("namespace"), big))
    reach = receipts.copies_reached(
        census,
        [],
        {},
        completed_at=T0,
        bucket=receipts.BucketReach(True, 30, True),
        cache_ttl_s=60,
        mirrors=big,
    )
    request = ErasureRequestInput(
        org="acme", scope_type="namespace", scope_value="docs", requester="ops"
    )
    steps = (*saga_steps.USER_STEPS, *saga_steps.NAMESPACE_STEPS, *saga_steps.SESSION_STEPS)
    run = saga._Run(
        input=request,
        row=saga.request_row_template(
            erasure_id=str(uuid.uuid4()),
            input=request,
            actor="admin",
            requested_at=T0,
            attempts=1,
            reference="",
            detail="",
        ),
        erasure_id=str(uuid.uuid4()),
        requested_at=T0,
        completed={name for name, _ in steps},
        scope_value="docs",
        run_id=str(uuid.uuid4()),
    )
    body = saga._receipt_change(run, T0, census, reach).body
    assert len(body["copies_reached"]) == len(reach) > len(census)
    assert body["residue"] == big * (len(census) - 1)  # the rebuild copies' key counts 0
    governance_journal.canonical(body)


async def test_a_refused_receipt_leaves_the_erasure_in_progress_without_spending_an_attempt(
    erasure: Any, outbox: Outbox
) -> None:
    """Every step ran: the op answers `in_progress` with them and writes no completed row,
    and its last checkpoint gives the attempt back. A recovery attempt refused the same
    way is not counted either, so the erasure is never abandoned for it, and the attempt
    the outbox takes completes it under the same record id."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.workers import recovery

    outbox.refuse.add("erasure.receipt")
    request = ErasureRequestInput(org="o", scope_type="namespace", scope_value="B", requester="ops")
    request, row, erasure_id, now = await saga.begin_erasure(request)
    out = await saga.run_saga(
        input=request, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )
    left = erasure.rows[-1]
    assert (out.status, out.steps_completed) == ("in_progress", left["steps_completed"])
    assert "verify.residue" in out.steps_completed
    assert (left["status"], left["attempts"]) == ("in_progress", 0)
    assert "completed" not in {r["status"] for r in erasure.rows}
    assert outbox.records("erasure.request") and not outbox.records("erasure.receipt")

    cfg = recovery.RecoveryConfig(max_attempts=5)
    stuck = {**left, "attempts": 4}  # one attempt short of the budget
    result = recovery.RecoveryResult()
    await recovery._recover_one(row=stuck, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert (erasure.rows[-1]["status"], erasure.rows[-1]["attempts"]) == ("in_progress", 4)
    assert result.failed_permanently == 0
    outbox.refuse.clear()
    result = recovery.RecoveryResult()
    await recovery._recover_one(row=stuck, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.completed == 1 and erasure.rows[-1]["status"] == "completed"
    (receipt,) = outbox.evidence("erasure.receipt")
    assert receipt["record_id"] == _id("erasure.receipt:" + erasure_id)


# -- evidence packs ------------------------------------------------------------------

PAGES = {"audit": [[{"event_type": "memory.set", "org": "acme"}]]}


async def test_an_export_records_its_manifest_digest_before_the_manifest(
    monkeypatch: pytest.MonkeyPatch, outbox: Outbox
) -> None:
    keys = fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    data, error = await stream(hold_of(plan_of(["audit"]), PAGES))
    assert error is None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        digest = hashlib.sha256(z.read("manifest.json")).hexdigest()
    (record,) = outbox.evidence("compliance.export")
    assert record["record_id"] == _id("compliance.export:e-1")
    assert (record["org"], record["filed_on"], record["actor"]) == (
        "acme",
        "org",
        "human:ana@example.com",
    )
    body = json.loads(record["body"])
    assert body == {
        "export_id": "e-1",
        "since": "2026-01-01T00:00:00.000Z",
        "until": "2026-02-01T00:00:00.000Z",
        "sections": ["audit"],
        "manifest_sha256": digest,
        "key_id": keys.kids[0],
    }
    assert got.audit[-1] == ("compliance.exported", got.audit[-1][1])
    assert got.audit[-1][1]["manifest_sha256"] == digest


async def test_a_refused_export_record_stops_the_pack_before_its_manifest(
    monkeypatch: pytest.MonkeyPatch, outbox: Outbox
) -> None:
    fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    outbox.refuse.add("compliance.export")
    data, error = await stream(hold_of(plan_of(["audit"]), PAGES))
    assert isinstance(error, pack.PackAborted) and error.reason == "evidence_unavailable"
    assert b"manifest.json" not in data and got.audit == []


# Fails when a key rotated during the stream, which the journal's history does not list
# yet, ends the pack as an audit failure rather than the retryable answer.
async def test_a_key_the_journals_history_does_not_list_yet_stops_the_pack_retryably(
    monkeypatch: pytest.MonkeyPatch, outbox: Outbox
) -> None:
    from server.insights.app import audit_signing

    fake_audit_key(monkeypatch)
    got = capture(monkeypatch)

    async def unlisted() -> str:
        raise audit_signing.KeyNotInHistory("the key history does not list ak-2 yet")

    monkeypatch.setattr(audit_signing, "current_kid", unlisted)
    data, error = await stream(hold_of(plan_of(["audit"]), PAGES))
    assert isinstance(error, pack.PackAborted) and error.reason == "evidence_unavailable"
    assert b"manifest.json" not in data and got.audit == []
    assert outbox.evidence("compliance.export") == []

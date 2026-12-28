"""After a restore that lost an erasure, `loom reconcile` makes it again from the governance
journal before anything is served (`server/cli/journal_replay.py`,
`server/erasure/app/replay.py`), run in this process on an org of the test's own, under
the authority the suite runs under.

A real user erasure runs and writes its request record and its receipt to the outbox; the
records reach a journal as the drainer appends them, to a bucket store whose objects are
held in memory (`tests/fixtures/governance`), the requester sealed. The restore is
simulated by writing the user's memory back as a backup taken before the erasure holds it,
and under the Postgres authority by dropping the erasure's ledger row too. The journal's
run then joins the request with its receipt and erases the memory again: on a
ClickHouse-only deployment in ClickHouse, with the residue census after; under the Postgres
authority, on a database of the test's own, in Postgres, whose ledger row it completes
under the receipt's requester.

On a ClickHouse-only deployment three more cases run: an erasure whose saga had not
completed, which the run leaves to the recovery worker under its request record's
requester and the worker's pass completes; a speaker erasure listed for re-issue while the
restore has taken back the preview record its saga erases by; and a speaker erasure built
from a real preview of a meeting and a decision quoting the person, which the restore
brought back, run again with `discover`, which removes both and leaves the census at zero.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pytest
from loom.erasure import speaker_request_from_preview

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.cli import journal_replay
from server.cli.journal_replay import JournalRun
from server.core import governance_journal, pg, pg_cursors
from server.core import governance_journal_store as journal_store
from server.core.ch import CHClient
from server.core.datetimes import iso_utc_ms
from server.core.store import governance_outbox
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app import speaker_saga
from server.erasure.app.saga import RECOVERY_WORKER_ACTOR, begin_erasure, run_saga
from server.erasure.app.speaker_preview import speaker_preview
from server.erasure.domain.scopes import hash_speaker_scope, parse_speaker_scope
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import recovery
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import SYNC_STATE_COPY
from server.knowledge.store import sources as sources_store
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.governance import (
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_row,
)
from tests.integration import _in_process, _lineage, _speakers
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration._stored_memory import seal_as_boot

pytestmark = pytest.mark.asyncio

Restored = Literal["clickhouse", "postgres"]

NAMESPACE = "team"
USER = "ada"
REQUESTER = "dpo@example.com"
VALUE = "moved to Lisbon"
COVERED = "2026-01-01T00:00:00.000000Z"


async def _erase(org: str) -> str:
    """A user erasure run whole by its saga: its id."""
    request = ErasureRequestInput(
        org=org, scope_type="user_id", scope_value=USER, requester=REQUESTER
    )
    request, row, erasure_id, now = await begin_erasure(request)
    out = await run_saga(
        input=request, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )
    assert out.status == "completed", out.residue
    return erasure_id


async def _journal(
    erasure_id: str, monkeypatch: pytest.MonkeyPatch, ch: Any, *, receipt: bool = True
) -> MemoryJournalStore:
    """A journal holding its genesis, then the erasure's request and, when its saga
    completed, its receipt, as the drainer appends them from the outbox."""
    kinds = ["erasure.receipt", "erasure.request"] if receipt else ["erasure.request"]
    ids = [governance_journal.erasure_record_id(erasure_id)]
    if receipt:
        ids.append(governance_journal.stable_record_id("erasure.receipt", erasure_id))
    now = datetime.now(UTC)
    rows = await governance_outbox.rows_by_id(
        now - timedelta(days=1),
        now + timedelta(days=1),
        ids,
        in_pg=governance_journal.outbox_store() == "postgres",
        ch=ch,
    )
    assert sorted(str(r["kind"]) for r in rows) == kinds
    return await _appended(monkeypatch, rows)


async def _appended(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> MemoryJournalStore:
    st = MemoryJournalStore()
    genesis = genesis_pending(journal_env(monkeypatch), coverage_start=COVERED)
    await st.append([genesis, *(journal_store.Pending.from_row(r) for r in rows)])
    return st


async def _run(st: MemoryJournalStore, restored: Restored, point: datetime, ch: Any) -> JournalRun:
    """The journal verified and replayed with `--apply`."""
    points = journal_replay.parse_points([point.isoformat()])
    report = journal_replay.new_report(restored, points, apply=True, store=st.kind)
    run = JournalRun(points, report, st)
    assert await run.prepare(restored) == 0
    assert await run.replay(restored, apply=True, ch=ch) == 0
    return run


async def _replayed(
    st: MemoryJournalStore, restored: Restored, point: datetime, ch: Any
) -> JournalRun:
    """The journal verified and replayed: the request applied once, from its receipt."""
    run = await _run(st, restored, point, ch)
    statuses = [(r.kind, r.status) for r in run.report.restrictive]
    assert statuses == [("erasure.request", "applied")]
    (entry,) = run.erased
    assert entry["requester"] == REQUESTER and entry["completed_at"] is not None
    assert run.counts() == {"erasures": 1, "open_erasures": 0, "redactions": 0}
    return run


@pytest.fixture
async def ch(ch_target_required: None) -> AsyncIterator[CHClient]:
    """This process's ClickHouse client, connected as a server's is: the saga, the run and
    the recovery worker read and write through it."""
    async with _in_process.stores() as client:
        yield client


@pytest.fixture
def journalled(monkeypatch: pytest.MonkeyPatch, ch_target_required: None) -> Iterator[None]:
    """This process with a journal store, so the saga writes its records to the outbox."""
    monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    yield


def _live_rows(ch_client: Any, org: str) -> int:
    return int(
        ch_client.query(
            "SELECT count() FROM loom.memory FINAL WHERE org = {org:String} "
            "AND user_id = {user:String} AND tombstoned_at IS NULL",
            parameters={"org": org, "user": USER},
            settings={"select_sequential_consistency": 1},
        ).result_rows[0][0]
    )


def _restore_memory_row(ch_client: Any, org: str, written: datetime) -> None:
    """The user's memory row as a backup taken before the erasure holds it."""
    row = {
        "org": org,
        "namespace": NAMESPACE,
        "agent": "writer",
        "user_id": USER,
        "session_id": "session",
        "memory_key": "moved",
        "memory_type": "fact",
        "value": VALUE,
        "version": int(written.timestamp() * 10**9),
        "memory_id": str(uuid.uuid4()),
        "created_at": written.replace(tzinfo=None),
        "updated_at": written.replace(tzinfo=None),
    }
    ch_client.insert("loom.memory", [list(row.values())], column_names=list(row))


@pytest.mark.skipif(
    pg.enabled(),
    reason="ClickHouse-only: test_a_postgres_restore_erases_again_under_the_receipts_requester "
    "covers the Postgres authority",
)
async def test_a_clickhouse_restore_erases_again_from_the_journals_receipt(
    journalled: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("restore-erases")
    point = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    erasure_id = await _erase(org)
    st = await _journal(erasure_id, monkeypatch, ch)
    # The restore takes back what the user wrote before asking.
    _restore_memory_row(ch_client, org, point - timedelta(minutes=5))
    assert _live_rows(ch_client, org) == 1

    run = await _replayed(st, "clickhouse", point, ch)
    assert _live_rows(ch_client, org) == 0
    assert await run.census() == 0


@pytest.mark.skipif(
    pg.enabled(), reason="ClickHouse-only: the recovery worker resumes from ClickHouse's ledger"
)
async def test_an_erasure_with_no_receipt_is_completed_by_the_recovery_worker(
    journalled: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The saga had not completed when the workers stopped: the journal holds its request
    and no receipt. The run leaves it to the recovery worker rather than run it as
    completed, and the worker's pass runs its saga and erases what the restore brought
    back."""
    org = unique_org("restore-requeued")
    point = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    request = ErasureRequestInput(
        org=org, scope_type="user_id", scope_value=USER, requester=REQUESTER
    )
    _input, _row, erasure_id, _now = await begin_erasure(request)
    st = await _journal(erasure_id, monkeypatch, ch, receipt=False)
    _restore_memory_row(ch_client, org, point - timedelta(minutes=5))

    run = await _run(st, "clickhouse", point, ch)
    (out,) = run.report.restrictive
    assert (out.status, out.detail.endswith("left to the recovery worker")) == ("applied", True)
    assert run.erased == [] and _live_rows(ch_client, org) == 1
    assert run.counts() == {"erasures": 0, "open_erasures": 1, "redactions": 0}

    # The worker resumes a row whose last checkpoint is older than its threshold.
    await asyncio.sleep(1.1)
    stuck = await erasure_ledger.list_stuck_in_progress(
        stale_threshold_seconds=0, max_attempts=5, batch_size=100_000, ch=ch
    )
    (row,) = [r for r in stuck if str(r["id"]) == erasure_id]
    # The request record names the requester, sealed in the journal: the row keeps it.
    assert (row["actor"], row["requester"]) == (RECOVERY_WORKER_ACTOR, REQUESTER)
    result = recovery.RecoveryResult()
    assert await recovery._recover_one(row=row, cfg=recovery.RecoveryConfig(), result=result)
    assert (result.completed, result.errors) == (1, [])
    assert _live_rows(ch_client, org) == 0


NS_SPEAKER = "calls"
ANA = Participant("Ana Ruiz", "ana.ruiz@example.com", "zoom-ana")
BEN = Participant("Ben Ortiz", "ben.ortiz@example.com", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
_HEADS = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)


def _speaker_records(
    org: str, erasure_id: str, scope: str, requested: datetime
) -> list[dict[str, Any]]:
    """A completed speaker erasure's request and receipt as its saga hands them to the
    outbox, filed on the org: requested at `requested`, completed now."""
    now = datetime.now(UTC)
    asked = {"requester": REQUESTER, "urgency": "normal"}
    request = {"erasure_id": erasure_id, "scope_type": "speaker", "scope_value": scope, **asked}
    receipt = {
        "erasure_id": erasure_id,
        "scope_type": "speaker",
        **asked,
        "requested_at": iso_utc_ms(requested),
        "completed_at": iso_utc_ms(now),
        "steps_completed": ["speaker.suppress", "speaker.decisions"],
        "residue": 0,
        "mirror_marked": False,
    }
    rows = []
    for kind, body, record_id in (
        ("erasure.request", request, governance_journal.erasure_record_id(erasure_id)),
        (
            "erasure.receipt",
            receipt,
            governance_journal.stable_record_id("erasure.receipt", erasure_id),
        ),
    ):
        row = outbox_row(now, body=body, kind=kind, record_id=record_id, actor="human:dpo")
        rows.append({**row, "org": org, "namespace": "", "filed_on": "org"})
    return rows


@pytest.mark.skipif(
    pg.enabled(), reason="ClickHouse-only: under Postgres the saga's items are kept"
)
async def test_a_speaker_erasure_whose_preview_record_is_gone_is_listed_for_reissue(
    journalled: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore took back the items the speaker saga recorded, its copy of the preview
    record among them, and the record itself, made after the point: the run lists the
    erasure for re-issue and runs nothing."""
    org = unique_org("restore-speaker")
    point = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    erasure_id = str(uuid.uuid4())
    request = {
        "preview_id": str(uuid.uuid4()),
        "namespaces": [NS_SPEAKER],
        "identifiers": {"emails": [ANA.email]},
    }
    scope = hash_speaker_scope(
        org,
        parse_speaker_scope(json.dumps(request)),
        preview_sha256="0" * 64,
        narrowed={},
        decisions_reach="scope",
    )
    records = _speaker_records(org, erasure_id, scope, datetime.now(UTC) - timedelta(minutes=2))

    run = await _run(await _appended(monkeypatch, records), "clickhouse", point, ch)
    (out,) = run.report.restrictive
    assert (out.status, out.detail) == ("re-issue", journal_replay.PREVIEW_LOST)
    assert run.erased == [] and not run.report.recovery_target_met
    ledger = "SELECT count() FROM loom.erasure_requests WHERE org = {org:String}"
    assert ch_client.query(ledger, parameters={"org": org}).result_rows[0][0] == 0


async def _stored_scope(org: str) -> str:
    """Ana's speaker erasure of NS_SPEAKER as `erasure.request` stores it: previewed, its
    request built from the preview, checked against the preview's record and hashed."""
    admin = AuthInfo(
        subject="dpo",
        org=org,
        namespaces=(NS_SPEAKER,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    request = {"org": org, "namespaces": [NS_SPEAKER], "identifiers": {"emails": [ANA.email]}}
    set_current_auth(admin)
    try:
        answer = await speaker_preview(
            ErasureSpeakerPreviewInput.model_validate(request), caller=admin
        )
    finally:
        set_current_auth(None)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer.model_dump(mode="json")}, requester=REQUESTER
    )
    stored = await speaker_saga.prepare(
        ErasureRequestInput.model_validate({"org": org, **body}), decisions_reach="scope"
    )
    return stored.scope_value


async def _decision(org: str, uri: str, speaker: str, words: str, *, turn_id: int) -> str:
    """A decision mined from the meeting `uri`, quoting `speaker`'s turn: its key."""
    key, _ = await _speakers.mined(
        org,
        NS_SPEAKER,
        NS_SPEAKER,
        uri,
        scenario=f"turn {turn_id}",
        speaker=speaker,
        words=words,
        turn_id=turn_id,
    )
    return key


@pytest.mark.skipif(
    pg.enabled(), reason="ClickHouse-only: under Postgres the saga's items are kept"
)
async def test_a_speaker_erasure_run_again_finds_the_persons_words_from_its_preview(
    journalled: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore brought back a meeting in which Ana speaks and the decision quoting
    her, and took back the items her erasure's saga recorded. The preview record her
    erasure was built from is there, as after a preview made before the point: the run
    finds her words again (`discover`), removes her turn and purges her decision, keeps
    Ben's turn and his decision, and the residue census counts nothing."""
    org = unique_org("restore-discover")
    point = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    weekly = _speakers.source(org, NS_SPEAKER, "Weekly planning", "recording")
    await sources_store.insert_source(weekly)
    planning = await _speakers.meeting(
        weekly, "Planning 2026-11-03", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
    )
    ship = await _decision(org, planning, "Ana Ruiz", SHIP, turn_id=1)
    demo = await _decision(org, planning, "Ben Ortiz", DEMO, turn_id=2)
    scope = await _stored_scope(org)
    params = {"org": org, "ns": NS_SPEAKER, "uri": planning}
    [(head,)] = ch_client.query(_HEADS, parameters=params).result_rows
    assert SHIP in head and set(await _lineage.rows(org, NS_SPEAKER)) == {ship, demo}
    # The erasure is recorded in a second after every write the restore brought back.
    await asyncio.sleep(1.1)
    erasure_id = str(uuid.uuid4())
    records = _speaker_records(org, erasure_id, scope, datetime.now(UTC))

    run = await _run(await _appended(monkeypatch, records), "clickhouse", point, ch)
    (out,) = run.report.restrictive
    assert (out.status, out.detail) == ("applied", f"erasure {erasure_id} (speaker, discover)")
    [(head,)] = ch_client.query(_HEADS, parameters=params).result_rows
    assert SHIP not in head and DEMO in head, head
    assert set(await _lineage.rows(org, NS_SPEAKER)) == {demo}
    assert await run.census() == 0


@pytest.fixture
async def postgres_authority(
    monkeypatch: pytest.MonkeyPatch, ch_target_required: None
) -> AsyncIterator[str]:
    """This process under the Postgres authority on a database of the test's own, with a
    journal store: the outbox and the ledger are that database's."""
    async with own_database(steps_passed=True) as target:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "governance_journal_store", "bucket")
        monkeypatch.setattr(pg_cursors, "_done", set())
        try:
            # The sync states' copy has ended, as a boot leaves it: the erasure's
            # knowledge step waits for it.
            await pg.execute(
                "INSERT INTO loom.cursors (org, consumer, namespace, scope, value) "
                "VALUES ('', $1, '', '', $2)",
                SYNC_STATE_COPY,
                pg_cursors.DONE,
            )
            yield target
        finally:
            await pg.close_pool()


async def _restore_head(org: str) -> None:
    """The user's memory head as a Postgres backup taken before the erasure holds it."""
    async with pg.dedicated() as conn:
        await conn.execute(
            "INSERT INTO loom.memory_current "
            "(org,namespace,agent,user_id,session_id,memory_key,memory_id,version,seq,"
            "content_sha256,row) VALUES($1,$2,'writer',$3,'session','moved',$4,1,1,$5,$6)",
            org,
            NAMESPACE,
            USER,
            uuid.uuid4(),
            hashlib.sha256(VALUE.encode()).hexdigest(),
            # A stored row carries its identity, as a real write's does.
            {
                "org": org,
                "namespace": NAMESPACE,
                "agent": "writer",
                "user_id": USER,
                "session_id": "session",
                "memory_key": "moved",
                "tags": [],
                "value": VALUE,
                "actor": "restore-fixture",
                "source_class": "imported",
            },
        )
        await seal_as_boot(conn)


async def _heads(org: str) -> int:
    return int(await pg.fetchval("SELECT count(*) FROM loom.memory_current WHERE org=$1", org))


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's heads and ledger")
async def test_a_postgres_restore_erases_again_under_the_receipts_requester(
    postgres_authority: str, ch: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Postgres restore takes back the head the erasure removed and the erasure's ledger
    row; the bucket journal holds both records, and the run removes the head again and
    completes a ledger row that names the requester its receipt carries."""
    org = unique_org("restore-erases-pg")
    point = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    await _restore_head(org)
    erasure_id = await _erase(org)
    assert await _heads(org) == 0
    st = await _journal(erasure_id, monkeypatch, ch)
    # The restore: the head is back, and the ledger holds no row of the erasure.
    await _restore_head(org)
    async with pg.dedicated() as conn:
        await conn.execute(
            "DELETE FROM loom.erasure_ledger WHERE org=$1 AND id=$2", org, uuid.UUID(erasure_id)
        )
    assert await _heads(org) == 1

    await _replayed(st, "postgres", point, ch)
    assert await _heads(org) == 0
    ledger = await pg.fetchrow(
        "SELECT requester, completed_at FROM loom.erasure_ledger WHERE org=$1 AND id=$2",
        org,
        uuid.UUID(erasure_id),
    )
    assert ledger is not None
    assert (ledger["requester"], ledger["completed_at"] is not None) == (REQUESTER, True)

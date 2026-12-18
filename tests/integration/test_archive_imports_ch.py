"""Archive import jobs against a real ClickHouse (`loom.knowledge_source_archive_imports`):
the rows read back whole and scoped, the reads leave the 'index' row out, the part hold the
blob sweep reads holds exactly what the domain's state rule holds, and the erasure steps
delete a namespace's jobs and blank a user's name on the decisions they made."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "eng"
SRC = "eng-chat"
SID = "11111111-2222-4333-8444-555555555555"
ALICE = "alice@example.com"


def _ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    return get_client()


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _sha(n: int) -> str:
    return f"{n:064x}"


async def _job(
    org: str,
    state: str,
    *,
    ns: str = NS,
    moved: timedelta = timedelta(minutes=5),
    job_id: str = "",
    **over: Any,
) -> str:
    from server.knowledge.domain.archive_jobs import JobRow, new_job_id
    from server.knowledge.store import archive_imports

    job_id = job_id or new_job_id()
    at = _now() - moved
    row = JobRow(
        org=org,
        namespace=ns,
        source_name=SRC,
        source_id=SID,
        job_id=job_id,
        state=state,
        created_at=at,
        changed_at=at,
        **over,
    )
    await archive_imports.insert_job(row)
    return job_id


async def _decide(
    org: str,
    job_id: str,
    kind: str,
    *,
    ago: timedelta = timedelta(minutes=1),
    at: datetime | None = None,
    by: str = f"human:{ALICE}",
    **over: Any,
) -> None:
    from server.knowledge.domain.archive_jobs import DecisionRow
    from server.knowledge.store import archive_imports

    row = DecisionRow(
        org=org,
        namespace=NS,
        source_name=SRC,
        source_id=SID,
        job_id=job_id,
        row_kind=kind,
        decided_by=by,
        created_at=at or _now() - ago,
        **over,
    )
    await archive_imports.insert_decision(row)


async def test_a_job_and_its_decisions_read_back_whole_and_scoped() -> None:
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    parts = (_sha(1), _sha(2))
    upload = str(uuid.uuid4())
    since = _now() - timedelta(days=900)
    job_id = await _job(
        org,
        "previewed",
        part_sha256=parts,
        upload_ids=(upload,),
        channels=("C0000001",),
        since=since,
        expires_at=_now() + timedelta(hours=24),
        counts='{"threads": 3}',
    )
    await _decide(org, job_id, "confirm", by="Human:Alice@Example.com", decided_sha256="ab" * 32)
    # The cross-day thread index: read only by its full key, never into a view.
    index = archive_imports.job_row(
        (await archive_imports.job(org, NS, SRC, job_id)).job,  # type: ignore[union-attr]
        version=1,
    )
    await ch.insert(archive_imports.TABLE, [{**index, "row_kind": "index"}])
    # The same job id in another namespace and another org is no job of this source.
    await _job(org, "running", ns="other", job_id=job_id)
    await _job(unique_org("archive-jobs"), "running", job_id=job_id)

    view = await archive_imports.job(org, NS, SRC, job_id)
    assert view is not None
    assert (view.job.state, view.job.part_sha256, view.job.upload_ids) == (
        "previewed",
        parts,
        (upload,),
    )
    assert view.job.since == since and view.job.namespace == NS
    assert list(view.decisions) == ["confirm"]
    assert view.decisions["confirm"].decided_by == f"human:{ALICE}"
    assert [v.job.job_id for v in await archive_imports.jobs_of(org, NS, SRC)] == [job_id]


async def test_a_source_s_jobs_are_its_newest_five_and_the_org_s_active_ones_moved_lately() -> None:
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    ids = [await _job(org, "done", moved=timedelta(hours=10 - i)) for i in range(6)]
    newest = await archive_imports.jobs_of(org, NS, SRC)
    assert [v.job.job_id for v in newest] == ids[::-1][:5]

    other = unique_org("archive-jobs")
    stale = await _job(other, "running", moved=timedelta(days=8))
    confirmed = await _job(other, "previewed", moved=timedelta(days=8))
    await _decide(other, confirmed, "confirm", ago=timedelta(minutes=2))
    fresh = await _job(other, "running")
    active = {v.job.job_id for v in await archive_imports.active_in_org(other)}
    assert active == {confirmed, fresh} and stale not in active


async def test_an_import_s_copies_are_the_sync_worker_s_pages_carrying_the_job() -> None:
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    job_id, tag, prefix = "ai_" + "d" * 24, "src:eng-chat", "chat://acme/C0000001/"

    def doc(uri: str, *, job: str = job_id, actor: str = SYNC_WORKER_ACTOR) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "doc_id": str(uuid.uuid4()),
            "content": "archived thread",
            "title": "thread",
            "metadata": f'{{"source_import_job": "{job}"}}',
            "content_sha256": "c" * 64,
            "tags": [tag],
            "actor": actor,
            "version": 10,
            "revision": 2,
            "superseded_at": None,
            "ingested_at": _now(),
        }

    await ch.insert(
        "loom.documents",
        [
            doc(f"{prefix}t1"),
            doc(f"{prefix}t2"),
            doc(f"{prefix}t3"),
            doc(f"{prefix}t4", job="ai_" + "e" * 24),  # another import's
            doc(f"{prefix}t5", actor="human:ana"),  # a person's write at the address
            doc("chat://acme/C0000002/t1"),  # outside the prefix
        ],
    )
    first = await archive_imports.import_copies(org, NS, prefix, tag, job_id, after="", limit=2)
    assert first == [(f"{prefix}t1", 2), (f"{prefix}t2", 2)]
    rest = await archive_imports.import_copies(org, NS, prefix, tag, job_id, after=first[-1][0])
    assert rest == [(f"{prefix}t3", 2)]


# (effective state, stored state, row moved, decisions as (kind, reason, ago), expires in)
_HOLD_CASES: list[tuple[str, str, timedelta, tuple[tuple[str, str, timedelta], ...], timedelta]] = [
    ("previewing", "previewing", timedelta(minutes=5), (), timedelta(0)),
    ("running", "running", timedelta(minutes=5), (), timedelta(0)),
    ("stalled", "running", timedelta(days=8), (), timedelta(0)),
    (
        "cancelling",
        "running",
        timedelta(minutes=5),
        (("cancel", "", timedelta(minutes=1)),),
        timedelta(0),
    ),
    (
        "cancelled",
        "running",
        timedelta(minutes=5),
        (("cancel", "source_removed", timedelta(minutes=1)),),
        timedelta(0),
    ),
    ("previewed", "previewed", timedelta(days=8), (), timedelta(hours=2)),
    ("expired", "previewed", timedelta(hours=30), (), -timedelta(hours=6)),
    (
        "queued",
        "previewed",
        timedelta(hours=30),
        (("confirm", "", timedelta(minutes=1)),),
        -timedelta(hours=6),
    ),
    (
        "stalled",
        "previewed",
        timedelta(days=9),
        (("confirm", "", timedelta(days=8)),),
        -timedelta(days=8),
    ),
    (
        "cancelled",
        "previewed",
        timedelta(minutes=5),
        (("cancel", "", timedelta(minutes=1)),),
        timedelta(hours=2),
    ),
    ("done", "done", timedelta(minutes=5), (), timedelta(0)),
    (
        "undo_queued",
        "done",
        timedelta(minutes=5),
        (("undo", "", timedelta(minutes=1)),),
        timedelta(0),
    ),
    ("undoing", "undoing", timedelta(minutes=5), (), timedelta(0)),
    ("paused_v9", "paused_v9", timedelta(minutes=5), (), timedelta(0)),
    ("stalled", "paused_v9", timedelta(days=8), (), timedelta(0)),
    (
        "paused_v9",
        "paused_v9",
        timedelta(minutes=5),
        (("cancel", "source_removed", timedelta(minutes=1)),),
        timedelta(0),
    ),
]


async def test_the_part_hold_holds_what_the_state_rule_holds_and_the_sweep_spares_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.knowledge.domain import archive_jobs
    from server.knowledge.store import archive_imports, blobs

    ch = _ch()
    await ch.connect()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    org = unique_org("archive-hold")
    shas: dict[str, str] = {}
    states: dict[str, str] = {}
    for n, (effective, state, moved, decisions, expires) in enumerate(_HOLD_CASES):
        sha = _sha(100 + n)
        job_id = await _job(
            org, state, moved=moved, part_sha256=(sha,), expires_at=_now() + expires
        )
        for kind, reason, ago in decisions:
            await _decide(org, job_id, kind, ago=ago, reason=reason)
        shas[job_id], states[job_id] = sha, effective
    # A running job of another namespace holds nothing here.
    await _job(org, "running", ns="other", part_sha256=(_sha(99),))

    now = datetime.now(UTC)
    views = await archive_imports.jobs_of(org, NS, SRC, limit=len(_HOLD_CASES))
    assert len(views) == len(_HOLD_CASES)
    want = {
        shas[v.job.job_id]
        for v in views
        if archive_jobs.holds_parts(archive_jobs.effective_state(v, now))
    }
    assert {v.job.job_id: archive_jobs.effective_state(v, now) for v in views} == states
    held = {
        str(r["sha"])
        for r in await ch.query_all(archive_imports.ARCHIVE_HELD_SQL, params={"org": org, "ns": NS})
    }
    assert held == want, sorted(states[j] for j, sha in shas.items() if sha in held ^ want)

    # The sweep: every part is an original nothing else names, written long ago.
    old = datetime.now(UTC) - timedelta(days=2)
    await ch.insert(
        "loom.document_blobs",
        [
            {"org": org, "namespace": NS, "sha256": s, "data": "", "size": 0, "created_at": old}
            for s in shas.values()
        ],
    )
    assert await blobs.needed(org, NS, list(shas.values())) == want
    swept = await blobs.unreferenced(org, NS, 60, 100, after="")
    assert set(swept.shas) == set(shas.values()) - want


async def test_a_namespace_erasure_deletes_its_jobs_and_a_user_erasure_blanks_their_name() -> None:
    from server.core.ch import own_write_reads
    from server.erasure.store import steps_archive_imports as steps
    from server.erasure.store.predicates import label_actors
    from server.knowledge.domain import archive_jobs
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-erasure")
    confirmed = await _job(org, "previewed", expires_at=_now() - timedelta(hours=1))
    await _decide(org, confirmed, "confirm", ago=timedelta(minutes=3))
    # A second version of the same decision: the older one is not merged away yet.
    await _decide(org, confirmed, "confirm", ago=timedelta(minutes=3))
    undo_at = _now() - timedelta(minutes=10)
    undone = await _job(org, "undone", checkpoint=f'{{"undo_of": "{undo_at.isoformat()}"}}')
    await _decide(org, undone, "undo", at=undo_at)
    await _decide(org, undone, "preview", by="human:bob@example.com")

    erased = await steps.blank_by_user(org, [ALICE])
    assert erased >= 2
    now = datetime.now(UTC)
    first = await archive_imports.job(org, NS, SRC, confirmed)
    assert first is not None and first.decisions["confirm"].decided_by == ""
    assert archive_jobs.effective_state(first, now) == "queued"
    second = await archive_imports.job(org, NS, SRC, undone)
    assert second is not None and archive_jobs.effective_state(second, now) == "undone"
    assert second.decisions["undo"].created_at == undo_at
    assert second.decisions["preview"].decided_by == "human:bob@example.com"
    with own_write_reads():
        left = await ch.query_one(
            f"SELECT count() AS n FROM {archive_imports.TABLE} "
            "WHERE org = {org:String} AND decided_by IN {actors:Array(String)}",
            params={"org": org, "actors": label_actors([ALICE])},
        )
    assert left is not None and int(left["n"]) == 0  # no version, merged or not, names her

    await _job(org, "running", ns="other")
    assert await steps.delete_by_namespace(org, NS) > 0
    assert await archive_imports.jobs_of(org, NS, SRC) == []
    assert len(await archive_imports.jobs_of(org, "other", SRC)) == 1

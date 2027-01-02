"""knowledge.ingest_retry: a failed job queued again from its stored upload, under either
job authority, and the failure class a job's end records."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import PreconditionFailedError, ProviderUnavailableError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import (
    KnowledgeIngestRetryInput,
    KnowledgeIngestRetryOutput,
)
from server.knowledge.app import (
    dependency_checks,
    dependency_holds,
    ingest,
    ingest_jobs,
    ingest_run,
)
from server.knowledge.store import ingestions, pg_jobs
from server.settings import settings
from tests.unit.test_knowledge_ingest import SQL, World, _answers, _ingest, _now, _run, _upload
from tests.unit.test_knowledge_ingest import on_pg as on_pg  # the fixture
from tests.unit.test_knowledge_ingest import world as world  # the fixture


def _retry(job_id: str, namespace: str = "ns") -> KnowledgeIngestRetryOutput:
    return asyncio.run(
        ingest.handle_knowledge_ingest_retry(
            KnowledgeIngestRetryInput(org="o", namespace=namespace, ingestion_id=job_id)
        )
    )


def _failed(world: World, monkeypatch: pytest.MonkeyPatch, **over: Any) -> str:
    """A job that failed on a defect of its run, which the patch then takes away."""

    def broken(*a: Any, **k: Any) -> Any:
        raise KeyError("boom")

    with monkeypatch.context() as m:
        m.setattr(ingest_run, "chunk_artifact", broken)
        job_id = _ingest(world, _upload(world), **over)
        assert _run(world, job_id) == "failed"
    return job_id


def test_a_failed_job_runs_again_from_its_stored_upload(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _failed(world, monkeypatch)
    failed = world.job(job_id)
    assert failed is not None and (failed["error_code"], failed["failure_class"]) == (
        "internal",
        "item",
    )
    out = _retry(job_id)
    assert (out.found, out.state, out.retried) == (True, "pending", True)
    assert out.next_attempt_at is not None
    job = world.job(job_id)
    assert job is not None and job["version"] > failed["version"]
    assert (job["state"], job["attempts"], job["error_code"], job["failure_class"]) == (
        "pending",
        0,
        "",
        "",
    )
    # The first writer's authorship and the job's identity stay.
    for kept in ("actor", "source_class", "agent", "user_id", "session_id", "sha256"):
        assert job[kept] == failed[kept], kept
    assert world.name_leases[-1][0] == ingest_jobs.lease_name(job_id)
    assert _run(world, job_id) == "ready" and len(world.documents) == 1


def test_a_retry_queues_a_job_with_the_format_its_run_routes_by(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job an earlier build queued, which stores no route format, is queued again with
    the one its run reads, so the queue leaves it out while that format's route is
    held."""
    job_id = _failed(world, monkeypatch)
    failed = world.job(job_id)
    assert failed is not None
    failed["route_format"] = ""
    _retry(job_id)
    job = world.job(job_id)
    assert job is not None and job["version"] > failed["version"]
    assert job["route_format"] == "sql"


def test_a_second_retry_finds_the_job_pending_and_queues_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _failed(world, monkeypatch)
    _retry(job_id)
    versions = len(world.jobs)
    out = _retry(job_id)
    assert (out.found, out.state, out.retried) == (True, "pending", False)
    assert out.next_attempt_at is not None and len(world.jobs) == versions


def test_a_job_that_did_not_fail_is_answered_as_it_is(world: World) -> None:
    job_id = _ingest(world, _upload(world))
    assert _run(world, job_id) == "ready"
    out = _retry(job_id)
    assert (out.found, out.state, out.retried, out.next_attempt_at) == (
        True,
        "ready",
        False,
        None,
    )


@pytest.mark.parametrize("job_id", ["not-a-uuid", "3f1c2a4e-0000-4000-8000-000000000001"])
def test_an_unknown_id_is_not_found(world: World, job_id: str) -> None:
    assert _retry(job_id) == KnowledgeIngestRetryOutput(found=False)


def test_a_job_of_another_namespace_answers_as_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _failed(world, monkeypatch)
    assert _retry(job_id, namespace="other") == KnowledgeIngestRetryOutput(found=False)
    assert world.job(job_id)["state"] == "failed"  # type: ignore[index]


def _refused(job_id: str) -> str:
    with pytest.raises(PreconditionFailedError) as e:
        _retry(job_id)
    return str(e.value.extra.get("reason"))


def test_a_cancelled_job_is_refused(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _failed(world, monkeypatch)
    world.cancels.append(job_id)
    assert _refused(job_id) == "cancel_requested"
    assert world.job(job_id)["state"] == "failed"  # type: ignore[index]


def test_a_job_whose_upload_is_gone_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _failed(world, monkeypatch)
    world.originals.clear()
    assert _refused(job_id) == "original_gone"


def test_a_job_a_later_write_of_its_document_overtook_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its older file would overwrite the newer revision."""
    job_id = _failed(world, monkeypatch)
    world.jobs[-1]["created_at"] = _now() - timedelta(minutes=5)
    later = _ingest(world, _upload(world, SQL + b"SELECT 2;\n"))
    assert _run(world, later) == "ready"
    assert _refused(job_id) == "superseded"


@pytest.mark.parametrize(
    ("guard", "ends", "revisions"),
    [({}, "ready", [1, 2, 3]), ({"expected_revision": 1}, "failed", [1, 2])],
)
def test_a_job_a_later_write_that_kept_its_documents_text_overtook_runs_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    guard: dict[str, int],
    ends: str,
    revisions: list[int],
) -> None:
    """A failed job whose document's newest row holds an `ingested_at` before the job was
    submitted, at a later revision, runs again: an unguarded job stores its file, a
    guarded one fails on the revision. That is the row a write that keeps the document's
    text and takes a revision stores (a reindex, `loom rechunk`, a save of the same
    text with no new original)."""
    assert _run(world, _ingest(world, _upload(world))) == "ready"
    world.documents[-1]["ingested_at"] = _now() - timedelta(minutes=10)
    job_id = _failed(world, monkeypatch, **guard)
    world.jobs[-1]["created_at"] = _now() - timedelta(minutes=5)
    world.documents.append({**world.documents[-1], "version": time.time_ns(), "revision": 2})
    assert _retry(job_id).retried
    assert _run(world, job_id) == ends
    assert [d["revision"] for d in world.documents] == revisions
    if guard:
        assert world.job(job_id)["error_code"] == "revision_conflict"  # type: ignore[index]


def test_a_job_whose_document_was_deleted_after_it_was_submitted_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its older file would bring back a document its writer deleted."""
    assert _run(world, _ingest(world, _upload(world))) == "ready"
    world.documents[-1]["ingested_at"] = _now() - timedelta(minutes=10)
    job_id = _failed(world, monkeypatch)
    world.jobs[-1]["created_at"] = _now() - timedelta(minutes=5)
    asyncio.run(ingest._require_rerunnable(world.job(job_id)))  # type: ignore[arg-type]
    gone = {**world.documents[-1], "version": time.time_ns(), "superseded_at": _now()}
    world.documents.append(gone)
    assert _refused(job_id) == "superseded"


SHADOW = naming.shadow_of("ns")
# The label set of the labelled write below, and the namespace it read.
SET_ID, READ = 7, "r1"


def _held_by_name(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The document store read as it keys its rows: a row of the shadow is no row of the
    namespace, and each name answers its own newest row."""
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.documents import DocumentRow

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
        rows = [d for d in world.documents if (d["source_uri"], d["namespace"]) == (uri, ns)]
        if not rows:
            return None
        d = max(rows, key=lambda r: r["version"])
        return DocumentRow(**{k: d[k] for k in DocumentRow.model_fields if k in d})

    monkeypatch.setattr(documents_repo, "get_one", get_one)


def _reading(*, label: bool) -> None:
    """A caller that reads the labelled write's set in the shadow, or one that does not."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if label:
            return LabelScope(targets=targets, shadows={SHADOW: (SET_ID,)})
        return LabelScope(targets=targets)

    label_scope.install(loader)


def _labelled_write(world: World, *, moved: datetime, written: datetime) -> None:
    """A write by a reader of `READ`, labelled, which stores the document in the shadow at
    `written` and, at `moved`, left a tombstone under the namespace carrying the label of
    the row it replaced there, which every reader reads."""
    stored = world.documents[-1]
    world.documents.append({**stored, "version": time.time_ns(), "superseded_at": moved})
    world.documents.append(
        {
            **stored,
            "namespace": SHADOW,
            "version": time.time_ns(),
            "ingested_at": written,
            "superseded_at": None,
            "label_set_id": SET_ID,
            "input_namespaces": [READ],
        }
    )


def test_a_document_a_labelled_write_moved_after_the_job_holds_nothing_to_whom_it_hides(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retry judges the document by its row under the namespace alone: the
    tombstone the labelled write left there, newer than the job, would refuse the retry
    as `superseded` to a caller whose labels hide the write, which `knowledge.get` answers
    as an address that holds nothing. Judged by the row the address answers the caller
    by, a reader of the label is refused and the job runs again for anyone else, as for
    an address no write reached."""
    _held_by_name(world, monkeypatch)
    assert _run(world, _ingest(world, _upload(world))) == "ready"
    world.documents[-1]["ingested_at"] = _now() - timedelta(minutes=10)
    job_id = _failed(world, monkeypatch)
    world.jobs[-1]["created_at"] = _now() - timedelta(minutes=5)
    _labelled_write(world, moved=_now(), written=_now())
    _reading(label=True)
    assert _refused(job_id) == "superseded"
    assert world.job(job_id)["state"] == "failed"  # type: ignore[index]
    _reading(label=False)
    out = _retry(job_id)
    assert (out.found, out.state, out.retried) == (True, "pending", True)


def test_a_write_in_the_shadow_after_the_job_is_a_later_write_to_a_reader_of_its_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retry judges the document by its row under the namespace alone: a
    labelled write moved it into the shadow before the job was submitted, and another
    wrote it there after, so the tombstone under the namespace predates the job and the
    job's older file would be queued over the later write that the caller reads."""
    _held_by_name(world, monkeypatch)
    assert _run(world, _ingest(world, _upload(world))) == "ready"
    world.documents[-1]["ingested_at"] = _now() - timedelta(minutes=20)
    _labelled_write(
        world, moved=_now() - timedelta(minutes=10), written=_now() - timedelta(minutes=10)
    )
    job_id = _failed(world, monkeypatch)
    world.jobs[-1]["created_at"] = _now() - timedelta(minutes=5)
    shadow_row = next(d for d in reversed(world.documents) if d["namespace"] == SHADOW)
    world.documents.append({**shadow_row, "version": time.time_ns(), "ingested_at": _now()})
    _reading(label=True)
    assert _refused(job_id) == "superseded"
    _reading(label=False)
    assert _retry(job_id).retried


def test_under_postgres_a_failed_job_is_queued_again_with_a_new_token(
    world: World, monkeypatch: pytest.MonkeyPatch, on_pg: None
) -> None:
    written: list[str] = []

    async def write(sql: str, org: str, ns: str, ingestion_id: str, *rest: Any) -> Any:
        assert sql == pg_jobs._REOPEN
        written.append(ingestion_id)
        job = world.held.get(ingestion_id)
        if job is None or job["row"]["state"] != "failed":
            return None
        job["row"] = pg_jobs._decode(rest[-1])
        job["token"] += 1
        return {"lease_token": job["token"]}

    monkeypatch.setattr(pg_jobs, "_write", write)
    job_id = _failed(world, monkeypatch)
    token = world.held[job_id]["token"]
    out = _retry(job_id)
    assert (out.state, out.retried) == ("pending", True)
    held = world.held[job_id]
    assert held["token"] == token + 1 and held["row"]["attempts"] == 0
    assert world.job(job_id)["state"] == "pending", "the projection follows"  # type: ignore[index]
    assert world.name_leases == [], "Postgres holds the job: no lease by name"
    assert _retry(job_id).retried is False and written == [job_id]
    assert _run(world, job_id) == "ready"


def test_under_postgres_a_job_another_call_queued_meanwhile_is_left(
    world: World, monkeypatch: pytest.MonkeyPatch, on_pg: None
) -> None:
    job_id = _failed(world, monkeypatch)

    async def write(*a: Any) -> Any:
        return None  # the row no longer reads failed

    monkeypatch.setattr(pg_jobs, "_write", write)
    assert not asyncio.run(pg_jobs.reopen(dict(world.held[job_id]["row"], state="pending")))


def test_a_reopen_whose_job_no_longer_reads_failed_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _failed(world, monkeypatch)
    stale = dict(world.job(job_id))  # type: ignore[arg-type]
    assert asyncio.run(ingest_jobs.reopen(stale))
    versions = len(world.jobs)
    assert not asyncio.run(ingest_jobs.reopen(stale)), "read again under the lease"
    assert len(world.jobs) == versions


def test_a_reopen_another_holder_s_lease_blocks_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases

    job_id = _failed(world, monkeypatch)

    async def taken(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(leases, "take", taken)
    versions = len(world.jobs)
    assert not asyncio.run(ingest_jobs.reopen(dict(world.job(job_id))))  # type: ignore[arg-type]
    assert len(world.jobs) == versions


def test_two_retries_of_one_failed_job_at_once_queue_it_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both calls read the job failed before either reopens it. The job's lease lets one
    queue it; the other is refused the lease while the first holds it, writes nothing and
    answers the job as it then is."""
    from server.core import leases

    job_id = _failed(world, monkeypatch)
    held: set[str] = set()
    refused: list[str] = []

    class _Lease:
        def __init__(self, name: str) -> None:
            self.name = name

        async def release(self) -> None:
            held.discard(self.name)

    async def take(name: str, **_: Any) -> _Lease | None:
        if name in held:
            refused.append(name)
            return None
        held.add(name)
        return _Lease(name)

    read = ingestions.get_ingestion

    async def slow_read(*a: Any, **k: Any) -> Any:
        await asyncio.sleep(0)  # the other call runs between a read and what follows it
        return await read(*a, **k)

    checked = ingest._require_rerunnable
    arrived: list[str] = []
    both = asyncio.Event()

    async def check(job: dict[str, Any]) -> None:
        await checked(job)
        arrived.append(job["state"])
        if len(arrived) == 2:
            both.set()
        await both.wait()

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(ingestions, "get_ingestion", slow_read)
    monkeypatch.setattr(ingest, "_require_rerunnable", check)
    versions = len(world.jobs)

    async def both_calls() -> list[KnowledgeIngestRetryOutput]:
        body = KnowledgeIngestRetryInput(org="o", namespace="ns", ingestion_id=job_id)
        return list(
            await asyncio.gather(
                ingest.handle_knowledge_ingest_retry(body),
                ingest.handle_knowledge_ingest_retry(body),
            )
        )

    outs = asyncio.run(both_calls())
    assert arrived == ["failed", "failed"], "both read the job failed"
    assert sorted(o.retried for o in outs) == [False, True]
    assert [(o.found, o.state) for o in outs] == [(True, "pending")] * 2
    assert refused == [ingest_jobs.lease_name(job_id)]
    assert len(world.jobs) == versions + 1, "one reopen written"
    assert world.job(job_id)["attempts"] == 0 and not held  # type: ignore[index]


# ---- the failure class a job's end records -------------------------------------------


@pytest.mark.parametrize("stored", ["absent", "empty"])
def test_a_row_without_a_failure_class_reads_empty_and_ends_as_the_item_s(
    world: World, stored: str
) -> None:
    """A row an older build wrote: a Postgres job row without the key, or a ClickHouse row
    with the column's default. It is written again with '', and a job that spent its
    attempts with no class recorded ends as an item failure."""
    job_id = _ingest(world, _upload(world))
    row = world.job(job_id)
    assert row is not None
    if stored == "absent":
        del row["failure_class"]
    else:
        row["failure_class"] = ""
    assert ingestions.ingestion_row(row)["failure_class"] == ""
    row["attempts"] = settings.knowledge_ingest_max_attempts
    assert _run(world, job_id) == "failed"
    job = world.job(job_id)
    assert job is not None and (job["error_code"], job["failure_class"]) == (
        "retries_exhausted",
        "item",
    )


def test_a_dependency_failure_whose_dependency_answers_is_charged_with_its_class(
    world: World, settings_override: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_override(knowledge_ingest_max_attempts=1)
    _answers(monkeypatch)
    world.fail_embed = ProviderUnavailableError("no answer", provider="p", model="m")
    job_id = _ingest(world, _upload(world))
    assert _run(world, job_id) == "failed"
    job = world.job(job_id)
    assert job is not None and (job["error_code"], job["failure_class"]) == (
        "retries_exhausted",
        "dependency",
    )


def test_a_held_job_waits_out_the_hold_with_no_attempt_spent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(dep: str, **_: Any) -> bool:
        return True

    monkeypatch.setattr(dependency_checks, "down", down)
    world.fail_embed = ProviderUnavailableError("no answer", provider="p", model="m")
    job_id = _ingest(world, _upload(world))
    world.job(job_id)["route_format"] = ""  # type: ignore[index]  # an earlier build's row
    for _ in range(3):
        dependency_holds._reset_for_tests()
        assert _run(world, job_id) == "pending"
    job = world.job(job_id)
    assert job is not None and job["attempts"] == 0
    assert job["route_format"] == "sql", "a run saves the route format it reads"
    assert (job["error_code"], job["failure_class"]) == ("dependency_hold", "dependency")
    held = dependency_holds.held_shared()
    assert held is not None and held.dependency == "embedder"
    world.fail_embed = None
    assert _run(world, job_id) == "ready"
    assert world.job(job_id)["failure_class"] == ""  # type: ignore[index]

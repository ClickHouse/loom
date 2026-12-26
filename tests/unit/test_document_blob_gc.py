"""document_blob_gc: the sweep walks one namespace at a time, reads each in
batches after a sha cursor, deletes with the age guard, counts what the delete
removed, and an idle pass says so; every delete of a pass runs inside the sweep's
journal path."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import governance_journal, object_store, pg
from server.core.governance_journal import GovernanceBypass
from server.knowledge.store import blobs, pg_blobs
from server.knowledge.workers import blob_gc
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.s3_fake import BUCKET, FakeS3


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # orphans: (org, ns) -> shas no live document names; spared: shas the
    # aged delete keeps (restamped by a write in flight).
    state: dict[str, Any] = {"orphans": {}, "spared": set(), "deleted": [], "reads": [], "idle": 0}

    async def namespaces(after: tuple[str, str], limit: int, **_: Any) -> list[tuple[str, str]]:
        return [k for k in sorted(state["orphans"]) if k > after][:limit]

    async def unreferenced(
        org: str, ns: str, min_age_s: int, limit: int, *, after: str = "", **_: Any
    ) -> blobs.Unreferenced:
        assert min_age_s == settings.document_blob_min_age_seconds
        state["reads"].append((org, ns, after))
        found = [s for s in sorted(state["orphans"][(org, ns)]) if s > after][:limit]
        return blobs.Unreferenced(found, found[-1] if len(found) == limit else "")

    async def delete(
        org: str, ns: str, shas: list[str], *, min_age_s: int = 0, **_: Any
    ) -> blobs.Deleted:
        gone = [s for s in shas if s not in state["spared"]]
        state["deleted"].append((org, ns, gone, min_age_s))
        state["orphans"][(org, ns)] -= set(gone)
        return blobs.Deleted(len(gone))

    monkeypatch.setattr(blobs, "namespaces", namespaces)
    monkeypatch.setattr(blobs, "unreferenced", unreferenced)
    monkeypatch.setattr(blobs, "delete", delete)
    monkeypatch.setattr(blob_gc.pass_context, "mark_idle", lambda: state.update(idle=1))
    return state


def test_a_pass_walks_namespaces_and_counts_only_what_was_deleted(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(blob_gc, "_BATCH", 2)
    monkeypatch.setattr(blob_gc, "_NAMESPACES", 1)
    store["orphans"] = {("o", "a"): {"1", "2", "3"}, ("o", "b"): {"4"}}
    store["spared"] = {"2"}  # restamped by an upload between the read and the delete
    out = asyncio.run(blob_gc.run_pass())
    age = settings.document_blob_min_age_seconds
    assert store["deleted"] == [
        ("o", "a", ["1"], age),
        ("o", "a", ["3"], age),
        ("o", "b", ["4"], age),
    ]
    # The cursor moves past the spared row: it is not read again this pass.
    assert store["reads"] == [("o", "a", ""), ("o", "a", "2"), ("o", "b", "")]
    assert out == blob_gc.BlobGcResult(deleted=3, namespaces=2) and store["idle"] == 0


def test_a_pass_with_nothing_to_delete_is_idle(store: dict[str, Any]) -> None:
    store["orphans"] = {("o", "a"): set()}
    assert asyncio.run(blob_gc.run_pass()).deleted == 0
    assert store["deleted"] == [] and store["idle"] == 1


def test_the_sweep_runs_on_its_own_switch_and_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.workers import registry

    monkeypatch.setattr(settings, "document_blob_gc_interval_seconds", 1234)
    meta = registry.worker_meta()["document_blob_gc"]
    assert meta == {
        "enabled": settings.document_blob_gc_enabled,
        "llm_off": False,  # the sweep calls no LLM
        "outside_mode": None,  # it runs in every mode
        "interval_seconds": 1234,
        "idle_interval_seconds": None,  # the sweep has no idle cadence
    }
    monkeypatch.setattr(settings, "document_blob_gc_enabled", False)
    assert registry.worker_meta()["document_blob_gc"]["enabled"] is False
    assert "document_blob_gc" not in {s.name for s in registry.enabled_workers()}


def test_a_kept_row_and_a_refused_object_delete_are_each_the_pass_s_failure(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.object_store import ObjectStoreError

    answers = iter(
        [
            blobs.Deleted(0, kept=1),  # a row naming an object outside the bucket
            blobs.Deleted(1, error=ObjectStoreError("delete failed", operation="delete")),
        ]
    )

    async def delete(*args: Any, **kw: Any) -> blobs.Deleted:
        return next(answers)

    failures: list[str] = []
    monkeypatch.setattr(blobs, "delete", delete)
    monkeypatch.setattr(
        blob_gc.pass_context, "note_failure", lambda e, what="": failures.append(what)
    )
    monkeypatch.setattr(blob_gc, "_BATCH", 1)
    store["orphans"] = {("o", "a"): {"1", "2"}}
    asyncio.run(blob_gc.sweep_namespace("o", "a", settings.document_blob_min_age_seconds))
    assert failures == [
        "document_blob_gc: unreachable objects",
        "document_blob_gc: object delete",
    ]


def test_a_pass_s_bucket_deletes_count_in_the_worker_s_written_rows(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    from types import SimpleNamespace

    from server.workers import status_store

    async def two_objects(min_age_s: int) -> int:
        return 2

    rec = SimpleNamespace(outcome=None)
    monkeypatch.setattr(blob_gc, "_sweep_bucket", two_objects)
    monkeypatch.setattr(blob_gc.settings, "document_s3_bucket", "b")
    monkeypatch.setattr(blob_gc, "record_pass", lambda name: contextlib.nullcontext(rec))
    store["orphans"] = {("o", "a"): {"1"}}
    asyncio.run(blob_gc.run_pass())
    _, _, written = status_store.counts(rec.outcome)
    assert written == 3, rec.outcome  # one original's rows and two bucket objects


def test_a_batch_of_originals_binds_as_one_parameter() -> None:
    """The delete binds a batch's shas in one parameter: it must fit the field."""
    from server.core.ch_params import chunks

    batch = [f"{i:064x}" for i in range(blob_gc._BATCH)]
    assert len(list(chunks(batch))) == 1
    assert blob_gc._BATCH * blob_gc._MAX_BATCHES == 20_000  # the docs' bound per namespace


ORG, NS = "acme", "team"
# The original no document names, the one whose last object the bucket walk deletes and
# the one whose bytes row no catalog row holds.
SWEPT, ORPHAN, UNNAMED = "a" * 64, "b" * 64, "c" * 64


class _Pool:
    """The Postgres pool of a pass, which keeps each statement. The catalog holds SWEPT
    alone, its bytes in ClickHouse."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def fetch(self, sql: str, *_: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        if sql.startswith(f"DELETE FROM {pg_blobs.CATALOG}"):
            return [{"sha256": SWEPT, "location": ""}]
        if sql.startswith(f"SELECT sha256 FROM {pg_blobs.CATALOG}"):  # the walk's candidates
            return [{"sha256": SWEPT}]
        if "WITH RECURSIVE ns" in sql:  # the namespaces holding originals
            return [{"org": ORG, "namespace": NS}]
        return []

    async def fetchval(self, sql: str, *_: Any) -> int:
        self.sent.append(sql)
        return 0

    async def execute(self, sql: str, *_: Any) -> str:
        self.sent.append(sql)
        return "OK"

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Pool]:
        yield self


def _sweep_world(
    authority: str,
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Callable[..., None],
    pooled_guard: Callable[[Any], Any],
) -> tuple[RecordingCH, _Pool, list[str]]:
    """A deployment under `authority` with work for every walk of a pass: an old object of
    ORPHAN that no row names, the bytes row of UNNAMED that no catalog row holds, and
    SWEPT, which no document names. Answers the ClickHouse client, the Postgres pool,
    whose statements the guard is shown, and the failures the pass notes."""
    settings_override(
        document_object_store="s3", document_s3_bucket=BUCKET, document_s3_prefix="loom/originals"
    )
    s3 = FakeS3()
    s3.objects[(BUCKET, object_store.original_prefix(ORG, NS, ORPHAN) + "w")] = (
        b"x",
        datetime.now(UTC),
    )
    s3.age_all(2 * settings.document_blob_min_age_seconds)
    ch = (
        RecordingCH(strict=False)
        .on("AS cutoff_ms", [{"cutoff_ms": 5}])
        .on("SELECT DISTINCT org, namespace FROM", [{"org": ORG, "namespace": NS}])
        .on("GROUP BY sha256", [{"sha": SWEPT}])
        .on("count() AS n", [{"n": 1, "last": (ORG, NS, UNNAMED)}])
        .on("GROUP BY org, namespace, sha256", [{"org": ORG, "namespace": NS, "sha": UNNAMED}])
    )
    pool = pooled_guard(_Pool())
    failures: list[str] = []

    async def no_holds(org: str, names: list[str]) -> set[str]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    for name in ("fetch", "execute", "transaction"):
        monkeypatch.setattr(pg, name, getattr(pool, name))
    monkeypatch.setattr(object_store, "_client", lambda: s3)
    monkeypatch.setattr(blobs, "_default_client", lambda: ch)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", no_holds)
    monkeypatch.setattr(
        blob_gc.pass_context, "note_failure", lambda e, what="": failures.append(f"{what}: {e}")
    )
    return ch, pool, failures


# The deletes a pass sends to each store, in order: the bucket walk's upload records, the
# bytes walk's rows, then the namespace walk's original and its upload records.
_DELETES = {
    "clickhouse": (["loom.blob_uploads", "loom.document_blobs", "loom.blob_uploads"], []),
    "postgres": (
        ["loom.document_blobs", "loom.document_blobs"],
        ["loom.document_uploaders", "loom.document_catalog", "loom.document_uploaders"],
    ),
}
# The table of the namespace walk's first delete, which the guard refuses outside a pass.
_FIRST_REFUSED = {"clickhouse": "loom.document_blobs", "postgres": "pg:loom.document_catalog"}


@pytest.mark.parametrize(
    ("authority", "watched"),
    [
        ("clickhouse", None),
        ("clickhouse", "loom.document_blobs"),
        ("clickhouse", "loom.blob_uploads"),
        ("postgres", None),
        ("postgres", "pg:loom.document_catalog"),
        ("postgres", "loom.document_blobs"),
        ("postgres", "pg:loom.document_uploaders"),
    ],
)
def test_a_pass_deletes_inside_the_sweeps_journal_path(
    authority: str,
    watched: str | None,
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Callable[..., None],
    census_guard: Callable[[Any], None],
    pooled_guard: Callable[[Any], Any],
) -> None:
    """A pass with work for every walk sends each of its deletes and notes no failure
    while the guard refuses a delete outside a journal path that holds its table: over the
    whole census, and over each content table a pass deletes from alone, so that a refused
    delete hides none after it."""
    ch, pool, failures = _sweep_world(authority, monkeypatch, settings_override, pooled_guard)
    census_guard(ch)
    if watched:
        assert watched in governance_journal.census()
        monkeypatch.setattr(governance_journal, "_census", frozenset({watched}))

    result = asyncio.run(blob_gc.run_pass())

    assert failures == []
    in_clickhouse, in_postgres = _DELETES[authority]
    sent = ch.statements("DELETE FROM", kind="execute")
    assert [s.sql.split()[2] for s in sent] == in_clickhouse
    assert [s.split()[2] for s in pool.sent if s.startswith("DELETE FROM")] == in_postgres
    freed = int(authority == "postgres")  # the bytes walk runs under that authority alone
    assert result == blob_gc.BlobGcResult(1, 1, objects=1, bytes_rows=freed)
    # Outside the pass the guard refuses the namespace walk's delete from a watched table.
    refused = f"{watched or _FIRST_REFUSED[authority]} written outside its governed path"
    with pytest.raises(GovernanceBypass, match=re.escape(refused)):
        asyncio.run(blob_gc.sweep_namespace(ORG, NS, settings.document_blob_min_age_seconds))

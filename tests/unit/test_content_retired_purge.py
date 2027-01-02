"""The retired-version purge on content shards (`server/erasure/app/content_retired_purge.py`,
docs/architecture/content-shards.md#the-retired-version-purge), on fakes: what a run stages
and deletes, in which order, what a legal hold keeps, the worker's cadence, and a pass that
reaches its deadline. The real statements are in
tests/integration/test_content_passes_pg.py."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import ch, content_directory
from server.core.content_directory import Entry, ShardRange
from server.core.errors import HoldsUnreadableError
from server.erasure.app import content_masking as cm
from server.erasure.app import content_retired_purge as purge
from server.erasure.store import content_passes as store
from server.erasure.workers import content_retired_purge as worker
from server.knowledge.app import content_holds
from server.knowledge.app.restore import RESTORE_WINDOW
from server.settings import settings
from server.workers import pass_context, supervisor
from server.workers.registry import worker_spec
from tests.unit.clock_fake import ManualClock

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
TEAM = Entry(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 3, 5),),
    state="active",
    generation=1,
    writer_buckets=4,
)
OPS = replace(TEAM, namespace="ops", ns_id=12)
HELD = replace(TEAM, namespace="held", ns_id=13)


class _Holds:
    def __init__(self, held: bool) -> None:
        self.held = held

    def any(self) -> bool:
        return self.held


class _Shard:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.timeouts: dict[str, list[float]] = {}  # each call's statement timeout, by name
        self.entries = [TEAM, OPS, HELD]
        self.holds: dict[str, bool | None] = {"held": True}  # None: unreadable
        self.marks: dict[tuple[int, int, str], store.Mark] = {}
        self.staged = 4
        self.fail_on = ""


@pytest.fixture
def shard(monkeypatch: pytest.MonkeyPatch) -> _Shard:
    s = _Shard()

    async def writer_client(shard_id: int) -> str:
        return f"shard-{shard_id}"

    async def placements(_c: Any, _shard_id: int, **_kw: Any) -> cm.Placements:
        return cm.Placements(list(s.entries), [])

    async def read(entry: Entry) -> _Holds:
        held = s.holds.get(entry.namespace, False)
        if held is None:
            raise HoldsUnreadableError("holds unread")
        return _Holds(held)

    async def now(_c: Any) -> datetime:
        return NOW

    async def marks(_c: Any, passes: Any) -> dict[tuple[int, int, str], store.Mark]:
        return {k: m for k, m in s.marks.items() if k[2] in passes}

    def recorder(name: str, result: Any = None) -> Any:
        async def call(_c: Any, *args: Any, **kw: Any) -> Any:
            if s.fail_on == name:
                raise RuntimeError(f"{name} failed")
            s.calls.append((name, *args, kw) if kw else (name, *args))
            s.timeouts.setdefault(name, []).append(ch.statement_timeout_var.get())
            return result() if callable(result) else result

        return call

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(purge, "placements", placements)
    monkeypatch.setattr(content_holds, "read", read)
    monkeypatch.setattr(store, "now", now)
    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(store, "new_run", lambda: 42)
    monkeypatch.setattr(store, "stage_retired", recorder("stage"))
    monkeypatch.setattr(store, "staged", recorder("staged", lambda: {store.RETIRED: s.staged}))
    monkeypatch.setattr(store, "carry_forward", recorder("carry"))
    monkeypatch.setattr(store, "purge", recorder("purge"))
    monkeypatch.setattr(store, "drop_run", recorder("drop_run"))
    monkeypatch.setattr(store, "write_marks", recorder("write_marks"))
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 3600)
    return s


async def test_a_run_stages_once_deletes_each_table_heads_last_then_advances(
    shard: _Shard,
) -> None:
    """Fails when a held namespace is staged, what a left version needs is not carried
    before the first delete, a table is left out, `heads` goes before the rows a cut run
    finds through it, or a watermark advances before every delete returned."""
    since = NOW - timedelta(days=2)
    shard.marks[(7, 11, store.RETIRED_SUPERSEDED)] = store.Mark(
        7, 11, store.RETIRED_SUPERSEDED, since, False, cm.NO_NONCE, since
    )
    result = purge.Result()
    await purge.purge_shard(5, result)
    names = [c[0] for c in shard.calls]
    tables = [c[1] for c in shard.calls if c[0] == "purge"]
    assert names == [
        "stage",
        "staged",
        "carry",
        *["purge"] * len(tables),
        "drop_run",
        "write_marks",
    ]
    assert ("carry", 42) in shard.calls
    assert tables == list(store.RETIRED_TABLES) and tables[-1] == "heads"
    assert {"segments", "vectors"} <= set(tables)
    [stage] = [c for c in shard.calls if c[0] == "stage"]
    superseded_upto = NOW - timedelta(seconds=3600)
    deleted_upto = NOW - RESTORE_WINDOW - timedelta(days=1)
    assert stage[1] == 42 and stage[3] == {
        "superseded_upto": superseded_upto,
        "deleted_upto": deleted_upto,
    }
    windows = stage[2]
    assert [(w.ns_id, w.superseded_since, w.deleted_since) for w in windows] == [
        (11, since, cm.EPOCH),
        (12, cm.EPOCH, cm.EPOCH),
    ]
    [(_, rows)] = [c for c in shard.calls if c[0] == "write_marks"]
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in rows] == [
        (11, store.RETIRED_SUPERSEDED, superseded_upto),
        (11, store.RETIRED_DELETED, deleted_upto),
        (12, store.RETIRED_SUPERSEDED, superseded_upto),
        (12, store.RETIRED_DELETED, deleted_upto),
    ]
    assert (result.namespaces, result.held, result.staged, result.deletes) == (2, 1, 4, len(tables))


async def test_holds_that_cannot_be_read_keep_the_namespace_whole(shard: _Shard) -> None:
    shard.holds = {"held": None, "ops": True}
    result = purge.Result()
    await purge.purge_shard(5, result)
    [stage] = [c for c in shard.calls if c[0] == "stage"]
    assert [w.ns_id for w in stage[2]] == [11] and result.held == 2


async def test_a_run_with_nothing_past_its_windows_sends_no_delete(shard: _Shard) -> None:
    shard.staged = 0
    await purge.purge_shard(5, purge.Result())
    assert [c[0] for c in shard.calls] == ["stage", "staged", "drop_run", "write_marks"]


async def test_a_shard_with_every_namespace_held_sends_nothing(shard: _Shard) -> None:
    shard.entries = [HELD]
    await purge.purge_shard(5, purge.Result())
    assert shard.calls == []


async def test_a_failed_delete_drops_no_run_and_advances_no_watermark(shard: _Shard) -> None:
    shard.fail_on = "purge"
    with pytest.raises(RuntimeError):
        await purge.purge_shard(5, purge.Result())
    assert [c[0] for c in shard.calls] == ["stage", "staged", "carry"]


def test_the_purge_reads_its_staged_versions_back_and_patches_heads_and_vectors() -> None:
    sql = store.mask_sql("heads", (store.RETIRED,), False, "retired_purge")
    assert sql.startswith("/* content:retired_purge */ DELETE FROM heads WHERE ")
    assert "kind IN {states:Array(String)}" in sql and "_DROPPING" not in sql
    for table in store.RETIRED_TABLES:
        patched = store.mask_settings(table)
        assert (patched.items() >= ch.SHARD_PATCH_DELETE.items()) is (table in store.PATCHED)


def test_the_stage_takes_only_imported_versions_ended_past_their_windows() -> None:
    sql = store._STAGE_RETIRED
    assert "HAVING class = 'imported'" in sql
    assert "newest = 'superseded' AND ended <= {superseded_upto:DateTime64(3)}" in sql
    assert "newest = 'deleted' AND ended <= {deleted_upto:DateTime64(3)}" in sql
    assert f"'{store.RETIRED}'" in sql and "ARRAY JOIN versions AS head" in sql


async def test_a_purge_of_a_table_outside_the_list_is_refused() -> None:
    with pytest.raises(ValueError, match="no content table"):
        await store.purge(Any, "placement", 42)  # type: ignore[arg-type]


async def test_the_worker_purges_once_a_day_and_a_failed_shard_at_each_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cursor = {"value": ""}
    ran: list[Any] = []
    failing = [6]

    async def run(only: Any = None) -> purge.Result:
        ran.append(only)
        return purge.Result(failed=[s for s in failing if only is None or s in only])

    monkeypatch.setattr(purge, "run", run)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", lambda v: cursor.update(value=v))
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 3600)
    await worker.run_pass()
    assert ran == [None]
    await worker.run_pass()
    assert ran == [None, [6]]
    failing.clear()
    await worker.run_pass()
    await worker.run_pass()
    assert ran == [None, [6], [6]]
    left = json.loads(cursor["value"])
    left["started"] -= worker.DAY_S
    cursor["value"] = json.dumps(left)
    await worker.run_pass()
    assert ran == [None, [6], [6], None]
    # The purge off: no pass, whatever is due.
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 0)
    cursor["value"] = ""
    await worker.run_pass()
    assert ran == [None, [6], [6], None]


@pytest.mark.parametrize("pass_seconds", [1500, 2700])
async def test_a_pass_at_the_settings_deadline_leaves_its_shard_to_the_next_look(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, pass_seconds: int
) -> None:
    """`content_retired_purge_pass_seconds` is the deadline the supervisor arms a pass of
    the worker with, and a run gives its staging insert, the read of what it staged and
    each delete what is left of it. Fails when the deadline is another setting's or a
    constant, when a pass a second before it leaves out a statement of a run or gives the
    insert, that read or a delete another timeout than that second, or when a pass at it
    stages, deletes or advances a watermark, or does not keep its shard among the failed
    ones the worker runs at its next look."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(pass_context, "time", clock)
    monkeypatch.setattr(supervisor, "time", clock)
    monkeypatch.setattr(settings, "content_retired_purge_pass_seconds", pass_seconds)

    async def serving_shards() -> list[int]:
        return [5]

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    spec = worker_spec(worker.WORKER)
    assert spec.deadline_seconds() == pass_seconds

    async def look(after_s: int) -> tuple[list[int], list[str]]:
        """A pass whose run starts `after_s` seconds in: the shards its cursor keeps as
        failed, and the statements it sent."""
        shard.calls.clear()
        shard.timeouts.clear()
        ctx = pass_context.begin(worker.WORKER)
        try:
            supervisor._arm_deadline(spec, ctx)
            clock.advance(after_s)
            await worker.run_pass()
            return json.loads(ctx.cursor)["failed"], [c[0] for c in shard.calls]
        finally:
            pass_context.clear()

    tables = len(store.RETIRED_TABLES)
    failed, sent = await look(pass_seconds - 1)
    assert failed == []
    assert sent == ["stage", "staged", "carry", *["purge"] * tables, "drop_run", "write_marks"]
    # The clock stands still through the run: the insert, the read of what it staged, the
    # carry and each delete have the whole second left.
    assert (shard.timeouts["stage"], shard.timeouts["staged"]) == ([1.0], [1.0])
    assert shard.timeouts["carry"] == [1.0]
    assert shard.timeouts["purge"] == [1.0] * tables
    assert await look(pass_seconds) == ([5], [])


async def test_a_restore_starts_the_purge_watermarks_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """A restore brings back heads with their original insert times, below a purge
    watermark that had passed them. Fails when `start_over` leaves the purge's watermarks,
    so a version it had purged that the restore brought back stays past the retention."""
    written: list[dict[str, Any]] = []

    async def write_marks(_c: Any, rows: list[dict[str, Any]]) -> None:
        written.extend(rows)

    monkeypatch.setattr(store, "write_marks", write_marks)
    await cm.start_over(object(), [TEAM])  # type: ignore[arg-type]
    assert {(r["pass"], r["watermark"]) for r in written} == {
        (p, store.utc(cm.EPOCH))
        for p in (
            store.MASKING,
            store.COMPACTION,
            store.EVIDENCE,
            store.RETIRED_SUPERSEDED,
            store.RETIRED_DELETED,
        )
    }

"""The pass records of document sources against a real ClickHouse
(`server.knowledge.store.source_passes`): a native and a worker pass read back whole, the
newest good pass per engine within its window, the documents written in the last hour, a
failed pass such as a lapsed worker turn leaves, a mirrored source's rows, reads that stay
inside their org and namespaces, and the namespace erasure. The rules that decide what a
caller is shown of them are `tests/unit/test_source_passes.py`'s."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

# The columns a pass does not fill, at their defaults.
_DEFAULTS = {"fields_seen": [], "hint_first": 0, "poll_first": 0}
# What `last_good` answers of a pass beside its source, namespace and engine.
_GOOD = ("pass_id", "started_at", "trigger", "full", "listed", "written", "unchanged")
_GOOD += ("retired", "failed", "withheld")


def _utc(value: Any) -> Any:
    """A time as an aware UTC datetime, whatever the driver answered; any other value as
    it is."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value


def _whole(row: dict[str, Any]) -> dict[str, Any]:
    return {key: _utc(value) for key, value in row.items()}


def _good(record: Any) -> dict[str, Any]:
    """The row `last_good` answers for `record`, its newest good pass."""
    return {
        "source_id": record.source_id,
        "namespace": record.namespace,
        "engine": record.engine,
        "last_ended_at": record.ended_at,
        **{key: getattr(record, key) for key in _GOOD},
    }


async def test_passes_read_back_whole_and_answer_the_newest_good_one_and_the_rate() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.erasure.store.steps_ledgers import delete_source_passes_by_namespace
    from server.knowledge.domain.source_passes import PassRecord, copy_records
    from server.knowledge.store import source_passes as store

    ch = get_client()
    set_query_tag("test.source_passes")
    org, other_org = unique_org("source-passes"), unique_org("other-source-passes")
    ns, other_ns, mirror = (f"team-{uuid.uuid4().hex[:6]}" for _ in range(3))
    sid, quiet = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    week = now - timedelta(days=7)
    native = PassRecord(
        org=org,
        namespace=ns,
        source_id=sid,
        home_namespace=ns,
        source_name="docs",
        pass_id=uuid.uuid4().hex,
        actor="worker:knowledge-source-sync",
        engine="native",
        trigger="request",
        full=True,
        complete=True,
        status="ok",
        started_at=now - timedelta(minutes=20),
        ended_at=now - timedelta(minutes=10),
        listed=9,
        written=4,
        unchanged=5,
        retired=1,
        failed=2,
        withheld=3,
    )
    worker = replace(
        native,
        pass_id=f"7.{uuid.uuid4().hex}",
        engine="worker",
        trigger="schedule",
        full=False,
        started_at=now - timedelta(minutes=40),
        ended_at=now - timedelta(minutes=30),
        written=6,
        total_estimate=120,
    )
    older = replace(native, pass_id=uuid.uuid4().hex, ended_at=now - timedelta(hours=3))
    # A worker turn that ran past its bound: recorded failed by the next claim.
    lapsed = replace(
        worker,
        pass_id=f"8.{uuid.uuid4().hex}",
        status="failed",
        ended_at=now - timedelta(minutes=5),
        written=2,
    )
    partial = replace(
        worker, pass_id=f"9.{uuid.uuid4().hex}", status="partial", ended_at=now, written=3
    )
    # A source whose only good pass is older than the window a last good pass is read in.
    stale = replace(native, source_id=quiet, ended_at=now - timedelta(days=8))
    try:
        await ch.connect()
        await store.insert([native, worker, older, lapsed, partial, stale])
        saved = await ch.query_all(
            "SELECT * FROM loom.knowledge_source_passes"
            " WHERE org = {org:String} AND namespace = {ns:String} AND source_id = {sid:String}"
            " ORDER BY ended_at",
            {"org": org, "ns": ns, "sid": sid},
        )
        written = [older, worker, native, lapsed, partial]
        assert [_whole(row) for row in saved] == [
            _whole({**store.pass_row(record), **_DEFAULTS}) for record in written
        ]

        good = await store.last_good(org, [ns], [sid, quiet], week)
        assert [_whole(row) for row in good] == [_good(native), _good(worker)]
        # The rate: every pass of the last hour, a failed or partial one too.
        assert await store.written_since(org, [ns], [sid, quiet], now - timedelta(hours=1)) == {
            (sid, ns): native.written + worker.written + lapsed.written + partial.written
        }
        # Another org, or another namespace of the org, reads none of them.
        assert await store.last_good(other_org, [ns], [sid], week) == []
        assert await store.last_good(org, [other_ns], [sid], week) == []
        assert await store.written_since(other_org, [ns], [sid], week) == {}

        # A mirrored source: its counts under the mirror, its codes and times at home.
        shared = replace(native, source_id=str(uuid.uuid4()), pass_id=uuid.uuid4().hex)
        home, kept = copy_records(shared, mirrored=True, mirror=mirror)
        await store.insert([home, kept])
        (at_home,) = await store.last_good(org, [ns], [shared.source_id], week)
        assert _whole(at_home) == _good(home) and at_home["written"] == 0
        (in_mirror,) = await store.last_good(org, [mirror], [shared.source_id], week)
        assert _whole(in_mirror) == _good(kept) and in_mirror["written"] == native.written

        # The namespace erasure, its mirror in scope, deletes them all, and no other org's.
        await store.insert([replace(native, org=other_org)])
        await delete_source_passes_by_namespace(org, [ns, mirror])
        left = await ch.query_all(
            "SELECT count() AS n FROM loom.knowledge_source_passes WHERE org = {org:String}",
            {"org": org},
        )
        assert left == [{"n": 0}]
        assert len(await store.last_good(other_org, [ns], [sid], week)) == 1
    finally:
        await ch.disconnect()

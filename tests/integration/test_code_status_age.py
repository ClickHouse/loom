"""`code.index_status` answers from a status at most `code_status_ttl_s` old, on
ClickHouse: the first call made a TTL after a head moved reads the head as stored, and
the `status_snapshot` row a computation publishes carries the date of its status."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.clock_fake import ManualClock


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[ManualClock]:
    """The clock a status is dated on and its cache expires on, with code intelligence on
    and no status kept."""
    from server.code.app import index_status
    from server.core import ttl_cache
    from server.settings import settings

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    index_status.reset_repo_status_cache()
    yield clock
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_the_first_status_call_past_the_ttl_reads_the_head_as_stored(
    ch_client: Any, clock: ManualClock
) -> None:
    """A head written while a status is kept shows on the first call past the TTL: that
    call computes the status from the stored rows, and is not answered the one kept
    before the write. Inside the TTL the kept status answers."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app import index_status
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    org, ns = unique_org("status-age"), "code-status-age"
    repo = CodeRepo()
    ask = CodeIndexStatusInput(org=org, namespace=ns)
    indexed, moved = "a" * 40, "b" * 40

    await repo.set_state(org, ns, "git_head", indexed)
    assert (await index_status.handle_code_index_status(ask)).git_head == indexed
    await repo.set_state(org, ns, "git_head", moved)
    clock.advance(settings.code_status_ttl_s - 1)
    assert (await index_status.handle_code_index_status(ask)).git_head == indexed
    clock.advance(1)
    assert (await index_status.handle_code_index_status(ask)).git_head == moved


async def _published_row(repo: Any, org: str, ns: str) -> Any:
    """The namespace's `status_snapshot` row, once the publish a computation deferred has
    landed."""
    from server.code.app.index_status import STATUS_SNAPSHOT_KEY

    for _ in range(200):
        row = (await repo.all_state(org, ns)).get(STATUS_SNAPSHOT_KEY)
        if row is not None:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("no status_snapshot row was published")


@pytest.mark.asyncio
async def test_the_published_status_row_is_dated_at_the_start_of_its_computation(
    ch_client: Any, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `status_snapshot` row a computation publishes, read back from ClickHouse, is
    dated when the computation began, not when it ended: one that took 20 s leaves a row
    20 s old, so another process's listing serves it for what is left of the TTL and
    refuses it under a TTL shorter than those 20 s. Its value is the listing-grade
    status that computation built."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app import index_status
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.settings import settings

    took = timedelta(seconds=20)
    built: list[Any] = []
    compute = index_status._repo_status

    async def _slow(cfg: Any, **read: Any) -> Any:
        st = await compute(cfg, **read)
        clock.advance(took.total_seconds())  # the time its reads took
        built.append(st)
        return st

    monkeypatch.setattr(index_status, "_repo_status", _slow)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    await get_client().connect()
    org, ns = unique_org("status-row"), "code-status-row"
    repo = CodeRepo()
    head = "a" * 40
    await repo.set_state(org, ns, "git_head", head)

    began = datetime.now(UTC)
    await index_status.handle_code_index_status(CodeIndexStatusInput(org=org, namespace=ns))
    row = await _published_row(repo, org, ns)
    ended = datetime.now(UTC)

    assert row["value"] == index_status.slim_status_snapshot_json(built[0])
    assert row["detail"] == "status snapshot shared across processes"
    at = row["updated_at"]
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    # The column holds whole seconds, so the row reads up to a second off its date.
    second = timedelta(seconds=1)
    assert began - took - second <= at <= ended - took + second
    state = {index_status.STATUS_SNAPSHOT_KEY: row}
    monkeypatch.setattr(settings, "code_status_ttl_s", 3600.0)
    served = index_status.published_status_snapshot(state)
    assert served is not None and served.git_head == head
    monkeypatch.setattr(settings, "code_status_ttl_s", 15.0)
    assert index_status.published_status_snapshot(state) is None

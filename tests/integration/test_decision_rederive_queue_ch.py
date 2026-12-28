"""A decision whose remaining sources are stating a version again, on the real schema: while
its `loom.decision_rederivations` row is pending it leaves the review queue's default view,
every `kind` filter and the `discussion_decision` count, is listed under its `memory_key`
with every review action refused `rederiving`, is served so by `memory.get_by_id`, and its
review answers 409; once the row is `done` it is back in each. The worker's reads of the
table: the removal's cap counts the versions it queued, never one it purged unqueued, and a
pass reads the rows past their deadline and the rows due for a try apart.

A defect these fail on: a queue view or count that lists the decision while no action can
run on it, a `memory_key` view that offers an action the review then refuses, a count that
lets the removal's unqueued purges use up its cap, or a due read that serves a late row as
a try or misses a due one.

Decisions, edges and rows are written and read in-process with every fleet mark open.
Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from server.core.errors import PreconditionFailedError
from server.memory.domain import decision_rederive as rd
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey
from server.memory.domain.review_copy import ERROR_COPY
from server.memory.domain.review_state import REDERIVING
from server.memory.store import decision_rederivations as store
from server.memory.store.decision_rederivations import Rederivation
from server.memory.store.records import active_decision_records
from tests.integration import _reviews as rv
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "rederiving"
ROWS = 10_000  # every row the other tests' orgs leave pending fits in a read


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> str:
    from server.core.ch import get_client
    from server.memory.app import decision_gates

    async def ready() -> bool:
        return True

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    rv.open_fleet(monkeypatch)
    monkeypatch.setattr(decision_gates, "rederive_ready", ready)
    return unique_org("rederive-queue")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _key(memory_key: str) -> MemoryKey:
    return (NS, EXTRACTOR_AGENT, "-", "-", memory_key)


def _row(memory_key: str, record_id: str, **over: object) -> Rederivation:
    base: dict[str, object] = {
        "key": _key(memory_key),
        "record_id": record_id,
        "removal_id": "rm-queue",
        "cause": "retention",
        "due_at": _now() + timedelta(hours=24),
        "sources": ((NS, "ticket/ops-7"),),
        "state": rd.PENDING,
        "released": True,
        "next_at": _now(),
    }
    return Rederivation(**{**base, **over})  # type: ignore[arg-type]


async def _active(org: str, memory_key: str) -> str:
    (record,) = [
        r
        for r in await active_decision_records(org, NS, [memory_key])
        if r.identity == (EXTRACTOR_AGENT, "-", "-")
    ]
    return record.record_id


async def test_a_decision_being_stated_again_leaves_the_queue_but_its_key(org: str) -> None:
    """Fails when the default view, a kind filter or the worklist count lists the decision
    while its row is pending, when its `memory_key` view or its read by id offers an
    action, when a review of it is not refused 409 `rederiving`, or when it does not come
    back to each once the row is `done`."""
    key, mid = await rv.mined(org, NS, "chat", said=_now() - timedelta(days=1))
    _other_key, other = await rv.mined(org, NS, "meeting", said=_now() - timedelta(days=1))
    rows, counts = await rv.queue(org, NS)
    assert sorted(rv.ids(rows)) == sorted([mid, other]) and counts["total"] == 2
    pending = _row(key, await _active(org, key))
    await store.write(org, [pending])

    rows, counts = await rv.queue(org, NS)
    assert rv.ids(rows) == [other] and counts["total"] == 1
    listed, counted = await rv.queue(org, NS, kind="unconfirmed")
    assert rv.ids(listed) == [other] and counted["total"] == 1
    badge, _entries = await rv.worklist(org, NS, "discussion_decision")
    assert badge.total == 1

    (row,), counted = await rv.queue(org, NS, memory_key=key)
    assert row.memory_id == mid and counted["total"] == 1
    assert row.review_actions == [] and row.review_refusals
    assert set(row.review_refusals.values()) == {REDERIVING}, row.review_refusals
    assert set(row.review_refusal_text.values()) == {ERROR_COPY[REDERIVING]}
    seen = await rv.by_id(org, NS, mid)
    assert seen.rederiving is True and seen.review_actions == []
    assert set(seen.review_refusals.values()) == {REDERIVING}
    with pytest.raises(PreconditionFailedError) as refused:
        await rv.review(org, NS, mid, "confirm")
    assert refused.value.to_detail()["reason"] == REDERIVING

    await store.write(org, [pending.moved(state=rd.DONE)])
    rows, counts = await rv.queue(org, NS)
    assert sorted(rv.ids(rows)) == sorted([mid, other]) and counts["total"] == 2
    badge, _entries = await rv.worklist(org, NS, "discussion_decision")
    assert badge.total == 2
    (row,), _counted = await rv.queue(org, NS, memory_key=key)
    assert "confirm" in row.review_actions and REDERIVING not in row.review_refusals.values()
    assert not (await rv.by_id(org, NS, mid)).rederiving


async def test_the_cap_counts_queued_versions_and_a_pass_reads_late_and_due_rows_apart(
    org: str,
) -> None:
    """Fails when the removal's count takes a version purged unqueued (for want of a
    notice or past the cap), when the late read serves a row whose deadline did not pass,
    or when the due read serves a late row, a row whose next try did not come, one held
    for its removal's purge, or an ended one."""
    now = _now()
    past, later = now - timedelta(minutes=5), now + timedelta(hours=1)
    rows = [
        _row("k-due", "v1", next_at=past),
        _row("k-waiting", "v1", next_at=later),
        _row("k-held", "v1", next_at=past, released=False),
        _row("k-late", "v1", next_at=later, due_at=past),
        _row("k-done", "v1", state=rd.DONE, next_at=past),
        _row("k-expired", "v1", state=rd.PURGED, reason=rd.PROVIDER, due_at=past),
        _row("k-notice", "v1", state=rd.PURGED, reason=rd.NOTICE),
        _row("k-capped", "v1", state=rd.PURGED, reason=rd.REMOVAL_CAP),
    ]
    await store.write(org, rows)
    assert await store.removal_count(org, "rm-queue") == 6

    def mine(found: list[tuple[str, Rederivation]]) -> list[str]:
        return sorted(r.key[4] for o, r in found if o == org)

    assert mine(await store.late(now, ROWS)) == ["k-late"]
    assert mine(await store.due(now, ROWS)) == ["k-due"]
    assert mine(await store.due(now, ROWS, refused=[org])) == []

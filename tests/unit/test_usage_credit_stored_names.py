"""Every writer of a usage credit records it under the name the credited row is stored in.

A person's kept version stored under the identity of the shared row keeps the shared row's
memory id, in the namespace's derived shadow, beside the shared row in the namespace. A
credit recorded under the namespace's name is the shared row's, so a writer that records a
kept version's credit there gives it to every reader of the shared row. Each writer here
records the kept version's credit under the shadow; the ledger row is read back whole, and
a search counts the credit on its person's hit alone. Every read counts a credit for the
row of its id stored under the name it was recorded under, and for no other. A label under
either name is cancelled under its own name. The statements run on clickhouse-local."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, leases
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_temporal import MemoryOutcomeInput
from server.memory.app import bulk_set, ops, proposals_ops, run_feedback
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.search import payload
from server.memory.store import proposals as proposals_repo
from server.memory.store import usage
from server.memory.store.rows import MemoryRow
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view
from tests.unit.test_search_requested_versions import (
    KEPT_SET,
    NS,
    ORG,
    SHADOW,
    SHARED_SET,
    _memory_row,
)
from tests.unit.test_search_usage_copies import KEPT, KEPT_COPY, OTHER, REMOVAL, SHARED, X, Y

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

NOW = datetime(2026, 3, 1, 12, 0, 0)
ACTOR = "user:pat"
# Every column of a ledger row, as it is read back.
_LEDGER = """
    SELECT toString(memory_id) AS memory_id, org, namespace, event_type, event_count, agent,
           consumer, run_id, actor, ts, credited_at
    FROM loom.memory_usage_events
    ORDER BY namespace, event_type, event_count
"""


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


PERSON = LabelScope(
    targets=(NS,),
    org=ORG,
    unheld={NS: (REMOVAL,)},
    shadows={SHADOW: (KEPT_SET,)},
    kept={SHADOW: frozenset({KEPT_SET})},
)
READER = LabelScope(targets=(NS,), org=ORG, shadows={SHADOW: (SHARED_SET,)})


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KeptCH]:
    """The shared row and the person's kept version of it, an empty ledger, and the
    person's label scope; every usage event is stamped `NOW`."""
    monkeypatch.setattr(leases, "_client", lambda ch: FakeLockTable())
    monkeypatch.setattr(usage, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_USAGE_BUFFER", [])
    _scoped(monkeypatch, PERSON)
    db = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_usage_events"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
        ddl("memory_folds"),
    )
    db.create(SHARED, KEPT_COPY)
    yield db


async def _ledger(db: KeptCH) -> list[dict[str, Any]]:
    """Every ledger row once the buffered events are flushed."""
    await usage._flush_once(db, background=False)
    return await db.query_all(_LEDGER)


def _credit(event_type: str, count: int, **kw: Any) -> dict[str, Any]:
    """A ledger row of the kept version, recorded under the shadow at `NOW`."""
    return {
        "memory_id": X,
        "org": ORG,
        "namespace": SHADOW,
        "event_type": event_type,
        "event_count": count,
        "agent": "",
        "consumer": "",
        "run_id": "",
        "actor": "",
        "ts": NOW,
        "credited_at": NOW,
    } | kw


def _kept_row() -> MemoryRow:
    """The kept version as a read of it by id answers its person."""
    return MemoryRow(
        memory_id=X,
        org=ORG,
        namespace=SHADOW,
        agent="bot",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="kept",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=NOW,
        expires_at=None,
        input_namespaces=list(KEPT),
        label_set_id=KEPT_SET,
    )


async def _counts(db: KeptCH, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, stored: str):
    """The usage counters a search under `scope` serves on its hit of the row at `k`
    stored under `stored`."""
    _scoped(monkeypatch, scope)
    monkeypatch.setattr(payload, "get_client", lambda: db)
    hit = SimpleNamespace(
        source="fact", memory_key="k", governed=None, namespace=NS, row_namespace=stored
    )
    asked = SimpleNamespace(
        include_usage=True,
        org=ORG,
        namespace=NS,
        scope="namespace",
        agent="",
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
    )
    await payload._fill_hit_usage([hit], asked)
    return {name: getattr(hit, name) for name in ("used_count", "harm_count", "evidence_count")}


async def test_memory_outcome_records_a_kept_versions_credit_under_the_shadow(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.outcome records the credit under the namespace's name: the shared
    row's hit, which another reader is served, counts the person's report on their own
    version."""

    async def by_id(*_a: Any, **_k: Any) -> MemoryRow:
        return _kept_row()

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    monkeypatch.setattr(ops, "label_actor", lambda: ACTOR)
    out = await ops.handle_memory_outcome(
        MemoryOutcomeInput(org=ORG, namespace=NS, memory_id=X, outcome="used", weight=2)
    )
    assert out.recorded
    await usage._flush_once(kept, background=False)
    assert await _counts(kept, monkeypatch, READER, NS) == {
        "used_count": 0,
        "harm_count": 0,
        "evidence_count": 1,
    }
    assert await _counts(kept, monkeypatch, PERSON, SHADOW) == {
        "used_count": 2,
        "harm_count": 0,
        "evidence_count": 1,
    }
    assert await _ledger(kept) == [_credit("used", 2, actor=ACTOR)]


async def test_run_complete_records_a_kept_versions_labels_under_the_shadow(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when run.complete records its labels under the namespace's name: the shared
    row's hit counts the use and the evidence of the person's run, and a report sent again
    reads none of them, so it labels the memory twice."""
    monkeypatch.setattr(run_feedback, "label_actor", lambda: ACTOR)
    run = run_feedback.ReportRun(
        org=ORG,
        namespace=NS,
        run_id="r1",
        agent="bot",
        outcome="positive",
        weight=1,
        scope=WHOLE_NAMESPACE,
        used_keys=set(),
        misled_keys=set(),
        likely_keys=set(),
    )
    counts = await run_feedback.record_report(
        run, used=["k"], misled=[], likely_used=[], room=10, ch=kept
    )
    assert (counts.used, counts.evidence) == (1, 1)
    await usage._flush_once(kept, background=False)
    assert await _counts(kept, monkeypatch, READER, NS) == {
        "used_count": 0,
        "harm_count": 0,
        "evidence_count": 1,
    }
    _scoped(monkeypatch, PERSON)
    labels = [
        _credit("evidence", 1, agent="bot", run_id="r1", actor=ACTOR),
        _credit("used", 1, agent="bot", run_id="r1", actor=ACTOR),
    ]
    assert await _ledger(kept) == labels
    again = await run_feedback.record_report(
        run, used=["k"], misled=[], likely_used=[], room=10, ch=kept
    )
    assert (again.used, again.evidence) == (0, 0)
    assert await _ledger(kept) == labels
    assert await _counts(kept, monkeypatch, PERSON, SHADOW) == {
        "used_count": 1,
        "harm_count": 0,
        "evidence_count": 2,
    }


async def test_a_batchs_merge_and_restatement_each_reinforce_the_row_they_name(
    kept: KeptCH,
) -> None:
    """One memory.bulk_set batch of an import merges into the shared row and restates the
    person's kept version, which keeps the shared row's id: each takes one evidence event
    under the name its row is stored in, and the batch sent again takes none, answered
    from the buffer and then from the table. Fails when the batch looks up a row's name by
    its id alone: one name wins, and the second event or the second batch's check names
    the wrong row."""
    batch = MemoryBulkSetInput(
        org=ORG,
        namespace=NS,
        agent="okf-import",
        entries=[{"memory_key": "k", "value": "v", "source_trace": "okf:concepts/k.md"}],
    )
    for flushed in (False, True, True):
        state, plan = _BulkWriteState(), BulkVerdictPlan()
        plan.reinforced, state.restated = [(NS, X)], [(SHADOW, X)]
        await bulk_set._bulk_settle_verdicts(kept, batch, state, plan)
        if flushed:
            await usage._flush_once(kept, background=False)
    assert await _ledger(kept) == [
        _credit("evidence", 1, namespace=NS, agent="okf-import"),
        _credit("evidence", 1, agent="okf-import"),
    ]


async def _label(db: KeptCH, namespace: str, event_type: str, count: int) -> None:
    await db.insert(
        "loom.memory_usage_events",
        [_credit(event_type, count, namespace=namespace, run_id="r1", actor=ACTOR)],
    )


async def test_a_retraction_cancels_each_label_under_the_name_it_was_recorded_under(
    kept: KeptCH,
) -> None:
    """A run's label of the kept version, under the shadow, and one an earlier build
    recorded under the namespace's name: each compensation goes under its label's name, so
    the totals of both names come back to zero, and the answer counts one memory. Fails
    when the retraction reads the namespace's name alone, or counts a memory once a
    name."""
    await _label(kept, SHADOW, "used", 2)
    await _label(kept, NS, "harm", 1)
    assert await run_feedback.run_has_labels(ORG, NS, "r1", ch=kept)
    done = await run_feedback.retract_credit(
        ORG, NS, run_id="r1", ts_from=NOW, dry_run=False, limit=10, ch=kept
    )
    # One memory, with labels under both names.
    assert (done.used, done.harm, done.memories) == (1, 1, 1)
    cancelled = await kept.query_all(
        "SELECT namespace, event_type, sum(event_count) AS net, count() AS n "
        "FROM loom.memory_usage_events GROUP BY namespace, event_type ORDER BY namespace"
    )
    assert cancelled == [
        {"namespace": NS, "event_type": "harm", "net": 0, "n": 2},
        {"namespace": SHADOW, "event_type": "used", "net": 0, "n": 2},
    ]


async def test_a_report_an_earlier_build_labelled_for_a_kept_version_is_not_labelled_again(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that recorded every label under the namespace's name labelled the person's
    report on their kept version there. The same report sent again labels nothing: the
    check reads a kept version's labels under its target's name too. Fails when it reads
    the shadow alone: the kept version is labelled a second time, and the shared row's
    readers and its person each count one report."""
    monkeypatch.setattr(run_feedback, "label_actor", lambda: ACTOR)
    earlier = [
        _credit("evidence", 1, namespace=NS, agent="bot", run_id="r1", actor=ACTOR),
        _credit("used", 1, namespace=NS, agent="bot", run_id="r1", actor=ACTOR),
    ]
    await kept.insert("loom.memory_usage_events", earlier)
    run = run_feedback.ReportRun(
        org=ORG,
        namespace=NS,
        run_id="r1",
        agent="bot",
        outcome="positive",
        weight=1,
        scope=WHOLE_NAMESPACE,
        used_keys=set(),
        misled_keys=set(),
        likely_keys=set(),
    )
    again = await run_feedback.record_report(
        run, used=["k"], misled=[], likely_used=[], room=10, ch=kept
    )
    assert (again.used, again.evidence) == (0, 0)
    assert await _ledger(kept) == earlier


async def test_a_credit_under_the_namespaces_name_counts_for_no_row_of_its_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace's row carries a removal the reader does not hold; a labelled row of
    the shadow that is no kept version holds its id, and the reader reads that one. The
    shared row's credits, under the namespace's name, are its own: no read the reader sends
    counts them for the labelled row, and the shared row's totals hold them. Fails while a
    read counts a credit under a target's name for a shadow row of its id: the labelled row
    shows the shared row's use, harm and rejections."""
    monkeypatch.setattr(usage, "naive_utc_now", lambda: NOW)
    reader = LabelScope(
        targets=(NS,), org=ORG, unheld={NS: (REMOVAL,)}, shadows={SHADOW: (SHARED_SET,)}
    )
    db = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_usage_events"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
        ddl("memory_folds"),
        ddl("memory_served_daily"),
    )
    db.create(SHARED, _memory_row(SHADOW, "-", X, SHARED_SET, "d" * 64, "labelled"))
    await db.insert(
        "loom.memory_usage_events",
        [
            _credit("used", 3, namespace=NS),
            _credit("harm", 1, namespace=NS),
            _credit("evidence", 2, namespace=NS),
            _credit("rejection", 4, namespace=NS),
        ],
    )
    assert await memory_repo.usage_totals_of_rows(ORG, [(SHADOW, X)], ch=db) == {}
    assert await usage.usage_totals_of(ORG, [(SHADOW, X)], ch=db) == {}
    assert await usage.rejection_count(ORG, SHADOW, X, ch=db) == 0
    assert await _counts(db, monkeypatch, reader, SHADOW) == {
        "used_count": 0,
        "harm_count": 0,
        "evidence_count": 1,
    }
    assert await _health_used(db, monkeypatch, reader) == {X: (0, 0)}
    assert await _owner_used(db, monkeypatch, reader) == {}
    assert await usage.usage_totals_of(ORG, [(NS, X)], ch=db) == {(NS, X): (3, 1, 2)}
    assert await usage.rejection_count(ORG, NS, X, ch=db) == 4


async def test_memory_proposals_reads_each_located_rows_usage_under_its_stored_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.proposals locates the pending rows of the namespace and its shadow
    (`proposals.locate_pending`) and reads each one's usage by the name it is stored in.
    Fails when a located row names no namespace: the person's kept version would be read
    under the namespace's name and show the shared row's credits."""
    db = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_usage_events"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
    )
    proposed: dict[str, Any] = {"status": "proposed"}
    db.create(
        _memory_row(NS, "-", X, 0, "a" * 64, "shared", removed=(REMOVAL,), **proposed),
        _memory_row(SHADOW, "-", X, KEPT_SET, "b" * 64, "kept", entries=KEPT, **proposed),
        _memory_row(SHADOW, "-", Y, SHARED_SET, "c" * 64, "other", key="k2", **proposed),
    )
    await db.insert(
        "loom.memory_usage_events",
        [
            _credit("used", 1, namespace=NS),
            _credit("used", 4),
            _credit("harm", 2),
            _credit("harm", 3, memory_id=Y),
        ],
    )

    async def listed(scope: LabelScope) -> dict[tuple[str, str], Any]:
        _scoped(monkeypatch, scope)
        located = await proposals_repo.locate_pending(
            db, ORG, NS, prefix="", tags=[], keys=[], scope=WHOLE_NAMESPACE, cap=10
        )
        counts = await proposals_ops._usage_counts(db, ORG, NS, located) or {}
        stored = [(proposals_ops._stored_id(r), str(r["memory_key"])) for r in located]
        return {(ns, key): counts.get((ns, mid)) for (ns, mid), key in stored}

    assert await listed(PERSON) == {(SHADOW, "k"): (4, 2, 0)}
    assert await listed(READER) == {(NS, "k"): (1, 0, 0), (SHADOW, "k2"): (0, 3, 0)}


async def _health_used(db: KeptCH, monkeypatch: pytest.MonkeyPatch, scope: LabelScope):
    """memory.health's used and harm counts of each live row `scope` reads, by memory id."""
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app import health

    _scoped(monkeypatch, scope)
    monkeypatch.setattr(health, "get_client", lambda: db)
    rows = await health._live_rows(MemoryHealthInput(org=ORG, namespace=NS), NOW.date())
    return {str(r["memory_id"]): (int(r["used_count"]), int(r["harm_count"])) for r in rows}


async def _owner_used(db: KeptCH, monkeypatch: pytest.MonkeyPatch, scope: LabelScope):
    """The owner report's used and harm counts of the rows `scope` reads, by namespace."""
    from server.auth.context import labelled_scope
    from server.memory.app import owner_report

    _scoped(monkeypatch, scope)
    filtered = await labelled_scope(ORG, [NS])
    (_, _, (sql, params)), _ = owner_report.build_queries(
        org=ORG, user_id="-", scope=filtered, since_hours=24, limit=10
    )
    return {
        str(r["namespace"]): (int(r["used"]), int(r["harm"]))
        for r in await db.query_all(sql, params)
    }


async def test_health_and_the_owner_report_count_each_credit_for_the_row_it_names(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.health and the owner report match a row's totals by its stored name and id.
    The person's use of their kept version, under the shadow, counts on that row alone; a
    use under the namespace's name counts for the shared row and not for the kept version,
    which the person reads in place of the shared row here; a harm of `OTHER`'s id under
    the namespace's name counts for no row. Fails while either reader counts a credit
    under a target's name for a shadow row of its id."""
    kept.create(ddl("memory_served_daily"), OTHER)
    await kept.insert(
        "loom.memory_usage_events",
        [
            _credit("used", 2),
            _credit("used", 3, namespace=NS),
            _credit("used", 1, memory_id=Y),
            _credit("harm", 1, namespace=NS, memory_id=Y),
        ],
    )
    assert await _health_used(kept, monkeypatch, PERSON) == {X: (2, 0)}
    assert await _health_used(kept, monkeypatch, READER) == {X: (3, 0), Y: (1, 0)}
    assert await _owner_used(kept, monkeypatch, PERSON) == {SHADOW: (2, 0)}
    assert await _owner_used(kept, monkeypatch, READER) == {NS: (3, 0), SHADOW: (1, 0)}

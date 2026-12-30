"""Every writer of a usage credit records it under the name the credited row is stored in.

A person's kept version stored under the identity of the shared row keeps the shared row's
memory id, in the namespace's derived shadow, beside the shared row in the namespace. A
credit recorded under the namespace's name is the shared row's, so a writer that records a
kept version's credit there gives it to every reader of the shared row. Each writer here
records the kept version's credit under the shadow; the ledger row is read back whole, and
a search counts the credit on its person's hit alone. A label under either name is
cancelled under its own name, and what an earlier build recorded under the namespace's
name still counts for a labelled row that is no kept version (`usage_counters.credit_owners`).
The statements run on clickhouse-local."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, leases, usage_counters
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_temporal import MemoryOutcomeInput
from server.memory.app import bulk_set, conflicts, ops, pipeline, run_feedback
from server.memory.app.search import payload
from server.memory.store import usage
from server.memory.store.rows import MemoryRow
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view
from tests.unit.test_search_requested_versions import KEPT_SET, NS, ORG, SHADOW, SHARED_SET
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
        ddl("memory_reinforcement"),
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
        include_usage=True, org=ORG, namespace=NS, user_id=None, session_id=None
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


async def test_each_evidence_bump_is_recorded_under_the_name_its_row_is_stored_in(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge into a peer (memory.set and memory.bulk_set), a byte-identical restatement
    and a capture's dropped restatement each name the row they reinforce, a kept version
    of the shadow here. Fails when one records its event under the writer's namespace."""

    async def policy(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(conflict_policy=conflicts.DEFAULT_CONFLICT_POLICY)

    monkeypatch.setattr("server.memory.app.namespace_types.get_type_config", policy)
    writer = SimpleNamespace(
        org=ORG, namespace=NS, agent="bot", memory_type="semantic", source_trace=""
    )
    await conflicts.auto_reinforce_peer(writer, X, peer_namespace=SHADOW, ch=kept)
    await bulk_set._record_evidence(writer, {X: SHADOW}, [X], "restatement reinforcement")
    await pipeline._reinforce_restated(writer, [X], {X: SHADOW})
    assert await _ledger(kept) == [_credit("evidence", 1, agent="bot")] * 3
    assert await _counts(kept, monkeypatch, READER, NS) == {
        "used_count": 0,
        "harm_count": 0,
        "evidence_count": 1,
    }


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
    the totals of both names come back to zero. Fails when the retraction reads the
    namespace's name alone."""
    await _label(kept, SHADOW, "used", 2)
    await _label(kept, NS, "harm", 1)
    assert await run_feedback.run_has_labels(ORG, NS, "r1", ch=kept)
    done = await run_feedback.retract_credit(
        ORG, NS, run_id="r1", ts_from=NOW, dry_run=False, limit=10, ch=kept
    )
    assert (done.used, done.harm, done.memories) == (1, 1, 2)
    cancelled = await kept.query_all(
        "SELECT namespace, event_type, sum(event_count) AS net, count() AS n "
        "FROM loom.memory_usage_events GROUP BY namespace, event_type ORDER BY namespace"
    )
    assert cancelled == [
        {"namespace": NS, "event_type": "harm", "net": 0, "n": 2},
        {"namespace": SHADOW, "event_type": "used", "net": 0, "n": 2},
    ]


async def test_an_earlier_builds_credit_counts_for_a_labelled_row_but_no_kept_version(
    kept: KeptCH,
) -> None:
    """The rule every per-row read takes: a credit under the namespace's name counts for a
    row of the shadow of its id, unless that row is a kept version, whose id is the shared
    row's."""
    other = "00000000-0000-0000-0000-0000000000e5"
    await kept.insert(
        "loom.memory_usage_events",
        [
            _credit("evidence", 3, namespace=NS),
            _credit("evidence", 2, namespace=NS, memory_id=other),
            _credit("evidence", 1, namespace=SHADOW, memory_id=other),
        ],
    )
    totals = await memory_repo.usage_totals_of_rows(
        ORG, [(SHADOW, X, True), (SHADOW, other, False)], ch=kept
    )
    assert {k: v["evidence_count"] for k, v in totals.items()} == {(SHADOW, other): 3}
    shared = await memory_repo.usage_totals_of_rows(ORG, [(NS, X, False)], ch=kept)
    assert shared[(NS, X)]["evidence_count"] == 3
    assert usage_counters.row_credit_names(SHADOW, kept=True) == [SHADOW]
    assert usage_counters.row_credit_names(SHADOW, kept=False) == [SHADOW, NS]
    held = await usage.evidence_recorded_by(ORG, [(SHADOW, other), (NS, X)], "", ch=kept)
    assert held == {(SHADOW, other), (NS, X)}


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
    """memory.health and the owner report take the rule as SQL. The person's use of their
    kept version, under the shadow, counts on that row alone; an earlier build's use under
    the namespace's name counts for the shared row and not for the kept version, which the
    person reads in place of the shared row here; an earlier build's harm of `OTHER`, a
    labelled row that is no kept version, counts for it. Fails while either reader matches
    a credit to the row stored under its name alone: `OTHER`'s harm counts for no row."""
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
    assert await _health_used(kept, monkeypatch, READER) == {X: (3, 0), Y: (1, 1)}
    assert await _owner_used(kept, monkeypatch, PERSON) == {SHADOW: (2, 0)}
    assert await _owner_used(kept, monkeypatch, READER) == {NS: (3, 0), SHADOW: (1, 1)}

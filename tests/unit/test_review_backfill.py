"""The review leg of the decision_cascade worker (`decision_review.review_records_leg`):
it rewrites the attestation of every decision whose records moved since its cursor,
keeps a decision it could not repair pending under its own namespace, pages by keyset
across passes, and stores an upgrade record for each attestation no record explains."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.app.log_once import LogOnce
from server.memory.domain.lineage import LineageEdge
from server.memory.store import MemoryRow
from server.memory.store import decision_reviews as store
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_decision_review import (
    ANA,
    BEN,
    CARL,
    HIDDEN,
    MID,
    SHA,
    T0,
    _decision,
    _hidden_world,
    _record_on,
    _World,
    past_the_limit,
    shadow_decision,
)

OTHER = "33333333-3333-4333-8333-333333333333"


class _Clock:
    def __init__(self) -> None:
        self.mono = 0.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return T0.timestamp()


class _Leg:
    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.state: dict[str, Any] = {}
        self.saved: list[dict[str, Any]] = []
        self.heads: dict[tuple[str, str], MemoryRow] = {}
        self.head_reads: list[tuple[str, list[str]]] = []
        self.pages: list[tuple[Any, ...]] = []
        self.reviewed: list[tuple[str, str]] = []
        self.attested: dict[str, list[str]] = {}
        self.writes: list[dict[str, Any]] = []
        self.clock = _Clock()
        self.stop_after_pages = 0
        # The reject sweep's candidates and the pages it read; the edges of each key, and
        # the status and edge writes.
        self.rejected: list[tuple[str, str]] = []
        self.reject_pages: list[tuple[Any, int]] = []
        self.stop_after_reject_pages = 0
        self.edges: dict[Any, list[LineageEdge]] = {}
        self.edge_writes: list[tuple[str, list[str]]] = []
        self.status_writes: list[tuple[str, str]] = []
        self.status_error: Exception | None = None
        leg = self

        async def leg_state(org: str, **kw: Any) -> dict[str, Any]:
            return dict(leg.state)

        async def save_leg_state(org: str, detail: Any, **kw: Any) -> None:
            leg.state = dict(detail)
            leg.saved.append(dict(detail))

        async def reviewed_since(org: str, since: Any, *, after: Any, limit: int, **kw: Any) -> Any:
            leg.pages.append((since, after, limit))
            if leg.stop_after_pages and len(leg.pages) >= leg.stop_after_pages:
                leg.clock.mono = 1e9
            rest = [p for p in sorted(leg.reviewed) if after is None or p > tuple(after)]
            return rest[:limit]

        async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
            leg.head_reads.append((ns, sorted(ids)))
            return {i: leg.heads[(ns, i)] for i in ids if (ns, i) in leg.heads}

        async def namespaces(org: str, **kw: Any) -> list[str]:
            return sorted(leg.attested)

        async def attested_without_records(org: str, ns: str, *, limit: int, **kw: Any) -> Any:
            have = {r.memory_id for r in world.records}
            return [{"mid": m} for m in leg.attested.get(ns, []) if m not in have][:limit]

        async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str, via: str) -> int:
            leg.writes.append(
                {"id": str(row.memory_id), "actor": actor, "verified_at": verified_at}
            )
            return int(row.version) + 1

        async def decisions_with_rejects(org: str, *, after: Any, limit: int, **kw: Any) -> Any:
            leg.reject_pages.append((after, limit))
            if leg.stop_after_reject_pages and len(leg.reject_pages) >= leg.stop_after_reject_pages:
                leg.clock.mono = 1e9
            rest = [p for p in sorted(leg.rejected) if after is None or p > tuple(after)]
            return rest[:limit]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: list(leg.edges[k]) for k in keys if k in leg.edges}

        async def set_edge_state(edges: Any, *, state: str, **kw: Any) -> int:
            leg.edge_writes.append((state, [e.source_uri for e in edges]))
            moved = {e.source_uri for e in edges}
            for k, es in leg.edges.items():
                leg.edges[k] = [
                    replace(e, state=state, cause="") if e.source_uri in moved else e for e in es
                ]
            return len(edges)

        def _status(ns: str, mid: str, status: str, reason: str) -> None:
            if leg.status_error is not None:
                raise leg.status_error
            leg.status_writes.append((mid, status))
            head = leg.heads[(ns, mid)]
            leg.heads[(ns, mid)] = head.model_copy(
                update={
                    "status": status,
                    "rejection_reason": reason,
                    "version": int(head.version) + 1,
                    "updated_at": leg.written_at,
                }
            )

        async def reject_by_identity(org, ns, agent, user_id, key, reason, *, skip=None, **kw):
            for (n, mid), head in list(leg.heads.items()):
                if n == ns and head.memory_key == key and not (skip and skip(head)):
                    _status(ns, mid, "rejected", reason)
                    return [head]
            return []

        async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
            if leg.heads[(ns, mid)].status != "rejected":
                return False
            _status(ns, mid, "active", "")
            return True

        monkeypatch.setattr(dr.store, "decisions_with_rejects", decisions_with_rejects)
        monkeypatch.setattr(dr.decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(dr.decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(dr, "reject_by_identity", reject_by_identity)
        monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
        monkeypatch.setattr(dr.store, "leg_state", leg_state)
        monkeypatch.setattr(dr.store, "save_leg_state", save_leg_state)
        monkeypatch.setattr(dr.store, "reviewed_since", reviewed_since)
        monkeypatch.setattr(dr.store, "namespaces_with_attested_decisions", namespaces)
        monkeypatch.setattr(dr.store, "attested_without_records", attested_without_records)
        monkeypatch.setattr(dr, "heads_by_ids_for_write", heads_by_ids)
        monkeypatch.setattr(dr, "time", self.clock)
        monkeypatch.setattr(dr, "_now", lambda: T0)
        monkeypatch.setattr(dr.org_registry, "takes_work", lambda org, refused: org not in refused)
        monkeypatch.setattr(mv, "write_attestation", write)

    # When the fake status writes land: after every record the tests seed.
    written_at = T0 + timedelta(hours=2)

    async def run(self, org: str = "o", refused: tuple[str, ...] = ()) -> dr.LegCounts:
        return await dr.review_records_leg(org, refused, stop_at=100.0)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> _Leg:
    world = _World(monkeypatch)
    return _Leg(world, monkeypatch)


def _mid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000000"


def _fresh_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each `LogOnce` of the leg starts empty, so a line an earlier case of the process
    logged that day silences none of the case's."""
    for name, held in list(vars(dr).items()):
        if isinstance(held, LogOnce):
            monkeypatch.setattr(dr, name, LogOnce())


async def test_a_decision_whose_columns_disagree_is_rewritten(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    counts = await leg.run()
    assert counts.reconciled == 1
    assert leg.writes == [
        {
            "id": MID,
            "actor": "human:alice",
            "verified_at": (T0 + timedelta(seconds=1)).replace(tzinfo=None),
        }
    ]
    names = [(n, kw["actor"]) for n, kw in leg.world.audits]
    assert names == [
        ("decision.review.projection", dr.RECONCILE_ACTOR),
        ("decision.review.reconcile", dr.RECONCILE_ACTOR),
    ]
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_an_agreeing_decision_takes_no_lease(leg: _Leg) -> None:
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.world.leases == [] and leg.writes == []


async def test_a_busy_decision_stays_pending_under_its_namespace(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]] and leg.writes == []
    leg.world.busy = False
    leg.reviewed = []
    leg.head_reads.clear()
    leg.world.reads.clear()
    assert (await leg.run()).reconciled == 1
    assert leg.head_reads[0] == ("B", [MID]) and leg.world.reads[0] == [("B", MID)]
    assert leg.state["pending"] == []


async def test_a_row_another_write_fixed_or_removed_is_neither_audited_nor_counted(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read outside the lease disagrees; the read under it finds the attestation a
    concurrent verify wrote, then no head at all: nothing is written, audited or kept."""
    alice = leg.world.add("confirm", "human:alice", 1)
    fixed = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    leg.reviewed = [("ns", MID)]
    reads: list[dict[str, MemoryRow]] = []

    async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
        return reads.pop(0)

    monkeypatch.setattr(dr, "heads_by_ids_for_write", heads_by_ids)
    for under_lease in ({MID: fixed}, {}):
        reads[:] = [{MID: _decision()}, under_lease]
        leg.state.pop("reconciled_through", None)
        assert (await leg.run()).reconciled == 0
        assert reads == [] and leg.writes == [] and leg.world.audits == []
        assert leg.state["pending"] == []


async def test_a_pair_that_fails_again_is_pending_once(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.state = {"converges": list(dr.CONVERGES), "pending": [["B", MID]]}
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]]


async def test_an_idle_pass_stores_no_state(leg: _Leg) -> None:
    through = (T0 - timedelta(hours=1)).isoformat()
    leg.state = {
        "converges": list(dr.CONVERGES),
        "pending": [],
        "reconciled_through": through,
        "backfill_completed_at": T0.isoformat(),
        "rejects_completed_at": T0.isoformat(),
    }
    await leg.run()
    assert leg.saved == [] and len(leg.pages) == 1 and leg.reject_pages == []
    # A record since moves the cursor.
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert len(leg.saved) == 1 and leg.state["reconciled_through"] != through


async def test_a_decision_past_the_record_limit_is_neither_repaired_nor_pending(leg: _Leg) -> None:
    leg.world.over_cap.add(MID)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert leg.writes == [] and leg.state["pending"] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_the_leg_projects_no_confirm_the_head_s_readers_do_not_read(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str
) -> None:
    """Ben confirmed the content of a shadow-stored decision where no reader of its head
    reads that confirm (`_hidden_world`), and Ana confirmed version 200 later, which the
    head's attestation names. The leg finds the head agreeing with its records and writes
    nothing, as with no record of Ben's. Fails when the leg folds every record of the id,
    which projects Ben, the earlier confirmer, and writes him into the head's
    `verified_by`."""
    later = T0 + timedelta(hours=1)
    head, _kept = await _hidden_world(monkeypatch, tmp_path, hidden, (200, ANA, "confirm", later))
    attested = {"verified_by": ANA, "verified_sha256": SHA, "verified_at": later}
    leg.heads[(head.namespace, MID)] = head.model_copy(update=attested)
    leg.reviewed = [(head.namespace, MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.writes == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_leg_projects_a_confirm_of_another_version_under_the_head_s_label_set(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ana confirmed version 150 of a shadow-stored decision, under the label set of version
    200, its head, and carrying no removal entry the head does not: every reader of the
    head reads that confirm, and the head's attestation names her. The leg finds the head
    agreeing with its records and writes nothing. Fails when the projection folds only the
    records made on the version served, which projects nobody and empties the head's
    `verified_by`."""
    head, kept = await shadow_decision(monkeypatch, tmp_path)
    await _record_on(kept, head, 150, ANA, "confirm")
    attested = {"verified_by": ANA, "verified_sha256": SHA, "verified_at": T0}
    leg.heads[(head.namespace, MID)] = head.model_copy(update=attested)
    leg.reviewed = [(head.namespace, MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.writes == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", [False, True], ids=["none", "past_the_limit"])
async def test_the_leg_converges_a_shadow_decision_past_the_limit_over_its_head_s_records(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: bool
) -> None:
    """A shadow-stored decision holds Carl's confirm of version 200, which its empty
    attestation columns do not name yet (a projection a review left behind), and, past the
    record limit (2 here), records of version 100, under another label set. The leg
    projects Carl onto the head from the records every reader of it reads, as a review of
    it folds them, and as with no record of version 100. Fails when the leg skips a
    decision past the limit among every record of its id, which leaves the projection
    behind for good."""
    monkeypatch.setattr(store, "MAX_RECORDS_PER_DECISION", 2)
    unread = (
        [(100, BEN, "confirm", T0), (100, BEN, "withdraw", T0, {"withdraws": "confirm-100"})]
        if hidden
        else []
    )
    later = T0 + timedelta(hours=1)
    head, _kept = await shadow_decision(
        monkeypatch, tmp_path, *unread, (200, CARL, "confirm", later)
    )
    leg.heads[(head.namespace, MID)] = head
    leg.reviewed = [(head.namespace, MID)]
    assert (await leg.run()).reconciled == 1
    assert [w["actor"] for w in leg.writes] == [CARL]


async def test_the_reconcile_pages_by_keyset_across_passes(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dr, "BACKFILL_ROWS", 2)
    leg.reviewed = [("a", _mid(i)) for i in range(3)] + [("b", _mid(i)) for i in range(2)]
    leg.stop_after_pages = 1
    await leg.run()
    assert leg.state["after"] == ["a", _mid(1)] and leg.state["run_started_at"] == T0.isoformat()
    assert "reconciled_through" not in leg.state
    leg.stop_after_pages = 0
    leg.clock.mono = 0.0
    await leg.run()
    afters = [p[1] for p in leg.pages]
    assert afters == [None, ("a", _mid(1)), ("b", _mid(0))]
    examined = [ids for _ns, ids in leg.head_reads]
    assert sorted(i for ids in examined for i in ids) == sorted(m for _n, m in leg.reviewed)
    assert "after" not in leg.state
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_the_backfill_stores_one_upgrade_record_per_attestation(leg: _Leg) -> None:
    at = T0.replace(tzinfo=None)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=at
    )
    leg.heads[("ns", OTHER)] = _decision(
        memory_id=OTHER, verified_by="process:ci", verified_sha256=SHA, verified_at=at
    )
    leg.attested = {"ns": [MID, OTHER]}
    assert (await leg.run()).backfilled == 2
    assert sorted(leg.world.actions()) == [
        ("confirm", "human:carol", "upgrade"),
        ("process_checked", "process:ci", "upgrade"),
    ]
    assert "backfill_completed_at" not in leg.state
    # The next run finds none, and says the backfill is done.
    leg.state.pop("backfill_completed_at", None)
    assert (await leg.run()).backfilled == 0
    assert len(leg.world.records) == 2 and leg.state["backfill_completed_at"] == T0.isoformat()


async def test_a_busy_backfill_candidate_is_left_for_the_next_run(leg: _Leg) -> None:
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=T0
    )
    leg.attested = {"ns": [MID]}
    leg.world.busy = True
    assert (await leg.run()).backfilled == 0 and leg.world.records == []


async def test_a_confirmer_past_the_spellings_read_is_counted_in_one_warning_a_day(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the backfill leaves upgrade records unstored for a confirmer past the
    spellings read and logs nothing, logs it at every pass, or names a decision or a
    person: the decisions stay candidates, the run stores no completion time, and one
    warning a day holds the org and their count. A skip for a running namespace erasure,
    which ends, logs none."""
    _fresh_logs(monkeypatch)
    at = T0.replace(tzinfo=None)
    for mid in (MID, OTHER):
        leg.heads[("ns", mid)] = _decision(
            memory_id=mid, verified_by="human:carol", verified_sha256=SHA, verified_at=at
        )
    leg.attested = {"ns": [MID, OTHER]}

    with caplog.at_level(logging.WARNING, logger=dr.__name__):
        leg.world.erasure = "namespace"
        assert (await leg.run()).backfilled == 0 and _stuck_warnings(caplog) == []
        leg.world.erasure = "past_bound"
        assert (await leg.run()).backfilled == 0
        assert (await leg.run()).backfilled == 0
    (line,) = _stuck_warnings(caplog)
    assert line.startswith("decision review leg: 2 upgrade records of org 'o' are not stored")
    assert "`loom claim-release`" in line
    assert not any(named in line for named in (MID, OTHER, "carol", "ns"))
    assert leg.world.records == [] and "backfill_completed_at" not in leg.state


def _stuck(leg: _Leg) -> None:
    """An attested decision whose upgrade record the backfill leaves unstored at each pass,
    for a confirmer past the spellings read."""
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=T0.replace(tzinfo=None)
    )
    leg.attested = {"ns": [MID]}
    leg.world.erasure = "past_bound"


def _stuck_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = (r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    return [line for line in lines if "upgrade records" in line]


async def test_a_stuck_backfill_warns_once_more_on_each_later_day(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the warning of a backfill stuck past the spellings read is logged once
    for good, at every pass of a later day, or by a date the leg's clock does not read: each
    day the clock reads logs it once, so a backfill stuck for days stays in the log."""
    _fresh_logs(monkeypatch)
    _stuck(leg)
    with caplog.at_level(logging.WARNING, logger=dr.__name__):
        await leg.run()
        await leg.run()
        assert len(_stuck_warnings(caplog)) == 1
        monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(days=1))
        await leg.run()
        await leg.run()
    assert len(_stuck_warnings(caplog)) == 2


async def test_a_day_that_fills_the_logged_keys_does_not_silence_the_next_days_warning(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the keys a process logged on earlier days count against a later day: a
    process that had logged a thousand keys then logs no stuck backfill until it restarts.
    The orgs past a day's thousandth are not logged that day, and the next day's are."""
    _fresh_logs(monkeypatch)
    _stuck(leg)
    with caplog.at_level(logging.WARNING, logger=dr.__name__):
        for n in range(1000):
            dr._warn_past_bound(f"org-{n}", 1)
        await leg.run()
        assert len(_stuck_warnings(caplog)) == 1000  # the day's room is used
        monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(days=1))
        await leg.run()
        await leg.run()
    assert len(_stuck_warnings(caplog)) == 1001


async def test_a_day_full_of_decision_warnings_still_logs_the_stuck_backfill_once(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the stuck backfill's warning shares its keys with the warnings logged for
    each decision: the leg repairs before it backfills, so a day in which a thousand
    decisions are warned of then logs no stuck backfill. The org's warning keeps keys of
    its own, and is logged once that same day."""
    _fresh_logs(monkeypatch)
    assert all(dr._once_a_day("pending", _mid(n)) for n in range(1000))
    assert not dr._once_a_day("pending", _mid(1000))  # the decisions' room is used
    _stuck(leg)
    with caplog.at_level(logging.WARNING, logger=dr.__name__):
        await leg.run()
        await leg.run()
    assert len(_stuck_warnings(caplog)) == 1


def test_a_day_that_fills_the_decisions_keys_does_not_silence_the_next_days_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keys of the warnings logged for each decision hold their date (a
    process that had warned of a thousand decisions then warns of no further one until it
    restarts), or when their day is read past the leg's clock. A decision past a day's
    thousandth is not warned of that day; the next day's room starts empty."""
    _fresh_logs(monkeypatch)
    monkeypatch.setattr(dr, "_now", lambda: T0)
    assert all(dr._once_a_day("pending", _mid(n)) for n in range(1000))
    assert not dr._once_a_day("pending", _mid(1000))  # the day's room is used
    monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(days=1))
    assert dr._once_a_day("pending", _mid(1000))
    assert not dr._once_a_day("pending", _mid(1000))


async def test_a_refused_org_and_a_fleet_behind_read_nothing(leg: _Leg) -> None:
    leg.reviewed = [("ns", MID)]
    assert await leg.run(refused=("o",)) == dr.LegCounts()
    leg.world.fleet = False
    assert await leg.run() == dr.LegCounts()
    assert leg.pages == [] and leg.saved == []


def test_the_leg_reads_its_state_through_the_store_only() -> None:
    from pathlib import Path

    assert "code_index_state" not in Path(dr.__file__).read_text()


# The status and edge steps, and the reject sweep

S2 = "b" * 64
KEY = ("ns", "loom-decisions", "-", "-", "decision:redis")


def _edge(state: str, uri: str, cause: str = "") -> LineageEdge:
    return LineageEdge(
        org="o",
        key=KEY,
        doc_namespace="ns",
        source_uri=uri,
        memory_id=MID,
        section="Weekly",
        doc_revision=2,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="p",
    )


def _reconciles(leg: _Leg) -> list[dict[str, Any]]:
    return [
        kw["subject"]
        for name, kw in leg.world.audits
        if name == "decision.review.reconcile" and kw["actor"] == dr.RECONCILE_ACTOR
    ]


def _states(leg: _Leg) -> dict[str, tuple[str, str]]:
    return {e.source_uri: (e.state, e.cause) for e in leg.edges[KEY]}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("status", ["rejected", "active"])
@pytest.mark.parametrize("past", [False, True], ids=["within_the_limit", "past_the_limit"])
async def test_the_leg_reopens_nothing_past_the_limit_where_a_hidden_mark_may_stand(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str, past: bool
) -> None:
    """Ana marked version 200 of a shadow-stored decision wrong and withdrew that mark after
    its status write, and Ben marked version 100 wrong, under another label set than the
    head's. The decision is rejected, or active with a refused edge (a reopen whose edge
    write was cut short). Ben's mark stands among every record of the id: the leg leaves
    the rejected decision and rejects the active one. Past the record limit among every
    record (`past_the_limit`), no mark stands in the records every reader of the head
    reads, and the leg reopens nothing and moves no edge back to live, since Ben's may
    stand. Fails when past the limit the leg reopens the rejected decision or moves the
    active one's edge to live over those records."""
    t1, t2 = T0 + timedelta(minutes=10), T0 + timedelta(minutes=20)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, ANA, "reject", T0),
        (200, ANA, "withdraw", t1, {"withdraws": "reject-200"}),
        (100, BEN, "reject", t2),
    )
    if past:
        await past_the_limit(kept, head)
    updated = T0 + timedelta(minutes=5) if status == "rejected" else t2 + timedelta(minutes=5)
    leg.heads[(head.namespace, MID)] = head.model_copy(
        update={"status": status, "updated_at": updated}
    )
    leg.edges[KEY] = [_edge("refused", "zoom://a")]
    leg.reviewed = [(head.namespace, MID)]
    await leg.run()
    rejects = [] if past or status == "rejected" else [(MID, "rejected")]
    assert (leg.status_writes, leg.edge_writes) == (rejects, [])


async def test_a_standing_mark_on_an_active_decision_is_applied_with_its_edges(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.edges[KEY] = [_edge("live", "zoom://a"), _edge("retired", "zoom://b")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "rejected")]
    assert leg.heads[("ns", MID)].rejection_reason == f"marked wrong in review {mark.review_id}"
    assert _states(leg) == {"zoom://a": ("refused", ""), "zoom://b": ("retired", "")}
    assert _reconciles(leg) == [
        {
            "memory_id": MID,
            "status": "rejected",
            "review_id": mark.review_id,
            "cause": "reject_unapplied",
        },
        {
            "memory_id": MID,
            "status": "rejected",
            "review_id": mark.review_id,
            "cause": "edges_refused",
        },
    ]
    assert leg.state["converges"] == ["status", "edges", "projection"]


async def test_a_withdrawn_mark_on_a_rejected_decision_reopens_it_with_its_edges(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    undo = leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(status="rejected", updated_at=T0 + timedelta(seconds=1))
    leg.edges[KEY] = [_edge("refused", "zoom://a")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "active")]
    assert _states(leg) == {"zoom://a": ("live", "")}
    assert [(s["status"], s["review_id"], s["cause"]) for s in _reconciles(leg)] == [
        ("active", undo.review_id, "reopen_unapplied"),
        ("active", "", "edges_live"),
    ]


async def test_a_reopen_whose_projection_moves_too_names_the_legs_cause(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.world.add("confirm", "human:bob", 3)
    leg.heads[("ns", MID)] = _decision(status="rejected", updated_at=T0 + timedelta(seconds=1))
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "active")] and len(leg.writes) == 1
    causes = [
        kw["subject"]["cause"] for name, kw in leg.world.audits if name.startswith("decision.")
    ]
    assert causes == ["reopen_unapplied", "reconcile", "projection"]


async def test_a_status_write_its_guard_skipped_is_neither_audited_nor_counted(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.reviewed = [("ns", MID)]

    async def moved(*args: Any, **kw: Any) -> list[str]:
        return []  # the head moved since `converge` read it

    monkeypatch.setattr(dr, "reject_by_identity", moved)
    assert (await leg.run()).reconciled == 0
    assert _reconciles(leg) == [] and leg.edge_writes == []
    assert leg.state["pending"] == []


async def test_a_persons_write_after_the_mark_is_left(leg: _Leg) -> None:
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        actor="human:b@x", value="Decided Keep both caches.", updated_at=T0 + timedelta(minutes=5)
    )
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.world.leases == [] and leg.status_writes == [] and _reconciles(leg) == []


@pytest.mark.parametrize(
    ("head_actor", "rejected"), [("worker:knowledge-source-sync", True), ("human:b@x", False)]
)
async def test_the_reject_sweep_rejects_a_mined_decision_a_build_without_the_guards_revived(
    leg: _Leg, head_actor: str, rejected: bool
) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        actor=head_actor,
        value="Decided Drop the Redis cache now.",
        updated_at=T0 + timedelta(minutes=5),
    )
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.rejected = [("ns", MID)]  # no record since the cursor: not among reviewed_since's
    await leg.run()
    if not rejected:
        assert leg.status_writes == [] and leg.world.leases == []
        return
    assert leg.status_writes == [(MID, "rejected")]
    assert _states(leg) == {"zoom://a": ("refused", "")}
    assert [(s["review_id"], s["cause"]) for s in _reconciles(leg)] == [
        (mark.review_id, "reject_unapplied"),
        (mark.review_id, "edges_refused"),
    ]
    assert "rejects_after" not in leg.state and leg.state["rejects_completed_at"] == T0.isoformat()


async def test_a_reopened_decision_and_a_gone_head_take_no_lease(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(updated_at=T0 + timedelta(seconds=3))
    leg.rejected = [("ns", MID), ("ns", OTHER)]
    await leg.run()
    assert leg.world.leases == [] and leg.status_writes == []


async def test_a_reopened_decision_whose_refused_edge_carries_an_erasure_agrees(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(updated_at=T0 + timedelta(seconds=3))
    leg.edges[KEY] = [_edge("refused", "zoom://a", cause="erasure")]
    leg.rejected = [("ns", MID)]
    await leg.run()
    assert leg.world.leases == [] and leg.edge_writes == [] and _reconciles(leg) == []


async def test_a_locked_decision_stays_pending(leg: _Leg) -> None:
    from fastapi import HTTPException

    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.reviewed = [("ns", MID)]
    leg.status_error = HTTPException(status_code=423, detail={"code": "LOCKED"})
    assert (await leg.run()).reconciled == 0
    assert leg.state["pending"] == [["ns", MID]]


async def test_the_reject_sweep_pages_by_keyset_and_waits_its_period(leg: _Leg) -> None:
    leg.rejected = [("ns", _mid(n)) for n in range(1200)]
    leg.stop_after_reject_pages = 1
    leg.state = {"converges": list(dr.CONVERGES), "backfill_completed_at": T0.isoformat()}
    await leg.run()
    assert leg.state["rejects_after"] == ["ns", _mid(499)]
    assert "rejects_completed_at" not in leg.state
    leg.stop_after_reject_pages = 0
    leg.clock.mono = 0.0
    await leg.run()
    assert [a for a, _limit in leg.reject_pages] == [None, ("ns", _mid(499)), ("ns", _mid(999))]
    assert "rejects_after" not in leg.state and leg.state["rejects_completed_at"] == T0.isoformat()
    await leg.run()
    assert len(leg.reject_pages) == 3  # the next sweep waits BACKFILL_EVERY_S


def test_the_sweep_reads_reject_records_by_the_reconcile_keyset() -> None:
    from server.memory.store import decision_reviews as store

    sql = store._WITH_REJECTS_SQL
    assert "action = 'reject'" in sql
    assert "(namespace, memory_id) > ({after_ns:String}, {after_id:UUID})" in sql
    assert "ORDER BY namespace, memory_id" in sql and "LIMIT {limit:UInt32}" in sql
    assert "toUUID(" not in sql and "AS memory_id" not in sql
    assert sql.replace("action = 'reject'", "") == store._REVIEWED_SINCE_SQL.replace(
        "at >= {since:DateTime64(3)}", ""
    )


async def test_a_state_of_a_build_that_repaired_only_the_projection_is_no_cursor(leg: _Leg) -> None:
    leg.state = {
        "converges": ["projection"],
        "reconciled_through": T0.isoformat(),
        "backfill_completed_at": T0.isoformat(),
        "rejects_completed_at": T0.isoformat(),
    }
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert leg.pages[0][0].year == 1970  # from the first record
    assert leg.status_writes == [(MID, "rejected")]
    assert leg.state["converges"] == ["status", "edges", "projection"]

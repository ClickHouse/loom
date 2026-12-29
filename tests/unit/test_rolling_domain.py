"""A rolling source's window: when a copy is derived again and when it expires
(`server.knowledge.domain.rolling`), and the Drive options that set it."""

from __future__ import annotations

import dataclasses
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.domain import kinds, rolling
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.kinds import gdrive
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
ATTESTED = {"terms_attestation": {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}}
URI = "https://docs.example.com/d/acme-plan"


def _source(kind: str = "gdrive", **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind=kind,
        source_id="s1",
        config={},
        items=[],
        **kw,
    )


def _clock(days: int = 28, *, rederive: bool = True, margin_h: int = 48) -> rolling.Clock:
    since = NOW - timedelta(days=60)
    return rolling.Clock(rolling.Rolling(days, rederive), since, timedelta(hours=margin_h), NOW)


def test_a_copy_is_kept_then_derived_again_then_due_for_removal() -> None:
    c = _clock()
    assert c.rederive_age == timedelta(days=26)
    assert c.expire_age == timedelta(days=27)
    for age, due in (
        (timedelta(0), "keep"),
        (c.rederive_age - timedelta(seconds=1), "keep"),
        (c.rederive_age, "rederive"),
        (c.expire_age, "purge"),
    ):
        assert c.due(NOW - age, URI) == due, age


def test_a_short_window_derives_again_at_half_its_expire_age() -> None:
    c = _clock(2)
    assert c.expire_age == timedelta(hours=24)
    assert c.rederive_age == timedelta(hours=12)


def test_strict_mode_never_derives_again() -> None:
    c = _clock(rederive=False)
    assert {c.due(NOW - timedelta(hours=h), URI) for h in range(0, 26 * 24, 7)} == {"keep"}
    assert c.due(NOW - c.expire_age, URI) == "purge"


def test_a_copy_from_before_the_window_is_spread_over_its_first_span() -> None:
    since = NOW - timedelta(days=3)
    c = rolling.Clock(rolling.Rolling(28, True), since, timedelta(hours=48), NOW)
    at = c.due_at(None, URI)
    assert since <= at < since + c.rederive_age
    assert c.due_at(since - timedelta(days=100), URI) == at
    # Never removed before the window's own expire age, counted from `since`.
    later = rolling.Clock(c.rolling, since, c.margin, since + c.expire_age - timedelta(seconds=1))
    assert later.due(since - timedelta(days=400), URI) != "purge"
    gone = rolling.Clock(c.rolling, since, c.margin, since + c.expire_age)
    assert gone.due(None, URI) == "purge"


def test_spread_is_stable_and_inside_its_span() -> None:
    span = timedelta(days=26)
    points = {rolling.spread(f"{URI}-{i}", span) for i in range(200)}
    assert all(timedelta(0) <= p < span for p in points)
    assert len(points) > 150
    assert rolling.spread(URI, span) == rolling.spread(URI, span)
    # The same fraction of every span: a shorter one never moves an address later.
    shorter = timedelta(days=23)
    assert all(
        rolling.spread(f"{URI}-{i}", shorter) <= rolling.spread(f"{URI}-{i}", span)
        for i in range(200)
    )


def test_the_sweep_runs_four_times_between_due_and_removal() -> None:
    c = _clock()
    assert c.sweep_every == timedelta(hours=6)
    assert c.sweep_due(None)
    assert not c.sweep_due(NOW - timedelta(hours=5))
    assert c.sweep_due(NOW - timedelta(hours=6))


def test_the_clock_starts_once_whatever_the_window_becomes() -> None:
    first, keys = rolling.clock({}, rolling.Rolling(28, True), margin_h=48, now=NOW)
    assert (first.since, keys) == (NOW, {"rolling_since": NOW.isoformat()})
    later = NOW + timedelta(days=3)
    for days, rederive in ((28, True), (30, True), (14, True), (14, False)):
        c, unchanged = rolling.clock(keys, rolling.Rolling(days, rederive), margin_h=48, now=later)
        assert (c.since, unchanged) == (NOW, {}), days


def test_a_shorter_window_never_makes_a_copy_due_or_expire_later() -> None:
    """Fails when tightening a window lets a copy outlive the window it had: a copy derived
    26 days into a 28-day window is due at once under 25 days, and no copy, derived under
    the window or before it began, is due or removed later than under the longer one."""

    def window(days: int, since: datetime, now: datetime = NOW) -> rolling.Clock:
        return rolling.Clock(rolling.Rolling(days, True), since, timedelta(hours=48), now)

    derived = NOW - timedelta(days=26)
    began = NOW - timedelta(days=40)
    assert (window(28, began).due(derived, URI), window(25, began).due(derived, URI)) == (
        "rederive",
        "purge",
    )
    assert window(25, began).due_at(derived, URI) <= NOW
    order = {"keep": 0, "rederive": 1, "purge": 2}
    for since in (began, NOW - timedelta(days=5)):
        for age in (None, 41, 26, 20, 10, 6, 4, 1):
            copy = None if age is None else NOW - timedelta(days=age)
            for uri in (f"{URI}-{i}" for i in range(20)):
                assert window(25, since).due_at(copy, uri) <= window(28, since).due_at(copy, uri)
                for now in (NOW + timedelta(hours=h) for h in range(0, 30 * 24, 7)):
                    longer = window(28, since, now).due(copy, uri)
                    assert order[window(25, since, now).due(copy, uri)] >= order[longer]


def test_every_drive_source_but_a_workers_is_rolling() -> None:
    assert rolling.rolling_of(_source()) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(credential_mode="connected")) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(credential_mode="crawl")) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(kind_options=ATTESTED)) is None
    assert rolling.rolling_of(_source(kind_options={**ATTESTED, "rolling_days": 60})) == (
        rolling.Rolling(60, True)
    )
    strict = {"rolling_days": 10, "rolling_rederive": False}
    assert rolling.rolling_of(_source(kind_options=strict)) == rolling.Rolling(10, False)
    assert rolling.rolling_of(_source("notion")) is None
    assigned = _source(credential_mode="worker", worker_subject="sa:reader")
    assert rolling.rolling_of(assigned) is None


def test_a_kind_is_rolling_when_its_terms_bound_a_copy() -> None:
    """Fails when the kinds whose spec bounds how long a copy may be kept and the dashboard's
    `ROLLING_KINDS` differ: it would offer mining, or hide the window, on a rolling kind."""
    bounded = {k for k, spec in kinds.SPECS.items() if spec.ceiling.storage == "bounded"}
    assert {k for k in kinds.SPECS if rolling.rolling_kind(k)} == bounded == {"gdrive"}
    ts = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"
    body = re.search(
        r"export const ROLLING_KINDS: readonly string\[\] = \[(.*?)\];", ts.read_text(), re.S
    )
    assert body and set(re.findall(r'"([^"]+)"', body.group(1))) == bounded


def test_a_copy_may_be_rolling_by_its_stamp_or_its_kind() -> None:
    assert rolling.may_be_rolling_at("notes/plan.md", {"source_terms": "rolling"})
    assert rolling.may_be_rolling_at("gdrive://plan-1", {"source_kind": "gdrive"})
    assert not rolling.may_be_rolling_at("notion://plan-1", {"source_kind": "notion"})
    assert not rolling.may_be_rolling_at("gdrive://plan-1", {"source_kind": ["gdrive"]})
    unstamped = {"source_kind": "gdrive"}
    uri = "gdrive://plan-1"
    assert rolling.document_rolling(uri, unstamped, None, None) == rolling.Rolling(28, True)
    attested = _source(kind_options=ATTESTED)
    assert rolling.document_rolling(uri, unstamped, attested, rolling.rolling_of(attested)) is None
    stamped = {**unstamped, "source_terms": "rolling"}
    # A copy stamped while its source rolled is under its source's terms in force: none
    # once an attestation lifts the bound, and the default while no source is found.
    assert rolling.document_rolling(uri, stamped, attested, None) is None
    assert rolling.document_rolling(uri, stamped, None, None) == rolling.Rolling(28, True)
    # A source's own window, as its caller read it, a worker-fed source's from its terms.
    week = rolling.Rolling(7, True)
    assert rolling.document_rolling(uri, stamped, attested, week) == week
    assert rolling.document_rolling(uri, unstamped, _source("notion"), None) == (
        rolling.Rolling(28, True)
    )


def test_a_copy_at_a_worker_fed_sources_addresses_is_under_its_window_stamped_or_not() -> None:
    """Fails when a copy a worker-fed source holds is judged by its stamp, not by the terms
    in force of the source its address names: one written before those terms bound its
    copies, or by an earlier build, carries none and stays under them, and one stamped
    while they bound them is not rolling once they bind none. A copy whose source is not
    found is under the default window, stamped or not."""
    fed = dataclasses.replace(_source("mcp"), source_id="7d9c1b0e-4f3a-4c2d-9e8b-1a2b3c4d5e6f")
    own = assigned_uri(fed.source_id, "conv-1")
    other = assigned_uri("0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0", "conv-1")
    unstamped = {"source_kind": "mcp", "source_name": "drive"}
    stamped = {**unstamped, "source_terms": "rolling"}
    assert rolling.may_be_rolling_at(own, unstamped)
    assert not rolling.may_be_rolling_at("notes/plan.md", unstamped)
    # Only its source's window decides an unstamped one; a stamp decides with no read.
    assert rolling.unresolved_at(own, unstamped) and not rolling.unresolved_at(own, stamped)
    assert not rolling.unresolved_at("notes/plan.md", unstamped)
    week = rolling.Rolling(7, True, worker_fed=True)
    assert rolling.document_rolling(own, unstamped, fed, week) == week
    assert rolling.document_rolling(own, stamped, fed, week) == week
    assert rolling.document_rolling(own, unstamped, fed, None) is None
    assert rolling.document_rolling(own, stamped, fed, None) is None
    # No source found, or another source's address: the source that wrote it is unknown.
    default = rolling.Rolling(28, True)
    for meta in (unstamped, stamped):
        assert rolling.document_rolling(own, meta, None, None) == default
        assert rolling.document_rolling(other, meta, fed, week) == default
    assert rolling.document_rolling("notes/plan.md", unstamped, fed, week) is None


@pytest.mark.parametrize(
    ("sent", "prior", "refused"),
    [
        (
            {"rolling_days": 1},
            {},
            "kind_options.rolling_days: a whole number of days, 2 to 30, or to 365 with a terms"
            " attestation",
        ),
        (
            {"rolling_days": 31},
            {},
            "kind_options.rolling_days: 31 is past this source's 30-day limit",
        ),
        ({"rolling_days": 31}, ATTESTED, ""),
        ({"rolling_days": 366}, ATTESTED, "kind_options.rolling_days: a whole number of days"),
        ({"rolling_rederive": "no"}, {}, "kind_options.rolling_rederive: true or false"),
    ],
)
def test_the_window_option_is_bounded(
    sent: dict[str, Any], prior: dict[str, Any], refused: str
) -> None:
    if not refused:
        assert kinds.parse_kind_options("gdrive", sent, prior=prior)["rolling_days"] == 31
        return
    with pytest.raises(BadConfigError) as e:
        kinds.parse_kind_options("gdrive", sent, prior=prior)
    assert refused in str(e.value)
    assert e.value.to_detail()["reason"] == "kind_options"


def test_the_options_wait_for_the_rolling_gate() -> None:
    from server.knowledge.domain.sources import GDRIVE_ROLLING_MIGRATION

    assert gdrive.ROLLING_DAYS.gate == gdrive.ROLLING_REDERIVE.gate == GDRIVE_ROLLING_MIGRATION


def test_the_admin_choice_is_the_window() -> None:
    assert rolling.rung_of(_source(kind_options={"rolling_days": 14})) == Rung("rolling", days=14)
    assert rolling.rung_of(_source(kind_options=ATTESTED)) is None
    assert rolling.rung_of(_source("notion")) is None


def test_the_purge_lead_covers_the_vector_purge_and_the_purge_pass() -> None:
    from server.workers.registry import worker_spec

    purge = worker_spec("knowledge_document_purge")
    assert rolling.PURGE_LEAD >= PURGE_DUE_BY + timedelta(seconds=purge.interval_seconds)


def test_a_source_settles_once_its_legacy_copies_are_past_their_expire_age() -> None:
    c = _clock()
    early = rolling.Clock(c.rolling, NOW - c.expire_age + timedelta(seconds=1), c.margin, NOW)
    assert not early.settled
    assert rolling.Clock(c.rolling, NOW - c.expire_age, c.margin, NOW).settled
    assert c.rolling.expire_age == c.expire_age == timedelta(days=27)


def test_a_source_is_overdue_only_once_settled_and_past_its_grace() -> None:
    c = _clock()
    due = c.rederive_age + rolling.ALERT_GRACE
    assert c.overdue(due) and not c.overdue(due - timedelta(seconds=1))
    young = rolling.Clock(c.rolling, NOW - timedelta(days=1), c.margin, NOW)
    assert not young.overdue(due)
    # A strict source derives nothing again, so no copy says it fell behind.
    assert not _clock(rederive=False).overdue(c.expire_age)


@pytest.mark.parametrize("margin_h", [25, 26, 27, 28])
def test_a_tight_margin_still_counts_a_copy_before_its_expire_age(margin_h: int) -> None:
    """Fails when a margin the setting allows leaves no age at which a copy counts overdue
    before the sweep removes it at its expire age: under four hours between the re-derive
    and expire ages, a copy counts halfway, never before its re-derive age."""
    c = _clock(margin_h=margin_h)
    span = c.expire_age - c.rederive_age
    halfway = c.rederive_age + min(rolling.ALERT_GRACE, span / 2)
    assert c.rederive_age < halfway < c.expire_age
    assert c.overdue(halfway) and not c.overdue(halfway - timedelta(seconds=1))
    assert halfway - c.rederive_age == (span / 2 if margin_h < 28 else rolling.ALERT_GRACE)


def test_a_strict_sources_removed_revisions_read_from_its_state() -> None:
    stored = {rolling.EXPIRED_KEY: {"f1": "r1", "f2": 7, "f3": None}}
    assert rolling.expired_map(stored, rolling.Rolling(14, False)) == {"f1": "r1"}
    # One that derives again fetches a removed copy as a new file: no record is kept.
    assert rolling.expired_map(stored, rolling.Rolling(14, True)) == {}
    assert rolling.expired_map({rolling.EXPIRED_KEY: ["f1"]}, rolling.Rolling(14, False)) == {}
    assert rolling.expired_map({}, rolling.Rolling(14, False)) == {}


def test_a_source_that_stops_rolling_clears_every_rolling_key() -> None:
    keys = rolling.cleared()
    assert keys[rolling.SINCE_KEY] == "" and keys[rolling.EXPIRY_SWEPT_KEY] == ""
    assert keys[rolling.DECISIONS_DONE_KEY] is False and keys[rolling.DECISIONS_HELD_KEY] == []
    assert keys[rolling.DECISIONS_AFTER_KEY] == []
    assert keys[rolling.MINED_KEY] == {} and keys[rolling.TERMS_READ_AT_KEY] == ""
    assert keys[rolling.TERMS_SWEPT_KEY] is False and keys[rolling.STAMP_WANTED_KEY] == ""
    assert keys[rolling.TERMS_SPENT_KEY] == {}
    assert keys[rolling.EXPIRED_KEY] == {} and keys[rolling.REMOVED_DONE_KEY] is False
    assert (keys[rolling.MAX_AGE_KEY], keys[rolling.PURGED_KEY]) == (0, 0)
    assert (keys[rolling.REDERIVED_KEY], keys[rolling.REDERIVE_QUEUED_KEY]) == (0, 0)
    # Each call answers fresh containers: a caller's write never reaches the next.
    keys[rolling.EXPIRED_KEY]["f"] = "r"
    assert rolling.cleared()[rolling.EXPIRED_KEY] == {}


def test_a_mined_decision_comes_due_well_before_its_copy_expires() -> None:
    """Fails when the decisions mined from a copy are stamped after its window ends, or
    so late that the cascade and the vector purge may not finish first."""
    window = rolling.Rolling(28, True)
    due = rolling.decision_due(NOW, window)
    assert due == NOW + window.expire_age - rolling.DECISION_LEAD
    assert due < NOW + window.expire_age - timedelta(hours=24)
    # The least window that mines still stamps well after the copy was derived.
    least = rolling.Rolling(rolling.MINING_MIN_DAYS, True)
    assert rolling.decision_due(NOW, least) - NOW >= timedelta(hours=42)
    assert rolling.decision_due(NOW, rolling.Rolling(rolling.MINING_MIN_DAYS - 1, True)) - NOW < (
        timedelta(hours=24)
    )


def test_the_decision_lead_covers_the_cascade_the_purge_and_a_sweep() -> None:
    """Fails when the cascade's forced sweep, the purge's bound, the governance sweep's
    interval or the wait for a mining turn's lease grows past what `DECISION_LEAD` holds: a
    decision stamped at its revision's due time could then outlive its copy's window.
    Fails too when the cascade's forced sweep and a governance sweep grow past
    `MINING_MARGIN`: an edge the cascade's backfill writes for a copy mined just past it
    could land after the read its range coming due starts, and wait for another range."""
    from server.knowledge.app import rolling_sweep
    from server.knowledge.workers import source_governance
    from server.memory.app import decision_cascade, decision_cascade_acts

    needed = (
        decision_cascade.FORCED_SWEEP_EVERY
        + decision_cascade_acts.PURGE_DUE_BY
        + rolling_sweep.SWEEP_EVERY
        + rolling.STAMP_WAIT
    )
    assert rolling.DECISION_LEAD >= needed
    assert rolling.MINING_MARGIN >= decision_cascade.FORCED_SWEEP_EVERY + rolling_sweep.SWEEP_EVERY
    # A mining turn yields its lease for longer than a pass, so a pass left behind takes it.
    assert rolling.STAMP_WAIT.total_seconds() > source_governance.MAX_PASS_SECONDS


def test_a_mined_copy_is_recorded_at_its_derivation_time_or_the_clock_start() -> None:
    since = NOW - timedelta(days=3)
    assert rolling.counted_from(NOW, since) == NOW
    # A legacy copy counts its age from the clock's start, as `Clock.due` does.
    assert rolling.counted_from(NOW - timedelta(days=9), since) == since
    assert rolling.counted_from(None, since) == since
    assert rolling.counted_from(NOW, None) == NOW
    assert rolling.counted_from(None, None) is None


def test_mined_revisions_are_kept_in_at_most_four_ranges() -> None:
    """Fails when a revision's range comes due later than its own derivation time would,
    when the record grows past `MINED_MAX` ranges, or when a revision is recorded twice."""
    ranges: list[rolling.Mined] = []
    for revision in range(1, 6):
        ranges = rolling.record_mined(ranges, revision, NOW + timedelta(days=revision))
    assert len(ranges) == rolling.MINED_MAX
    # The two oldest merged at the earlier time: revision 2 comes due no later than its own.
    assert ranges[0] == (1, 2, NOW + timedelta(days=1))
    assert [r[:2] for r in ranges[1:]] == [(3, 3), (4, 4), (5, 5)]
    assert rolling.record_mined(ranges, 2, NOW + timedelta(days=20)) == ranges
    stored = rolling.stored_ranges(ranges)
    assert rolling.mined_ranges(stored) == ranges
    # A malformed entry is left out, never taken for a range.
    assert rolling.mined_ranges([*stored, [3, 1, NOW.isoformat()], ["1", 2, ""], 5]) == ranges
    assert rolling.mined_ranges("x") == []
    # A sync state's map keeps each address that holds a well-formed range.
    detail = {rolling.MINED_KEY: {URI: stored, "https://example.com/b": "x"}}
    assert rolling.mined_map(detail) == {URI: ranges}
    assert rolling.mined_map({rolling.MINED_KEY: "x"}) == rolling.mined_map({}) == {}


def test_a_recorded_copy_comes_due_before_its_window_ends() -> None:
    """Fails when the window end a mined decision carries is not its copy's, or falls
    before the decision comes due."""
    window = rolling.Rolling(14, True)
    copy = rolling.Recorded.of(3, NOW, window)
    assert copy == (3, rolling.decision_due(NOW, window), NOW + timedelta(days=14))
    assert copy.due < copy.ends


def test_an_edge_comes_due_by_its_revisions_range_or_at_once() -> None:
    """Fails when an edge is not stamped by the range holding its revision, or at once with
    none; when an edge the decision cascade's backfill wrote since mining was turned on,
    which cites revision 0, is stamped at once beside a range or later than the earliest
    of its address's; or when one it wrote before then, or with mining off, waits."""
    window = rolling.Rolling(14, True)
    since = NOW - timedelta(days=3)

    def stamp_at(ranges: list[rolling.Mined], revision: int, written: datetime | None) -> Any:
        return rolling.stamp_at(ranges, revision, window, NOW, written_at=written, since=since)

    ranges = rolling.record_mined([], 3, NOW - timedelta(days=1))
    assert stamp_at(ranges, 3, None) == rolling.decision_due(NOW - timedelta(days=1), window)
    # Mined before mining was turned on, or its range dropped once due: stamped now.
    assert stamp_at(ranges, 2, NOW) == NOW
    assert stamp_at([], 3, NOW) == NOW
    # The backfill's edge comes due with the earliest range, whichever revisions it holds,
    # read back as ClickHouse answers a time (naive UTC).
    ranges = rolling.record_mined(ranges, 1, NOW - timedelta(days=2))
    written = (since + timedelta(hours=1)).replace(tzinfo=None)
    assert stamp_at(ranges, 0, written) == rolling.decision_due(NOW - timedelta(days=2), window)
    assert stamp_at([], 0, written) == NOW
    # Written before mining was turned on (an older decision's), at no known time, or with
    # mining off: it may rest on a copy no range records, so it is stamped now.
    assert stamp_at(ranges, 0, since - timedelta(seconds=1)) == NOW
    assert stamp_at(ranges, 0, None) == NOW
    assert rolling.stamp_at(ranges, 0, window, NOW, written_at=written, since=None) == NOW


def test_an_edges_window_ends_by_its_revisions_range_or_is_unknown() -> None:
    """Fails when the window end a decision takes from another copy it rests on is not
    the one that copy's own decisions carry (`Recorded.ends`), when an edge no range
    judges, which is stamped at once, names one, or when one the backfill wrote ends later
    than its address's earliest range, or names one though written before mining was
    turned on."""
    window = rolling.Rolling(14, True)
    at, since = NOW - timedelta(days=1), NOW - timedelta(days=3)

    def window_end(ranges: list[rolling.Mined], revision: int, written: datetime) -> Any:
        return rolling.window_end(ranges, revision, window, written_at=written, since=since)

    ranges = rolling.record_mined([], 3, at)
    assert window_end(ranges, 3, since) == rolling.Recorded.of(3, at, window).ends
    assert window_end(ranges, 2, NOW) is None
    assert window_end([], 3, NOW) is None
    # The backfill's edge, citing revision 0, ends with its address's earliest range.
    ranges = rolling.record_mined(ranges, 5, NOW)
    assert window_end(ranges, 0, NOW) == at + timedelta(days=14)
    assert window_end([], 0, NOW) is None
    assert window_end(ranges, 0, since - timedelta(seconds=1)) is None


def test_the_maps_keyed_by_address_are_document_maps() -> None:
    """Fails when a sync-state map keyed by address stays whole in the state's head, which
    every write of the source rewrites."""
    from server.knowledge.domain.sources import DOCUMENT_MAPS

    by_address = {
        rolling.QUEUE_KEY,
        rolling.EXPIRED_KEY,
        rolling.MINED_KEY,
        rolling.TERMS_SPENT_KEY,
    }
    assert by_address <= DOCUMENT_MAPS


@pytest.mark.asyncio
async def test_a_cited_copys_window_end_is_read_from_its_sources_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the end of a cited copy's window is not read from the ranges its source
    recorded, when a copy of a source that is not rolling, or that is gone, names one, when
    the backfill's edge written before mining was turned on names one, or when a source is
    read more than once."""
    import json

    from server.knowledge.app import document_reads
    from server.knowledge.store import sources as source_store

    at = NOW - timedelta(days=2)
    since = at - timedelta(hours=1)  # when mining was turned on
    sources = {
        "drive": _source(kind_options={rolling.DAYS_KEY: 14}, mining_enabled_at=since.isoformat()),
        "wiki": dataclasses.replace(_source("notion"), name="wiki", source_id="s2"),
    }
    reads: list[tuple[str, Any]] = []

    async def get_source(org: str, ns: str, name: str, **kw: Any) -> Any:
        reads.append(("source", name))
        return sources.get(name)

    async def read_states(org: str, ns: str, by_name: Any, **kw: Any) -> Any:
        reads.append(("state", kw["entries"]))
        mined = {URI: rolling.stored_ranges(rolling.record_mined([], 3, at))}
        return {name: {"detail": json.dumps({rolling.MINED_KEY: mined})} for name in by_name}

    monkeypatch.setattr(source_store, "get_source", get_source)
    monkeypatch.setattr(source_store, "read_states", read_states)
    backfilled = ("docs", "drive", URI, 0, at)  # the backfill's edge, since mining is on
    cited = {
        ("docs", "drive", URI, 3, None),
        backfilled,
        ("docs", "drive", URI, 0, since - timedelta(hours=1)),  # written before mining
        ("docs", "drive", URI, 2, None),  # no range holds it
        ("docs", "wiki", "https://example.com/page", 1, None),  # not rolling
        ("docs", "gone", URI, 3, None),  # no source by the name
        ("docs", "", URI, 3, None),  # no source at all
    }
    ends = await document_reads.copy_window_ends("acme", cited)
    end = at + timedelta(days=14)
    assert ends == {("docs", "drive", URI, 3, None): end, backfilled: end}
    assert sorted(reads, key=str) == sorted(
        [
            ("source", "drive"),
            ("source", "gone"),
            ("source", "wiki"),
            ("state", {"drive": {rolling.MINED_KEY: [URI]}}),
        ],
        key=str,
    )


@pytest.mark.asyncio
async def test_a_cited_copy_of_a_worker_fed_source_ends_with_its_terms_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy of a source a worker feeds, whose card's terms bound its copies to
    7 days, carries no window end, as if its source kept copies for good."""
    import json

    from server.knowledge.app import document_reads, source_windows
    from server.knowledge.store import sources as source_store
    from tests.unit.test_source_uri_prefix import _assigned

    src = _assigned()
    at = NOW - timedelta(days=2)
    terms = json.dumps({"storage": "bounded", "bounded_days": 7})

    async def get_source(org: str, ns: str, name: str, **kw: Any) -> Any:
        return src if name == src.name else None

    async def read_states(org: str, ns: str, by_name: Any, **kw: Any) -> Any:
        mined = {URI: rolling.stored_ranges(rolling.record_mined([], 3, at))}
        return {name: {"detail": json.dumps({rolling.MINED_KEY: mined})} for name in by_name}

    async def read_cards(org: str, keys: Any, **_: Any) -> Any:
        return {tuple(k): {"terms_override": terms} for k in keys}

    monkeypatch.setattr(source_store, "get_source", get_source)
    monkeypatch.setattr(source_store, "read_states", read_states)
    monkeypatch.setattr(source_windows.catalog_store, "read_cards", read_cards)
    cited = (src.namespace, src.name, URI, 3, None)
    ends = await document_reads.copy_window_ends(src.org, {cited})
    assert ends == {cited: at + timedelta(days=7)}

"""The revisions of one item that reads were served: which entry each pair of the read
record belongs to, the window a read covers, and the sentences that say the counts.

Every rule is a pure function of `server/tasks/domain/revision_outcomes.py`; the form
of an MCP session's run is the one rule that also lives in SQL, so it is run there.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from server.core import ch_params
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, SKILL, ServedPair
from server.tasks.domain import revision_outcomes as ro
from server.tasks.domain.reliance import Revision
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL, is_session_run_id
from tests.unit.clickhouse_local import CLICKHOUSE, run

ROOT = Path(__file__).resolve().parents[2]
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
V3 = 1_780_000_000_000_000_003
H1 = "a" * 64
H2 = "b" * 64
T0 = datetime(2026, 3, 1, 12, 0, 0)
NOW = datetime(2026, 6, 1, 9, 30, 15, 250000)


def _pair(version: int, sha256: str, at: int = 0, receipts: int = 1) -> ServedPair:
    return ServedPair(version, sha256, receipts, T0 + timedelta(seconds=at))


# ------------------------------------------------------------------ entries


def test_versions_of_one_content_are_one_revision() -> None:
    """A row and its search document are written at different versions: one content is
    one revision under both. Grouped by version, the answer would list it twice."""
    entries = ro.entries_of([_pair(V1, H1, at=1), _pair(V2, H1, at=5), _pair(V3, H2, at=3)])

    assert [(e.revision, e.pairs, e.last_served) for e in entries] == [
        (Revision(H1, (V1, V2)), ((V1, H1), (V2, H1)), T0 + timedelta(seconds=5)),
        (Revision(H2, (V3,)), ((V3, H2),), T0 + timedelta(seconds=3)),
    ]


def test_reads_whose_revision_was_not_recorded_are_one_entry() -> None:
    """A passage hit and an item whose notes disagreed store neither a version nor a
    hash. They are one entry that is no revision, after a recorded one served in the
    same second."""
    entries = ro.entries_of([_pair(0, "", at=4, receipts=7), _pair(V1, H1, at=4)])

    assert [(e.revision, e.pairs) for e in entries] == [
        (Revision(H1, (V1,)), ((V1, H1),)),
        (None, ((0, ""),)),
    ]
    # Alone, they are still one entry, and not a recorded one.
    [alone] = ro.entries_of([_pair(0, "", at=4)])
    assert alone.revision is None


def test_a_hashless_read_at_a_version_two_revisions_hold_joins_neither() -> None:
    """A key several users' rows hold can store two contents at one version. A read of
    that version with no hash is not a read of either content: it is unrecorded."""
    entries = ro.entries_of(
        [_pair(V1, H1, at=1), _pair(V1, H2, at=2), _pair(V1, "", at=3), _pair(0, "", at=0)]
    )

    assert [(e.revision, e.pairs) for e in entries] == [
        (None, ((V1, ""), (0, ""))),
        (Revision(H2, (V1,)), ((V1, H2),)),
        (Revision(H1, (V1,)), ((V1, H1),)),
    ]


def test_a_hashless_read_joins_the_one_revision_that_lists_its_version() -> None:
    entries = ro.entries_of([_pair(V1, H1, at=1), _pair(V1, "", at=2), _pair(V2, "", at=0)])

    assert [(e.revision, e.pairs) for e in entries] == [
        (Revision(H1, (V1,)), ((V1, H1), (V1, ""))),
        # A version no hashed revision lists is a revision of its own.
        (Revision("", (V2,)), ((V2, ""),)),
    ]


def test_a_revision_held_by_hash_alone_has_no_versions_and_is_not_comparable() -> None:
    from server.tasks.app.revision_runs import _revision

    [entry] = ro.entries_of([_pair(0, H1, at=1)])
    assert entry.revision == Revision(H1, ())

    listed = _revision(MEMORY, entry, _counts())

    assert (listed.versions, listed.comparable, listed.revision_recorded) == ([], False, True)
    assert listed.written_at is None
    assert listed.statement.startswith("Held by its content alone: ")
    # The answer carries no hash.
    assert H1 not in listed.model_dump_json()


def test_entries_are_ordered_by_last_served_then_version_then_recorded_first() -> None:
    entries = ro.entries_of(
        [
            _pair(V1, H1, at=9),
            _pair(V3, H2, at=9),
            _pair(0, "", at=9),
            _pair(V2, "", at=10),
        ]
    )

    assert [e.revision for e in entries] == [
        Revision("", (V2,)),
        Revision(H2, (V3,)),
        Revision(H1, (V1,)),
        None,
    ]


def test_every_pair_is_in_exactly_one_entry() -> None:
    pairs = [
        _pair(V1, H1),
        _pair(V1, H2),
        _pair(V1, ""),
        _pair(V2, H1),
        _pair(V3, ""),
        _pair(0, H2),
        _pair(0, ""),
    ]

    placed = [pair for entry in ro.entries_of(pairs) for pair in entry.pairs]

    assert sorted(placed) == sorted((p.version, p.sha256) for p in pairs)


# ------------------------------------------------------------------ written_at


def test_written_at_is_the_lowest_versions_write_time_and_null_for_a_revision_number() -> None:
    from server.memory.app import curation
    from server.memory.store.rows import version_time

    revision = Revision(H1, (V1, V2))
    assert ro.written_at(MEMORY, revision) == version_time(V1)
    # The bounds are the curation's: a version outside them is no write time there either.
    for version, a_time in (
        (ro.WRITE_TIME_MIN_NS - 1, False),
        (ro.WRITE_TIME_MIN_NS, True),
        (ro.WRITE_TIME_END_NS - 1, True),
        (ro.WRITE_TIME_END_NS, False),
    ):
        assert (ro.written_at(MEMORY, Revision("", (version,))) is not None) is a_time, version
        assert (curation._version_time(version) is not None) is a_time, version
        if a_time:
            assert ro.written_at(MEMORY, Revision("", (version,))) == version_time(version)
    # A document's and a skill's version is a revision number, whatever its size.
    assert ro.written_at(DOCUMENT, Revision("", (3,))) is None
    assert ro.written_at(SKILL, Revision(H1, (V1,))) is None
    assert ro.written_at(MEMORY, Revision(H1, ())) is None
    assert ro.written_at(MEMORY, None) is None


# ------------------------------------------------------------------ the sentences


def _counts(**changed: int) -> object:
    from server.memory.domain.read_receipts import RevisionCounts

    counts = {"receipts": 3, "unlabelled": 0, "runs": 0, "session_runs": 0, "readers": 2}
    counts.update(changed)
    return RevisionCounts(1, **counts, first_served=T0, last_served=T0 + timedelta(hours=1))


def test_the_statement_says_each_count_and_each_unknown() -> None:
    first, last = "2026-03-01T12:00:00.000Z", "2026-03-01T13:00:00.000Z"

    def said(name: str, **counts: int) -> str:
        return ro.revision_statement(name, first_served_at=first, last_served_at=last, **counts)

    plural = said(
        ro.revision_name(MEMORY, Revision(H1, (V1,)), "2026-05-28T20:26:40.000Z"),
        receipts=5,
        readers=2,
        runs=3,
        session_runs=2,
        unlabelled_receipts=4,
    )
    assert plural == (
        "Written 2026-05-28T20:26:40.000Z. The record holds 5 reads of it by 2 readers, from"
        f" {first} to {last}. 3 runs read it. 2 MCP sessions read it under the session's own"
        " run, which holds no grade. 4 reads named no run."
    )
    singular = said(
        ro.revision_name(DOCUMENT, Revision("", (3, 4)), None),
        receipts=1,
        readers=1,
        runs=1,
        session_runs=1,
        unlabelled_receipts=1,
    )
    assert singular == (
        f"Revision 3. The record holds 1 read of it by 1 reader, from {first} to {last}."
        " 1 run read it. 1 MCP session read it under the session's own run, which holds no"
        " grade. 1 read named no run."
    )
    # A zero count has no sentence.
    quiet = said(
        ro.revision_name(MEMORY, None, None),
        receipts=2,
        readers=1,
        runs=0,
        session_runs=0,
        unlabelled_receipts=0,
    )
    assert quiet == (
        "Reads whose revision was not recorded. The record holds 2 reads of it by 1 reader,"
        f" from {first} to {last}."
    )
    # A memory whose lowest version is no write time is named by that version.
    assert ro.revision_name(MEMORY, Revision("", (7,)), None) == "Version 7."
    assert ro.revision_name(SKILL, Revision(H1, (2,)), None) == "Revision 2."
    assert ro.revision_name(MEMORY, Revision(H1, ()), None) == (
        "Held by its content alone: the record has no version for it, so it cannot be named"
        " in a comparison."
    )


def test_the_answers_statement_says_what_was_found_cut_and_listed() -> None:
    since, until = "2026-05-02T09:30:15.000Z", "2026-06-01T09:30:16.000Z"

    def said(**facts: object) -> str:
        facts = {"recorded": 0, "unrecorded": False, "cut": False, "more_than": None, **facts}
        return ro.answer_statement("memory", since, until, **facts)  # type: ignore[arg-type]

    assert said() == (
        f"No served read of this memory is on record from {since} to {until}. An item that"
        " was never served and one that does not exist answer alike."
    )
    assert said(recorded=1) == (
        f"The record holds reads of 1 revision of this memory from {since} to {until}."
    )
    assert said(recorded=3, unrecorded=True, more_than=2) == (
        f"The record holds reads of 3 revisions of this memory from {since} to {until}."
        " Some reads recorded no revision; they are one entry."
        " The 2 served most recently are listed."
    )
    assert said(unrecorded=True) == (
        f"The record holds reads of this memory from {since} to {until}."
        " Some reads recorded no revision; they are one entry."
    )
    assert said(recorded=40, cut=True, more_than=10) == (
        f"The record holds reads of more revisions of this memory from {since} to {until}"
        " than one read takes: the oldest are left out and the total is not known."
        " The 10 served most recently are listed."
    )


# ------------------------------------------------------------------ the session form

_LABELS = [
    "mcp-" + "0" * 40,
    "mcp-" + "9af3" * 10,
    "mcp-" + "0" * 39,
    "mcp-" + "0" * 41,
    "MCP-" + "0" * 40,
    "mcp-" + "A" * 40,
    "mcp-" + "g" * 40,
    "x-mcp-" + "0" * 40,
    "mcp-" + "0" * 40 + "\n",
    "run-1",
    "-",
    "",
]


@needs_clickhouse
def test_the_session_form_in_sql_matches_the_python_check() -> None:
    """The counts tell a session's own run from a run by `match`: a label the two forms
    disagree on would count under `runs` in one read and under `session_runs` in
    another."""
    rows = run(
        [],
        "SELECT label, match(label, {form:String}) AS session"
        " FROM (SELECT arrayJoin({labels:Array(String)}) AS label)",
        {"form": SESSION_RUN_ID_SQL, "labels": _LABELS},
    )

    assert len(rows) == len(_LABELS)
    for row in rows:
        assert bool(row["session"]) is is_session_run_id(row["label"]), row["label"]
    assert sum(1 for row in rows if row["session"]) == 2


# ------------------------------------------------------------------ the bounds


def test_the_pair_cap_fits_one_parameter() -> None:
    """The second read binds the listed entries' pairs as one parameter."""
    longest = [(2**64 - 1, "f" * 64)] * ro.PAIR_CAP

    assert ch_params.fits(longest)
    assert not ch_params.fits(longest * 2)


def test_the_window_defaults_rounds_and_refuses() -> None:
    days = timedelta(days=1)
    # No bound: 30 days up to now, `until` ending after now's second.
    assert ro.window_of(None, None, NOW) == (
        datetime(2026, 5, 2, 9, 30, 15),
        datetime(2026, 6, 1, 9, 30, 16),
    )
    # An `until` later than now is now; an aware bound is read in UTC.
    later = (NOW + days).replace(tzinfo=UTC)
    since = datetime(2026, 5, 30, 11, 0, 0, 900000, tzinfo=timezone(timedelta(hours=2)))
    assert ro.window_of(since, later, NOW) == (
        datetime(2026, 5, 30, 9, 0, 0),
        datetime(2026, 6, 1, 9, 30, 16),
    )
    # `until` on a whole second is exclusive as given.
    whole = datetime(2026, 5, 31, 0, 0, 0)
    assert ro.window_of(whole - days, whole, NOW) == (whole - days, whole)

    backwards = "since must be before until and before now"
    assert ro.window_of(whole, whole, NOW) == backwards
    assert ro.window_of(whole, whole - days, NOW) == backwards
    assert ro.window_of(NOW + days, None, NOW) == backwards
    too_long = "the window spans at most 190 days, as long as a read receipt is kept; shorten it"
    assert ro.window_of(NOW - 191 * days, None, NOW) == too_long
    assert isinstance(ro.window_of(NOW - 190 * days, None, NOW), tuple)
    # An offset that takes a bound out of the calendar is refused, not raised.
    edge = datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert isinstance(ro.window_of(None, edge, NOW), str)
    start = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
    assert isinstance(ro.window_of(start, None, NOW), str)
    # A window that starts before 1970 is refused: a receipt's time cannot hold the bound,
    # and the statement would fail on it.
    out_of_range = "since and until must be dates between 1970 and 9999"
    assert ro.window_of(datetime(1, 1, 1), datetime(1, 2, 1), NOW) == out_of_range
    before = datetime(1969, 12, 31, 23, 59, 59)
    assert ro.window_of(before, datetime(1970, 1, 2), NOW) == out_of_range
    assert isinstance(ro.window_of(datetime(1970, 1, 1), datetime(1970, 1, 2), NOW), tuple)
    # So is an `until` whose default start falls before 1970, or out of the calendar.
    assert ro.window_of(None, datetime(1970, 1, 10), NOW) == out_of_range
    assert ro.window_of(None, datetime(1, 1, 5), NOW) == out_of_range


def test_the_longest_window_is_the_records_retention() -> None:
    schema = (ROOT / "schemas" / "schema.sql").read_text(encoding="utf-8")
    table = schema.split("CREATE TABLE IF NOT EXISTS loom.read_receipts\n", 1)[1].split(";", 1)[0]
    [days] = re.findall(r"TTL ts \+ toIntervalDay\((\d+)\)", table)

    assert int(days) == ro.MAX_WINDOW_DAYS
    assert ro.DEFAULT_WINDOW_DAYS <= ro.MAX_WINDOW_DAYS

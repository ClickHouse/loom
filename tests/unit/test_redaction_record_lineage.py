"""The decision records a redaction deletes with the versions it scrubs.

`decision.record` writes a version's row and a typed record from one payload, and a
record carries no memory version. `records_of_versions` names the records of the
redacted versions by the stamp they were first written at and by the text they state,
and never the live head's record.
"""

from __future__ import annotations

import json

from server.core.hashing import sha256_value
from server.memory.domain.decision_rederive import stripped
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.redaction_lineage import RecordStamp, Version, records_of_versions


def _fields(outcome: str) -> dict[str, str]:
    return {
        "category": "storage",
        "scenario": "which store holds the sessions",
        "reasoning": "it fits the write rate",
        "outcome": outcome,
        "alternatives": "one file per session\na key-value store",
    }


def _sha(outcome: str, *, proposed: bool = False) -> str:
    """The content hash of the row `decision.record` writes for these fields."""
    return sha256_value(memory_value(_fields(outcome), proposed=proposed))


def _record(record_id: str, first_version: int, outcome: str) -> RecordStamp:
    fields = json.dumps(_fields(outcome), sort_keys=True)
    return RecordStamp(record_id, first_version, fields, "decision")


def test_serial_writes_map_one_record_to_each_version() -> None:
    """Three decisions under one key: each version's record is the one stamped between
    its row and the next write. A rule that took every older record of the key would
    return two for the middle version."""
    history = [Version(10, _sha("a")), Version(20, _sha("b")), Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "b"), _record("r3", 31, "c")]
    assert records_of_versions(history, [10], records, live=30) == ["r1"]
    assert records_of_versions(history, [20], records, live=30) == ["r2"]


def test_a_version_written_by_an_update_maps_no_record() -> None:
    """A version `memory.update_by_id` wrote has no record of its own, and no record
    states its text."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64), Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r3", 31, "c")]
    assert records_of_versions(history, [20], records, live=30) == []


def test_the_record_written_before_an_update_goes_with_its_version() -> None:
    """The row was revised without a new record: the key's active record was written
    with the older version and is deleted with it."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64)]
    assert records_of_versions(history, [10], [_record("r1", 11, "a")], live=20) == ["r1"]


def test_two_overlapping_writes_map_by_text() -> None:
    """Two calls wrote the key at once: the first call's record landed after the second
    call's row, outside its own version's span. Its statement still has its version's
    hash, whether a later write or the second call's row is the live head."""
    overlapping = [Version(10, _sha("a")), Version(12, _sha("b"))]
    records = [_record("rb", 13, "b"), _record("ra", 14, "a")]
    later = [*overlapping, Version(30, _sha("c"))]
    assert records_of_versions(later, [10], [*records, _record("r3", 31, "c")], live=30) == ["ra"]
    assert records_of_versions(overlapping, [10], records, live=12) == ["ra"]


def test_a_record_in_the_span_that_states_another_version_stays() -> None:
    """The other call's record of two overlapping writes sits in the redacted version's
    span and states a version nobody redacted: its stamp does not make it the redacted
    version's record."""
    history = [Version(10, _sha("a")), Version(12, _sha("b")), Version(30, _sha("c"))]
    records = [_record("rb", 13, "b"), _record("ra", 14, "a"), _record("r3", 31, "c")]
    assert records_of_versions(history, [12], records, live=30) == ["rb"]


def test_a_head_record_stamped_below_its_row_stays() -> None:
    """A row is stamped above the head it replaces, the record on the writer's own
    clock: after a head from a faster clock, the new head's record is stamped below its
    row and inside an older version's span. It states the head's text and stays."""
    history = [Version(100, _sha("a")), Version(1000, _sha("b")), Version(1002, _sha("c"))]
    records = [_record("r0", 101, "a"), _record("r1", 1001, "b"), _record("r2", 961, "c")]
    assert records_of_versions(history, [100], records, live=1002) == ["r0"]


def test_a_later_copys_record_goes_with_the_named_version() -> None:
    """A delete copies the text into a tombstone version, and a restatement of the same
    decision writes a copy with a record of its own: the copies are redacted with the
    named version, and so are their records."""
    deleted = [Version(10, _sha("a")), Version(20, _sha("a"))]
    assert records_of_versions(deleted, [10, 20], [_record("r1", 11, "a")], live=None) == ["r1"]
    restated = [*deleted, Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "a"), _record("r3", 31, "c")]
    assert records_of_versions(restated, [10, 20], records, live=30) == ["r1", "r2"]


def test_the_live_heads_record_is_never_returned() -> None:
    """The head is not redacted, whatever its record states: a head that states the
    redacted text again keeps its record, and so does a head that only differs from the
    redacted version by its stage (a record does not hold the stage)."""
    again = [Version(10, _sha("a")), Version(20, _sha("b")), Version(30, _sha("a"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "b"), _record("r3", 31, "a")]
    assert records_of_versions(again, [10], records, live=30) == ["r1"]
    staged = [Version(10, _sha("a", proposed=True)), Version(20, _sha("a"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "a")]
    assert records_of_versions(staged, [10], records, live=20) == ["r1"]


def test_a_head_that_copies_the_named_version_keeps_the_record() -> None:
    """A pin, a touch or an entity pass copies the head without a new record: the record
    written with the first version of that run is the live head's, so redacting a
    version of the run deletes none."""
    history = [Version(10, _sha("a")), Version(20, _sha("a")), Version(30, _sha("a"))]
    records = [_record("r1", 11, "a")]
    assert records_of_versions(history, [10], records, live=30) == []
    assert records_of_versions(history, [20], records, live=30) == []
    # Once the key is deleted there is no head, and the record goes with its version.
    assert records_of_versions(history, [10, 20, 30], records, live=None) == ["r1"]


def test_a_copy_a_racing_write_left_is_found_by_its_text() -> None:
    """A re-decision that copied the redacted record while it was purged leaves a row
    stamped after the new head's. It states the redacted text and not the head's, so a
    repeat of the redaction returns it."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64), Version(30, _sha("c"))]
    records = [_record("r3", 31, "c"), _record("r1", 32, "a")]
    assert records_of_versions(history, [10], records, live=30) == ["r1"]


def test_a_head_without_a_hash_keeps_every_record_from_its_stamp_on() -> None:
    """A head row written before content hashes names no text to compare: a record
    first written at or after its stamp stays."""
    history = [Version(10, _sha("a")), Version(20, "0")]
    records = [_record("r1", 11, "a"), _record("late", 21, "a")]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_a_version_the_redaction_leaves_keeps_its_record() -> None:
    """X at 10, Y at 20, X written again at 30 and Z at 40, the live head: version 30 is
    no copy of 10, so a redaction of 10 leaves it, and its record stays though it states
    the redacted text."""
    history = [
        Version(10, _sha("x")),
        Version(20, _sha("y")),
        Version(30, _sha("x")),
        Version(40, _sha("z")),
    ]
    records = [
        _record("r11", 11, "x"),
        _record("r21", 21, "y"),
        _record("r31", 31, "x"),
        _record("r41", 41, "z"),
    ]
    assert records_of_versions(history, [10], records, live=40) == ["r11"]


def test_a_version_an_earlier_redaction_scrubbed_gives_up_its_record() -> None:
    """X at 10 and its copy at 15, the head: a redaction of 10 keeps record 11, the
    head's. Once Y at 20 is the head, or a delete tombstones the key at 20, a redaction
    of version 15 takes record 11 too: version 10 reads as redacted. Fails when a version
    counts as redacted only when this call names it."""
    records = [_record("r11", 11, "x"), _record("r21", 21, "y")]
    pinned = [Version(10, _sha("x")), Version(15, _sha("x"))]
    assert records_of_versions(pinned, [10], records, live=15) == []
    scrubbed = [Version(10, _sha("x"), redacted=True), Version(15, _sha("x"))]
    moved_on = [*scrubbed, Version(20, _sha("y"))]
    assert records_of_versions(moved_on, [15], records, live=20) == ["r11"]
    deleted = [*scrubbed, Version(20, _sha("x"), tombstoned=True)]
    assert records_of_versions(deleted, [15, 20], records[:1], live=None) == ["r11"]


def test_a_rewrite_after_a_delete_gives_up_the_deleted_versions_record() -> None:
    """X at 10, deleted at 15, written again at 20 and replaced by Y at 30, the head: an
    earlier redaction of 10 and 15 kept record 11 while 20 was the head, and a redaction
    of 20 takes it with record 21."""
    history = [
        Version(10, _sha("x"), redacted=True),
        Version(15, _sha("x"), tombstoned=True, redacted=True),
        Version(20, _sha("x")),
        Version(30, _sha("y")),
    ]
    records = [_record("r11", 11, "x"), _record("r21", 21, "x"), _record("r31", 31, "y")]
    assert records_of_versions(history[:3], [10, 15], records[:2], live=20) == []
    assert records_of_versions(history, [20], records, live=30) == ["r11", "r21"]


def test_a_doubtful_record_goes_only_when_both_versions_of_its_text_are_scrubbed() -> None:
    """C at 50, A at 100, B at 1000 from a faster clock and C again at 1002, the head,
    whose record is stamped at 961, below A's version: a live version of other text lies
    between version 50 and the record, and the head holds its text, so the record could
    be either's and a redaction of 50 keeps it. Fails when a record goes with the newest
    version at or before its stamp holding its text."""
    history = [
        Version(50, _sha("c")),
        Version(100, _sha("a")),
        Version(1000, _sha("b")),
        Version(1002, _sha("c")),
    ]
    records = [
        _record("r51", 51, "c"),
        _record("r101", 101, "a"),
        _record("r1001", 1001, "b"),
        _record("r961", 961, "c"),
    ]
    assert records_of_versions(history, [50], records, live=1002) == ["r51"]


def test_a_record_of_overlapping_calls_stays_while_its_earlier_version_is_unscrubbed() -> None:
    """X at 10, Y at 20 from an overlapping call, a record of X stamped at 22, after that
    call's row, X again at 30 (record 31) and Z at 40, the head. A redaction of 30 purges
    record 31 alone: record 22 could be version 10's, which no redaction scrubbed, or
    version 30's. Once 10 is redacted too, record 22 goes. Fails when a doubtful record
    goes with the later version alone: record 22 is purged with version 30 (2)."""
    history = [
        Version(10, _sha("x")),
        Version(20, _sha("y")),
        Version(30, _sha("x")),
        Version(40, _sha("z")),
    ]
    records = [_record("r22", 22, "x"), _record("r31", 31, "x"), _record("r41", 41, "z")]
    assert records_of_versions(history, [30], records, live=40) == ["r31"]
    assert records_of_versions(history, [10, 30], records, live=40) == ["r22", "r31"]


def test_a_text_redacted_under_the_other_name_takes_the_records_no_version_here_holds() -> None:
    """A redaction of a version stored under the key's other name names its text: a
    record that states it and no text of a version here goes, and one that states the
    text of a version here is paired with that version."""
    records = [_record("r11", 11, "x"), _record("r21", 21, "y")]
    apart = [Version(20, _sha("y"))]
    assert records_of_versions(apart, [], records, live=20, apart_texts=[_sha("x")]) == ["r11"]
    held = [Version(20, _sha("x"))]
    assert records_of_versions(held, [], records[:1], live=20, apart_texts=[_sha("x")]) == []


def test_a_record_whose_text_no_version_here_holds_is_paired_with_none() -> None:
    """X at 10 (record r11), the target deleted at 21 by a previous build's labelled write
    of Y beside it, whose record r22 states Y, and Z at 30, the live head. A redaction of
    version 10 takes r11 alone: no version here holds Y, so r22 belongs to the version
    stored apart and goes only when that version is redacted, which names its text. A
    record an erasure scrubbed states no text and is paired by its stamp."""
    history = [Version(10, _sha("x")), Version(21, _sha("x"), tombstoned=True)]
    history.append(Version(30, _sha("z")))
    records = [_record("r11", 11, "x"), _record("r22", 22, "y")]
    assert records_of_versions(history, [10, 21], records, live=30) == ["r11"]
    assert records_of_versions(history, [], records, live=30, apart_texts=[_sha("y")]) == ["r22"]
    scrubbed = RecordStamp("r22", 22, json.dumps({"outcome": "", "scrubbed": True}), "decision")
    assert records_of_versions(history, [10, 21], [scrubbed], live=30) == ["r22"]


def test_a_record_an_erasure_emptied_goes_only_with_a_redaction_naming_its_version() -> None:
    """X at 10 and Y at 20, each with its record, W at 15 with none, and Z at 30, the
    head. A person erasure emptied record 11, marked it scrubbed, redacted version 10 and
    keeps the record: paired by its stamp with version 10, it goes with a redaction that
    names version 10 and stays at one of version 20 or 15. The decision cascade's strip
    empties a record's texts unmarked and redacts the versions that held them: the record
    states the empty statement, which no version holds, so no redaction pairs it with the
    version the cascade redacted. Fails when a later redaction takes a kept record with a
    version an earlier erasure redacted."""
    history = [
        Version(10, _sha("x"), redacted=True),
        Version(15, _sha("w")),
        Version(20, _sha("y")),
        Version(30, _sha("z")),
    ]
    scrubbed = RecordStamp("r11", 11, json.dumps({"outcome": "", "scrubbed": True}), "decision")
    records = [scrubbed, _record("r21", 21, "y")]
    assert records_of_versions(history, [20], records, live=30) == ["r21"]
    assert records_of_versions(history, [15], records, live=30) == []
    assert records_of_versions(history, [10], records, live=30) == ["r11"]
    strip = RecordStamp("r11", 11, json.dumps(stripped(_fields("x"), ())), "decision")
    assert records_of_versions(history, [20], [strip, records[1]], live=30) == ["r21"]
    assert records_of_versions(history, [10, 15], [strip], live=30) == []


def test_a_scrubbed_records_pending_removal_waits_for_a_call_naming_its_version() -> None:
    """X at 10 (record 11) and X again at 12, the head: a writer's redaction of 10 keeps
    record 11, of the head's run. An erasure then scrubs record 11 and leaves version 10
    as it was, since the head shares it. Once Z at 30 is the head, a redaction of 12 keeps
    record 11, and one that names 10 takes it. Fails when a scrubbed record goes with a
    version an earlier redaction scrubbed."""
    history = [
        Version(10, _sha("x"), redacted=True),
        Version(12, _sha("x")),
        Version(30, _sha("z")),
    ]
    scrubbed = RecordStamp("r11", 11, json.dumps({"outcome": "", "scrubbed": True}), "decision")
    assert records_of_versions(history, [12], [scrubbed], live=30) == []
    assert records_of_versions(history, [10, 12], [scrubbed], live=30) == ["r11"]


def test_a_record_that_is_not_an_object_is_matched_by_its_stamp_alone() -> None:
    history = [Version(10, _sha("a")), Version(20, _sha("b"))]
    records = [
        RecordStamp("r1", 11, "not json", "decision"),
        RecordStamp("r2", 21, "[]", "hypothesis"),
    ]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_a_version_or_a_record_read_twice_counts_once() -> None:
    history = [Version(10, _sha("a")), Version(10, _sha("a")), Version(20, _sha("b"))]
    records = [_record("r1", 11, "a"), _record("r1", 11, "a")]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_the_statement_of_a_record_is_the_rows_text() -> None:
    """The record stores its alternatives as lines and the payload as a list: both read
    as one statement, so a stored record hashes to the row written from its payload."""
    payload = {**_fields("a"), "alternatives": ["one file per session", "a key-value store"]}
    assert sha256_value(memory_value(payload)) == _sha("a")

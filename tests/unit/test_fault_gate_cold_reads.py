"""I4 on content shards (scripts/gates/testsupport/fault_gate/cold_reads.py): a search that
reads a byte of a scanned table from the object store, loads a mark or a primary index, or
misses the mark cache fails, unless a window a case recorded holds it; a search whose only
source reads are keyed tables' data files passes, as does every statement of another op."""

from __future__ import annotations

from scripts.gates.testsupport.fault_gate.cold_reads import (
    SourceRead,
    Statement,
    Window,
    judge,
)
from scripts.gates.testsupport.fault_gate.oracle import Report


def _search(
    query_id: str, *, shard: str = "pooled-1", misses: int = 0, loads: int = 0
) -> Statement:
    return Statement(shard, query_id, "knowledge.search", 100.0, misses, loads)


def _read(query_id: str, table: str, file: str, *, shard: str = "pooled-1") -> SourceRead:
    return SourceRead(shard, query_id, table, file, 4096)


def _judge(
    statements: list[Statement], reads: list[SourceRead], windows: tuple[Window, ...] = ()
) -> Report:
    report = Report()
    judge(statements, reads, windows, report)
    return report


def test_a_search_reading_only_keyed_data_files_passes() -> None:
    reads = [
        _read("q1", "heads", "data.bin"),
        _read("q1", "vectors", "q8.bin"),
        _read("q1", "segments", "text.bin"),
    ]
    report = _judge([_search("q1")], reads)
    assert report.violations == [] and report.notes == []


def test_a_search_reading_a_scanned_table_from_the_object_store_fails() -> None:
    for table in ("vector_codes", "vector_centres"):
        report = _judge([_search("q1")], [_read("q1", table, "data.bin")])
        assert [str(v) for v in report.violations] == [
            f"I4 statement q1 on pooled-1 (knowledge.search): read a scanned table:"
            f" {table}/data.bin (4096 B)"
        ]


def test_a_search_loading_a_mark_or_a_primary_index_of_any_table_fails() -> None:
    reads = [
        _read("q1", "heads", "data.cmrk4"),
        _read("q2", "vectors", "q8.mrk2"),
        _read("q3", "heads", "primary.cidx"),
        _read("q4", "segments", "primary.idx"),
    ]
    report = _judge([_search(q) for q in ("q1", "q2", "q3", "q4")], reads)
    assert [(v.ref.split()[1], v.detail.split(":")[0]) for v in report.violations] == [
        ("q1", "loaded a mark"),
        ("q2", "loaded a mark"),
        ("q3", "loaded a primary index"),
        ("q4", "loaded a primary index"),
    ]


def test_a_search_that_missed_the_mark_cache_or_loaded_a_primary_index_fails() -> None:
    report = _judge([_search("q1", misses=2), _search("q2", loads=1)], [])
    assert [(v.ref.split()[1], v.detail) for v in report.violations] == [
        ("q1", "missed the mark cache 2 times"),
        ("q2", "loaded 1 primary index files"),
    ]


def test_a_source_read_of_a_file_no_table_holds_fails_naming_its_object() -> None:
    report = _judge([_search("q1")], [_read("q1", "", "/var/lib/clickhouse/objects/abc/def")])
    assert [v.detail for v in report.violations] == [
        "read a file no table holds now: /var/lib/clickhouse/objects/abc/def (4096 B)"
    ]


def test_reads_are_matched_to_their_own_shard_and_statement() -> None:
    reads = [
        _read("q1", "vector_codes", "data.bin", shard="pooled-2"),
        _read("q9", "vector_codes", "data.bin"),
    ]
    assert _judge([_search("q1")], reads).violations == []


def test_a_statement_of_another_op_is_not_judged() -> None:
    other = Statement("pooled-1", "q1", "knowledge.add", 100.0, 3, 1)
    assert _judge([other], [_read("q1", "vector_codes", "data.bin")]).violations == []


def test_a_cold_read_inside_a_window_on_its_shard_is_noted_not_gated() -> None:
    reads = [_read("q1", "vector_codes", "data.bin"), _read("q2", "vector_codes", "data.bin")]
    late = Statement("pooled-1", "q2", "knowledge.search", 200.0, 0, 0)
    windows = [
        Window("pooled-1", "a new part before the warm read", 90.0, 110.0),
        Window("pooled-2", "an unplanned switch", 0.0, 300.0),
    ]
    report = _judge([_search("q1"), late], reads, tuple(windows))
    assert [v.ref for v in report.violations] == ["statement q2 on pooled-1 (knowledge.search)"]
    assert report.notes == [
        "I4 statement q1 on pooled-1 (knowledge.search) in a new part before the warm read:"
        " read a scanned table: vector_codes/data.bin (4096 B)"
    ]

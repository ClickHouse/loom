"""A ReplacingMergeTree keeps the row with the highest version under FINAL, so
every writer of a table must stamp versions in one unit. A millisecond version
written after a nanosecond one is a million times smaller and never wins: the
later edit is lost without an error.

The unit is nanoseconds. A `UInt64` version column defaults to a nanosecond
clock or has no default (every writer sends it), and no server writer builds a
version from `timestamp() * 1000`.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.unit.schema_ddl import columns, ddl, engine, tables

ROOT = Path(__file__).resolve().parents[2]

_ENGINE_ARGS = re.compile(r"^ENGINE = ReplacingMergeTree\((\w+)", re.M)
_MS_VERSION = re.compile(r"\.timestamp\(\)\s*\*\s*1_?000\)")
# Millisecond times that are no row version, with the count of their lines.
_NOT_A_VERSION = {
    # `turn_ms`: a transcript turn's time, compared with the plugin's off-record spans,
    # which are milliseconds (`turnMs`); no table stores it.
    "server/cli/client_state.py": 1,
    # `row_key`: an audit row's `ts` in a verification walk's keyset, bound back through
    # `fromUnixTimestamp64Milli`; no table stores it.
    "server/insights/store/audit.py": 1,
    # `_epoch_ms`: an erasure re-verify's census time, compared with the times
    # `vi.stamp_ms` reads from a document index state row's detail (when its centroids
    # were taken, when a re-centre's first hold was written); no table stores it.
    "server/knowledge/app/vector_ivf_maintenance.py": 1,
    # `due_ms`: the time a mail copy's access list must be read again before, compared in a
    # read with the copy's list read time; no table stores it.
    "server/knowledge/app/mail_ingest.py": 1,
    # `_millis`: a link's newest assertion time in its place in a node's served links; no
    # table stores it.
    "server/knowledge/domain/item_links.py": 1,
    # `deleted_ms`: a tombstone's time, compared with an audit row's
    # `toUnixTimestamp64Milli(ts)`; no table stores it.
    "server/knowledge/store/deletions.py": 1,
    # `count_stale_lists`' cutoffs: each source's cutoff (now less its bound) in epoch
    # milliseconds, compared in a read with a copy's `toUnixTimestamp64Milli` list read
    # time. `_millis`: the span a declaration's audit row is looked up in, bound back
    # through `fromUnixTimestamp64Milli`. No table stores either.
    "server/knowledge/store/sources.py": 2,
    # `clock_ms`: the present on the clock the processes' beats are judged on, compared
    # with the age in milliseconds of an older build's newest beat
    # (`instances.read_below`); a walk's cursor keeps it as the time the walk or its lap
    # began, and no row takes it as a version.
    "server/memory/app/key_walk.py": 1,
    # `decided_ms`: a decision's time in entity.history's page cursor by entity; no table
    # stores it.
    "server/memory/domain/entity_history_cursor.py": 1,
}


def _unit(expr: str) -> str:
    if "Milli" in expr:
        return "ms"
    if "Nano" in expr or "* 1000000000" in expr:
        return "ns"
    return "unknown"


def _integer_versions() -> dict[str, str | None]:
    """`{table: default expression or None}` for every ReplacingMergeTree whose
    version column is an integer (DateTime versions are seconds by type)."""
    out: dict[str, str | None] = {}
    for name in tables():
        if engine(name) != "ReplacingMergeTree":
            continue
        m = _ENGINE_ARGS.search(ddl(name))
        if m is None:
            continue
        spec = columns(name)[m.group(1)]
        if not spec.startswith("UInt64"):
            continue
        d = re.search(r"\b(?:DEFAULT|MATERIALIZED) (.+?)(?: CODEC\(.*)?$", spec)
        out[name] = d.group(1) if d else None
    return out


def test_integer_versions_default_to_nanoseconds_or_to_nothing() -> None:
    units = {n: _unit(e) for n, e in _integer_versions().items() if e is not None}
    assert len(units) > 40
    assert not {n: u for n, u in units.items() if u == "unknown"}
    assert not sorted(n for n, u in units.items() if u == "ms")


def test_no_writer_builds_a_millisecond_version() -> None:
    found: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        hits = [line for line in path.read_text().splitlines() if _MS_VERSION.search(line)]
        if hits:
            found[path.relative_to(ROOT).as_posix()] = len(hits)
    assert found == _NOT_A_VERSION, found


def test_the_unit_classifier() -> None:
    assert _unit("toUnixTimestamp64Milli(now64(3))") == "ms"
    assert _unit("toUInt64(toUnixTimestamp64Nano(now64(9)))") == "ns"
    assert _unit("toUnixTimestamp(updated_at) * 1000000000") == "ns"
    assert _MS_VERSION.search("version = int(now.timestamp() * 1000)")
    assert not _MS_VERSION.search("ms = int((time.monotonic() - t0) * 1000)")

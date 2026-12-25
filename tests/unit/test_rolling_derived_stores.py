"""Every store outside the two purge maps that could hold text derived from a rolling
copy is named in `rolling.DERIVED_STORES`, with why it needs no removal step: the answer
caches and the curator's queue are never written from a rolling copy, and the summaries,
the embedding cache and the miss logs hold no text of one; or that it has none and keeps
such text to its own TTL, as the search trace log keeps a query Loom composed. A new
writer of a summary row, or a column that could carry a copy's text, fails here first."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain import rolling
from server.knowledge.store.document_purge import PURGED_TABLES
from server.memory.store.decision_purge import DECISION_PURGE_TABLES
from tests.unit import schema_ddl

ROOT = Path(__file__).resolve().parents[2]
SUMMARIES = {"loom.session_summaries", "loom.entity_summaries"}
TEXT_COLUMNS = {"content", "text", "snippet", "excerpt", "passage", "answer"}
# The behaviour test that shows each store never written from a rolling copy.
NEVER_WRITTEN_TESTS = {
    "loom.llm_response_cache": "tests/unit/test_rolling_ask_cache.py",
    "loom.learnings_queue": "tests/unit/test_curator_drafts.py",
}


def _calls(name: str) -> set[str]:
    """The files under server/ that call `name` (its definition is no call)."""
    call = re.compile(rf"(?<!def )\b{name}\(")
    return {
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        if call.search(path.read_text())
    }


def test_every_store_is_a_table_outside_the_purge_maps_with_a_reason() -> None:
    purged = {t.removeprefix("pg:").removeprefix("copy:") for t in PURGED_TABLES}
    decided = {t.removeprefix("pg:") for t in DECISION_PURGE_TABLES}
    for table, (cls, reason) in rolling.DERIVED_STORES.items():
        assert table.removeprefix("loom.") in schema_ddl.tables(), table
        assert table not in purged and table not in decided, table
        assert cls in (rolling.NEVER_WRITTEN, rolling.NO_COPY_TEXT, rolling.KEPT_TO_TTL), table
        assert len(reason) >= 20, table


def test_a_store_that_holds_no_copy_text_has_no_text_column() -> None:
    for table, (cls, _) in rolling.DERIVED_STORES.items():
        if cls == rolling.NO_COPY_TEXT and table not in SUMMARIES:
            found = set(schema_ddl.columns(table.removeprefix("loom."))) & TEXT_COLUMNS
            assert not found, (table, found)


def test_only_the_trace_log_keeps_copy_text_to_its_ttl_and_it_has_one() -> None:
    kept = {t for t, (c, _) in rolling.DERIVED_STORES.items() if c == rolling.KEPT_TO_TTL}
    assert kept == {"loom.search_trace_log"}
    for table in kept:
        assert schema_ddl.ttl(table.removeprefix("loom.")), table


def test_only_the_known_writers_build_a_summary_row() -> None:
    assert _calls("build_entity_summary_row") == set()
    assert _calls("build_session_summary_row") == {
        "server/memory/app/session_summary.py",
        "server/memory/app/evidence_transfer.py",
    }


def test_each_store_never_written_from_a_copy_names_its_behaviour_test() -> None:
    never = {t for t, (cls, _) in rolling.DERIVED_STORES.items() if cls == rolling.NEVER_WRITTEN}
    assert never == set(NEVER_WRITTEN_TESTS)
    for test in NEVER_WRITTEN_TESTS.values():
        assert (ROOT / test).is_file(), test

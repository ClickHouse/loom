"""The speaker census: which tables a speaker erasure counts, and which step a residue
key reopens. Its counts are `speaker_saga.speaker_residue`, never a table predicate."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION, SPEAKER_ERASURE_MIGRATION
from server.erasure.store import census, steps_ledgers

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def test_the_speaker_erasure_gate_names_its_migration() -> None:
    [migration] = MIGRATIONS.glob("*_speaker_suppressions.sql")
    assert int(migration.name.split("_", 1)[0]) == SPEAKER_ERASURE_MIGRATION


def _statements(migration: Path) -> str:
    lines = [ln.strip() for ln in migration.read_text().splitlines() if not ln.startswith("--")]
    return " ".join(s for s in lines if s)


def test_the_per_item_gate_names_the_migration_past_the_outside_rows_columns() -> None:
    """The gate is a file of no statement above the one that adds the outside rows'
    columns and the one that indexes the label sets the preview's search from the person's
    copies reads: the first build that records the copies and erases them as sources."""
    [columns] = MIGRATIONS.glob("*_person_erasure_per_item_rows.sql")
    assert _statements(columns) == (
        "ALTER TABLE loom.speaker_outside_rows"
        " ADD COLUMN IF NOT EXISTS `per_item` UInt8 DEFAULT 0,"
        " ADD COLUMN IF NOT EXISTS `mirror_line` LowCardinality(String) DEFAULT '';"
    )
    [indexed] = MIGRATIONS.glob("*_person_erasure_mirrored_rows.sql")
    index = (
        "ADD INDEX IF NOT EXISTS label_set_bloom label_set_id"
        " TYPE bloom_filter(0.01) GRANULARITY 4;"
    )
    assert _statements(indexed) == (
        f"ALTER TABLE loom.memory {index} ALTER TABLE loom.memory_versions {index}"
    )
    [gate] = MIGRATIONS.glob("*_person_erasure_copies_gate.sql")
    assert int(gate.name.split("_", 1)[0]) == PERSON_PER_ITEM_MIGRATION
    assert _statements(gate) == ""
    below = (int(m.name.split("_", 1)[0]) for m in (columns, indexed))
    assert all(PERSON_PER_ITEM_MIGRATION > n for n in below)


def test_the_person_decision_gate_names_its_comment_only_migration() -> None:
    [migration] = MIGRATIONS.glob("*_person_decision_versions_gate.sql")
    assert int(migration.name.split("_", 1)[0]) == PERSON_DECISION_MIGRATION
    assert all(ln.startswith("--") for ln in migration.read_text().splitlines() if ln.strip())


def test_twenty_five_tables_belong_to_a_speaker_step() -> None:
    owned = {s.table: s.speaker_step for s in census._CENSUS if s.speaker_step}
    assert owned == {
        **dict.fromkeys(
            (
                "loom.code_gh_items",
                "loom.code_pr_decision_reads",
                "loom.code_pr_history",
                "loom.code_pr_reviews",
            ),
            "speaker.code_rows",
        ),
        "loom.memory": "speaker.decisions",
        "loom.memory_versions": "speaker.decisions",
        "loom.decision_reviews": "speaker.decisions",
        "loom.decision_sources": "speaker.decisions",
        "loom.documents": "speaker.rewrite",
        "loom.discussion_turns": "speaker.rewrite",
        "loom.read_receipts": "speaker.receipts",
        "loom.read_receipts_private": "speaker.receipts",
        "loom.citation_credits": "speaker.receipts",
        # The other read records that can name a person a trusted caller read for.
        "loom.run_reads": "speaker.receipts",
        "loom.answer_feedback": "speaker.receipts",
        "loom.search_misses": "speaker.receipts",
        "loom.memory_exposures": "speaker.receipts",
        "loom.search_trace_log": "speaker.receipts",
        "loom.entity_records": "speaker.entities",
        "loom.entity_pairs": "speaker.entities",
        "loom.item_links": "speaker.entities",
        "loom.item_link_ends": "speaker.entities",
        "loom.link_target_checks": "speaker.entities",
        "loom.address_aliases": "speaker.entities",
        "loom.address_alias_owners": "speaker.entities",
    }
    assert census.census_tables("speaker") == [s.table for s in census._CENSUS if s.speaker_step]


def test_every_table_the_receipts_census_counts_by_name_is_a_row_of_its_step() -> None:
    """Fails when the receipts step's census (`steps_ledgers.count_speaker_rows`) counts a
    table under its own name that no census row gives `speaker.receipts`: its residue
    would reopen no step, so the saga could never clear it, and the census of the
    speaker scope would not list it. The ledger streams and the spend rollup count under
    `events:`, which reopens the step without a row of their own."""
    owned = {s.table: s.speaker_step for s in census._CENSUS if s.speaker_step}
    named = set(steps_ledgers._SPEAKER_CENSUS) - steps_ledgers.SPEAKER_EVENT_TABLES
    assert named, "the census counts no table under its own name"
    assert {t: owned.get(t) for t in named} == dict.fromkeys(named, "speaker.receipts")
    for table in named:
        assert census.steps_to_reopen({table: 1}, "speaker") == {"speaker.receipts"}


def test_the_suppressions_are_a_guard_a_speaker_census_does_not_count() -> None:
    assert "loom.speaker_suppressions" not in census.census_tables("speaker")
    assert "loom.speaker_suppressions" in census.census_tables("namespace")


@pytest.mark.parametrize(
    ("residue", "steps"),
    [
        ({"versions:loom.chunks": 2}, {"speaker.purge_versions"}),
        ({"loom.documents": 1}, {"speaker.rewrite"}),
        ({"documents": 1}, {"speaker.rewrite"}),
        ({"decisions:pg:memory_current": 1}, {"speaker.decisions"}),
        ({"notes:loom.knowledge_source_rules": 1}, {"speaker.rewrite"}),
        ({"loom.decision_sources": 3}, {"speaker.decisions"}),
        ({"decision_scrub:loom.memory_record_fields": 1}, {"speaker.decisions"}),
        ({"decision_people:loom.memory": 2}, {"speaker.decisions"}),
        ({"loom.read_receipts_private": 1}, {"speaker.receipts"}),
        ({"loom.citation_credits": 1}, {"speaker.receipts"}),
        ({"events:loom.agent_events": 2}, {"speaker.receipts"}),
        ({"events:loom.agent_spend_hourly": 1}, {"speaker.receipts"}),
        ({"loom.run_reads": 1}, {"speaker.receipts"}),
        ({"answer_feedback": 2}, {"speaker.receipts"}),
        ({"loom.search_misses": 1, "loom.memory_exposures": 3}, {"speaker.receipts"}),
        ({"loom.entity_records": 1}, {"speaker.entities"}),
        ({"address_alias_owners": 1}, {"speaker.entities"}),
        # The documents on content shards the rewrite still changes.
        ({"content.heads": 1}, {"speaker.rewrite"}),
        ({"content.discussion_turns": 2}, {"speaker.rewrite"}),
        # Those the derived and added steps still end a version of.
        ({"derived:content.heads": 1}, {"speaker.derived"}),
        ({"added:content.heads": 1}, {"speaker.added"}),
        ({"loom.documents": 0, "versions:loom.chunks": 0}, set()),
    ],
)
def test_a_speaker_residue_key_reopens_its_step(residue: dict[str, int], steps: set[str]) -> None:
    assert census.steps_to_reopen(residue, "speaker") == steps


def test_under_postgres_the_runs_reads_reopen_the_postgres_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the runs' reads and their item entries live there: their
    residue reopens the step that deletes them, and a speaker census lists them."""
    monkeypatch.setattr(census.pg, "enabled", lambda: True)
    residue = {"pg:loom.run_reads": 1, "pg:loom.run_read_items": 2}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.pg_reads"}
    assert census.census_tables("speaker")[-2:] == ["pg:loom.run_reads", "pg:loom.run_read_items"]
    monkeypatch.setattr(census.pg, "enabled", lambda: False)
    assert census.steps_to_reopen(residue, "speaker") == set()


async def test_a_speaker_census_is_never_a_table_count() -> None:
    with pytest.raises(TypeError):
        await census.table_residue("o", "speaker", "{}")

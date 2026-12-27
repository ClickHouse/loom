"""The speaker census: which tables a speaker erasure counts, and which step a residue
key reopens. Its counts are `speaker_saga.speaker_residue`, never a table predicate."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION, SPEAKER_ERASURE_MIGRATION
from server.erasure.store import census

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


def test_twenty_tables_belong_to_a_speaker_step() -> None:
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
        "loom.entity_records": "speaker.entities",
        "loom.entity_pairs": "speaker.entities",
        "loom.item_links": "speaker.entities",
        "loom.item_link_ends": "speaker.entities",
        "loom.link_target_checks": "speaker.entities",
        "loom.address_aliases": "speaker.entities",
        "loom.address_alias_owners": "speaker.entities",
        "loom.citation_credits": "speaker.receipts",
    }
    assert census.census_tables("speaker") == [s.table for s in census._CENSUS if s.speaker_step]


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
        ({"loom.entity_records": 1}, {"speaker.entities"}),
        ({"address_alias_owners": 1}, {"speaker.entities"}),
        ({"loom.documents": 0, "versions:loom.chunks": 0}, set()),
    ],
)
def test_a_speaker_residue_key_reopens_its_step(residue: dict[str, int], steps: set[str]) -> None:
    assert census.steps_to_reopen(residue, "speaker") == steps


async def test_a_speaker_census_is_never_a_table_count() -> None:
    with pytest.raises(TypeError):
        await census.table_residue("o", "speaker", "{}")

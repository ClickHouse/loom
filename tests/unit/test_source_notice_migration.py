"""The fleet gate of a source's state notices names the migration that adds the webhook
outbox's source columns.

webhook.register refuses `source.state_changed` while a replica runs a build below that
migration: such a build's delivery worker would send a source event shaped as a memory
event. This test fails when the gate's number differs from the migration file's, so a
renumbered file cannot open the gate early.
"""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.webhook_events import SOURCE_NOTICE_MIGRATION


def test_the_gate_names_the_migration_that_adds_the_source_columns() -> None:
    added = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "ALTER TABLE loom.memory_webhook_outbox ADD COLUMN IF NOT EXISTS `source_state`"
        in path.read_text(encoding="utf-8")
    ]
    assert added == [f"{SOURCE_NOTICE_MIGRATION:03d}_webhook_source_events.sql"]

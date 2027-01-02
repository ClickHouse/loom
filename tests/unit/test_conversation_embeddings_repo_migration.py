"""Backfill migration `566_conversation_embeddings_repo.sql` preserves live `repo` stamps."""

from pathlib import Path

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")


def test_migration_566_backfills_repo_from_live_conversations() -> None:
    migration = (
        Path(__file__).resolve().parents[2]
        / "schemas/migrations/566_conversation_embeddings_repo.sql"
    ).read_text()
    setup = [
        """CREATE TABLE loom.conversations (
            org String, namespace String, agent String, thread_id String, msg_id String,
            label_set_id UInt64 DEFAULT 0,
            metadata String, tombstoned_at Nullable(DateTime), ts DateTime64(3, 'UTC')
        ) ENGINE MergeTree ORDER BY (org, namespace, agent, thread_id, msg_id)""",
        """CREATE TABLE loom.conversation_embeddings (
            org String, namespace String, agent String, thread_id String, msg_id String,
            label_set_id UInt64 DEFAULT 0,
            embedding_model String, content_excerpt String,
            tombstoned_at Nullable(DateTime), ts DateTime64(3, 'UTC')
        ) ENGINE ReplacingMergeTree(ts)
        ORDER BY (org, namespace, embedding_model, thread_id, msg_id)""",
        """INSERT INTO loom.conversations VALUES
            ('o', 'n', 'a', 't1', 'm1', 0, '{"repo":"repo-a"}', NULL, '2026-01-01 00:00:00.000'),
            ('o', 'n', 'a', 't1', 'm2', 0, '{}', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm3', 0, '{"repo":"repo-old"}', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm3', 0, '{"repo":""}', NULL, '2026-01-01 00:00:02.000'),
            ('o', 'n', 'a', 't1', 'm4', 0, '{"repo":"repo-dead"}', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm4', 0, '{"repo":"repo-dead"}', '2026-01-01 00:00:02', '2026-01-01 00:00:02.000'),
            ('o', 'n', 'a', 't1', 'm5', 0, '{"repo":"repo-b"}', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm6', 1, '{"repo":"repo-shadow-1"}', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm6', 2, '{"repo":"repo-shadow-2"}', NULL, '2026-01-01 00:00:02.000')""",
        """INSERT INTO loom.conversation_embeddings VALUES
            ('o', 'n', 'a', 't1', 'm1', 0, 'mod', 'one', NULL, '2026-01-01 00:00:00.000'),
            ('o', 'n', 'a', 't1', 'm2', 0, 'mod', 'two', NULL, '2026-01-01 00:00:01.000'),
            ('o', 'n', 'a', 't1', 'm3', 0, 'mod', 'three', NULL, '2026-01-01 00:00:02.000'),
            ('o', 'n', 'a', 't1', 'm4', 0, 'mod', 'four', NULL, '2026-01-01 00:00:02.000'),
            ('o', 'n', 'a', 't1', 'm5', 0, 'mod', 'five', '2026-01-01 00:00:03', '2026-01-01 00:00:03.000'),
            ('o', 'n', 'a', 't1', 'm6', 1, 'mod', 'six', NULL, '2026-01-01 00:00:03.000')""",
        migration,
        # Re-running the backfill statement is idempotent.
        migration,
    ]
    rows = run(
        setup,
        "SELECT msg_id, repo FROM loom.conversation_embeddings FINAL ORDER BY msg_id",
    )
    assert rows == [
        {"msg_id": "m1", "repo": "repo-a"},
        {"msg_id": "m2", "repo": ""},
        {"msg_id": "m3", "repo": ""},
        {"msg_id": "m4", "repo": ""},
        {"msg_id": "m5", "repo": ""},
        {"msg_id": "m6", "repo": "repo-shadow-1"},
    ]

"""The spend rollup's bot rows (scope 'b') come from 338_agent_spend_by_bot.sql, which
replaces the refresh's query with 170_agent_spend_hourly.sql's plus one grouping set, and
every reader that sums the namespace and user spend still names its scope, so the bot rows
add to none of their figures."""

from __future__ import annotations

import re

from server.core.paths import MIGRATIONS_DIR
from server.observability import budget, otel_probes

FIRST = MIGRATIONS_DIR / "170_agent_spend_hourly.sql"
BOT = MIGRATIONS_DIR / "338_agent_spend_by_bot.sql"


def _query(sql: str, start: str) -> str:
    """From `start` to the end of the view's statement, comments dropped and whitespace
    folded."""
    body = sql[sql.index(start) :]
    body = body[: body.index("min_insert_block_size_bytes = 0;")]
    body = re.sub(r"--[^\n]*", "", body)
    return " ".join(body.split())


def test_the_new_query_is_the_old_one_plus_the_bot_set() -> None:
    old = _query(FIRST.read_text(), "AS WITH")[len("AS ") :]
    new = _query(BOT.read_text(), "ALTER TABLE loom.agent_spend_hourly_refresh MODIFY QUERY")
    new = new[len("ALTER TABLE loom.agent_spend_hourly_refresh MODIFY QUERY ") :]
    edits = [
        (
            "if(grouping(uid) = 0, 'u', 'n') AS scope, uid AS user_id,",
            "multiIf(grouping(bot) = 0, 'b', grouping(uid) = 0, 'u', 'n') AS scope, "
            "if(grouping(bot) = 0, bot, uid) AS user_id,",
        ),
        (
            "if(user_id IN ('', '-'), '', user_id) AS uid, operation,",
            "if(user_id IN ('', '-'), '', user_id) AS uid, bot, operation,",
        ),
        (
            "(org, namespace, uid, hour))",
            "(org, namespace, uid, hour), (org, bot, hour))",
        ),
        (
            "HAVING NOT (grouping(uid) = 0 AND uid = '')",
            "HAVING NOT (grouping(uid) = 0 AND uid = '') AND NOT (grouping(bot) = 0 AND bot = '')",
        ),
    ]
    for before, after in edits:
        assert before in old, before
        old = old.replace(before, after)
    assert new == old


def test_the_migration_changes_only_the_query() -> None:
    statements = [s for s in re.sub(r"--[^\n]*", "", BOT.read_text()).split(";") if s.strip()]
    assert len(statements) == 1


def test_the_namespace_and_user_readers_name_their_scopes() -> None:
    for with_users in (False, True):
        spend = " ".join(budget.spend_sql(with_users=with_users).split())
        assert "(scope = 'n' OR (scope = 'u' AND" in spend
        assert "scope = 'b'" not in spend
    assert "WHERE scope = 'n' AND hour >= since" in " ".join(otel_probes._SPEND_MISSED_SQL.split())

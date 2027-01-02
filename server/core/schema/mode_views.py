"""Views whose text depends on the storage mode.

Under the Postgres authority a compacted or undone turn's tombstone is a row of
`loom.conversation_states`, not a stamp on its `loom.conversations` rows, so the SQL
surface's conversation view reads both tables. The migrations define the ClickHouse-only
text; under Postgres the migration runner sends the variant here in the place of a file's
statement that creates or replaces the view, once every table the variant reads exists,
so such a statement does not store the file's text. Before they exist the variant cannot
be created: the statement is sent as the file wrote it, and the end of a run that applied
its files, or had none pending, puts the variant into a view that does not hold it
(`migrate.py`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.core import ch_names
from server.core.naming import not_reserved_sql

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client


@dataclass(frozen=True)
class ModeView:
    select: str  # the Postgres-mode SELECT
    reads: tuple[str, ...]  # the loom tables and views it reads


# The SQL surface's scope and restricted namespaces, each source read once per query as a
# scalar, as every migration's sql_v1 view reads them: under the Postgres authority the
# sources read Postgres (`server.insights.app.sql_surface_pg`), never ClickHouse's frozen
# `loom.sql_access`.
_SOURCES = """WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))"""

# The namespaces the SQL user was granted, less restricted ones and reserved names. The
# same text as the migrations' views.
_SCOPE = f"""((org, namespace) IN (SELECT org, namespace FROM scope)
           OR org IN (SELECT org FROM scope WHERE namespace = '*')
           OR (SELECT count() FROM scope WHERE org = '*') > 0)
      AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
      AND {not_reserved_sql()}"""

# One row per message key, as the ClickHouse-only text gives. A key is left out when its
# rows carry the ClickHouse stamp or a state version tombstones it, and its user is the
# state row's when that names one (a saver). The merge join streams both sorted sides, so
# the view holds no hash table of the state rows. An outer filter on org, namespace or
# thread_id reaches both reads through the join keys.
_CONVERSATIONS = f"""{_SOURCES}
SELECT
    c.org AS org, c.namespace AS namespace, c.agent AS agent,
    if(s.user_id NOT IN ('-', ''), s.user_id, c.user_id) AS user_id,
    c.thread_id AS thread_id, c.msg_id AS msg_id, c.role AS role, c.content AS content,
    c.tokens AS tokens, c.run_id AS run_id, c.ts AS ts
FROM
(
    SELECT
        org, namespace, thread_id, agent, msg_id,
        argMax(r.user_id, r.ts) AS user_id,
        argMax(r.role, r.ts) AS role,
        argMax(r.content, r.ts) AS content,
        max(r.tokens) AS tokens,
        argMax(r.run_id, r.ts) AS run_id,
        max(r.ts) AS ts
    FROM loom.conversations AS r
    WHERE {_SCOPE}
    GROUP BY org, namespace, thread_id, agent, msg_id
    HAVING countIf(r.tombstoned_at IS NOT NULL) = 0
) AS c
ANY LEFT JOIN
(
    SELECT
        org, namespace, thread_id, agent, msg_id,
        argMax(p.user_id, p.version) AS user_id,
        countIf(p.tombstoned_at IS NOT NULL) > 0 AS gone
    FROM loom.conversation_states AS p
    WHERE {_SCOPE}
    GROUP BY org, namespace, thread_id, agent, msg_id
) AS s ON c.org = s.org AND c.namespace = s.namespace AND c.thread_id = s.thread_id
    AND c.agent = s.agent AND c.msg_id = s.msg_id
WHERE NOT s.gone
SETTINGS join_algorithm = 'full_sorting_merge', join_use_nulls = 0"""

MODE_VIEWS: dict[str, ModeView] = {
    "sql_v1_conversations": ModeView(
        select=_CONVERSATIONS,
        reads=(
            "conversations",
            "conversation_states",
            "sql_surface_scope",
            "sql_surface_restricted",
        ),
    ),
}

# How many of the tables the variant reads exist, and whether the stored view is the
# variant. Both texts go through the same server's formatter, so layout does not count.
_CHECK = """SELECT
    (SELECT count() FROM system.tables
     WHERE database = {db:String} AND name IN {reads:Array(String)}),
    (SELECT countIf(as_select = formatQuerySingleLine({select:String})) FROM system.tables
     WHERE database = {db:String} AND name = {name:String})"""


# A statement that creates or replaces a view of this schema: after any comments, with the
# name in backticks, in double quotes or bare, with or without the schema's name before
# it. A name that goes on (`name$old`, `name.x`, a quote that does not close) is another.
_DEFINES = re.compile(
    r"(?:\s|/\*(?:[^*]|\*(?!/))*\*/|--[^\n]*(?:\n|\Z))*"
    r"(?i:CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
    r"(?:(?:`loom`|\"loom\"|loom)\s*\.\s*)?"
    r"(?:`(\w+)`|\"(\w+)\"|(\w+))(?![\w.$`\"]|\s*\.)"
)


def defined_by(stmt: str) -> str | None:
    """The MODE_VIEWS view one migration statement creates or replaces, None for any
    other statement."""
    found = _DEFINES.match(stmt)
    if found is None:
        return None
    name = found[1] or found[2] or found[3]
    return name if name in MODE_VIEWS else None


def _state(ch: Client, name: str) -> tuple[bool, bool]:
    """Whether every table the variant of `name` reads exists, and whether the stored
    view is the variant."""
    view = MODE_VIEWS[name]
    params = {
        "db": ch_names.database(),
        "reads": list(view.reads),
        "select": ch_names.qualify(view.select),
        "name": name,
    }
    present, same = ch.query(_CHECK, parameters=params).result_rows[0]
    return present == len(view.reads), bool(same)


def tables_exist(ch: Client, name: str) -> bool:
    """Whether every table the variant of `name` reads exists, so the view can hold it."""
    return _state(ch, name)[0]


def stale(ch: Client) -> list[str]:
    """The MODE_VIEWS views not holding their variant whose tables all exist."""
    out = []
    for name in MODE_VIEWS:
        present, same = _state(ch, name)
        if present and not same:
            out.append(name)
    return out


def statement(name: str) -> str:
    return (
        f"CREATE OR REPLACE VIEW loom.{name}\n"
        f"DEFINER = CURRENT_USER SQL SECURITY DEFINER\n"
        f"AS\n{MODE_VIEWS[name].select}"
    )

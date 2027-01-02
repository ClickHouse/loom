"""The reads behind `memory.inspect`: one namespace's live rows split by one identity
column, the subject's ledger calls, and the version counts of the rows it lists.

Every statement filters on (org, namespace), the prefix of each table's sort key; a read of
memory rows takes its namespace condition from `label_scope`. Every read of memory rows
that selects them takes the caller's read `scope`; the preview and version reads are keyed
by the ids those reads returned. The subject's column is one of
three fixed names, never a caller's value; the id is bound.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Literal

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.decision_schema import TAGS_WITHOUT_VALUE_SQL
from server.memory.store.lifecycle import served_rows
from server.observability.store.event_reads import MASKED_EVENTS, served_labels

# The identity column each subject is matched on.
SUBJECT_COLUMN: dict[str, str] = {"user": "user_id", "agent": "agent", "session": "session_id"}

View = Literal["own", "others"]


def _live(label: LabelScope, params: dict[str, Any]) -> str:
    """The namespace's live memory rows the request may read."""
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    return (
        f"FROM loom.memory FINAL WHERE org = {{org:String}} AND {names} AND tombstoned_at IS NULL"
    )


def _view(subject: str, view: View, scope: ReadFilters, params: dict[str, Any]) -> str:
    col = SUBJECT_COLUMN[subject]
    split = f"{col} = {{id:String}}" if view == "own" else f"{col} != {{id:String}}"
    return split + scope_and(scope, params)


def _params(org: str, subject_id: str, **extra: Any) -> dict[str, Any]:
    return {"org": org, "id": subject_id, **extra}


async def view_counts(
    org: str,
    namespace: str,
    subject: str,
    subject_id: str,
    view: View,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(memory_type, status, source_class, rows, first, last) over the view's rows."""
    params = _params(org, subject_id)
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    live = _live(label, params)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT memory_type, toString(status) AS status, source_class, count() AS rows,
               min(updated_at) AS first_at, max(updated_at) AS last_at
        {live} AND {_view(subject, view, scope, params)}
        GROUP BY memory_type, status, source_class
        """,
        params=params,
    )


async def view_tags(
    org: str,
    namespace: str,
    subject: str,
    subject_id: str,
    view: View,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The view's most used tags, (tag, rows). A `high` row counts under no people tag:
    the view serves no value, and those tags name a decision's owner and decision maker
    as its value does."""
    params = _params(org, subject_id, lim=int(limit))
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    live = _live(label, params)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT tag, count() AS rows
        FROM (
            SELECT arrayJoin({TAGS_WITHOUT_VALUE_SQL}) AS tag
            {live} AND {_view(subject, view, scope, params)}
        )
        GROUP BY tag ORDER BY rows DESC, tag LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def view_categories(
    org: str,
    namespace: str,
    subject: str,
    subject_id: str,
    view: View,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(category_id, rows): the categories the view's rows are filed under."""
    params = _params(org, subject_id)
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    live = _live(label, params)
    # The filings hold no label column: the names alone, joined to the rows the request reads.
    filed = label_scope.key_sql(label, params, table="loom.memory")
    return await (ch or _default_client()).query_all(
        f"""
        SELECT c.category_id AS category_id, count() AS rows
        FROM (SELECT memory_key, category_id FROM loom.memory_categories FINAL
              WHERE org = {{org:String}} AND {filed}
                AND tombstoned_at IS NULL) AS c
        INNER JOIN (SELECT memory_key {live} AND {_view(subject, view, scope, params)}) AS m
          ON c.memory_key = m.memory_key
        GROUP BY category_id ORDER BY rows DESC
        """,
        params=params,
    )


async def view_newest(
    org: str,
    namespace: str,
    subject: str,
    subject_id: str,
    view: View,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The view's newest rows: identifiers, then `value_preview` for those rows only, none
    for a high-sensitivity row. The order is not the sort key, so under FINAL one
    statement would read every row's value before the limit; the rows are located without
    it, and their previews read by (memory_id, version), as `memory.list` does. The id is
    selected as `id`: an alias named memory_id would shadow the column. Under Postgres a
    row the authority no longer serves is left out after the limit. Under either authority
    a row whose located version the preview read did not return (merged away under a newer
    version of its key, or erased, between the two statements) is left out too, so the
    sample can be short of `limit` while older rows are live."""
    client = ch or _default_client()
    params = _params(org, subject_id, lim=int(limit))
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    live = _live(label, params)
    located = await client.query_all(
        f"""
        SELECT memory_key, toString(memory_id) AS id, version, memory_type,
               toString(status) AS status, source_class, agent, user_id, session_id, actor,
               updated_at, sensitivity, org, namespace, redacted_at
        {live} AND {_view(subject, view, scope, params)}
        ORDER BY updated_at DESC, memory_key, agent, user_id, session_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    located = await served_rows(located)
    pairs = [(r["id"], int(r["version"])) for r in located if r["sensitivity"] != "high"]
    previews: dict[tuple[str, int], str] = {}
    if pairs:
        # The located versions passed the whole condition; their previews need the names.
        fetch_params: dict[str, Any] = {"org": org, "pairs": pairs}
        rows = await client.query_all(
            f"""
            SELECT toString(memory_id) AS id, version, value_preview, value_len > 2048 AS cut
            FROM loom.memory
            WHERE org = {{org:String}}
              AND {label_scope.key_sql(label, fetch_params, table="loom.memory")}
              AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
            LIMIT 1 BY memory_id, version
            """,
            params=fetch_params,
        )
        previews = {
            (r["id"], int(r["version"])): excerpt(str(r["value_preview"]), bool(r["cut"]))
            for r in rows
        }
    return [
        {**r, "excerpt": previews.get((r["id"], int(r["version"])), "")}
        for r in located
        if r["sensitivity"] == "high" or (r["id"], int(r["version"])) in previews
    ]


def excerpt(preview: str, cut: bool) -> str:
    """The first 200 characters of a value's preview, a JSON string decoded. A preview
    `cut` inside a long string is closed and decoded, dropping a cut escape and half of
    a surrogate pair; an uncut one is decoded whole or kept as it is."""
    if preview.startswith('"'):
        for drop in range(7 if cut else 1):
            closed = preview if drop == 0 else preview[: len(preview) - drop + 1] + '"'
            try:
                text = json.loads(closed)
            except ValueError:
                continue
            if isinstance(text, str):
                text = text[:200]
                # A cut between the two escapes of a pair leaves half a character, which
                # no UTF-8 response can carry.
                if text and "\ud800" <= text[-1] <= "\udbff":
                    text = text[:-1]
                return text
    return preview[:200]


async def version_counts(
    org: str, namespace: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """memory_id -> the versions the history holds for it that the request may read, as
    `memory.history` lists them (a row not yet merged away is counted once)."""
    if not memory_ids:
        return {}
    params: dict[str, Any] = {"org": org, "ids": list(memory_ids)}
    sql = await label_scope.filled(
        """
        SELECT toString(memory_id) AS id, uniqExact(version) AS versions
        FROM loom.memory_versions
        WHERE org = {org:String} AND /*label*/
          AND memory_id IN {ids:Array(UUID)}
        GROUP BY memory_id
        """,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory_versions",
    )
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return {str(r["id"]): int(r["versions"]) for r in rows}


async def subject_calls(
    org: str,
    namespace: str,
    subject: str,
    subject_id: str,
    *,
    window_seconds: int,
    skip_consumers: Sequence[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(operation, calls, succeeded, first, last) for the calls the ledger files under
    the subject in the window, whoever made them, leaving out the consumers that inspect
    a namespace on a person's behalf."""
    col = SUBJECT_COLUMN[subject]
    ch = ch or _default_client()
    where = (
        "org = {org:String} AND namespace = {ns:String}"
        " AND ts >= now() - INTERVAL {win:UInt32} SECOND"
        f" AND {col} = {{id:String}} AND kind != 'worker'"
        " AND consumer NOT IN {skip:Array(String)}"
    )
    params = _params(
        org, subject_id, ns=namespace, win=int(window_seconds), skip=list(skip_consumers)
    )
    # A call filed here through a row the caller may not read counts only for a caller that
    # row is served to (`event_reads.served_labels`).
    params.update(await served_labels(org, where, params, ch=ch))
    return await ch.query_all(
        f"""
        SELECT operation, count() AS calls, countIf(success) AS succeeded,
               min(ts) AS first_at, max(ts) AS last_at
        FROM {MASKED_EVENTS}
        WHERE {where}
        GROUP BY operation ORDER BY calls DESC, operation
        LIMIT 200
        """,
        params=params,
    )

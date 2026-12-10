"""Repository for loom.knowledge_suite_drafts: one row per draft case a writer filed for
a regression suite, and one more per dismissal (docs/architecture/regression-suites.md).

A row is only inserted. A draft is pending while no row of its id is a dismissal (a row
whose `content` is empty) and no revision of its suite holds its id: each read derives
that from the draft's rows and the `case_ids` of `loom.knowledge_suites`, so a publish
that takes a draft writes no row here. No stamp decides the state: a draft and its
dismissal may be written through replicas whose clocks differ. Only `pending` selects
`content`, the column that holds the draft's text; `pending_counts` and `pending_ids`
test whether it is empty, which reads the column's sizes and not its text.

Under the Postgres authority the ClickHouse side is the tail alone: the rows of a build
that writes ClickHouse alone stamped at or after the backfill's boundary
(`suites.TAIL`). `tail_pending` reads the drafts the tail's own rows leave pending and
`tail_marks` the ids the tail dismisses or a tail revision holds, which
`server/knowledge/app/suite_stores.py` checks against Postgres's rows."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.suites import DRAFT_PREFIX, MAX_PENDING_DRAFTS
from server.knowledge.store.suites import TAIL

_SCOPE = "org = {org:String} AND namespace = {ns:String}"
_ONE_SUITE = _SCOPE + " AND suite = {suite:String}"
# Pending drafts one read serves: the ceiling, and the drafts filed at once that passed
# it. A suite never holds more pending drafts than a few above the ceiling.
_MAX_SERVED = 2 * MAX_PENDING_DRAFTS  # not a setting: follows the ceiling
# Rows one tail read answers. The tail holds the rows a build that writes ClickHouse
# alone sent within about an hour before the backfill's last pass; a read past this
# raises rather than serve a cut answer.
MAX_TAIL = 50_000  # not a setting: a bound on a rollout's last hour of drafts


class TailBoundError(RuntimeError):
    """The tail holds more draft rows than one read answers."""


def _pending(
    where: str, *, columns: str = "", text: str = "", narrowed: str = "", tail: bool = False
) -> str:
    """The pending drafts of the suites under `where`, as `suite, case_id` and
    `columns`: each draft none of whose rows is a dismissal, less the ids any revision
    of its suite holds. `text` adds aggregates over the draft's rows, and `narrowed` a
    filter on them. With `tail`, the tail's rows alone decide, and a draft needs its own
    row there."""
    drafts, revisions = where, where
    filed = ""
    if tail:
        drafts += TAIL.format(stamp="drafted_at")
        revisions += TAIL.format(stamp="written_at")
        filed = " AND NOT filed"
        text += ", min(empty(content)) AS filed"
    return (
        f"SELECT suite, case_id{columns} FROM ("
        f"SELECT suite, case_id, max(empty(content)) AS dismissed{text} "
        f"FROM loom.knowledge_suite_drafts WHERE {drafts}{narrowed} GROUP BY suite, case_id) "
        f"WHERE NOT dismissed{filed} AND (suite, case_id) NOT IN ("
        f"SELECT suite, arrayJoin(case_ids) FROM loom.knowledge_suites WHERE {revisions})"
    )


async def insert_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write drafts or dismissals, committed before it returns (the next read must see
    them)."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.knowledge_suite_drafts",
        rows,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def pending(
    org: str,
    namespace: str,
    suite: str,
    case_ids: Sequence[str] | None = None,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The suite's pending drafts, oldest first, or those of them `case_ids` names: each
    with its id, its case as stored (`content`), who filed it and when."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "suite": suite, "lim": _MAX_SERVED}
    narrowed = ""
    if case_ids is not None:
        narrowed = " AND case_id IN {ids:Array(String)}"
        params["ids"] = list(case_ids)
    rows: list[dict[str, Any]] = await ch.query_all(
        _pending(
            _ONE_SUITE,
            columns=", draft.1 AS content, draft.2 AS drafted_by, draft.3 AS drafted_at",
            # The draft's own row: the one row of its id that holds content.
            text=", argMin((content, drafted_by, drafted_at), empty(content)) AS draft",
            narrowed=narrowed,
        )
        + " ORDER BY drafted_at, case_id LIMIT {lim:UInt32}",
        params=params,
    )
    return rows


async def pending_counts(
    org: str, namespace: str, suite: str = "", *, ch: _CHClient | None = None
) -> dict[str, int]:
    """How many pending drafts each suite of the namespace holds, or `suite` alone; a
    suite with none has no entry. One statement, and no draft text."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if suite:
        params["suite"] = suite
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT suite, count() AS pending FROM ("
        + _pending(_ONE_SUITE if suite else _SCOPE)
        + ") GROUP BY suite",
        params=params,
    )
    return {str(r["suite"]): int(r["pending"]) for r in rows}


async def pending_ids(
    org: str, namespace: str, suite: str, case_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The ids of `case_ids` that are pending drafts of the suite, sorted. No draft
    text."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _pending(_ONE_SUITE, narrowed=" AND case_id IN {ids:Array(String)}") + " ORDER BY case_id",
        params={"org": org, "ns": namespace, "suite": suite, "ids": list(case_ids)},
    )
    return [str(r["case_id"]) for r in rows]


async def tail_pending(
    org: str,
    namespace: str,
    suite: str,
    tail: datetime,
    case_ids: Sequence[str] | None = None,
    *,
    text: bool = True,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The drafts of `suite` (every suite when '') whose own row is in the tail and that
    the tail's rows leave pending, or those of them `case_ids` names: each with its
    suite, id and `drafted_at`, and with `text` its case as stored and who filed it."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "tail": tail, "lim": MAX_TAIL + 1}
    narrowed = ""
    if case_ids is not None:
        narrowed = " AND case_id IN {ids:Array(String)}"
        params["ids"] = list(case_ids)
    where = _SCOPE
    if suite:
        where, params["suite"] = _ONE_SUITE, suite
    columns = ", draft.3 AS drafted_at"
    if text:
        columns += ", draft.1 AS content, draft.2 AS drafted_by"
    rows: list[dict[str, Any]] = await ch.query_all(
        _pending(
            where,
            columns=columns,
            text=", argMin((content, drafted_by, drafted_at), empty(content)) AS draft",
            narrowed=narrowed,
            tail=True,
        )
        + " ORDER BY suite, drafted_at, case_id LIMIT {lim:UInt32}",
        params=params,
    )
    return _bounded(rows)


async def tail_marks(
    org: str,
    namespace: str,
    suite: str,
    tail: datetime,
    case_ids: Sequence[str] | None = None,
    *,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """The `(suite, case_id)` of every draft id of `suite` (every suite when '') that a
    tail row dismisses or a tail revision holds, or of those `case_ids` names: what
    leaves a draft whose own row is in Postgres not pending."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "tail": tail,
        "prefix": DRAFT_PREFIX,
        "lim": MAX_TAIL + 1,
    }
    where = _SCOPE
    if suite:
        where, params["suite"] = _ONE_SUITE, suite
    dismissals, held = "", "c -> startsWith(c, {prefix:String})"
    if case_ids is not None:
        dismissals = " AND case_id IN {ids:Array(String)}"
        held = "c -> has({ids:Array(String)}, c)"
        params["ids"] = list(case_ids)
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT DISTINCT suite, case_id FROM ("
        "SELECT suite, case_id FROM loom.knowledge_suite_drafts WHERE "
        + where
        + TAIL.format(stamp="drafted_at")
        + dismissals
        + " AND empty(content) UNION ALL "
        f"SELECT suite, arrayJoin(arrayFilter({held}, case_ids)) AS case_id "
        "FROM loom.knowledge_suites WHERE "
        + where
        + TAIL.format(stamp="written_at")
        + ") ORDER BY suite, case_id LIMIT {lim:UInt32}",
        params=params,
    )
    return [(str(r["suite"]), str(r["case_id"])) for r in _bounded(rows)]


def _bounded(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) > MAX_TAIL:
        raise TailBoundError(f"the suite drafts' tail holds more than {MAX_TAIL} rows")
    return rows

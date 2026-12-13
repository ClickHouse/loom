"""Repository for loom.knowledge_suites: one row per published revision of a
namespace's regression suite, the highest revision current
(schemas/migrations/130_knowledge_suites.sql).

A suite's current revision is read as one aggregate: the columns are taken together,
as a tuple, from the row of the highest revision, so no read mixes two rows. Only
`head` selects `cases`, the column that holds case text; `heads` reads no text and no
case id, `selections` reads what each suite covers and nothing else, and
`heads_with_ids` adds the ids for the results of a suite's cases.

Every read answers `required`, the requirement in force at the revision it reads: the
newest value a revision at or below it states
(schemas/migrations/138_knowledge_suite_required.sql). A revision written by a build
without the column states none (-1) and leaves the requirement as it was; a suite no
revision states one for is not required.

Every read answers `source_uris` and `source_uri_prefixes` the same way: the document
selection in force at the revision it reads, which is the pair of arrays of the newest
revision at or below it that states one (`documents_stated`,
schemas/migrations/189_knowledge_suite_documents.sql). No read serves a revision's own
arrays: a revision that states no selection holds two empty ones and keeps the
selection as it was, and a suite no revision states one for selects no document.

Under the Postgres authority each read is given `tail`, the backfill's boundary: it then
reads only the rows a build that writes ClickHouse alone sent (`id` '') stamped at or
after it, and answers `required_revision` and `documents_revision`, the revisions
`required` and the document selection come from (0 for none), so
`server/knowledge/app/suite_stores.py` can merge it with Postgres's rows."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.suites import MAX_SUITES

_HEAD_COLUMNS = ("memory_keys", "memory_key_prefixes", "case_kinds", "written_by", "written_at")
_SCOPE = "org = {org:String} AND namespace = {ns:String}"
# The rows the Postgres authority reads here: those of a build that writes ClickHouse
# alone, stamped at or after the backfill's boundary.
TAIL = " AND id = '' AND {stamp} >= {{tail:DateTime64(3)}}"


def _head_select(
    columns: tuple[str, ...], where: str, having: str = "", *, tail: bool = False
) -> str:
    """Each suite's highest revision under `where`, with `columns` of that row, the
    requirement in force at it (`required`, 0 or 1) and the document selection in force
    at it (`source_uris`, `source_uri_prefixes`). `having` keeps the suites whose
    highest revision under `where` it admits. With `tail`, the tail rows alone, and the
    revisions that state the requirement and the selection (`required_revision`,
    `documents_revision`)."""
    taken = ", ".join(f"head.{i} AS {name}" for i, name in enumerate(columns, 1))
    stated = outer = ""
    if tail:
        where += TAIL.format(stamp="written_at")
        # Qualified: the bare name is the `required` aggregate's alias.
        stated = (
            "maxIf(revision, knowledge_suites.required >= 0) AS required_revision, "
            "maxIf(revision, documents_stated >= 0) AS documents_revision, "
        )
        outer = "required_revision, documents_revision, "
    return (
        f"SELECT suite, head_revision AS revision, required, {outer}"
        f"documents.1 AS source_uris, documents.2 AS source_uri_prefixes, {taken} FROM ("
        f"SELECT suite, max(revision) AS head_revision, "
        f"argMax(({', '.join(columns)}), revision) AS head, {stated}"
        f"argMaxIf(required, revision, required >= 0) AS required, "
        f"argMaxIf((source_uris, source_uri_prefixes), revision, documents_stated >= 0) "
        f"AS documents "
        f"FROM loom.knowledge_suites WHERE {where} GROUP BY suite{having})"
    )


def _tail_params(params: dict[str, Any], tail: datetime | None) -> dict[str, Any]:
    return params if tail is None else {**params, "tail": tail}


async def insert_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write revisions, committed before it returns (the next read must see them)."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.knowledge_suites",
        rows,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def heads(
    org: str, namespace: str, *, tail: datetime | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The current revision of every suite of the namespace, by name: the keys and the
    documents it covers, its cases' kinds, who published it and when."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _head_select(_HEAD_COLUMNS, _SCOPE, tail=tail is not None)
        + " ORDER BY suite LIMIT {lim:UInt32}",
        params=_tail_params({"org": org, "ns": namespace, "lim": MAX_SUITES}, tail),
    )
    return rows


async def selections(
    org: str, namespace: str, *, tail: datetime | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The current revision of every suite of the namespace, by name, with the memory
    keys, key prefixes and documents it covers and whether it is required: what says
    which suite covers a key or an address."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _head_select(("memory_keys", "memory_key_prefixes"), _SCOPE, tail=tail is not None)
        + " ORDER BY suite LIMIT {lim:UInt32}",
        params=_tail_params({"org": org, "ns": namespace, "lim": MAX_SUITES}, tail),
    )
    return rows


async def heads_with_ids(
    org: str,
    namespace: str,
    suite: str = "",
    *,
    tail: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The current revision of every suite of the namespace, or of `suite` alone, as
    `heads` reads it with its cases' ids beside their kinds. No case text."""
    ch = ch or _default_client()
    where = _SCOPE
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": MAX_SUITES}
    if suite:
        where += " AND suite = {suite:String}"
        params["suite"] = suite
    rows: list[dict[str, Any]] = await ch.query_all(
        _head_select((*_HEAD_COLUMNS, "case_ids"), where, tail=tail is not None)
        + " ORDER BY suite LIMIT {lim:UInt32}",
        params=_tail_params(params, tail),
    )
    return rows


async def head(
    org: str,
    namespace: str,
    suite: str,
    revision: int = 0,
    *,
    tail: datetime | None = None,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """One suite's current revision with its cases, or its revision `revision`; None
    when the suite or that revision does not exist. With `tail`, the tail's highest
    revision at or below `revision`, which the merge with Postgres's rows checks."""
    ch = ch or _default_client()
    where = _SCOPE + " AND suite = {suite:String}"
    params: dict[str, Any] = {"org": org, "ns": namespace, "suite": suite}
    having = ""
    if revision:
        # Every revision up to the named one: an earlier one may state its requirement
        # or its document selection.
        where += " AND revision <= {rev:UInt32}"
        having = "" if tail is not None else " HAVING head_revision = {rev:UInt32}"
        params["rev"] = revision
    row: dict[str, Any] | None = await ch.query_one(
        _head_select((*_HEAD_COLUMNS, "cases"), where, having, tail=tail is not None),
        params=_tail_params(params, tail),
    )
    return row


async def max_revision(org: str, namespace: str, suite: str, *, ch: _CHClient | None = None) -> int:
    """The suite's highest revision in this table, whichever build wrote it: the one a
    new revision must be above, so no number repeats where a ClickHouse-only build reads."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT max(revision) AS top FROM loom.knowledge_suites "
        "WHERE " + _SCOPE + " AND suite = {suite:String}",
        params={"org": org, "ns": namespace, "suite": suite},
    )
    return int(row["top"]) if row else 0

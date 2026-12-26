"""Proven queries (`server.live.domain.proven`): the record of each ad hoc ClickHouse
statement an answer cited (`keep`), written through the memory write path as a shared row
of its live source's namespace, and those a refusal offers over the tables a refused
statement names (`examples`).

A record is written by its asker (`writer_actor`), so the asker's user erasure removes
it. No log line holds a statement, a literal, a table name or a run id: a record is named
by its live source and the start of its shape.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.auth import machines
from server.core.ch import set_query_tag
from server.core.errors import LoomServerError
from server.live.api.models import ProvenQueryOut
from server.live.app import registrations
from server.live.domain import sqltext
from server.live.domain.model import SourceRow
from server.live.domain.proven import (
    EXAMPLES_MAX,
    PROVEN_QUERY_MIGRATION,
    CitedStatement,
    ProvenParam,
    ProvenValue,
    proven_tables,
    record_key,
    record_tags,
    run_tag,
    table_tags,
)
from server.live.store import proven as store
from server.memory.api.models_crud import MemorySetInput
from server.memory.app.query import shared_rows
from server.memory.app.write import handle_memory_set
from server.memory.domain.delete_marks import proven_trace
from server.memory.domain.memory_types import PROVEN_QUERY
from server.observability import metrics

log = logging.getLogger(__name__)


async def keep(org: str, run_id: str, statements: Sequence[CitedStatement]) -> None:
    """One record per statement shape of each live source the answer `run_id` cited, in
    the source's namespace: a statement on a source that is gone or not ClickHouse, that
    is not a query or names none of the source's tables, or whose record cannot be stored
    is skipped. A key already kept (a retry of the task) counts as kept. Nothing is kept
    until every live replica runs `PROVEN_QUERY_MIGRATION`, whose erasure step removes
    the records. Runs in the request's context, as its asker, after the answer: it never
    raises."""
    set_query_tag("live.proven.keep")
    try:
        if not await machines.fleet_at_cached(PROVEN_QUERY_MIGRATION):
            log.info(
                "proven queries not kept: not every server runs migration %d (%d statements)",
                PROVEN_QUERY_MIGRATION,
                len(statements),
            )
            return
        seen: set[str] = set()
        for s in statements:
            write = await _record(org, run_id, s)
            if write is None:
                metrics.record_live_proven(result="skipped")
                continue
            if write.memory_key in seen:
                continue
            seen.add(write.memory_key)
            if await _stored(write):
                metrics.record_live_proven(result="kept")
                log.info(
                    "proven query kept: registration=%s/%s shape=%s",
                    s.namespace,
                    s.source_name,
                    write.memory_key.split(":")[2],
                )
            else:
                metrics.record_live_proven(result="skipped")
    except Exception as e:  # noqa: BLE001 — a proven-query record never fails an answer
        log.warning("proven queries not kept: %s", type(e).__name__)


async def _record(org: str, run_id: str, s: CitedStatement) -> MemorySetInput | None:
    """The write of `s`'s record, or None when it is skipped (`keep`)."""
    row = await registrations.row(org, s.namespace, s.source_name)
    if row is None or row.deleted or row.engine != "clickhouse":
        return None
    # Off the event loop: a statement near its bound takes tens of milliseconds to read.
    parsed, tables = await asyncio.to_thread(_read, s.sql, row)
    if parsed is None or not tables:
        return None
    try:
        value = ProvenValue(
            statement=parsed.statement,
            params=[ProvenParam.model_validate({"name": n, "type": t}) for n, t in parsed.params],
            example=dict(parsed.example),
            statement_digest=s.statement_digest,
            shape=parsed.shape,
            tables=tables,
            registration=f"{s.namespace}/{row.source_name}",
            source_id=row.source_id,
            columns=list(s.columns),
            as_of=s.as_of,
            run_id=run_id,
        )
    except PydanticValidationError:
        return None
    write = MemorySetInput(
        org=org,
        namespace=s.namespace,
        agent="-",
        user_id="-",
        session_id="-",
        memory_key=record_key(row.source_name, parsed.shape, run_id),
        memory_type=PROVEN_QUERY,
        value=value.model_dump(mode="json"),
        tags=record_tags(row.source_name, tables),
        source_class="derived",
        # One record per key: a retry finds it kept.
        if_match_sha256="absent",
    )
    # The reserved trace, which no caller's write may carry and the refusal's read
    # requires.
    write._trace = proven_trace(run_tag(run_id))
    return write


def _read(sql: str, row: SourceRow) -> tuple[sqltext.Parameterized | None, list[str]]:
    """`sql` parameterized, and the source's tables it reads."""
    named = sqltext.tables_named(sqltext.lex_or_empty(sql), row.database)
    return sqltext.parameterize(sql), proven_tables(named, row.objects)


async def _stored(write: MemorySetInput) -> bool:
    """Whether the record is stored: written now, or already at its key. Any other refusal
    of the write (its value too large, a blocked pattern) is logged and skips it; a
    failure of a store raises."""
    try:
        await handle_memory_set(write)
    except (HTTPException, LoomServerError) as e:
        code = _code(e)
        if code == "PRECONDITION_FAILED":
            return True
        if e.status_code >= 500:
            raise
        log.warning("proven query not kept: the write was refused (%s)", code or e.status_code)
        return False
    return True


def _code(e: HTTPException | LoomServerError) -> str:
    detail: Any = e.detail if isinstance(e, HTTPException) else e.to_detail()
    return str(detail.get("code", "")) if isinstance(detail, dict) else ""


async def examples(row: SourceRow, tables: Sequence[str]) -> list[ProvenQueryOut]:
    """Up to `EXAMPLES_MAX` proven queries of the live source `row` over `tables` (lower-case
    `db.table`), one per shape, the most tables in common first, then the newest, as the
    request is served their records: a record whose value is not a proven query's, or that
    a registration of the same name removed since wrote, is left out. Best effort: a store
    that fails answers none."""
    set_query_tag("live.proven.examples")
    tags = table_tags(tables)
    if not tags:
        return []
    try:
        keys = await store.example_keys(row.org, row.namespace, row.source_name, tags)
        found = {r.memory_key: r for r in await shared_rows(row.org, row.namespace, keys)}
        out: list[ProvenQueryOut] = []
        for key in keys:
            if (record := found.get(key)) is None:
                continue
            try:
                value = ProvenValue.model_validate(record.value)
            except PydanticValidationError:
                continue
            if value.source_id != row.source_id:
                continue
            out.append(
                ProvenQueryOut(
                    statement=value.statement,
                    params=value.params,
                    example=value.example,
                    tables=value.tables,
                    as_of=value.as_of,
                    memory_key=key,
                )
            )
    except Exception as e:  # noqa: BLE001 — a refusal's proven queries never fail the refusal
        log.warning("proven queries not read: %s", type(e).__name__)
        return []
    if out:
        metrics.record_live_proven(result="returned", n=len(out))
    return out[:EXAMPLES_MAX]

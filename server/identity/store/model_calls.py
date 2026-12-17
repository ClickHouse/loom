"""Repository for loom.org_model_calls: whether an org's data may go to a model.

One row per change, ReplacingMergeTree(version) keyed on org, so the newest
setting wins; no row means enabled. Under the Postgres authority the table is in
Postgres (`server.core.pg_model_calls`), one row per org.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from server.core import mode_steps, pg, pg_model_calls
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client

log = logging.getLogger(__name__)


async def insert_row(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one setting, committed before it returns (the next read must see it)."""
    if pg.enabled():
        await pg_model_calls.write(row)
        return
    ch = ch or _default_client()
    await ch.insert(
        "loom.org_model_calls",
        [row],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def get(org: str, *, ch: _CHClient | None = None) -> dict[str, Any] | None:
    """The org's current setting; None when it was never set."""
    if pg.enabled():
        return await pg_model_calls.row(org)
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT enabled, reason, updated_by, updated_at, locked, locked_by "
        "FROM loom.org_model_calls FINAL "
        "WHERE org = {org:String} LIMIT 1",
        params={"org": org},
    )
    return row


_COPY_PAGE = 1000  # not a setting: orgs a page of the one-time copy reads and inserts


def copy_step(ch: Any, retired: Callable[[list[str]], Awaitable[list[str]]]) -> mode_steps.Step:
    """Under the Postgres authority, the upgrade's one-time step that copies each org's
    setting into the Postgres table a page at a time in org order, leaving a row already
    copied as it is (`pg_model_calls.copy_rows`). It leaves out the orgs `retired` names,
    those deleting or deleted, whose names are never used again, and an org name Postgres
    cannot store, which names no org under Postgres. No erasure saga reaches the table,
    which holds no memory content, so no saga's scope is left out. The ClickHouse table
    stays as it was; only org deletion still touches it."""

    async def page(after: str | None) -> mode_steps.Page:
        # The cursor holds the org as JSON text: a jsonb value holds no NUL, and the org of
        # a row the copy skips may.
        found = await ch.query_all(
            "SELECT org, enabled, reason, updated_by, updated_at, locked, locked_by "
            "FROM loom.org_model_calls FINAL WHERE org > {after:String} "
            "ORDER BY org LIMIT {n:UInt32}",
            params={"after": json.loads(after) if after else "", "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)
        orgs = []
        for r in found:
            if pg.unstorable(r["org"]):
                log.warning(
                    "the model-call switch copy skips org %s: Postgres cannot store its name",
                    log_value(r["org"]),
                )
            else:
                orgs.append(str(r["org"]))
        kept = set(orgs) - set(await retired(orgs))

        async def insert(conn: Any) -> int:
            return await pg_model_calls.copy_rows(conn, [r for r in found if r["org"] in kept])

        last = json.dumps(str(found[-1]["org"])) if len(found) == _COPY_PAGE else None
        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)

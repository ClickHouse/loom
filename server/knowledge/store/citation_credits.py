"""loom.citation_credits: one row per item a citing call cited and checked, against the
citing run. Identifiers and versions only: no content, no quote and no query text."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.core.ch_writes import async_insert_settings, encodable_row
from server.core.datetimes import naive_utc_now_seconds
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.citation_credits import CREDIT_KINDS, Basis, CreditItem
from server.memory.domain.trust import PROCESS_PREFIX

TABLE = "loom.citation_credits"
# The migration that creates TABLE (tests/unit/test_citation_credits.py ties it to the
# file). Every credit write waits until each live replica is at it: an older replica's
# erasure has no step for the table.
MIGRATION = 476
# The receipts a run's uncited items are read from. A literal: a store does not import
# another plane's store (tests/unit/test_citation_credits.py ties it to the receipts
# store's TABLE).
RECEIPTS_TABLE = "loom.read_receipts"


@dataclass(frozen=True, slots=True)
class Citer:
    """Who cited, and in which request and run: the same on every row of one call."""

    org: str
    operation: str
    run_id: str
    request_id: str
    actor: str  # kind:subject from the token
    agent: str
    user_id: str
    user_bound: bool  # the credential vouches for user_id
    session_id: str


def build_rows(citer: Citer, basis: Basis, items: Sequence[CreditItem]) -> list[dict[str, Any]]:
    """The rows of one call's credits, each under the namespace that holds its item. Each
    shares its insert with every credit the batch sends, so a string UTF-8 cannot encode
    (a token's claim can hold a lone surrogate) is stored as `?` (`encodable_row`)."""
    now = naive_utc_now_seconds()
    return [
        encodable_row(
            {
                "ts": now,
                "org": citer.org,
                "namespace": item.namespace,
                "kind": item.kind,
                "item_key": item.item_key,
                "version": item.version,
                "doc_version": item.doc_version,
                "chunk_idx": item.chunk_idx,
                "run_id": citer.run_id,
                "basis": basis,
                "operation": citer.operation,
                "request_id": citer.request_id,
                "actor": citer.actor,
                "source_class": "observed",
                "agent": citer.agent or "-",
                "user_id": citer.user_id or "-",
                "user_bound": int(citer.user_bound),
                "session_id": citer.session_id or "-",
            }
        )
        for item in items
    ]


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write the read batch's credit rows in the background window: no call waits on
    them."""
    await (ch or _default_client()).insert(
        TABLE, rows, settings=async_insert_settings(background=True)
    )


async def credit_counts(
    org: str,
    items: Sequence[tuple[str, str, str]],
    *,
    days: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str], int]:
    """The distinct citing principals of each (kind, namespace, item_key) of `items`
    within the last `days`. A person's own credential (a `human:` actor) counts once,
    whatever user a row names or binds, so a person who checks an item and labels it
    counts once. A service account counts once per user its credential vouched for, and
    once for all the users its requests only named: one token naming many users counts
    once. One `IN` list over a prefix of the sort key, the org first. No item, no
    statement. Its one reader is a search's citation prior
    (`server/knowledge/app/citation_prior.py`)."""
    if not items:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT kind, namespace, item_key,
               uniqExact(actor, if(user_bound = 1 AND startsWith(actor, {{service:String}}),
                                   user_id, '')) AS n
        FROM {TABLE}
        WHERE org = {{org:String}}
          AND (kind, namespace, item_key) IN {{items:Array(Tuple(String, String, String))}}
          AND ts >= now() - toIntervalDay({{days:UInt16}})
        GROUP BY kind, namespace, item_key
        """,
        params={
            "org": org,
            "items": [tuple(i) for i in items],
            "days": days,
            "service": PROCESS_PREFIX,
        },
    )
    return {(str(r["kind"]), str(r["namespace"]), str(r["item_key"])): int(r["n"]) for r in rows}


async def uncited_for_run(
    org: str, namespace: str, run_id: str, *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The (kind, item_key) pairs of a kind a credit can name (`CREDIT_KINDS`) that the run
    was served in `namespace` and credited none of, in order. For tests: no op calls it.
    The run's rows are found by `run_id_bloom_idx` in both tables."""
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT kind, item_key
        FROM {RECEIPTS_TABLE}
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND run_id = {{run:String}}
          AND kind IN {{kinds:Array(String)}}
        GROUP BY kind, item_key
        HAVING (kind, item_key) NOT IN (
            SELECT kind, item_key FROM {TABLE}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND run_id = {{run:String}})
        ORDER BY kind, item_key
        """,
        params={"org": org, "ns": namespace, "run": run_id, "kinds": list(CREDIT_KINDS)},
    )
    return [(str(r["kind"]), str(r["item_key"])) for r in rows]

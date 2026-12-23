"""Statements over loom.code_repo_audience: each repository's audience grants (the groups,
or the public principal, it is served to under an audience), who set them and at which
configuration generation. The table stays in ClickHouse under either memory authority. Its
reads decide what an audience reads, so each is sequential and keeps the query condition
cache off; its one write is governed (`governance_journal.governed_write`)."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from server.code.domain.audience import Source, Stored
from server.core import ch, governance_journal

TABLE: Final = "loom.code_repo_audience"
# not a setting: one org's repositories, read whole into the audience cache; past it the
# read refuses rather than serve a partial map
ORG_ROWS_MAX: Final = 100_000

_COLUMNS: Final = "namespace, audience_grants, source, config_generation, config_digest, set_at"


class TooManyRows(RuntimeError):
    """An org holds more audience rows than `ORG_ROWS_MAX`."""


def stored(row: Mapping[str, Any]) -> Stored:
    """A row as the domain reads it."""
    source: Source = "config" if row.get("source") == "config" else "op"
    return Stored(
        grants=tuple(row.get("audience_grants") or ()),
        source=source,
        generation=int(row.get("config_generation") or 0),
        digest=str(row.get("config_digest") or ""),
    )


def new_row(
    org: str,
    namespace: str,
    grants: Sequence[str],
    *,
    source: Source,
    generation: int,
    digest: str,
) -> dict[str, Any]:
    """One whole row: `grants` set by `source` at `generation`, newer than any before it."""
    return {
        "org": org,
        "namespace": namespace,
        "audience_grants": sorted(grants),
        "source": source,
        "config_generation": generation,
        "config_digest": digest,
        "set_at": datetime.now(UTC).replace(tzinfo=None),
        "version": time.time_ns(),
    }


async def load_org(org: str) -> dict[str, Stored]:
    """Every repository of `org` that names an audience, by namespace. Raises `TooManyRows`
    past `ORG_ROWS_MAX`."""
    with ch.sequential_reads():
        rows = await ch.get_client().query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} LIMIT {{lim:UInt32}}",
            {"org": org, "lim": ORG_ROWS_MAX + 1},
            settings=ch.decision_settings(),
        )
    if len(rows) > ORG_ROWS_MAX:
        raise TooManyRows(f"more than {ORG_ROWS_MAX} repository audience rows in one org")
    return {str(r["namespace"]): stored(r) for r in rows}


async def read_many(org: str, namespaces: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The stored rows of `namespaces`, by namespace: what a writer compares and replaces,
    never the cache."""
    if not namespaces:
        return {}
    with ch.sequential_reads():
        rows = await ch.get_client().query_all(
            f"SELECT org, {_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {ns:Array(String)}",
            {"org": org, "ns": list(namespaces)},
            settings=ch.decision_settings(),
        )
    return {str(r["namespace"]): r for r in rows}


async def read_one(org: str, namespace: str) -> dict[str, Any] | None:
    """The stored row of `namespace`, None when it never named an audience."""
    return (await read_many(org, [namespace])).get(namespace)


async def change_audited(org: str, namespace: str, event: str, change: str) -> bool:
    """Whether the audit log holds `event` for `change` on `namespace` within 30 days: a
    configuration change is audited once, however many replicas or retries apply it."""
    with ch.sequential_reads(), ch.decision_reads():
        row = await ch.get_client().query_one(
            "SELECT count() AS n FROM loom.audit_log "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND event_type = {event:String} AND ts >= now64(3) - INTERVAL 30 DAY "
            "AND JSONExtractString(subject, 'change') = {change:String}",
            {"org": org, "ns": namespace, "event": event, "change": change},
        )
    return bool(row and int(row["n"]))


async def write(row: dict[str, Any], *, held: dict[str, Any] | None) -> None:
    """`row` written as its namespace's new version, journalled against `held`, the row the
    caller read before deciding it (None for no row): an added grant is a widening record,
    a removed one a restrictive record."""

    async def insert() -> None:
        with ch.quorum_writes():
            await ch.get_client().insert(TABLE, [row], settings={"async_insert": 0})

    await governance_journal.governed_write(
        TABLE, [row], insert, stored=[] if held is None else [held]
    )


__all__ = [
    "ORG_ROWS_MAX",
    "TABLE",
    "TooManyRows",
    "change_audited",
    "load_org",
    "new_row",
    "read_many",
    "read_one",
    "stored",
    "write",
]

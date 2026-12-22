"""The credential inventory's reads: one keyset-paged statement per sealed-column entry,
on ClickHouse or, for an entry the Postgres authority holds, on Postgres; and the org's
live delegations.

Every table and column identifier comes from `server.core.sealed_columns`, never from a
caller. A row carries its value's 12-character head, which dates it, and, when asked, the
value itself, which only names the root it opens under and never leaves the handler.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import pg
from server.core.repo_base import _CHClient, _default_client
from server.core.sealed_columns import STORED, STORED_PG, SealedColumn
from server.core.secrets_at_rest import HEAD_CHARS

CONSENTS: Final = "loom.delegation_consents"
# Every entry a credential lives in, in the order a page walks them: an entry's index here
# is its row source in a cursor, the same whatever the store authority.
ENTRIES: Final[tuple[SealedColumn, ...]] = tuple(c for c in (*STORED, *STORED_PG) if c.listed)
# The entries past this index are `STORED_PG`'s.
_FIRST_PG: Final = sum(1 for c in STORED if c.listed)
_PG_TABLES: Final = frozenset(c.table for c in STORED_PG)


@dataclass(frozen=True, slots=True)
class Source:
    """Where one entry's rows are read now: its index in `ENTRIES`, and on Postgres or not."""

    index: int
    entry: SealedColumn
    on_pg: bool


def sources() -> list[Source]:
    """The entries read under the store authority in force. Under the Postgres authority a
    ClickHouse entry whose table Postgres holds is read through its Postgres twin, or
    from Postgres's table of the same columns (`pg_head`); without it, no Postgres entry."""
    held = pg.enabled()
    out: list[Source] = []
    for index, entry in enumerate(ENTRIES):
        if index >= _FIRST_PG:
            if held:
                out.append(Source(index, entry, True))
        elif not (held and entry.table in _PG_TABLES):
            out.append(Source(index, entry, held and entry.pg_head))
    return out


def _named(column: str, alias: str, *, none: str = "''") -> str:
    return f"{column} AS {alias}" if column else f"{none} AS {alias}"


def _ch_statement(entry: SealedColumn, *, org: bool, after: bool, values: bool) -> str:
    keys = [f"toString({k})" for k in entry.key]
    cols = [f"{k} AS k{i}" for i, k in enumerate(keys)]
    org_col = "''" if entry.owner_scope == "deployment" else "org"
    cols += [
        f"{org_col} AS org",
        _named(entry.namespace, "namespace"),
        _named(entry.name, "name"),
        _named(entry.owner, "owner"),
        _named(entry.age_from, "age_from", none="NULL"),
        _named(entry.verified_from, "verified_from", none="NULL"),
        _named(entry.scope_from, "scope"),
        _named(entry.uses_from, "uses_from"),
        _named(entry.serves_if, "serving", none="true"),
        f"substring({entry.column}, 1, {HEAD_CHARS}) AS head",
    ]
    if values:
        cols.append(f"{entry.column} AS sealed")
    where = [f"{entry.column} != ''"]
    if org:
        where.append("org = {org:String}")
    if entry.where:
        where.append(entry.where)
    if after:
        bound = ", ".join(f"{{a{i}:String}}" for i in range(len(keys)))
        where.append(f"tuple({', '.join(keys)}) > tuple({bound})")
    return (
        f"SELECT {', '.join(cols)} FROM {entry.table} FINAL WHERE {' AND '.join(where)} "
        f"ORDER BY {', '.join(keys)} LIMIT {{n:UInt64}}"
    )


def _pg_statement(entry: SealedColumn, *, org: bool, after: bool, values: bool) -> str:
    keys = [f"{k}::text" for k in entry.key]
    cols = [f"{k} AS k{i}" for i, k in enumerate(keys)]
    org_col = "''" if entry.owner_scope == "deployment" else "org"
    cols += [
        f"{org_col} AS org",
        _named(entry.namespace, "namespace"),
        _named(entry.name, "name"),
        _named(entry.owner, "owner"),
        _named(entry.age_from, "age_from", none="NULL::timestamptz"),
        _named(entry.verified_from, "verified_from", none="NULL::timestamptz"),
        _named(entry.scope_from, "scope"),
        _named(entry.uses_from, "uses_from"),
        _named(entry.serves_if, "serving", none="true"),
        f"left({entry.column}, {HEAD_CHARS}) AS head",
    ]
    if values:
        cols.append(f"{entry.column} AS sealed")
    where = [f"{entry.column} <> ''"]
    n = 0
    if org:
        n += 1
        where.append(f"org = ${n}")
    if entry.where:
        where.append(entry.where)
    if after:
        bound = ", ".join(f"${n + 1 + i}" for i in range(len(keys)))
        n += len(keys)
        where.append(f"({', '.join(keys)}) > ({bound})")
    return (
        f"SELECT {', '.join(cols)} FROM {entry.table} WHERE {' AND '.join(where)} "
        f"ORDER BY {', '.join(keys)} LIMIT ${n + 1}"
    )


async def entry_page(
    source: Source,
    *,
    org: str | None,
    after: Sequence[str] | None,
    limit: int,
    values: bool = True,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` rows of the entry holding a value, in key order past `after`, of
    `org` (every org's with None; a deployment value has no org). Each row's `key` is its
    key columns as text."""
    entry = source.entry
    by_org = org is not None and entry.owner_scope != "deployment"
    if source.on_pg:
        sql = _pg_statement(entry, org=by_org, after=after is not None, values=values)
        args = [*([org] if by_org else []), *(after or ()), limit]
        rows = [dict(r) for r in await pg.fetch(sql, *args)]
    else:
        sql = _ch_statement(entry, org=by_org, after=after is not None, values=values)
        params: dict[str, Any] = {"n": limit}
        if by_org:
            params["org"] = org
        params |= {f"a{i}": v for i, v in enumerate(after or ())}
        rows = await (ch or _default_client()).query_all(sql, params=params)
    for row in rows:
        row["key"] = tuple(str(row.pop(f"k{i}")) for i in range(len(entry.key)))
    return rows


async def live_consents(org: str | None, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The live delegations of `org` (every org's with None): not revoked and not expired,
    in key order."""
    by_org = "org = {org:String} AND " if org is not None else ""
    return await (ch or _default_client()).query_all(
        "SELECT org, bot_id, person_id, consent_id, kind, group_name, namespaces, granted_at "
        f"FROM {CONSENTS} FINAL WHERE {by_org}revoked = 0 AND expires_at > now64(3) "
        "ORDER BY org, bot_id, person_id, consent_id",
        params={"org": org} if org is not None else {},
    )

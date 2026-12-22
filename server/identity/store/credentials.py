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
# The entries a credential lives in, in the order a page walks them.
_LISTED: Final = tuple(c for c in STORED if c.listed)
_LISTED_PG: Final = tuple(c for c in STORED_PG if c.listed)
_PG_TABLES: Final = frozenset(c.table for c in STORED_PG)


@dataclass(frozen=True, slots=True)
class Source:
    """Where one entry's rows are read now: on Postgres or not."""

    entry: SealedColumn
    on_pg: bool


def sources() -> list[Source]:
    """The entries read under the store authority in force. Under the Postgres authority a
    ClickHouse entry whose table Postgres holds is read through its Postgres twin, or
    from Postgres's table of the same columns (`pg_head`); without it, no Postgres entry."""
    held = pg.enabled()
    out = [Source(e, held and e.pg_head) for e in _LISTED if not (held and e.table in _PG_TABLES)]
    if held:
        out += [Source(e, True) for e in _LISTED_PG]
    return out


def _named(column: str, alias: str, *, none: str = "''") -> str:
    return f"{column} AS {alias}" if column else f"{none} AS {alias}"


def _fixed_filters(entry: SealedColumn) -> list[str]:
    """The entry's own filter, and for a table whose removal clears the value, its live rows
    alone: a removed row that still holds one (a build's removal before the clearing) is no
    credential, and the reseal, which reads every row, clears it."""
    return [f for f in (entry.where, "active" if entry.clear_retired else "") if f]


def _ch_statement(
    entry: SealedColumn, *, org: bool, after: bool, values: bool, named: bool = False
) -> str:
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
    where = [f"{entry.column} != ''", *_fixed_filters(entry)]
    if org:
        where.append("org = {org:String}")
    if named and entry.namespace:
        where.append(f"({entry.namespace}, {entry.name}) IN {{h:Array(Tuple(String, String))}}")
    elif named:
        where.append(f"{entry.name} IN {{h:Array(String)}}")
    if after:
        bound = ", ".join(f"{{a{i}:String}}" for i in range(len(keys)))
        where.append(f"tuple({', '.join(keys)}) > tuple({bound})")
    return (
        f"SELECT {', '.join(cols)} FROM {entry.table} FINAL WHERE {' AND '.join(where)} "
        f"ORDER BY {', '.join(keys)} LIMIT {{n:UInt64}}"
    )


def _pg_statement(
    entry: SealedColumn, *, org: bool, after: bool, values: bool, named: bool = False
) -> str:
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
    where = [f"{entry.column} <> ''", *_fixed_filters(entry)]
    n = 0
    if org:
        n += 1
        where.append(f"org = ${n}")
    if named and entry.namespace:
        n += 2
        where.append(
            f"({entry.namespace}, {entry.name}) IN "
            f"(SELECT * FROM unnest(${n - 1}::text[], ${n}::text[]))"
        )
    elif named:
        n += 1
        where.append(f"{entry.name} = ANY(${n}::text[])")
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
    named: Sequence[tuple[str, str]] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` rows of the entry holding a value, in key order past `after`, of
    `org` (every org's with None; a deployment value has no org); with `named`, only the
    rows of those (namespace, name) holders, by name alone in an entry with no namespace
    column. Each row's `key` is its key columns as text."""
    entry = source.entry
    by_org = org is not None and entry.owner_scope != "deployment"
    pairs = sorted(set(named))
    names = [name for _, name in pairs]
    shape = {"org": by_org, "after": after is not None, "values": values, "named": bool(pairs)}
    if source.on_pg:
        sql = _pg_statement(entry, **shape)
        held: list[list[str]] = []
        if pairs:
            held = [[ns for ns, _ in pairs], names] if entry.namespace else [names]
        args = [*([org] if by_org else []), *held, *(after or ()), limit]
        rows = [dict(r) for r in await pg.fetch(sql, *args)]
    else:
        sql = _ch_statement(entry, **shape)
        params: dict[str, Any] = {"n": limit}
        if by_org:
            params["org"] = org
        if pairs:
            params["h"] = pairs if entry.namespace else names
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

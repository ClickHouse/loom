"""What other planes read of the erasure registry and ledger: the tables a namespace's
rows live in, which the in-use check of a new name reads; the namespaces of completed
erasures, which the regression suites' copy at boot cleans up after; the erasures still
open in an org, which the knowledge plane's move of originals to the bucket is fenced
by; those that may reach one namespace's rows, which a document restore checks; the
namespace erasures that will still run, which a document source's add waits for; and
the unfinished namespace erasures that source worker setup writes (an approval, an
account enrollment) are fenced by."""

from __future__ import annotations

from typing import Any

from server.erasure.domain.scopes import applied_purge, may_cover, parse_namespace_list
from server.erasure.store import census, ledger, pg_ledger, steps_pg

LEDGER_CLOCK_MARGIN_S = 60  # not a setting: a bound on clock skew, answered conservatively
_OPEN_SCOPE_ROWS = 100  # not a setting: bounds one read; a full page counts as erasing


def namespace_tables() -> list[str]:
    """The census tables a namespace lookup reads (`census.namespace_tables`)."""
    return census.namespace_tables()


async def pg_holds_namespace(org: str, namespace: str) -> bool:
    """Whether Postgres holds a memory of (org, namespace) (`steps_pg.pg_holds_namespace`)."""
    return await steps_pg.pg_holds_namespace(org, namespace)


async def unfinished_since(
    org: str, since_s: int, margin_s: int, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """The org's erasures that had not finished by `since_s` (`ledger.unfinished_since`)."""
    return await ledger.unfinished_since(org, since_s, margin_s, limit=limit)


async def completed_namespaces(*, ch: Any = None) -> set[tuple[str, str]]:
    """(org, namespace) of every namespace a completed namespace erasure in the ledger
    named."""
    out: set[tuple[str, str]] = set()
    for r in await ledger.completed_namespace_scopes(ch=ch):
        org, scope = str(r["org"]), str(r["scope_value"])
        if r["scope_type"] == "namespace_list":
            out.update((org, ns) for ns in parse_namespace_list(scope))
        else:
            out.add((org, scope))
    return out


async def open_namespace_erasures(org: str, *, ch: Any = None) -> list[dict[str, Any]]:
    """The org's namespace erasures that will still run (`ledger.open_namespace_erasures`):
    a source add waits for them."""
    return await ledger.open_namespace_erasures(org, ch=ch)


async def namespace_erasure_open_on(conn: Any, org: str, namespace: str) -> bool:
    """Whether Postgres's ledger, read on the caller's transaction, holds an unfinished
    erasure that may delete the namespace's rows; an unreadable list may, and so may a
    full page. User erasures are left out: they delete no collection-owned row."""
    rows = await pg_ledger.open_namespace_scopes_on(conn, org, namespace, _OPEN_SCOPE_ROWS)
    return len(rows) >= _OPEN_SCOPE_ROWS or any(
        may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in rows
    )


async def unfinished_reaching(
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    *,
    skip_abandoned: bool = False,
) -> list[dict[str, Any]]:
    """The org's unfinished erasures that may reach `namespace` (`ledger.unfinished_reaching`)."""
    return await ledger.unfinished_reaching(
        org, namespace, user_id, since_s, margin_s, skip_abandoned=skip_abandoned
    )


def purges(row: dict[str, Any]) -> bool:
    """Whether the saga of this ledger row deletes rather than tombstones, as it runs."""
    return applied_purge(str(row["scope_type"]), str(row["scope_value"]), bool(row["purge"]))

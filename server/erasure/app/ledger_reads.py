"""What other planes read of the erasure registry and ledger: the tables a namespace's
rows live in, which the in-use check of a new name reads; the erasures still open in an
org, which the knowledge plane's move of originals to the bucket is fenced by; those
that may reach one namespace's rows, which a document restore checks; the namespace
erasures that will still run, which a document source's add waits for and the source
governance pass's link repair of removed sources leaves alone; the unfinished namespace
erasures that source worker setup writes (an approval, an account enrollment) are fenced
by; the session sagas that will still run, which a session delete reuses and caps by;
the erasures not completed, which the boot copy of the conversation messages' saved
state leaves out; the namespaces an org holds rows in, as an org deletion finds them,
which the evidence pack narrows to the caller's org-wide scope; and whether the user
erasures a fence read name one of a set of people (`names_a_person`).

Under the Postgres authority the fences (`unfinished_since`, `unfinished_reaching`,
`open_namespace_erasures`) read Postgres's ledger, which records every saga before its
first step and its end after the last; under the ClickHouse authority they read
`loom.erasure_requests` with sequential consistency, as decision statements."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any

from server.auth import aliases
from server.core import pg
from server.erasure.domain.scopes import Unfinished, may_cover, unfinished
from server.erasure.store import census, ledger, org_deletions, pg_ledger, steps_pg

LEDGER_CLOCK_MARGIN_S = 60  # not a setting: a bound on clock skew, answered conservatively
# How much later than an older build's start of a session saga, which names no run, or a
# run's failed row, a receipt's census closes that start (`restore_carry._SESSIONS_OPEN`),
# and how long after a failed session saga's checkpoint and its last `erasure.failed` audit
# row, whichever is later, `loom erasure-re-verify --resume` waits: the bound and a second,
# so a census at or past it is more than the bound later.
CENSUS_AFTER_START_S = LEDGER_CLOCK_MARGIN_S + 1
_OPEN_SCOPE_ROWS = 100  # not a setting: bounds one read; a full page counts as erasing
# The user a read with `users=False` names: no user scope holds it, since an erasure request
# naming it is refused (`api.erasure._NO_USER`), so the read leaves every user scope out.
_NO_USER = ""


def _reached_user(user_id: str | None, users: bool) -> str | None:
    """The user whose scopes a ledger read takes: `user_id` (every user's when None), or
    none with `users` False."""
    return user_id if users else _NO_USER


def namespace_tables() -> list[str]:
    """The census tables a namespace lookup reads (`census.namespace_tables`)."""
    return census.namespace_tables()


def namespace_census() -> list[str]:
    """The cell's ClickHouse tables the namespace scope's census counts, `loom.<table>`."""
    return [t for t in census.census_tables("namespace") if t.startswith("loom.")]


async def pg_holds_namespace(org: str, namespace: str) -> bool:
    """Whether Postgres holds a memory or a live repository entry of (org, namespace)
    (`steps_pg.pg_holds_namespace`)."""
    return await steps_pg.pg_holds_namespace(org, namespace)


def pg_answered_tables() -> frozenset[str]:
    """The census and state tables Postgres answers for in the in-use check under the
    Postgres authority (`pg_holds_namespace` reads their rows there), so the ClickHouse
    check (`namespace_census.in_use`) leaves them out: the heads of
    `steps_pg.PG_IN_USE_LIVE`, whose mirrors' read would wait on the org's deliveries, and
    the tables of `steps_pg.PG_IN_USE_FROZEN`, whose ClickHouse rows are stale. None under
    ClickHouse-only."""
    if not pg.enabled():
        return frozenset()
    return frozenset(steps_pg.PG_IN_USE_LIVE) | steps_pg.PG_IN_USE_FROZEN


async def pg_holds_org(org: str) -> bool:
    """Whether Postgres holds a row that takes `org` (`steps_pg.pg_holds_org`)."""
    return await steps_pg.pg_holds_org(org)


def pg_answered_org_tables() -> frozenset[str]:
    """The ClickHouse tables the org probe (`namespace_census.org_in_use`) leaves out under
    the Postgres authority, because a boot step copied them and `pg_holds_org` reads their
    Postgres tables: those of `steps_pg.PG_ORG_COPIES`. None under ClickHouse-only."""
    if not pg.enabled():
        return frozenset()
    return frozenset(steps_pg.PG_ORG_COPIES)


async def org_namespaces(org: str) -> list[str]:
    """The namespaces `org` holds rows in, registered or holding memory or documents, as an
    org deletion finds them (`org_deletions.org_namespaces`)."""
    return await org_deletions.org_namespaces(org)


async def unfinished_since(
    org: str,
    since_s: int,
    margin_s: int,
    *,
    limit: int | None = None,
    skip_abandoned: bool = False,
) -> list[dict[str, Any]]:
    """The org's erasures that had not finished by `since_s` (`ledger.unfinished_since`,
    `pg_ledger.unfinished_since`), an abandoned one left out when `skip_abandoned`."""
    if pg.enabled():
        return await pg_ledger.unfinished_since(
            org, since_s, margin_s, limit=limit, skip_abandoned=skip_abandoned
        )
    return await ledger.unfinished_since(
        org, since_s, margin_s, limit=limit, skip_abandoned=skip_abandoned
    )


async def names_a_person(
    org: str, erased: Collection[str], people: Iterable[str], *, conn: Any = None
) -> bool:
    """Whether one of `erased`, the lower-cased values of the user erasures a fence read,
    names a spelling of one of `people`: one directory read for each person, lower-cased,
    and none while `erased` is empty. A person more pairs name than the read takes
    (`aliases.TooManySpellings`) counts as named, since the read cannot tell. Raises when
    the directory cannot be read. Under Postgres a caller inside a transaction passes its
    connection (`conn`)."""
    if not erased:
        return False
    for person in {p.lower() for p in people}:
        try:
            found = await aliases.spellings(org, person, conn=conn)
        except aliases.TooManySpellings:
            return True
        if any(s.lower() in erased for s in found):
            return True
    return False


async def open_namespace_erasures(org: str, *, ch: Any = None) -> list[dict[str, Any]]:
    """The org's namespace erasures that will still run (`ledger.open_namespace_erasures`,
    `pg_ledger.open_namespace_erasures`): a source add waits for them, and the source
    governance pass's link repair leaves the removed sources they may cover alone."""
    if pg.enabled():
        return await pg_ledger.open_namespace_erasures(org)
    return await ledger.open_namespace_erasures(org, ch=ch)


async def uncompleted() -> Unfinished:
    """The scopes of the erasures Postgres's ledger holds not completed, abandoned ones
    included (`pg_ledger.uncompleted_scopes`)."""
    return unfinished(await pg_ledger.uncompleted_scopes())


async def open_session_sagas(
    org: str, namespace: str, session_id: str, *, requester: str
) -> list[dict[str, Any]]:
    """The session sagas that will still run of this session or of `requester`
    (`ledger.open_session_sagas`)."""
    return await ledger.open_session_sagas(org, namespace, session_id, requester=requester)


async def namespace_erasure_open_on(conn: Any, org: str, namespace: str) -> bool:
    """Whether Postgres's ledger, read on the caller's transaction, holds an unfinished
    erasure that may delete the namespace's rows; an unreadable list may, and so may a
    full page. User and session erasures are left out: they delete no collection-owned
    row."""
    rows = await pg_ledger.open_namespace_scopes_on(conn, org, namespace, _OPEN_SCOPE_ROWS)
    return len(rows) >= _OPEN_SCOPE_ROWS or any(
        may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in rows
    )


async def evidence_erased_on(
    conn: Any, org: str, namespace: str, since_s: int, *, users: bool = True
) -> bool:
    """Whether Postgres's ledger, read on the caller's transaction, holds an erasure of the
    org unfinished at `since_s` (seconds, less the clock margin) that may reach the
    namespace's rows: a private candidate proposed then may rest on what it deleted. A
    full page counts as one. Every user's erasure counts, or with `users` False none."""
    rows = await pg_ledger.unfinished_reaching_on(
        conn,
        org,
        namespace,
        _reached_user(None, users),
        since_s,
        LEDGER_CLOCK_MARGIN_S,
        _OPEN_SCOPE_ROWS,
    )
    return len(rows) >= _OPEN_SCOPE_ROWS or any(
        may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in rows
    )


async def evidence_erased(org: str, namespace: str, since_s: int, *, users: bool = True) -> bool:
    """`evidence_erased_on`, on a pooled connection of its own."""
    async with pg.connection() as conn:
        return await evidence_erased_on(conn, org, namespace, since_s, users=users)


async def unfinished_reaching(
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    *,
    users: bool = True,
    skip_abandoned: bool = False,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """The org's unfinished erasures that may reach `namespace` (`ledger.unfinished_reaching`,
    `pg_ledger.unfinished_reaching`, on `conn` when a Postgres transaction passes one): with
    `users` False no user's, whatever `user_id` names."""
    user_id = _reached_user(user_id, users)
    if pg.enabled():
        return await pg_ledger.unfinished_reaching(
            org, namespace, user_id, since_s, margin_s, skip_abandoned=skip_abandoned, conn=conn
        )
    return await ledger.unfinished_reaching(
        org, namespace, user_id, since_s, margin_s, skip_abandoned=skip_abandoned
    )

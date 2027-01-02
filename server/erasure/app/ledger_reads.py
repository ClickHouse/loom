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
which the evidence pack narrows to the caller's org-wide scope; whether the user
erasures a fence read name one of a set of people (`names_a_person`); and the decisions a
completed speaker erasure recorded for its purge, or a speaker erasure's wait rows name,
whose rows in a namespace's derived shadow the lineage worker's residue pass takes
(`decisions_erased`, `decisions_released`).

Under the Postgres authority the fences (`unfinished_since`, `unfinished_reaching`,
`open_namespace_erasures`) read Postgres's ledger, which records every saga before its
first step and its end after the last; under the ClickHouse authority they read
`loom.erasure_requests` with sequential consistency, as decision statements."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any, NamedTuple

from server.auth import aliases
from server.core import pg
from server.erasure.domain.scopes import Unfinished, may_cover, unfinished
from server.erasure.store import (
    census,
    hold_waits,
    ledger,
    org_deletions,
    pg_ledger,
    speaker_items,
    steps_pg,
)
from server.memory.domain.lineage import EXTRACTOR_WRITER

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


async def _completed_speaker_erasures(org: str) -> dict[str, int]:
    """erasure id -> when it was requested (Unix nanoseconds, the earlier of the ledgers'),
    for each of the org's speaker erasures that completed in every ledger that holds it.
    An erasure either ledger holds unfinished, running again or abandoned, is none."""
    rows = list(await ledger.speaker_erasures(org))
    if pg.enabled():
        rows += await pg_ledger.speaker_erasures(org)
    unfinished: set[str] = set()
    requested: dict[str, int] = {}
    for r in rows:
        eid = str(r["eid"])
        if not r["done"]:
            unfinished.add(eid)
        at = int(r["requested_s"]) * 10**9
        requested[eid] = min(requested.get(eid, at), at)
    return {eid: at for eid, at in requested.items() if eid not in unfinished}


class Erased(NamedTuple):
    """The bounds of the versions of a decision a completed speaker erasure's purge saw
    (Unix nanoseconds). `whole`: up to it the purge took every version and copy, frozen
    ones included. `judged`: up to it, past `whole`, a version is judged as a privacy
    cause's: the item's record in ClickHouse under the Postgres authority, where a build
    before this one stamped a copy written back from Postgres at the read that wrote it,
    which may follow the purge."""

    whole: int
    judged: int


async def decisions_erased(
    org: str, namespace: str, memory_keys: Collection[str]
) -> dict[str, Erased]:
    """Each of `memory_keys`, the extractor's decisions under `namespace`, that a completed
    speaker erasure recorded for its decision purge (`speaker_items.decision_item`), with
    the bounds of the versions that purge saw (`Erased`; of several erasures, the latest):
    the record of a saga that purged every version and copy of the decision, frozen ones
    included, which an earlier build ran under the namespace's name alone. The saga
    purges a key after it records it, a late extraction it finds after its decisions step
    started too, so a key's bound is the later of the step's start and the item's record
    in ClickHouse (`speaker_items.recorded_decisions`). Under the Postgres authority a read
    of the items writes back to ClickHouse those it lacks, which a build before this one
    stamped at the read, so there the item's record bounds only the versions judged as a
    privacy cause's, and the step's start those taken whole. ClickHouse's ledger row
    records the step's start in its `detail` (`ledger.decisions_started`), which Postgres's
    ledger does not keep; an erasure whose row records none (a build before the step
    recorded it, or a ClickHouse row gone) answers its request's time. An erasure still
    running and one either ledger holds unfinished record nothing here
    (`_completed_speaker_erasures`). Under the Postgres authority both ledgers and both
    copies of the items are read. A record lives as long as its ledger row: about 90 days
    after the request."""
    if not memory_keys:
        return {}
    completed = await _completed_speaker_erasures(org)
    if not completed:
        return {}
    texts = {speaker_items.key_text((namespace, *EXTRACTOR_WRITER, k)): k for k in memory_keys}
    recorded = await speaker_items.recorded_decisions(org, list(completed), namespace, list(texts))
    if not recorded:
        return {}
    started = await ledger.decisions_started(org, sorted({eid for eid, _text in recorded}))
    items_bound = not pg.enabled()
    found: dict[str, Erased] = {}
    for (eid, text), item_at in recorded.items():
        step_at = started[eid] * 10**6 if eid in started else completed[eid]
        judged = max(step_at, item_at)
        old = found.get(texts[text], Erased(0, 0))
        whole = judged if items_bound else step_at
        found[texts[text]] = Erased(max(old.whole, whole), max(old.judged, judged))
    return found


async def decisions_released(
    org: str, namespace: str, memory_keys: Collection[str]
) -> dict[str, int]:
    """Each of `memory_keys`, the extractor's decisions under `namespace`, that a speaker
    erasure's wait row for a held document names (`hold_waits.speaker_decision_keys`):
    a decision the release of the document, or a mining of it while held, purged for the
    erasure, which an earlier build ran under the namespace's name alone, with the
    newest write of such a row (Unix nanoseconds). Each write that adds a key is followed
    by a purge of every key the row names, but a write that adds none (a hold's change,
    the release's end) is not, so the bound may pass the last purge. A row stays 90 days
    after its release."""
    if not memory_keys:
        return {}
    texts = {speaker_items.key_text((namespace, *EXTRACTOR_WRITER, k)): k for k in memory_keys}
    named = await hold_waits.speaker_decision_keys(org, list(texts))
    return {texts[text]: at for text, at in named.items() if text in texts}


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

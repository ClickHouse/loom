"""Repository for loom.namespace_grants.

Per-namespace authz grants. ReplacingMergeTree(version) collapses
on (org, namespace, subject) so a new grant supersedes the older
one; revocation is a separate INSERT with `revoked_at` populated
+ a higher version. Under the Postgres authority the table is a
Postgres head (`server.core.pg_grants`): each function branches on
`pg.enabled()`, and a write replaces the row under its lock.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from server.core import ch_params, governance_journal, grant_cache, pg, pg_grants, pg_mirrors
from server.core.ch import decision_reads, own_write_reads, query_tag, uncounted_in_request
from server.core.ch import sequential_reads as ch_sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.errors import ValidationError
from server.core.grant_sql import (
    GRANT_RANK_SQL,
    LIVE_GRANT,
    UNENDED_GRANT,
    VERIFIED_EMAIL_SQL,
    grant_rank_sql,
    has_aliases_sql,
    platform_row_refusal,
    refuse_undecided,
    unended_grant,
)
from server.core.pg_registry import folded_or_wide
from server.core.principals import (
    AGENT,
    EVERYONE,
    GROUP,
    PLATFORM,
    PUBLIC,
    SERVICE_ACCOUNT,
    has_aliases,
)
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.grants import GrantCover, GrantPerson, GrantState, PendingGrant

TABLE = "loom.namespace_grants"


async def insert_row(
    row: dict[str, Any],
    *,
    announce: bool = True,
    keep_date: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Insert one grant row, with its field classes (`with_classes`). Used by both
    create and revoke (revoke is a new row with `revoked_at` populated + bumped
    version). `announce=False` leaves the watermark to a caller that writes many rows
    and moves it once; under Postgres every write moves it in its own transaction.
    `keep_date` marks an erasure's rewrite: the Postgres head versions it one above the
    row it replaces, never by the clock (`pg_grants.put`); ClickHouse stores the row's
    own version."""
    await _governed([row], announce=announce, keep_date=keep_date, ch=ch)


async def insert_rows(
    rows: list[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Insert several grant rows in ONE synchronous statement, with their field classes
    (`with_classes`). A mint that grants a token eleven restricted namespaces paid
    eleven inserts at 1.6 s p50 / 5 s p95 each on a Cloud cluster; one statement costs
    one."""
    if rows:
        await _governed(rows, announce=True, ch=ch)


async def _governed(
    rows: list[dict[str, Any]],
    *,
    announce: bool,
    ch: _CHClient | None,
    keep_date: bool = False,
) -> None:
    """The rows, each with its field classes (`with_classes`), through the governance
    journal (`governed_write`): a revocation's record before it, a grant's after it. A row
    that leaves out its expiry or reason (`refuse_undecided`), a platform grant out of its
    shape (`platform_row_refusal`: an erasure's rewrite, `keep_date`, only blanks text in a
    row already checked), and under Postgres one the head cannot store, is refused before
    the journal reads or records anything. `keep_date` as `insert_row` reads it."""
    if pg.enabled():
        pg_grants.refuse(rows)  # refuses an undecided row too
    else:
        refuse_undecided(rows)
    if not keep_date:
        for row in rows:
            if reason := platform_row_refusal(row):
                raise ValidationError(reason)
    rows = await with_classes(rows, ch=ch)

    async def write() -> None:
        if pg.enabled():
            await pg_grants.write(rows, keep_date=keep_date)
            return
        try:
            await (ch or _default_client()).insert(
                TABLE, rows, settings={"async_insert": 0, "wait_for_async_insert": 1}
            )
        finally:
            if announce:
                await _changed(rows)  # a reply lost after the write landed still drops it

    await governance_journal.governed_write(TABLE, rows, write)


async def with_classes(
    rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`rows`, each naming the field classes it writes. A row is written whole, so one
    that leaves them out would drop them: a row that names them keeps them, a revocation
    lists none, and any other takes its key's live row's (none for a new grant), so a
    role change, an approval or a restore keeps a grant's classes. One read per org of
    the keys that need it."""
    wanted: dict[str, set[tuple[str, str]]] = {}
    for r in rows:
        if "field_classes" not in r and r.get("revoked_at") is None:
            wanted.setdefault(r["org"], set()).add((r["namespace"], r["subject"]))
    carried: dict[tuple[str, str, str], list[str]] = {}
    for org, keys in sorted(wanted.items()):
        for ns, subject, classes in await _live_classes(org, sorted(keys), ch=ch):
            carried[(org, ns, subject)] = classes
    return [
        r
        if "field_classes" in r
        else {**r, "field_classes": carried.get((r["org"], r["namespace"], r["subject"]), [])}
        for r in rows
    ]


async def _live_classes(
    org: str, keys: list[tuple[str, str]], *, ch: _CHClient | None
) -> list[tuple[str, str, list[str]]]:
    """(namespace, subject, classes) of each row of `keys` that lists any and has not
    ended (`UNENDED_GRANT`), so no write carries an expired grant's classes: a decision
    read, on the key's prefix."""
    with query_tag("identity.grants.carry_classes"), decision_reads():
        if pg.enabled():
            namespaces, subjects = [k[0] for k in keys], [k[1] for k in keys]
            rows = await pg.fetch_rows(
                "SELECT namespace, subject, field_classes FROM loom.namespace_grants"
                " WHERE org = $1 AND (namespace, subject) IN"
                " (SELECT * FROM unnest($2::text[], $3::text[]))"
                f" AND {UNENDED_GRANT} AND cardinality(field_classes) > 0",
                org,
                namespaces,
                subjects,
            )
        else:
            with own_write_reads():
                rows = await query_all_sliced(
                    ch or _default_client(),
                    "SELECT namespace, subject, field_classes FROM loom.namespace_grants FINAL"
                    " WHERE org = {org:String}"
                    " AND (namespace, subject) IN {keys:Array(Tuple(String, String))}"
                    f" AND {UNENDED_GRANT} AND notEmpty(field_classes)",
                    {"org": org, "keys": keys},
                    "keys",
                )
    return [(str(r["namespace"]), str(r["subject"]), list(r["field_classes"])) for r in rows]


async def _changed(rows: list[dict[str, Any]]) -> None:
    """This process's namespace gate sees a grant change at once; every other
    one at its next watermark poll (`grant_cache.changed`)."""
    for org in {r["org"] for r in rows}:
        await grant_cache.changed(org, [r["subject"] for r in rows if r["org"] == org])


# Where a window of `pending_to_decide` ends: the last row's (since, namespace, subject),
# `since` in epoch seconds, so the next window starts after it.
PendingCursor = tuple[int, str, str]


async def pending_to_decide(
    org: str,
    subjects: list[str],
    *,
    claim: list[str] | None,
    within: list[str] | None = None,
    after: PendingCursor | None = None,
    limit: int = 500,
    ch: _CHClient | None = None,
) -> tuple[list[PendingGrant], PendingCursor | None]:
    """The pending requests (a join, or an elevation on an existing grant) that
    `subjects`, one person's spellings, may be asked to decide, newest first and never
    their own: those in the namespaces where they hold an active admin grant
    (`has_admin`) and those in the namespaces where nobody does, on an active directory
    row, that `claim` reaches: every one for None, the ones it names for a list, none for
    []. A restricted namespace is read too: the caller's gate decides it, as
    `grants.approve`'s does. `within` names the only namespaces read (None: every one).
    One pass over the org's grants serves the approvals bell.

    Returns the window and, when it is full, the cursor the next window starts `after`."""
    since_s, after_ns, after_subject = after or (0, "", "")
    if pg.enabled():
        rows = await pg.fetch_rows(
            _PG_PENDING,
            org,
            subjects,
            claim != [],
            claim is not None,
            claim or [],
            after is not None,
            since_s,
            after_ns,
            after_subject,
            int(limit),
            within is not None,
            within or [],
        )
        return _pending_window(rows, limit)
    ch = ch or _default_client()
    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        rows = await ch.query_all(
            """
            SELECT r.namespace AS namespace, n.kind AS kind, r.subject AS subject,
                   r.role AS role, r.status AS status, r.pending_role AS pending_role,
                   r.pending_since AS pending_since, r.granted_at AS granted_at,
                   r.has_admin AS has_admin, toUnixTimestamp(r.since) AS since_s
            FROM (
                SELECT namespace, own > 0 AS has_admin,
                       req.1 AS subject, req.2 AS role, req.3 AS status,
                       req.4 AS pending_role, req.5 AS pending_since, req.6 AS granted_at,
                       ifNull(req.5, req.6) AS since
                FROM (
                    SELECT namespace,
                           countIf(role = 'admin' AND {live}) AS admins,
                           countIf(role = 'admin' AND {live} AND subject IN {subs:Array(String)})
                               AS own,
                           groupArrayIf(
                               (subject, role, ifNull(toString(status), 'active'), pending_role,
                                pending_since, granted_at),
                               {unended}
                               AND (toString(status) = 'pending' OR pending_role IS NOT NULL)
                               AND subject NOT IN {subs:Array(String)}
                           ) AS requests
                    FROM loom.namespace_grants FINAL
                    WHERE org = {org:String}
                      AND (NOT {bounded:Bool} OR namespace IN {within:Array(String)})
                    GROUP BY namespace
                    HAVING notEmpty(requests) AND (own > 0 OR (admins = 0 AND {without:Bool}))
                )
                ARRAY JOIN requests AS req
            ) AS r
            LEFT JOIN (
                SELECT namespace, kind, active
                FROM loom.namespaces FINAL
                WHERE org = {org:String}
            ) AS n ON n.namespace = r.namespace
            WHERE (r.has_admin
                   OR (n.active
                       AND (NOT {named:Bool} OR r.namespace IN {claim:Array(String)})))
              AND (NOT {paged:Bool}
                   OR (toUnixTimestamp(r.since), r.namespace, r.subject)
                      < ({since_s:UInt32}, {after_ns:String}, {after_subject:String}))
            ORDER BY since_s DESC, namespace DESC, subject DESC
            LIMIT {lim:UInt32}
            """.replace("{live}", LIVE_GRANT).replace("{unended}", UNENDED_GRANT),
            params={
                "org": org,
                "subs": subjects,
                "without": claim != [],
                "named": claim is not None,
                "claim": claim or [],
                "paged": after is not None,
                "since_s": since_s,
                "after_ns": after_ns,
                "after_subject": after_subject,
                "lim": int(limit),
                "bounded": within is not None,
                "within": within or [],
            },
        )
    return _pending_window(rows, limit)


def _pending_window(
    rows: list[dict[str, Any]], limit: int
) -> tuple[list[PendingGrant], PendingCursor | None]:
    cursor: PendingCursor | None = None
    if rows and len(rows) == limit:
        last = rows[-1]
        cursor = (int(last["since_s"]), str(last["namespace"]), str(last["subject"]))
    return [PendingGrant.from_row(r) for r in rows], cursor


# `pending_to_decide` on the Postgres heads: the requests of each namespace with the
# caller's and everyone's admin counts there, beside the namespace's registry row.
_PG_PENDING = f"""
WITH admins AS (
    SELECT namespace,
           count(*) FILTER (WHERE role = 'admin' AND {LIVE_GRANT}) AS admins,
           count(*) FILTER (WHERE role = 'admin' AND {LIVE_GRANT} AND subject = ANY($2::text[]))
               AS own
    FROM loom.namespace_grants
    WHERE org = $1 AND (NOT $11 OR namespace = ANY($12::text[]))
    GROUP BY namespace
), requests AS (
    SELECT g.namespace, g.subject, g.role, g.status, g.pending_role, g.pending_since,
           g.granted_at, a.own > 0 AS has_admin,
           extract(epoch FROM coalesce(g.pending_since, g.granted_at))::bigint AS since_s
    FROM loom.namespace_grants AS g
    JOIN admins AS a ON a.namespace = g.namespace
    WHERE g.org = $1 AND {unended_grant("g")}
      AND (g.status = 'pending' OR g.pending_role IS NOT NULL)
      AND NOT (g.subject = ANY($2::text[]))
      AND (a.own > 0 OR (a.admins = 0 AND $3))
)
SELECT r.namespace, coalesce(n.kind, '') AS kind, r.subject, r.role, r.status,
       r.pending_role, r.pending_since, r.granted_at, r.has_admin, r.since_s
FROM requests AS r
LEFT JOIN loom.namespaces AS n ON n.org = $1 AND n.namespace = r.namespace
WHERE (r.has_admin
       OR (n.active AND (NOT $4 OR r.namespace = ANY($5::text[]))))
  AND (NOT $6 OR (r.since_s, r.namespace, r.subject) < ($7, $8, $9))
ORDER BY r.since_s DESC, r.namespace DESC, r.subject DESC
LIMIT $10
"""


async def list_active(
    org: str,
    namespace: str,
    *,
    limit: int = 100,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Grants on (org, namespace) — revoked and expired rows excluded. Includes BOTH
    active and pending grants; callers filter by `status` field if they
    only want one or the other."""
    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT subject, role, status, pending_role, pending_since, granted_at, granted_by"
            " FROM loom.namespace_grants WHERE org = $1 AND namespace = $2"
            f" AND {UNENDED_GRANT} ORDER BY granted_at DESC LIMIT $3",
            org,
            namespace,
            int(limit),
        )
    ch = ch or _default_client()
    return await ch.query_all(
        """
        SELECT subject, role, status, pending_role, pending_since,
               granted_at, granted_by
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND {unended}
        ORDER BY granted_at DESC
        LIMIT {lim:UInt32}
        """.replace("{unended}", UNENDED_GRANT),
        params={"org": org, "ns": namespace, "lim": int(limit)},
    )


# Fold live spellings before the keyset and limit. Active rows set access;
# pending rows contribute requests without raising the active role. A row the gate reads
# (`gate`, `_PERSON_OF`) names the person and sets the role, status and field classes; a
# person none of whose rows the gate reads is listed by those rows (`counts`). Each
# spelling folds by `{folds}`, the table `_bound_folds` reads apart and binds.
_PEOPLE_PAGE = """
SELECT head.1 AS subject,
       if(active_rows > 0, active.1, head.7) AS role,
       if(active_rows > 0, 'active', head.2) AS status,
       if(active_rows > 0, request.1, head.3) AS pending_role,
       if(active_rows > 0, request.2, head.4) AS pending_since,
       head.5 AS granted_at, head.6 AS granted_by,
       if(active_rows > 0, active.2, head.8) AS expires_at,
       if(active_rows > 0, active.3, head.9) AS reason,
       arrayMap(k -> k.2, arrayFilter(k -> lowerUTF8(k.2) != lowerUTF8(head.1),
                                      arrayReverseSort(spellings))) AS also,
       field_classes
FROM (
    SELECT argMax(tuple(subject, status, pending_role, pending_since, granted_at, granted_by, role,
                        expires_at, reason),
                  tuple(gate, granted_at, subject)) AS head,
           countIf(counts AND {live}) AS active_rows,
           arraySort(groupUniqArrayArrayIf(field_classes, counts AND {live})) AS field_classes,
           -- The highest live role, with the expiry and reason of its newest row.
           argMaxIf(tuple(role, expires_at, reason), tuple({rank}, granted_at, subject),
                    counts AND {live}) AS active,
           argMaxIf(tuple(asked, asked_at), tuple({rank_asked}, granted_at, subject),
                    counts AND asked IS NOT NULL) AS request,
           groupArray(tuple(granted_at, subject)) AS spellings
    FROM (
        SELECT *, gate OR NOT max(gate) OVER (PARTITION BY person) AS counts
        FROM (
            SELECT g.subject AS subject, g.role AS role, g.status AS status,
                   g.revoked_at AS revoked_at, g.expires_at AS expires_at, g.reason AS reason,
                   g.pending_role AS pending_role, g.pending_since AS pending_since,
                   g.granted_at AS granted_at, g.granted_by AS granted_by,
                   g.field_classes AS field_classes,
                   -- What the row asks for: a pending row's role, or an active row's elevation.
                   if(g.status = 'pending', g.role, g.pending_role) AS asked,
                   if(g.status = 'pending', ifNull(g.pending_since, g.granted_at),
                      g.pending_since) AS asked_at,
                   if({has_aliases}, ifNull(nullIf(t.person, ''), lowerUTF8(g.subject)),
                      lowerUTF8(g.subject)) AS person,
                   NOT ({has_aliases} AND t.stranded = 1) AS gate
            FROM (
                SELECT subject, role, status, revoked_at, expires_at, reason, pending_role,
                       pending_since, granted_at, granted_by, field_classes
                FROM loom.namespace_grants FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND {unended}
            ) AS g
            LEFT JOIN ({folds}) AS t ON t.spelling = lowerUTF8(g.subject)
        )
    )
    GROUP BY person
    HAVING {first:Bool} OR (head.5, head.1) < (toDateTime({at:String}, 'UTC'), {sub:String})
    ORDER BY head.5 DESC, head.1 DESC
    LIMIT {lim:UInt32}
)
ORDER BY granted_at DESC, subject DESC
"""
# The person each spelling `{spellings}` admits folds into: the lower-cased login handle of
# the org's active account whose handle or verified email it is, the least one when several
# are, else of the person who holds it as a verified alias that ties them (`{held}`, a table
# of `address` and `holder` that `held_table` binds). An account comes first, as in
# `aliases.verified_ties`. A spelling it leaves out is its own person. `stranded` is 1
# when a verified alias alone ties the spelling and the spelling holds a letter beyond
# ASCII: the gate's grant map holds a person's verified aliases but no such address
# (`server.core.grant_cache.GrantMap`), so it admits nobody by a row stored under that
# spelling (`gate`). `shared` is 1 when two accounts hold the spelling. A verified alias has
# one holder: the claim check, under the org's alias lease, refuses an address another
# person holds (`alias_rows.judge`), and `{held}` maps each address to one handle.
# `grants.list`, its member count and `grants.resolve` fold by this one map, read apart
# from the statement it folds (`_bound_folds`).
_PERSON_OF = """
            SELECT spelling, min(via_alias) AS alias_only,
                   alias_only = 1 AND length(spelling) != lengthUTF8(spelling) AS stranded,
                   if(alias_only = 0, minIf(handle, via_alias = 0), min(handle)) AS person,
                   uniqExactIf(handle, via_alias = 0) > 1 AS shared
            FROM (
                SELECT lowerUTF8(owner_email) AS handle,
                       arrayJoin([handle, lowerUTF8(contact_email)]) AS spelling,
                       0 AS via_alias
                FROM loom.namespaces FINAL
                WHERE org = {org:String} AND ifNull(active, true) = true AND contact_email != ''
                  -- A row under `public` is the public principal's, never an account's.
                  AND lowerUTF8(owner_email) != '{public}' AND {verified}
                UNION ALL
                SELECT lowerUTF8(holder), lowerUTF8(address), 1 FROM ({held})
            )
            WHERE {spellings}
            GROUP BY spelling
        """.replace("{verified}", VERIFIED_EMAIL_SQL).replace("{public}", PUBLIC)
# Only spellings that ever held a grant on the namespace (a superset of the live ones needs
# no FINAL): the map then grows with the namespace, not the org.
_GRANTED_HERE = """spelling IN (
                SELECT lowerUTF8(subject) FROM loom.namespace_grants
                WHERE org = {org:String} AND namespace = {ns:String}
            )"""
# The map read apart: each spelling's person, whether the gate reads no row under it, and
# whether two accounts hold it, for the spellings `{spellings}` admits.
_FOLDS = f"SELECT spelling, person, stranded, shared FROM ({_PERSON_OF})"
_FOLD_COLUMNS = ("spelling", "person", "stranded", "shared")
_FOLD_TYPES = ("String", "String", "UInt8", "UInt8")
# Those of the spellings ever granted on the namespace, for `people_page`.
_PAGE_FOLDS = _FOLDS.replace("{spellings}", _GRANTED_HERE)
_PEOPLE_PAGE = (
    _PEOPLE_PAGE.replace("{live}", LIVE_GRANT)
    .replace("{unended}", UNENDED_GRANT)
    .replace("{rank}", GRANT_RANK_SQL)
    .replace("{rank_asked}", grant_rank_sql("asked"))
    .replace("{has_aliases}", has_aliases_sql("g.subject"))
)

# `grants.resolve`'s read: the spellings asked (`{asked}`, a table of one column `asked`
# that `ch_params.bound_rows` binds) beside the namespace's live grant rows, each folded
# onto its person by `_PERSON_OF` (`{folds}`, `_COVERING_FOLDS` read apart) as
# `_PEOPLE_PAGE` folds a row; for each person both name, the spellings asked and the
# person's row as the gate reads it: only a stored row the gate reads (`counts`) covers a
# spelling and sets the answer. A spelling two accounts hold names neither, so it covers
# nothing.
_COVERING = """
SELECT asks, head.1 AS subject,
       if(active_rows > 0, active_role, head.5) AS role,
       if(active_rows > 0, 'active', head.2) AS status,
       head.3 AS granted_at, head.4 AS granted_by
FROM (
    SELECT groupArrayIf(spelling, asking) AS asks,
           argMaxIf(tuple(spelling, status, granted_at, granted_by, role),
                    tuple(granted_at, spelling), counts) AS head,
           countIf(counts AND {live}) AS active_rows,
           argMaxIf(role, {rank}, counts AND {live}) AS active_role
    FROM (
        SELECT g.spelling AS spelling, g.asking AS asking, g.role AS role,
               g.status AS status, g.revoked_at AS revoked_at, g.expires_at AS expires_at,
               g.granted_at AS granted_at, g.granted_by AS granted_by,
               if({has_aliases}, ifNull(nullIf(t.person, ''), lowerUTF8(g.spelling)),
                  lowerUTF8(g.spelling)) AS person,
               NOT g.asking AND NOT ({has_aliases} AND t.stranded = 1) AS counts
        FROM (
            SELECT subject AS spelling, false AS asking, role, status, revoked_at, expires_at,
                   granted_at, granted_by
            FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND {unended}
            UNION ALL
            SELECT asked, true, '', '', NULL, NULL, toDateTime(0), '' FROM ({asked})
        ) AS g
        LEFT JOIN ({folds}) AS t ON t.spelling = lowerUTF8(g.spelling)
        WHERE NOT (g.asking AND {has_aliases} AND t.shared = 1)
    )
    GROUP BY person
    HAVING countIf(asking) > 0 AND countIf(counts) > 0
)
"""
# The spellings ever granted on the namespace and those asked.
_COVERING_FOLDS = _FOLDS.replace(
    "{spellings}", f"({_GRANTED_HERE} OR spelling IN (SELECT lowerUTF8(asked) FROM ({{asked}})))"
)
_COVERING = (
    _COVERING.replace("{live}", LIVE_GRANT)
    .replace("{unended}", UNENDED_GRANT)
    .replace("{rank}", GRANT_RANK_SQL)
    .replace("{has_aliases}", has_aliases_sql("g.spelling"))
)


async def active_on(
    org: str, namespace: str, *, limit: int | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(subject, role) of every active grant on (org, namespace), at most `limit` of
    them (None: no limit)."""
    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT subject, role FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = $2 AND {LIVE_GRANT} LIMIT $3",
            org,
            namespace,
            limit,
        )
    ch = ch or _default_client()
    bound = "" if limit is None else "LIMIT {limit:UInt32}"
    return await ch.query_all(
        f"""
        SELECT subject, role FROM loom.namespace_grants FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND {LIVE_GRANT}
        {bound}
        """,
        params={"org": org, "ns": namespace, "limit": limit},
    )


def held_table(params: dict[str, Any], held: Mapping[str, str]) -> str:
    """`held`, each address a verified alias that ties its person mapped to the person's
    login handle (`server.auth.aliases.alias_holders`), as the table `_PERSON_OF` reads,
    bound in `params`."""
    return ch_params.bound_rows(
        params, "held", ("address", "holder"), ("String", "String"), sorted(held.items())
    )


async def _bound_folds(
    client: _CHClient,
    folds: str,
    read: dict[str, Any],
    held: Mapping[str, str],
    *,
    into: dict[str, Any],
) -> str:
    """The person each spelling `folds` (a `_FOLDS` statement, under its parameters `read`)
    admits folds onto, with `held` its alias holders, read and bound in `into` as the
    table the statement it folds joins (`{folds}`). The read is private work inside a
    request (`ch.uncounted_in_request`), as the account registry's other reads for one
    subject are (`server.auth.aliases._rows`): under ClickHouse-only it takes in every
    account of the org, `loom.namespaces` being sorted by `(org, namespace)`. So the
    request counts the statement it folds, which reads the namespace's grants alone, and
    none of the accounts. A failure still raises."""
    sql = folds.replace("{held}", held_table(read, held))
    with uncounted_in_request():
        rows = await client.query_all(sql, params=read)
    found = [
        (str(r["spelling"]), str(r["person"]), int(r["stranded"]), int(r["shared"]))
        for r in rows
    ]
    return ch_params.bound_rows(into, "folds", _FOLD_COLUMNS, _FOLD_TYPES, found)


async def people_page(
    org: str,
    namespace: str,
    *,
    after: tuple[datetime, str] | None,
    limit: int,
    held: Mapping[str, str],
    ch: _CHClient | None = None,
) -> list[GrantPerson]:
    """At most `limit` people below `after`, ordered by their newest grant.

    Fold all live spellings before the keyset so no page splits a person: a spelling an
    account ties, or an address of `held` (`held_table`), folds into its person. The rows
    the gate reads name the person and set the role and status; a row stored under an
    address beyond ASCII that only a verified alias ties, which the gate reads for nobody,
    is listed in `also`, and a person with no other row is listed by it.
    """
    ch = ch or _default_client()
    at, sub = after if after is not None else (datetime(1970, 1, 1), "")
    if pg.enabled():
        subjects, folds = await _persons(org, [namespace], held)
        rows = await pg.fetch_rows(
            _pg_people("WHERE $6 OR (granted_at, subject) < ($7, $8)")
            + " ORDER BY granted_at DESC, subject DESC LIMIT $9",
            org,
            [namespace],
            subjects,
            *folds,
            after is None,
            pg_grants.utc(at),
            sub,
            int(limit),
        )
        return [GrantPerson.from_row(_with_also(r)) for r in rows]
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "first": after is None,
        # UTC text, read back with toDateTime(…, 'UTC'): the driver binds a datetime
        # in its own zone, and DateTime has no sub-second part.
        "at": to_naive_utc(at).strftime("%Y-%m-%d %H:%M:%S"),
        "sub": sub,
        "lim": int(limit),
    }
    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        read = {"org": org, "ns": namespace}
        folds = await _bound_folds(ch, _PAGE_FOLDS, read, held, into=params)
        rows = await ch.query_all(_PEOPLE_PAGE.replace("{folds}", folds), params=params)
    return [GrantPerson.from_row(r) for r in rows]


async def covering(
    org: str,
    namespace: str,
    spellings: Sequence[str],
    *,
    held: Mapping[str, str],
    ch: _CHClient | None = None,
) -> dict[str, GrantCover]:
    """Each of `spellings` that a live grant row on (org, namespace) the gate reads covers,
    mapped to the person's grant there as those rows set it. A spelling folds onto a person
    as a grant row's subject does in `people_page`: by the account whose handle or verified
    email it is, or the person holding it as an address of `held`, else itself in any case.
    A row stored under an address beyond ASCII that only a verified alias ties covers no
    one, as the gate's grant map holds no such address; a spelling two accounts hold, and
    one no such row covers, are left out. Under ClickHouse-only one decision statement,
    and the fold it joins read apart (`_bound_folds`), each read past a grant another
    replica just wrote, as the caller's next grant write follows the answer; raises when
    the grants or the directory cannot be read."""
    if not spellings:
        return {}
    if pg.enabled():
        return await _pg_covering(org, namespace, spellings, held)
    client = ch or _default_client()
    rows_asked = [(s,) for s in spellings]
    params: dict[str, Any] = {"org": org, "ns": namespace}
    asked = ch_params.bound_rows(params, "asked", ("asked",), ("String",), rows_asked)
    read: dict[str, Any] = {"org": org, "ns": namespace}
    asking = ch_params.bound_rows(read, "asked", ("asked",), ("String",), rows_asked)
    with pg_mirrors.reading(pg_mirrors.orgs([org])), decision_reads(), ch_sequential_reads():
        fold = _COVERING_FOLDS.replace("{asked}", asking)
        folds = await _bound_folds(client, fold, read, held, into=params)
        sql = _COVERING.replace("{asked}", asked).replace("{folds}", folds)
        rows = await client.query_all(sql, params=params)
    return {str(s): GrantCover.from_row(r) for r in rows for s in r["asks"]}


async def _pg_covering(
    org: str, namespace: str, spellings: Sequence[str], held: Mapping[str, str]
) -> dict[str, GrantCover]:
    """`covering` on the Postgres heads, folded by `_pg_people`, a person answered only by
    the rows the gate reads (`gate_reads`). A spelling Postgres cannot store names no row
    there."""
    asked = [s for s in spellings if not pg.unstorable(s)]
    subjects = await _granted_subjects(org, [namespace])
    ties = await _person_of(org, [*subjects, *asked], held)
    wanted = {s: _person(s, ties) for s in asked if not _tie(s, ties).shared}
    rows = await pg.fetch_rows(
        _pg_people("WHERE gate_reads AND person = ANY($6::text[])"),
        org,
        [namespace],
        subjects,
        *_folds(subjects, ties),
        sorted(set(wanted.values())),
    )
    by_person = {str(r["person"]): GrantCover.from_row(r) for r in rows}
    return {s: by_person[p] for s, p in wanted.items() if p in by_person}


# `_PEOPLE_PAGE`'s map of spellings to persons, on the registry's and the links' heads: the
# active verified accounts of `$1` with an email whose handle or email may be one of the
# spellings `$2`, but an account whose handle is `public`: that row is the public principal's.
_PG_PERSON_ROWS = f"""
SELECT n.owner_email, n.contact_email FROM loom.namespaces AS n
WHERE n.org = $1 AND n.active AND n.contact_email <> '' AND {pg_grants.VERIFIED_EMAIL}
  AND lower(n.owner_email) <> '{PUBLIC}'
  AND ({folded_or_wide("n.owner_email", "ANY($2::text[])")}
       OR {folded_or_wide("n.contact_email", "ANY($2::text[])")})
"""


@dataclass(frozen=True, slots=True)
class _Tie:
    """Whom a spelling folds onto, as `_PERSON_OF` answers it: `person`, the least handle
    tying it; `stranded`, whether a verified alias alone ties it at an address beyond
    ASCII, which the gate's grant map does not hold, so the gate reads no row stored under
    it; `shared`, whether two accounts hold it."""

    person: str
    stranded: bool = False
    shared: bool = False


async def _persons(
    org: str, namespaces: list[str], held: Mapping[str, str]
) -> tuple[list[str], tuple[list[str], list[bool]]]:
    """Every subject ever granted on `namespaces`, and `_folds` of them: the person each
    folds into, as `_PEOPLE_PAGE`'s map folds it (its account's or its alias holder's
    handle, or the subject lowered), and whether the gate reads no row under it
    (`_Tie.stranded`)."""
    subjects = await _granted_subjects(org, namespaces)
    return subjects, _folds(subjects, await _person_of(org, subjects, held))


def _folds(subjects: list[str], ties: dict[str, _Tie]) -> tuple[list[str], list[bool]]:
    """`_pg_people`'s `$4` and `$5` for the subjects `$3`: each one's person, and whether the
    gate reads no row under it (`_Tie.stranded`)."""
    return [_person(s, ties) for s in subjects], [_tie(s, ties).stranded for s in subjects]


async def _granted_subjects(org: str, namespaces: list[str]) -> list[str]:
    """Every subject ever granted on `namespaces`, on the grants head."""
    found = await pg.fetch_rows(
        "SELECT DISTINCT subject FROM loom.namespace_grants"
        " WHERE org = $1 AND namespace = ANY($2::text[])",
        org,
        namespaces,
    )
    return [str(r["subject"]) for r in found]


async def _person_of(
    org: str, spellings: Sequence[str], held: Mapping[str, str]
) -> dict[str, _Tie]:
    """Whom each of `spellings` an account ties, or `held` names, folds onto, by the
    spelling lowered, as `_PERSON_OF` folds it: the least lower-cased handle of the accounts
    `_PG_PERSON_ROWS` reads for it, else of the alias holder `held` maps it to, whether only
    `held` ties it at an address beyond ASCII (`_Tie.stranded`), and whether two accounts
    do (an alias has one holder)."""
    lowered = {s.lower() for s in spellings if has_aliases(s)}
    accounts: dict[str, set[str]] = {}
    holders: dict[str, set[str]] = {}
    if lowered:
        # Private work inside a request, as the fold is under ClickHouse-only
        # (`_bound_folds`).
        with uncounted_in_request():
            found = await pg.fetch_rows(_PG_PERSON_ROWS, org, sorted(lowered))
        # The person keys are lowered as ClickHouse's lowerUTF8 lowers them, so each row is
        # lowered here: the SQL fold matches ASCII letters alone (`folded_or_wide`).
        for r in found:
            handle = str(r["owner_email"]).lower()
            for spelling in {handle, str(r["contact_email"]).lower()} & lowered:
                accounts.setdefault(spelling, set()).add(handle)
    for address, holder in held.items():
        if (spelling := address.lower()) in lowered:
            holders.setdefault(spelling, set()).add(holder.lower())
    ties: dict[str, _Tie] = {}
    for spelling in accounts.keys() | holders.keys():
        # An account comes first: an alias holder names the person only where none does.
        handles = accounts.get(spelling) or holders[spelling]
        stranded = spelling not in accounts and not spelling.isascii()
        shared = len(accounts.get(spelling, ())) > 1
        ties[spelling] = _Tie(min(handles), stranded, shared)
    return ties


def _tie(spelling: str, ties: dict[str, _Tie]) -> _Tie:
    """Whom `spelling` folds onto: its entry of `ties`, or itself lowered."""
    lowered = spelling.lower()
    return (ties.get(lowered) or _Tie(lowered)) if has_aliases(spelling) else _Tie(lowered)


def _person(spelling: str, ties: dict[str, _Tie]) -> str:
    """The person `spelling` folds into: the handle of its account or of the person holding
    it as a verified alias, or the spelling lowered."""
    return _tie(spelling, ties).person


def _pg_people(having: str) -> str:
    """`_PEOPLE_PAGE`'s fold on the Postgres head, `having` filtering the folded people:
    the live rows of `$2`'s namespaces in `$1`, each subject of `$3` folded into the person
    `$4` pairs it with, which each folded row names (`person`); `$5` marks a subject whose
    rows the gate does not read (`_Tie.stranded`). The rows the gate reads name the person
    and set the role, status and field classes, the others too for a person with none of
    those (`counts`); `gate_reads` says whether the person has one."""
    head = "ORDER BY gate DESC, granted_at DESC, subject DESC"
    newest = "ORDER BY granted_at DESC, subject DESC"
    asked = f"ORDER BY {pg_grants.rank_sql('asked')} DESC, granted_at DESC, subject DESC"
    active = f"ORDER BY {pg_grants.RANK} DESC, granted_at DESC, subject DESC"
    return f"""
WITH g AS (
    SELECT g.subject, g.role, g.status, g.pending_role, g.pending_since, g.granted_at,
           g.granted_by, g.field_classes, g.expires_at, g.reason, {LIVE_GRANT} AS live,
           CASE WHEN g.status = 'pending' THEN g.role ELSE g.pending_role END AS asked,
           CASE WHEN g.status = 'pending' THEN coalesce(g.pending_since, g.granted_at)
                ELSE g.pending_since END AS asked_at,
           coalesce(t.person, lower(g.subject)) AS person,
           NOT coalesce(t.stranded, false) AS gate
    FROM loom.namespace_grants AS g
    LEFT JOIN unnest($3::text[], $4::text[], $5::boolean[]) AS t(subject, person, stranded)
        ON t.subject = g.subject
    WHERE g.org = $1 AND g.namespace = ANY($2::text[]) AND {unended_grant("g")}
), c AS (
    SELECT *, gate OR NOT bool_or(gate) OVER (PARTITION BY person) AS counts FROM g
), folded AS (
    SELECT person, (array_agg(subject {head}))[1] AS subject,
           (array_agg(role {head}))[1] AS head_role,
           (array_agg(status {head}))[1] AS head_status,
           (array_agg(pending_role {head}))[1] AS head_pending_role,
           (array_agg(pending_since {head}))[1] AS head_pending_since,
           (array_agg(granted_at {head}))[1] AS granted_at,
           (array_agg(granted_by {head}))[1] AS granted_by,
           (array_agg(expires_at {head}))[1] AS head_expires_at,
           (array_agg(reason {head}))[1] AS head_reason,
           bool_or(gate) AS gate_reads,
           count(*) FILTER (WHERE live AND counts) AS active_rows,
           (array_agg(role ORDER BY {pg_grants.RANK} DESC) FILTER (WHERE live AND counts))[1]
               AS active_role,
           -- The expiry and reason of the newest row at that role.
           (array_agg(expires_at {active}) FILTER (WHERE live AND counts))[1]
               AS active_expires_at,
           (array_agg(reason {active}) FILTER (WHERE live AND counts))[1] AS active_reason,
           (array_agg(asked {asked}) FILTER (WHERE asked IS NOT NULL AND counts))[1] AS asked,
           (array_agg(asked_at {asked}) FILTER (WHERE asked IS NOT NULL AND counts))[1]
               AS asked_at,
           array_agg(subject {newest}) AS spellings
    FROM c
    GROUP BY person
), classes AS (
    SELECT person, array_agg(DISTINCT fc ORDER BY fc) AS field_classes
    FROM c, unnest(c.field_classes) AS fc
    WHERE live AND counts
    GROUP BY person
)
SELECT person, subject, granted_at, granted_by, spellings, gate_reads,
       CASE WHEN active_rows > 0 THEN active_role ELSE head_role END AS role,
       CASE WHEN active_rows > 0 THEN 'active' ELSE head_status END AS status,
       CASE WHEN active_rows > 0 THEN asked ELSE head_pending_role END AS pending_role,
       CASE WHEN active_rows > 0 THEN asked_at ELSE head_pending_since END AS pending_since,
       CASE WHEN active_rows > 0 THEN active_expires_at ELSE head_expires_at END AS expires_at,
       CASE WHEN active_rows > 0 THEN active_reason ELSE head_reason END AS reason,
       coalesce(classes.field_classes, '{{}}') AS field_classes
FROM folded LEFT JOIN classes USING (person)
{having}"""


def _with_also(row: dict[str, Any]) -> dict[str, Any]:
    """A folded person with `also`, its other spellings, newest first."""
    head = str(row["subject"]).lower()
    return {**row, "also": [s for s in row["spellings"] if str(s).lower() != head]}


# Grants that open a collection to more people than they name: the org (`everyone`, `*`),
# every caller (`public`), a group, and an agent (every end user signed in under it). With
# service accounts and operators (`platform:`, no member of the org), they are the subjects
# that are not one of the org's people; `user:<id>` is an end user, so a person.
_SHARED_WIDER = (
    f"lowerUTF8(subject) IN ('{EVERYONE}', '{PUBLIC}', '*') "
    f"OR startsWith(lowerUTF8(subject), '{GROUP}') "
    f"OR startsWith(lowerUTF8(subject), '{AGENT}')"
)
_NOT_A_PERSON = (
    f"{_SHARED_WIDER} OR startsWith(lowerUTF8(subject), '{SERVICE_ACCOUNT}') "
    f"OR startsWith(lowerUTF8(subject), '{PLATFORM}')"
)
# The same on the Postgres head: the prefixes are ASCII, so lower() folds them alike.
_PG_SHARED_WIDER = (
    f"lower(subject) IN ('{EVERYONE}', '{PUBLIC}', '*') "
    f"OR starts_with(lower(subject), '{GROUP}') "
    f"OR starts_with(lower(subject), '{AGENT}')"
)
_PG_NOT_A_PERSON = (
    f"{_PG_SHARED_WIDER} OR starts_with(lower(subject), '{SERVICE_ACCOUNT}') "
    f"OR starts_with(lower(subject), '{PLATFORM}')"
)


# `_PEOPLE_PAGE` over a collection's lineage (it and its ancestors), and its fold: a
# parent's grant reaches every child, so one person's grants anywhere on it fold into one
# row.
_LINEAGE_PEOPLE = _PEOPLE_PAGE.replace(
    "namespace = {ns:String}", "namespace IN {lineage:Array(String)}"
)
_LINEAGE_FOLDS = _PAGE_FOLDS.replace(
    "namespace = {ns:String}", "namespace IN {lineage:Array(String)}"
)


async def member_count(
    org: str, lineage: list[str], *, held: Mapping[str, str], ch: _CHClient | None = None
) -> tuple[int, int]:
    """Returns `(people, shared)`. `people` is the people holding an active grant on any
    namespace of `lineage` (a namespace and, for a collection, its ancestors), folded as
    `people_page` folds them with `held`, less service accounts and operators; `shared` is
    the active grants to everyone, a group or an agent, whose members are not listed. A
    pending request alone is not counted."""
    ch = ch or _default_client()
    if pg.enabled():
        subjects, folds = await _persons(org, lineage, held)
        found = await pg.fetch_rows(
            f"SELECT count(*) FILTER (WHERE status = 'active' AND NOT ({_PG_NOT_A_PERSON}))"
            f" AS people, count(*) FILTER (WHERE status = 'active' AND ({_PG_SHARED_WIDER}))"
            f" AS shared FROM ({_pg_people('')}) AS people",
            org,
            lineage,
            subjects,
            *folds,
        )
        return (int(found[0]["people"]), int(found[0]["shared"])) if found else (0, 0)
    # The whole folded set: no keyset (`first`), no limit.
    params: dict[str, Any] = {
        "org": org,
        "lineage": lineage,
        "first": True,
        "at": "1970-01-01 00:00:00",
        "sub": "",
        "lim": 2**32 - 1,
    }
    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        read = {"org": org, "lineage": lineage}
        folds = await _bound_folds(ch, _LINEAGE_FOLDS, read, held, into=params)
        folded = _LINEAGE_PEOPLE.replace("{folds}", folds)
        row = await ch.query_one(
            f"SELECT countIf(status = 'active' AND NOT ({_NOT_A_PERSON})) AS people, "
            f"countIf(status = 'active' AND ({_SHARED_WIDER})) AS shared "
            f"FROM ({folded})",
            params=params,
        )
    return (int(row["people"]), int(row["shared"])) if row else (0, 0)


async def reader_counts(
    org: str, namespaces: list[str], *, public: bool, ch: _CHClient | None = None
) -> dict[str, int]:
    """For each of `namespaces` that holds one, its live, active grants whose subject is not
    a service account or an operator: a person, everyone, a group or an agent, and the
    public when `public` holds, which the caller sets from the org's public grants switch.
    A namespace with none has no entry. With `public`, the sum over a lineage is zero
    exactly when `member_count` answers (0, 0). One statement for the names one parameter
    carries (`ch_params`), and one more for each further such list."""
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT namespace, count(*) AS readers FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = ANY($2::text[]) AND {LIVE_GRANT}"
            " AND NOT starts_with(lower(subject), $3) AND NOT starts_with(lower(subject), $4)"
            " AND ($5::boolean OR lower(subject) <> $6) GROUP BY namespace",
            org,
            namespaces,
            SERVICE_ACCOUNT,
            PLATFORM,
            public,
            PUBLIC,
        )
        return {str(r["namespace"]): int(r["readers"]) for r in found}
    client = ch or _default_client()
    counts: dict[str, int] = {}
    for names in ch_params.chunks(namespaces):
        rows = await client.query_all(
            "SELECT namespace, count() AS readers FROM loom.namespace_grants FINAL "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)} "
            f"AND {LIVE_GRANT} AND NOT startsWith(lowerUTF8(subject), {{sa:String}}) "
            "AND NOT startsWith(lowerUTF8(subject), {platform:String}) "
            "AND ({public:Bool} OR lowerUTF8(subject) != {pub:String}) "
            "GROUP BY namespace",
            params={
                "org": org,
                "names": names,
                "sa": SERVICE_ACCOUNT,
                "platform": PLATFORM,
                "public": public,
                "pub": PUBLIC,
            },
        )
        counts.update((str(r["namespace"]), int(r["readers"])) for r in rows)
    return counts


async def find_active_grant(
    org: str,
    namespace: str,
    subject: str,
    *,
    ch: _CHClient | None = None,
) -> GrantState | None:
    """Look up the current ACTIVE grant for (org, ns, subject), if any.
    Pending grants are intentionally excluded — they don't authorize
    action yet."""
    if pg.enabled():
        return await _pg_state(org, namespace, subject, LIVE_GRANT)
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT role, granted_by, status, pending_role, pending_since, field_classes,
               expires_at, reason
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND subject = {sub:String} AND {live}
        LIMIT 1
        """.replace("{live}", LIVE_GRANT),
        params={"org": org, "ns": namespace, "sub": subject},
    )
    return None if row is None else GrantState.from_row(row)


async def granted_spelling(org: str, subject: str, *, ch: _CHClient | None = None) -> str | None:
    """The subject, as stored, of a live grant in `org` that matches `subject` in any
    case; None when there is none. Read past a grant another replica just wrote."""
    from server.core.ch import own_write_reads

    if pg.enabled():
        # Lowered as ClickHouse's lower() lowers it, ASCII letters alone.
        found = await pg.fetch_rows(
            "SELECT subject FROM loom.namespace_grants WHERE org = $1"
            f' AND lower(subject) = lower($2::text COLLATE "C") AND {LIVE_GRANT}'
            " ORDER BY subject LIMIT 1",
            org,
            subject,
        )
        return str(found[0]["subject"]) if found else None

    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            """
            SELECT subject FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND lower(subject) = lower({sub:String}) AND {live}
            ORDER BY subject
            LIMIT 1
            """.replace("{live}", LIVE_GRANT),
            params={"org": org, "sub": subject},
        )
    return None if row is None else str(row["subject"])


# `grant_spellings_in_org` on the grants' head: per spelling, one probe of the subject index.
_PG_GRANT_SPELLINGS = (
    f"SELECT DISTINCT subject FROM {pg_grants.person_grants('subject', 'revoked_at IS NULL')}"
    " AS g ORDER BY subject"
)


async def grant_spellings_in_org(
    org: str, subjects: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """Each subject, as stored, of an unrevoked grant on any namespace of `org` that matches
    one of `subjects` in any case, ASCII letters folded as the grant reads fold them, in
    order: what a revocation of a person's grants rewrites (`live_rows_of` matches one
    exactly). Read past a grant another replica just wrote."""
    from server.core.ascii_case import ascii_lower
    from server.core.ch import own_write_reads

    wanted = sorted({ascii_lower(s) for s in subjects})
    if not wanted:
        return []
    if pg.enabled():
        rows = await pg.fetch_rows(_PG_GRANT_SPELLINGS, org, wanted)
    else:
        with own_write_reads(), decision_reads():
            rows = await (ch or _default_client()).query_all(
                """
                SELECT DISTINCT subject FROM loom.namespace_grants FINAL
                WHERE org = {org:String} AND lower(subject) IN {subs:Array(String)}
                  AND revoked_at IS NULL
                ORDER BY subject
                """,
                params={"org": org, "subs": wanted},
            )
    return [str(r["subject"]) for r in rows]


async def live_rows_of(
    org: str, subject: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every live row naming `subject` in `org`, whole, for a rewrite."""
    from server.core.ch import own_write_reads

    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT * FROM loom.namespace_grants"
            " WHERE org = $1 AND subject = $2 AND revoked_at IS NULL",
            org,
            subject,
        )

    ch = ch or _default_client()
    with own_write_reads():
        return await ch.query_all(
            """
            SELECT * FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND subject = {sub:String} AND revoked_at IS NULL
            """,
            params={"org": org, "sub": subject},
        )


async def newest_row(
    org: str, namespace: str, subject: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The newest row of one grant, whole, for a rewrite under its claim."""
    from server.core.ch import own_write_reads

    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT * FROM loom.namespace_grants"
            " WHERE org = $1 AND namespace = $2 AND subject = $3",
            org,
            namespace,
            subject,
        )
        return found[0] if found else None

    ch = ch or _default_client()
    with own_write_reads():
        return await ch.query_one(
            """
            SELECT * FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND subject = {sub:String}
            """,
            params={"org": org, "ns": namespace, "sub": subject},
        )


async def rows_granted_by(
    org: str, granter: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every newest row `granter` issued in `org`, whole, for a rewrite."""
    from server.core.ch import own_write_reads

    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT * FROM loom.namespace_grants WHERE org = $1 AND granted_by = $2",
            org,
            granter,
        )

    ch = ch or _default_client()
    with own_write_reads():
        return await ch.query_all(
            """
            SELECT * FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND granted_by = {by:String}
            """,
            params={"org": org, "by": granter},
        )


_PLATFORM_COLUMNS = "namespace, subject, role, granted_by, granted_at, expires_at, reason"


async def live_platform_grants(
    org: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live platform grants of `org`, soonest expiry first, at most `limit` rows: those
    to `platform:` in any case, as the gate reads a subject (`principals.is_platform`)."""
    from server.core.ch import own_write_reads

    if pg.enabled():
        return await pg.fetch_rows(
            f"SELECT {_PLATFORM_COLUMNS} FROM loom.namespace_grants"
            f" WHERE org = $1 AND starts_with(lower(subject), 'platform:') AND {LIVE_GRANT}"
            " ORDER BY expires_at, namespace, subject LIMIT $2",
            org,
            limit,
        )

    ch = ch or _default_client()
    with own_write_reads():  # an admin lists right after granting, on any replica
        return await ch.query_all(
            f"""
            SELECT {_PLATFORM_COLUMNS} FROM loom.namespace_grants FINAL
            WHERE org = {{org:String}} AND startsWith(lowerUTF8(subject), 'platform:')
              AND {LIVE_GRANT}
            ORDER BY expires_at, namespace, subject
            LIMIT {{limit:UInt32}}
            """,
            params={"org": org, "limit": limit},
        )


async def find_any_grant(
    org: str,
    namespace: str,
    subject: str,
    *,
    ch: _CHClient | None = None,
) -> GrantState | None:
    """Look up ANY unended grant — active OR pending. Used by the
    join handler to detect already-requested-but-not-yet-approved
    self-joins so they aren't duplicated."""
    if pg.enabled():
        return await _pg_state(org, namespace, subject, UNENDED_GRANT)
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT role, granted_by, status, pending_role, pending_since, field_classes,
               expires_at, reason
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND subject = {sub:String} AND {unended}
        LIMIT 1
        """.replace("{unended}", UNENDED_GRANT),
        params={"org": org, "ns": namespace, "sub": subject},
    )
    return None if row is None else GrantState.from_row(row)


async def _pg_state(org: str, namespace: str, subject: str, where: str) -> GrantState | None:
    found = await pg.fetch_rows(
        "SELECT role, granted_by, status, pending_role, pending_since, field_classes,"
        " expires_at, reason"
        " FROM loom.namespace_grants WHERE org = $1 AND namespace = $2 AND subject = $3"
        f" AND {where}",
        org,
        namespace,
        subject,
    )
    return GrantState.from_row(found[0]) if found else None


async def stored_spellings(
    org: str,
    namespace: str,
    spellings: list[str],
    *,
    rows: Literal["live", "active", "all"] = "live",
    ch: _CHClient | None = None,
) -> list[str]:
    """The subjects the rows on (org, namespace) are stored under that match one of
    `spellings` in any case, as the gate matches them. `rows`: "live" reads the
    rows not ended (a pending request too, as `find_any_grant` reads them),
    "active" the ones that admit, "all" every row ever written."""
    if not spellings:
        return []
    if pg.enabled():
        kept = {"live": f"AND {UNENDED_GRANT}", "active": f"AND {LIVE_GRANT}", "all": ""}[rows]
        # Both sides lowered as ClickHouse lowers them, ASCII letters alone.
        found = await pg.fetch_rows(
            "SELECT DISTINCT subject FROM loom.namespace_grants WHERE org = $1"
            " AND namespace = $2"
            ' AND lower(subject) = ANY(SELECT lower(s COLLATE "C") FROM unnest($3::text[]) AS s)'
            f" {kept} ORDER BY subject LIMIT 64",
            org,
            namespace,
            sorted(set(spellings)),
        )
        return [str(r["subject"]) for r in found]
    ch = ch or _default_client()
    live_only = {"live": f"AND {UNENDED_GRANT}", "active": f"AND {LIVE_GRANT}", "all": ""}[rows]
    found = await ch.query_all(
        f"""
        SELECT DISTINCT subject FROM loom.namespace_grants FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          -- both sides lowered by ClickHouse, as the grant map lowers them
          AND has(arrayMap(s -> lower(s), {{subs:Array(String)}}), lower(subject))
          {live_only}
        ORDER BY subject
        LIMIT 64
        """,
        params={"org": org, "ns": namespace, "subs": sorted(set(spellings))},
    )
    return [str(r["subject"]) for r in found]


async def held_by_others(
    org: str, namespaces: list[str], subjects: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Those of `namespaces` on which a subject other than `subjects` (one person's
    spellings) holds a live grant, any role, in one read."""
    if not namespaces:
        return set()
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT DISTINCT namespace FROM loom.namespace_grants"
            " WHERE org = $1 AND namespace = ANY($2::text[])"
            f" AND NOT (lower(subject) = ANY($3::text[])) AND {LIVE_GRANT}",
            org,
            pg.storable(namespaces),
            _excluded(subjects),
        )
        return {str(r["namespace"]) for r in found}
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT DISTINCT namespace FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace IN {ns:Array(String)}
          AND lower(subject) NOT IN {subs:Array(String)} AND {live}
        """.replace("{live}", LIVE_GRANT),
        params={"org": org, "ns": namespaces, "subs": [s.lower() for s in subjects]},
    )
    return {str(r["namespace"]) for r in rows}


async def count_active_admins(
    org: str, namespace: str, *, lasting: bool = False, ch: _CHClient | None = None
) -> int:
    """Live admin grants on (org, namespace); with `lasting`, only those with no expiry. A
    pending admin request is not an admin: it neither keeps a namespace owned nor blocks
    an operator adopting an orphaned one."""
    admins = f"role = 'admin' AND {LIVE_GRANT}" + (" AND expires_at IS NULL" if lasting else "")
    if pg.enabled():
        return await pg_grants.count(f"org = $1 AND namespace = $2 AND {admins}", org, namespace)
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND {admins}
        """.replace("{admins}", admins),
        params={"org": org, "ns": namespace},
    )
    return int((row or {}).get("n") or 0)


async def active_admin_subjects(
    org: str,
    namespace: str,
    *,
    excluding: Sequence[str] = (),
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The subjects of at most `limit` live admin grants on (org, namespace), in name
    order, without those of the subjects in `excluding`, compared whatever their case,
    and without a service account's (`sa:`), which publishes nothing that needs a person.
    A pending admin request is not an admin."""
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT subject FROM loom.namespace_grants WHERE org = $1 AND namespace = $2"
            f" AND role = 'admin' AND {LIVE_GRANT} AND NOT starts_with(lower(subject), 'sa:')"
            " AND NOT (lower(subject) = ANY($3::text[])) ORDER BY subject LIMIT $4",
            org,
            namespace,
            _excluded(excluding),
            limit,
        )
        return [str(r["subject"]) for r in found]
    ch = ch or _default_client()
    live = LIVE_GRANT + " AND NOT startsWith(lower(subject), 'sa:')"
    params: dict[str, Any] = {"org": org, "ns": namespace, "n": limit}
    if excluding:
        live += " AND lower(subject) NOT IN {subs:Array(String)}"
        params["subs"] = [s.lower() for s in excluding]
    rows = await ch.query_all(
        """
        SELECT subject FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND role = 'admin' AND {live}
        ORDER BY subject
        LIMIT {n:UInt32}
        """.replace("{live}", live),
        params=params,
    )
    return [str(r["subject"]) for r in rows]


def _excluded(subjects: Sequence[str]) -> list[str]:
    """Spellings to leave out, lowered, without one Postgres cannot store: no row holds it,
    so it leaves out nothing, and the read would match none with it bound."""
    return [s.lower() for s in pg.storable(subjects)]


# `ranked_live_grants` on the grants' head (`pg_grants.person_grants`).
_PG_RANKED = f"""
    SELECT namespace, role
    FROM {pg_grants.person_grants("namespace, role, granted_at", LIVE_GRANT)} AS g
    ORDER BY {pg_grants.RANK} DESC, granted_at DESC LIMIT $3
"""


async def ranked_live_grants(
    org: str, subjects: list[str], *, limit: int = 200, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`subjects`' live grants in `org` (namespace, role), highest role
    first, then the most recent. A subject matches whatever its case, as
    at the gate (`authz.grant_role_for`)."""
    if pg.enabled():
        return await pg.fetch_rows(_PG_RANKED, org, [s.lower() for s in subjects], int(limit))
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT namespace, role
        FROM (SELECT * FROM loom.namespace_grants FINAL) AS g
        WHERE g.org = {org:String}
          AND lower(g.subject) IN {subs:Array(String)}
          AND {live}
        ORDER BY {rank} DESC, g.granted_at DESC
        LIMIT {lim:UInt32}
        """.replace("{live}", LIVE_GRANT).replace("{rank}", GRANT_RANK_SQL),
        params={"org": org, "subs": [s.lower() for s in subjects], "lim": int(limit)},
    )
    return list(rows or [])


async def org_people_among(
    org: str, candidates: Sequence[str], *, ch: _CHClient | None = None
) -> tuple[int, frozenset[str]]:
    """How many people hold a live grant in `org`, each spelling lower-cased (no group,
    agent, service account, operator, `everyone` or `public`), and which of `candidates`,
    lower-cased, are among them: what a grant to `everyone` admits, read without listing
    the org's people. Read past every write a replica acknowledged."""
    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT count(*) AS people,"
            " coalesce(array_agg(subject) FILTER (WHERE subject = ANY($2::text[])), '{}') AS among"
            " FROM (SELECT DISTINCT lower(subject) AS subject FROM loom.namespace_grants"
            f" WHERE org = $1 AND {LIVE_GRANT} AND NOT ({_PG_NOT_A_PERSON})) AS people",
            org,
            list(candidates),
        )
    else:
        with ch_sequential_reads():
            rows = await (ch or _default_client()).query_all(
                "SELECT count() AS people,"
                " groupArrayIf(subject, has({among:Array(String)}, subject)) AS among"
                " FROM (SELECT DISTINCT lowerUTF8(subject) AS subject"
                " FROM loom.namespace_grants FINAL"
                f" WHERE org = {{org:String}} AND {LIVE_GRANT} AND NOT ({_NOT_A_PERSON}))",
                params={"org": org, "among": list(candidates)},
            )
    if not rows:
        return 0, frozenset()
    return int(rows[0]["people"]), frozenset(str(s) for s in rows[0]["among"] or ())


async def lineage_grants(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str, int]]:
    """Each live grant on `namespaces` (a collection's lineage) as (namespace, subject,
    rank), read past every write a replica acknowledged."""
    if not namespaces:
        return []
    if pg.enabled():
        rows = await pg.fetch_rows(
            f"SELECT namespace, subject, {pg_grants.RANK} AS rank FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = ANY($2::text[]) AND {LIVE_GRANT}",
            org,
            namespaces,
        )
    else:
        with ch_sequential_reads():
            rows = await (ch or _default_client()).query_all(
                f"SELECT namespace, subject, {GRANT_RANK_SQL} AS rank"
                " FROM loom.namespace_grants FINAL"
                " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
                f" AND {LIVE_GRANT}",
                params={"org": org, "nss": namespaces},
            )
    return [(str(r["namespace"]), str(r["subject"]), int(r["rank"])) for r in rows]

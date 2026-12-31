"""Repository for loom.namespaces, the namespace directory.

ReplacingMergeTree(updated_at) keyed on (org, namespace): a writer that re-inserts a row
must carry every column forward, so the rewrite paths read the whole row here first.

Under the Postgres authority each read here that names the registry alone reads its
Postgres head (`server.core.pg_registry`), which answers for every write committed;
`login_emails` reads it beside the links' head (`loom.sso_links`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from server.core import pg, pg_grants, pg_registry
from server.core.ascii_case import ascii_lower
from server.core.ch import (
    decision_reads,
    decision_settings,
    own_write_reads,
    uncounted_in_request,
)
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.per_item_scope import LIMIT_NAMES
from server.core.pg_registry import each_spelling, equals, exactly, folded
from server.core.repo_base import _CHClient, _default_client

# The namespace switches a capture reads: nullable Bool columns, NULL when never set.
SwitchColumn = Literal["user_corrections", "link_suggestions"]
# The head's active row of (org, namespace).
_ACTIVE = "org = $1 AND namespace = $2 AND active"


async def fetch_row(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The directory row of (org, namespace), every column, active or soft-deleted; None when
    the name was never registered."""
    if pg.enabled():
        return await pg_registry.row(org, namespace)
    ch = ch or _default_client()
    # A decision statement: whether the name is registered, and to whom, decides a claim.
    with decision_reads():
        row = await ch.query_one(
            """
            SELECT * FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    return dict(row) if row else None


async def holds_account(org: str, subject: str, *, ch: _CHClient | None = None) -> bool:
    """Whether `subject` owns an active namespace of `org`: an account a sign-in signs in
    as (`login._identity_from_rows`)."""
    if pg.enabled():
        return await pg_registry.matches(
            f"org = $1 AND {exactly('owner_email', '$2')} AND active", org, subject
        )
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS accounts FROM loom.namespaces FINAL
        WHERE org = {org:String} AND owner_email = {sub:String} AND active = 1
        """,
        params={"org": org, "sub": subject},
    )
    return bool(row and int(row.get("accounts") or 0))


async def classifications(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The classification of each of `namespaces` that has a directory row."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace", "classification"),
            "org = $1 AND namespace = ANY($2::text[])",
            org,
            list(namespaces),
        )
        return {str(r["namespace"]): str(r["classification"]) for r in rows}
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT namespace, toString(classification) AS classification
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace IN {ns:Array(String)}
        LIMIT {n:UInt32}
        """,
        params={"org": org, "ns": list(namespaces), "n": len(namespaces)},
    )
    return {str(r["namespace"]): str(r["classification"]) for r in rows}


async def owners(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The `owner_email` of each of `namespaces` that has a directory row."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace", "owner_email"),
            "org = $1 AND namespace = ANY($2::text[])",
            org,
            list(namespaces),
        )
    else:
        rows = await (ch or _default_client()).query_all(
            """
            SELECT namespace, owner_email FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace IN {ns:Array(String)}
            LIMIT {n:UInt32}
            """,
            params={"org": org, "ns": list(namespaces), "n": len(namespaces)},
        )
    return {str(r["namespace"]): str(r["owner_email"] or "") for r in rows}


LIFECYCLE_COLUMNS = (
    "namespace",
    "archived_on",
    "preferred_namespaces",
    "archived_down_rank_factor",
)


async def directory_columns(
    org: str,
    namespaces: Sequence[str],
    columns: Sequence[str],
    *,
    settings: dict[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """{namespace: its `columns`} of each of `namespaces` that has a directory row, from the
    registry's head under the Postgres authority. `columns` includes `namespace`;
    `settings` go with the ClickHouse read."""
    names = sorted(set(namespaces))
    if not names:
        return {}
    if pg.enabled():
        rows = await pg_registry.select(
            columns, "org = $1 AND namespace = ANY($2::text[])", org, names
        )
    else:
        rows = await (ch or _default_client()).query_all(
            f"SELECT {', '.join(columns)} FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace IN {ns:Array(String)} LIMIT {n:UInt32}",
            params={"org": org, "ns": names, "n": len(names)},
            settings=settings,
        )
    return {str(r["namespace"]): dict(r) for r in rows}


async def mining_uploads(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """(org, namespace) of every active namespace whose uploads are mined
    (`mine_uploads`), in order: a scan of the registry, which holds a row a namespace, a
    page at a time in Postgres."""
    if pg.enabled():
        rows = [r async for r in pg_registry.walk((), "mine_uploads AND active")]
    else:
        rows = await (ch or _default_client()).query_all(
            "SELECT org, namespace FROM loom.namespaces FINAL "
            "WHERE mine_uploads AND active ORDER BY org, namespace"
        )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def lifecycle_rows(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """{namespace: its archive date, replacements and down-rank factor} of each of
    `namespaces` that has a directory row."""
    return await directory_columns(org, namespaces, LIFECYCLE_COLUMNS, ch=ch)


async def opt_out_lists(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """{namespace: its stored attribution opt-out list} of each of `namespaces` that has a
    directory row."""
    rows = await directory_columns(org, namespaces, ("namespace", "attribution_opt_out"), ch=ch)
    return {ns: str(r["attribution_opt_out"] or "") for ns, r in rows.items()}


async def person_grouping(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """{namespace: its stored person-grouping policy} of each of `namespaces` that has a
    directory row, read from a replica that has every change of it. Its answer decides
    whether a read is refused."""
    rows = await directory_columns(
        org,
        namespaces,
        ("namespace", "facet_person_grouping"),
        settings={"select_sequential_consistency": 1, **decision_settings()},
        ch=ch,
    )
    return {ns: str(r["facet_person_grouping"]) for ns, r in rows.items()}


async def answer_defaults(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """{namespace: its stored default answer set} of each of `namespaces` that has a
    directory row."""
    columns = ("namespace", "assistant_default_namespaces")
    rows = await directory_columns(org, namespaces, columns, ch=ch)
    return {ns: list(r["assistant_default_namespaces"] or []) for ns, r in rows.items()}


async def per_item_limits(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, str]]:
    """{namespace: {limit name: its stored value}} of the per-item limits (`LIMIT_NAMES`)
    of each of `namespaces` that has a directory row, read from a replica that has every
    change of it. Its answer decides whether a read serves per-item content."""
    rows = await directory_columns(
        org,
        namespaces,
        ("namespace", *LIMIT_NAMES),
        settings={"select_sequential_consistency": 1, **decision_settings()},
        ch=ch,
    )
    return {ns: {name: str(r[name] or "") for name in LIMIT_NAMES} for ns, r in rows.items()}


async def unclaimed_rows(
    namespace: str, unclaimed_sql: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(org, namespace, password_hash) of the active accounts named `namespace`
    that `unclaimed_sql` (`claim_codes.UNCLAIMED_SQL`, constants only) matches,
    in every org."""
    ch = ch or _default_client()
    return await ch.query_all(
        """
        SELECT org, namespace, password_hash FROM loom.namespaces FINAL
        WHERE namespace = {ns:String} AND active = 1 AND {unclaimed}
        ORDER BY org
        """.replace("{unclaimed}", unclaimed_sql),
        params={"ns": namespace},
    )


def claimed_row(
    row: dict[str, Any], password_hash: str, tag: str, description: str, now: datetime
) -> dict[str, Any]:
    """`row` as a claim leaves it, every other column carried forward: the
    claimer's password, the claim's tag, and `description` in place of the
    sign-up's default."""
    return {
        **row,
        "password_hash": password_hash,
        "tags": [*row["tags"], tag],
        "description": description,
        "updated_at": max(now, row["updated_at"]),
    }


async def is_active(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Is (org, namespace) a registered, active namespace? A soft-deleted one is not."""
    if pg.enabled():
        return await pg_registry.matches(_ACTIVE, org, namespace)
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT 1 AS one FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND active
        LIMIT 1
        """,
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def active_kind(org: str, namespace: str, *, ch: _CHClient | None = None) -> str | None:
    """The kind of (org, namespace) when it is registered and active (`memory` for a row
    whose kind is empty); None otherwise. Read past a namespace another replica just registered."""
    if pg.enabled():
        rows = await pg_registry.select(("kind",), _ACTIVE, org, namespace)
        return str(rows[0]["kind"] or "memory") if rows else None
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            """
            SELECT kind FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND active
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    return None if row is None else str(row["kind"] or "memory")


async def account_handle(org: str, subject: str, *, ch: _CHClient | None = None) -> str | None:
    """The owner, as stored, of an active row of `org` owned under `subject` in any case
    (an account's own row, or a namespace registered for that owner); None when none is.
    Read past a row another replica just made."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("owner_email",),
            f"org = $1 AND active AND {equals(folded('owner_email'), folded('$2::text'))}",
            org,
            subject,
            order=("owner_email",),
            limit=1,
        )
        return str(rows[0]["owner_email"]) if rows else None
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            """
            SELECT owner_email FROM loom.namespaces FINAL
            WHERE org = {org:String} AND active AND lower(owner_email) = lower({sub:String})
            ORDER BY owner_email
            LIMIT 1
            """,
            params={"org": org, "sub": subject},
        )
    return None if row is None else str(row["owner_email"])


async def owned_by(
    org: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """(namespace, owner) of every row of `org`, in any state, owned under one of `owners`
    exactly as stored, in namespace order: what a person's removal erases is read from it.
    Read past a row another replica just wrote."""
    wanted = sorted(set(owners))
    if not wanted:
        return []
    if pg.enabled():
        # ASCII letters folded on both sides, as `folded` folds the column the owner index
        # keys; then matched exactly below.
        folded_owners = pg.storable(sorted({ascii_lower(o) for o in wanted}))
        rows = await pg.fetch_rows(_PG_OWNED_BY, org, folded_owners)
    else:
        with own_write_reads(), decision_reads():
            rows = await (ch or _default_client()).query_all(
                """
                SELECT namespace, owner_email FROM loom.namespaces FINAL
                WHERE org = {org:String} AND owner_email IN {owners:Array(String)}
                ORDER BY namespace
                """,
                params={"org": org, "owners": wanted},
            )
    return [
        (str(r["namespace"]), str(r["owner_email"])) for r in rows if r["owner_email"] in wanted
    ]


# `owned_by` on the registry's head: per folded owner (`each_spelling`), one probe of the
# folded owner index.
_PG_OWNED_BY = f"""
SELECT n.namespace, n.owner_email
FROM {each_spelling("$2::text[]")} AS s
CROSS JOIN LATERAL (
    SELECT n.namespace, n.owner_email FROM loom.namespaces AS n
    WHERE n.org = $1 AND {equals(folded("n.owner_email"), "s.spelling")}
    OFFSET 0
) AS n
ORDER BY n.namespace
"""


async def holds_login_email(org: str, email: str, *, ch: _CHClient | None = None) -> bool:
    """Whether a password account of `org` signs in with `email` (its `contact_email`, one
    per account in the org), in any case. Read past an account another replica just made."""
    if pg.enabled():
        return await pg_registry.matches(
            "org = $1 AND active AND password_hash <> '' "
            f"AND {equals(folded('contact_email'), folded('$2::text'))}",
            org,
            email,
        )
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            """
            SELECT 1 AS held FROM loom.namespaces FINAL
            WHERE org = {org:String} AND active AND password_hash != ''
              AND lower(contact_email) = lower({email:String})
            LIMIT 1
            """,
            params={"org": org, "email": email},
        )
    return row is not None


async def login_emails(org: str, subjects: list[str], *, ch: _CHClient | None = None) -> list[str]:
    """The email of each active account of `org` one of `subjects` names, in any case: by
    its handle, or by its email where that is verified (a grant written under the address
    before the person signed in). Only an account's row holds an email
    (`self_signup.provision_account`), so an agent is left out; and an unverified email
    names nobody, so a sign-up that typed another person's address gets none of their mail.
    One email per address, in address order.

    It reads the addresses of the admins a join mails (none of them the caller) and of the
    admins a source's removal mails, or the caller's own address for an org deletion's
    receipt. Inside a request it is private work and the request counts none of it: under
    ClickHouse-only the statement reads every account of the org and every org's SSO links
    (`VERIFIED_EMAIL_SQL`), and under the Postgres authority, for a join or a source's
    removal it reads other admins' addresses. A failure still raises."""
    subs = [s.lower() for s in subjects]
    if pg.enabled():
        with uncounted_in_request():
            rows = await pg.fetch_rows(_PG_LOGIN_EMAILS, org, pg.storable(subs))
        return [str(r["email"]) for r in rows]
    sql = """
        SELECT any(contact_email) AS email FROM loom.namespaces FINAL
        WHERE org = {org:String} AND active AND contact_email != ''
          AND (lower(owner_email) IN {subs:Array(String)}
               OR (lower(contact_email) IN {subs:Array(String)} AND {verified}))
        GROUP BY lower(contact_email)
        ORDER BY lower(contact_email)
        """.replace("{verified}", VERIFIED_EMAIL_SQL)
    with uncounted_in_request():
        rows = await (ch or _default_client()).query_all(sql, params={"org": org, "subs": subs})
    return [str(r["email"]) for r in rows]


# `login_emails` on the registry's and the links' heads: per spelling (`each_spelling`), one
# probe of each folded index.
_PG_LOGIN_EMAILS = f"""
SELECT min(n.contact_email) AS email
FROM {each_spelling("$2::text[]")} AS s
CROSS JOIN LATERAL (
    SELECT n.contact_email FROM loom.namespaces AS n
    WHERE n.org = $1 AND n.active AND n.contact_email <> ''
        AND {equals(folded("n.owner_email"), "s.spelling")}
    UNION ALL
    SELECT n.contact_email FROM loom.namespaces AS n
    WHERE n.org = $1 AND n.active AND n.contact_email <> ''
        AND {equals(folded("n.contact_email"), "s.spelling")} AND {pg_grants.VERIFIED_EMAIL}
) AS n
GROUP BY {folded("n.contact_email")}
ORDER BY {folded("n.contact_email")}
"""


async def labels(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, str]]:
    """The directory title and description of each of `namespaces` that has either."""
    if not namespaces:
        return {}
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace", "title", "description"),
            "org = $1 AND namespace = ANY($2::text[]) AND (title <> '' OR description <> '')",
            org,
            namespaces,
        )
    else:
        ch = ch or _default_client()
        rows = await ch.query_all(
            """
            SELECT namespace, title, description FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace IN {ns:Array(String)}
              AND (title != '' OR description != '')
            LIMIT {n:UInt32}
            """,
            params={"org": org, "ns": namespaces, "n": len(namespaces)},
        )
    return {
        str(r["namespace"]): {"title": str(r["title"]), "description": str(r["description"])}
        for r in rows
    }


async def logging_ever_set(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether anybody ever set the namespace's Record conversations switch, by its audit
    rows: a `conversation.set_logging`, or a `namespace.register` that sent
    `conversation_logging_enabled` as true or false (a settings save that left it alone
    sends null). Every build audits both ops, so a turn-off made before the switch's
    change time was stored, or served by the previous build, still counts."""
    row = await (ch or _default_client()).query_one(
        """
        SELECT 1 AS set FROM loom.audit_log
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (event_type = 'conversation.set_logging'
               OR (event_type = 'namespace.register'
                   AND JSONExtractRaw(subject, 'conversation_logging_enabled')
                       IN ('true', 'false')))
        LIMIT 1
        """,
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def switch(
    org: str, namespace: str, column: SwitchColumn, *, ch: _CHClient | None = None
) -> bool | None:
    """The namespace's `column` switch: None when it was never set or the name is not
    registered."""
    if pg.enabled():
        rows = await pg_registry.select((column,), "org = $1 AND namespace = $2", org, namespace)
        row = rows[0] if rows else None
    else:
        row = await (ch or _default_client()).query_one(
            f"""
            SELECT {column} FROM loom.namespaces FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    value = row.get(column) if row else None
    return None if value is None else bool(value)

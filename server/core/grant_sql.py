"""The SQL fragments the grant reads share: the rows of `loom.namespace_grants`
that confer access, a subject's highest grant first, the subjects the
directory may tie to a person, and the account emails that tie; and the
columns every grant row write decides.

The authorization gate (`server/auth`) and the identity plane read the same
tables, and a platform package may not import a domain package nor a domain
store a platform one, so the fragments live here, once.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.datetimes import as_aware_utc
from server.core.principals import EVERYONE, ONE_SPELLING, is_platform


def unended_grant(alias: str = "") -> str:
    """Whether a grant has not ended: unrevoked, and before its expiry; plain SQL in both
    stores, on the grants table aliased `alias` in a statement that joins another table.
    Nothing sweeps an expired row: every read that decides or lists liveness takes this
    term (tests/unit/test_grant_expiry_census.py), and the row stays as written."""
    on = f"{alias}." if alias else ""
    return f"{on}revoked_at IS NULL AND ({on}expires_at IS NULL OR {on}expires_at > now())"


UNENDED_GRANT = unended_grant()
# A grant confers access only while unended and active: a `pending` row is
# a join request awaiting an admin (namespace.join on an approval-gated
# namespace) and grants nothing.
LIVE_GRANT = f"{UNENDED_GRANT} AND status = 'active'"


def unended(row: Mapping[str, Any]) -> bool:
    """`UNENDED_GRANT` over a row read whole: not revoked, and not past its expiry."""
    expires = row.get("expires_at")
    if row.get("revoked_at") is not None:
        return False
    return expires is None or as_aware_utc(expires) > datetime.now(UTC)


# The columns a grant row write must name, so no writer ends an expiry by leaving it
# out: a row is written whole, and a column it omits takes its default (no expiry).
DECIDED_COLUMNS = ("expires_at", "reason")


def refuse_undecided(rows: Iterable[Mapping[str, Any]]) -> None:
    """ValueError for a grant row that does not name `expires_at` and `reason`: a writer's
    bug, refused before anything is written. No expiry (None) and no reason ("") are
    decisions too."""
    for row in rows:
        missing = [c for c in DECIDED_COLUMNS if c not in row]
        if missing:
            raise ValueError(f"a loom.namespace_grants row leaves out {', '.join(missing)}")


# not a setting: the longest a platform grant runs, the bound an org is promised; renewing
# is a new grant
PLATFORM_GRANT_DAYS = 30
# The roles a platform grant gives: never admin, which would let the operator grant others.
PLATFORM_GRANT_ROLES = ("viewer", "writer")


def platform_row_refusal(row: Mapping[str, Any]) -> str | None:
    """Why a grant row to an operator (`platform:<subject>`) may not be written, or None:
    one that ends nothing (no `revoked_at`) must give viewer or writer, carry a reason,
    and expire at most PLATFORM_GRANT_DAYS after it was granted. None for any other row."""
    if not is_platform(str(row.get("subject") or "")) or row.get("revoked_at") is not None:
        return None
    if row.get("role") not in PLATFORM_GRANT_ROLES:
        return "a platform grant gives viewer or writer"
    if not str(row.get("reason") or "").strip():
        return "a platform grant carries a reason"
    expires, granted = row.get("expires_at"), row.get("granted_at")
    if expires is None or granted is None:
        return "a platform grant carries an expiry"
    if as_aware_utc(expires) > as_aware_utc(granted) + timedelta(days=PLATFORM_GRANT_DAYS):
        return f"a platform grant expires at most {PLATFORM_GRANT_DAYS} days after it is given"
    return None


def grant_rank_sql(column: str) -> str:
    """ORDER BY key (DESC) that puts the highest grant role in `column` first; a
    value that is not a grant role ranks below viewer."""
    return f"multiIf({column} = 'admin', 3, {column} = 'writer', 2, {column} = 'viewer', 1, 0)"


# ORDER BY key (DESC) that puts a subject's highest grant row first.
GRANT_RANK_SQL = grant_rank_sql("role")


def has_aliases_sql(column: str) -> str:
    """`server.core.principals.has_aliases` over the subject column `column`:
    whether the directory may tie it to a person's other spellings."""
    one_spelling = [f"NOT startsWith({column}, '{prefix}')" for prefix in ONE_SPELLING]
    return " AND ".join([f"{column} NOT IN ('', '*', '{EVERYONE}')", *one_spelling])


def org_links_sql(*columns: str, where: str = "") -> str:
    """The linked SSO links of `{org:String}`: each (org, namespace, email) at its newest
    version, with the link's `columns` past those three, narrowed by `where` (conditions on
    the key columns, each led by AND). `loom.sso_links` sorts by `email` first, so an `org`
    filter on the table prunes nothing; this reads its `by_org` projection, sorted by
    `(org, namespace, email)`, which no FINAL read takes. So it keeps each key's newest row
    itself: the one of the highest version, and on a version tie an unlink while the two
    rows are in separate parts (of two links, either one's columns); a merge keeps the row
    written last, as FINAL answers."""
    newest = ", ".join(("linked", *columns))
    picked = "".join(f", newest.{i} AS {column}" for i, column in enumerate(columns, 2))
    return (
        f"SELECT org, namespace, email{picked} FROM ("
        f"SELECT org, namespace, email, argMax(tuple({newest}), (version, linked = 0)) AS newest"
        f" FROM loom.sso_links WHERE org = {{org:String}}{where}"
        " GROUP BY org, namespace, email) WHERE newest.1 = 1"
    )


# Whether a `loom.namespaces` row's `contact_email` is verified, so another spelling of
# its owner: an SSO account's (no password) or one linked in `loom.sso_links`, read from
# the org's links alone (`org_links_sql`). Binds `{org:String}`.
VERIFIED_EMAIL_SQL = (
    f"(password_hash = '' OR (org, namespace, contact_email) IN ({org_links_sql()}))"
)

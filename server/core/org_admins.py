"""Owner claims and org admins (docs/architecture/cells.md, "Owner claims"). On a cell: the
claim columns of an org's Postgres `loom.orgs` row, which the org_directory_sync worker
copies from the router's org directory, and Postgres `loom.org_admins`, the subjects that
are org admins: by a redeemed claim, or made by an org admin or a platform admin
(`server.identity.app.org_admin_changes`). With no router under the ClickHouse authority (`local`):
ClickHouse's `loom.org_directory` (`server.auth.local_orgs`) and `loom.org_admins`, each row
written at its next version under the org's lease (`lease_name`). Sign-in reads one org admin
row per token (`is_admin`).

The claim itself, S, is an HMAC under a key derived from the first cell's root secret, over
the org, its create request's hash and its claim version, so the first cell recomputes it
for a replayed create and stores nothing it could leak. The stored hash also covers the
email a claim is bound to (a sign-up's verified email, or the `owner_email` a create or a
reissue names), so the binding is read from the hash, never from the row: S is 32 bytes of
key material, so the hash cannot be tested against candidate emails.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from server.core import absorbs_here, governance_journal, leases, pg, pg_grants, pg_registry
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.grant_sql import LIVE_GRANT
from server.core.listed_names import quoted_name
from server.settings import settings

_KEY_LABEL = b"loom.org_owner_claim"
LEASE_TTL_S = 30.0  # not a setting: one change's bound, not a capacity
LEASE_WAIT_S = 5.0  # not a setting: how long a second writer waits its turn

_CLAIM = (
    "SELECT org, display_name, origin, owner_claim_sha256, owner_claim_expires_at, "
    "owner_claim_version, claimed_at, now() AS now FROM loom.orgs "
    "WHERE org = $1 AND state = 'active'"
)
# The conflict arm writes only over a revoked row, so the statement returns a row exactly
# when it made the subject a live org admin: a live row is left as it is.
_GRANT = (
    "INSERT INTO loom.org_admins AS held (org, subject, granted_at) VALUES ($1, $2, now()) "
    "ON CONFLICT (org, subject) DO UPDATE SET granted_at = now(), revoked_at = NULL "
    "WHERE held.revoked_at IS NOT NULL RETURNING true"
)
# The update revokes only a live row, so `revoked` says whether this statement revoked it;
# `held` reads the row beside it, live or revoked, and is false for a subject with none.
_REVOKE = (
    "WITH done AS (UPDATE loom.org_admins SET revoked_at = now() "
    "WHERE org = $1 AND subject = $2 AND revoked_at IS NULL RETURNING 1) "
    "SELECT EXISTS (SELECT 1 FROM done) AS revoked, EXISTS (SELECT 1 FROM "
    "loom.org_admins WHERE org = $1 AND subject = $2) AS held"
)
_LIVE = (
    "SELECT EXISTS (SELECT 1 FROM loom.org_admins "
    "WHERE org = $1 AND subject = $2 AND revoked_at IS NULL)"
)
# The org's live admin rows. A removal that keeps one reads them FOR UPDATE, so two
# removals that would each leave the other the last one run one after the other.
_ADMINS = "SELECT subject FROM loom.org_admins WHERE org = $1 AND revoked_at IS NULL"
TABLE = "loom.org_admins"
# Every column of ClickHouse's loom.org_admins: each write inserts the whole row.
CH_COLUMNS = ("org", "subject", "granted_at", "revoked_at", "version")
_CH_ADMIN = (
    "SELECT granted_at, revoked_at, version FROM loom.org_admins FINAL "
    "WHERE org = {org:String} AND subject = {subject:String}"
)
_CH_ADMINS = (
    "SELECT subject FROM loom.org_admins FINAL WHERE org = {org:String} AND revoked_at IS NULL"
)


def local() -> bool:
    """Whether this deployment keeps its own org directory and org admins in ClickHouse: no
    router (LOOM_CELL unset) under the ClickHouse authority. A cell keeps them in Postgres,
    and a Postgres deployment with no router has none."""
    return not settings.cell and not pg.enabled()


async def absorb_brings(org: str, ch: Any = None) -> bool:
    """Whether an absorb begun here brings `org` and has not landed it, read only where
    each of its passes deletes the org's rows here as its own copies: with no router under
    the ClickHouse authority (`local`). A person's first account there waits until it
    lands, and a security canary round does not start (`absorbs_here`)."""
    if not local():
        return False
    return bool(await absorbs_here.unlanded(get_client() if ch is None else ch, [org]))


def kept() -> bool:
    """Whether this deployment keeps org admin rows at all: on a cell, or with no router
    under the ClickHouse authority (`local`)."""
    return bool(settings.cell) or local()


def last_admin(org: str, subject: str) -> PreconditionFailedError:
    """The refusal of a removal that would leave `org` with no org admin row."""
    return PreconditionFailedError(
        f"{subject!r} is the last org admin of org {org!r}: make another one first",
        reason="last_org_admin",
    )


def lease_name(org: str) -> str:
    """The lease every write of `org`'s directory row and admin rows takes with no router,
    as an absorb's pass does to delete a start's row (`instance_absorb._drop_started`)."""
    return f"org-directory:{org}"


class LeaseRefused(OverloadedError):
    """The org's lease stayed busy, or its store did not answer the take: the admin row was
    neither read nor written."""


def _fields(*parts: bytes) -> bytes:
    return b"".join(len(p).to_bytes(4, "big") + p for p in parts)


def secret(org: str, request_hash: bytes, claim_version: int) -> str:
    """The owner claim of `org` at `claim_version`, in hex: what its owner posts."""
    key = hmac.new(str(settings.jwt_secret).encode(), _KEY_LABEL, hashlib.sha256).digest()
    parts = _fields(org.encode(), request_hash, str(claim_version).encode())
    return hmac.new(key, parts, hashlib.sha256).hexdigest()


def stored_hash(claim: str, org: str, email: str = "") -> bytes:
    """What the directory stores of `claim`: a SHA-256 over it, the org and the email the
    claim is bound to ('' for an unbound claim)."""
    parts = _fields(claim.encode(), org.encode(), email.strip().lower().encode())
    return hashlib.sha256(parts).digest()


@dataclasses.dataclass(frozen=True)
class Claimable:
    """An org's row as a claim is checked against it."""

    org: str
    display_name: str
    origin: str
    claim_hash: bytes | None
    expires_at: datetime | None
    claim_version: int
    claimed_at: datetime | None
    now: datetime
    # Set on the host's claim: it opens the org whatever the org holds. None for any other
    # claim, which redeems only in an org open to the redeeming account.
    opens_at: datetime | None = None

    def bound_email(self, claim: str, email: str = "") -> str | None:
        """The email `claim` is bound to when it is this org's live claim: `email` when the
        stored hash covers it, '' when the claim is bound to none. None for a claim that is
        not live, and for a bound claim posted without its email or with another."""
        if self.claim_hash is None or self.claimed_at is not None or self.expires_at is None:
            return None
        if self.expires_at <= self.now:
            return None
        posted = email.strip()
        for tried in (posted, "") if posted else ("",):
            if hmac.compare_digest(self.claim_hash, stored_hash(claim, self.org, tried)):
                return tried
        return None

    def admits(self, claim: str, email: str = "") -> bool:
        """Whether `claim` posted with `email` is this org's live claim."""
        return self.bound_email(claim, email) is not None


async def claimable(org: str) -> Claimable | None:
    """`org`'s active row on this cell, or None."""
    row: Any = await pg.fetchrow(_CLAIM, org)
    if row is None:
        return None
    digest = row["owner_claim_sha256"]
    return Claimable(
        org=row["org"],
        display_name=row["display_name"],
        origin=row["origin"] or "",
        claim_hash=bytes(digest) if digest is not None else None,
        expires_at=row["owner_claim_expires_at"],
        claim_version=int(row["owner_claim_version"]),
        claimed_at=row["claimed_at"],
        now=row["now"],
    )


async def grant(org: str, subject: str) -> bool:
    """Make `subject` an org admin of `org`, again if it was revoked. Whether this call
    made it one: False for a subject that held a live row, which is left as it is. With no
    router, LeaseRefused when the org's lease was not taken, and OrgExistsError for an org
    an absorb begun here and not landed brings, read under the lease
    (`instance_absorb._drop_started`). Nothing was written then."""
    granted = {"org": org, "subject": subject, "revoked_at": None}
    return await governance_journal.governed_write(
        TABLE, [granted], lambda: _grant(org, subject), wrote=bool
    )


async def _grant(org: str, subject: str) -> bool:
    if not local():
        return await pg.fetchval_in_transaction(_GRANT, org, subject) is not None
    async with _admin_lease(org):
        row = await _admin_row(org, subject)
        if row is not None and row["revoked_at"] is None:
            return False
        await absorbs_here.refuse_unlanded(get_client(), org)
        now = datetime.now(UTC).replace(tzinfo=None)
        await _insert_admin(org, subject, now, None, _next_version(row))
        return True


async def revoke(org: str, subject: str, *, keep_one: bool = False) -> bool | None:
    """Revoke `subject`'s org admin row of `org`. True when this call revoked it, False
    when an earlier call had, which writes nothing, and None when the subject never held
    one. `keep_one`: refuse (`last_admin`) when its live row is the org's last one. With no
    router, LeaseRefused when the org's lease was not taken. Journalled once the refusal no
    longer applies, so a refused revocation leaves no record."""
    if not local():
        async with pg.transaction() as conn:
            if keep_one:
                held = await conn.fetch(f"{_ADMINS} FOR UPDATE", org)
                if {str(r["subject"]) for r in held} == {subject}:
                    raise last_admin(org, subject)
            # Both on `conn`: the governance record and the revocation commit together.
            done: Any = await governance_journal.governed_write(
                TABLE,
                [{"org": org, "subject": subject}],
                lambda: conn.fetchrow(_REVOKE, org, subject),
                sets={"revoked_at": datetime.now(UTC).replace(tzinfo=None)},
                pg_conn=conn,
            )
            return bool(done["revoked"]) if done["held"] else None
    async with _admin_lease(org):
        row = await _admin_row(org, subject)
        if row is None:
            return None
        if row["revoked_at"] is not None:
            return False
        if keep_one and await _ch_admins(org) == {subject}:
            raise last_admin(org, subject)
        now = datetime.now(UTC).replace(tzinfo=None)
        stored = {"org": org, "subject": subject, **row}
        revoked = {**stored, "revoked_at": now, "version": _next_version(row)}
        await governance_journal.governed_write(
            TABLE,
            [revoked],
            lambda: _insert_admin(org, subject, row["granted_at"], now, revoked["version"]),
            stored=[stored],
        )
        return True


@asynccontextmanager
async def _admin_lease(org: str) -> AsyncIterator[None]:
    """Hold `org`'s lease for one read and write of an admin row. The fenced insert has
    landed or can no longer land once the lease is free, so the next holder reads it."""
    async with AsyncExitStack() as stack:
        try:
            held = await stack.enter_async_context(
                leases.holding(
                    lease_name(org), ttl_s=LEASE_TTL_S, wait_s=LEASE_WAIT_S, settle_writes=True
                )
            )
        except leases.LeaseUnavailable as e:
            raise LeaseRefused(f"the lease of org {quoted_name(org)} was not taken; retry") from e
        if not held:
            raise LeaseRefused(f"another change of org {quoted_name(org)} is running; retry")
        # Raised inside the block, a LeaseUnavailable may follow a sent insert that can
        # still land, so it is not a refusal.
        yield


async def _admin_row(org: str, subject: str) -> dict[str, Any] | None:
    # A write made on another replica a moment ago is read here.
    with sequential_reads():
        row: dict[str, Any] | None = await get_client().query_one(
            _CH_ADMIN, params={"org": org, "subject": subject}
        )
    return row


def _next_version(row: dict[str, Any] | None) -> int:
    """Above the row read under the lease, whatever the clock did."""
    return int(row["version"]) + 1 if row is not None else 1


async def _insert_admin(
    org: str, subject: str, granted_at: datetime, revoked_at: datetime | None, version: int
) -> None:
    row = (org, subject, granted_at, revoked_at, version)
    await get_client().insert("loom.org_admins", [dict(zip(CH_COLUMNS, row, strict=True))])


async def admins(org: str) -> set[str]:
    """The subjects holding a live org admin row of `org`; none on a Postgres deployment
    with no router (`kept`)."""
    if settings.cell:
        return {str(r["subject"]) for r in await pg.fetch(_ADMINS, org)}
    return await _ch_admins(org) if local() else set()


async def _ch_admins(org: str) -> set[str]:
    # A write made on another replica a moment ago is read here.
    with sequential_reads():
        rows = await get_client().query_all(_CH_ADMINS, params={"org": org})
    return {str(r["subject"]) for r in rows}


async def is_admin(org: str, subject: str) -> bool:
    """Whether `subject` holds a live org admin row of `org`. A Postgres deployment with no
    router has none."""
    if settings.cell:
        return bool(await pg.fetchval(_LIVE, org, subject))
    if not local():
        return False
    # A decision statement: it grants org admin authority, and JIT's `free_name` takes a
    # name no live admin row names.
    with decision_reads():
        row = await get_client().query_one(_CH_ADMIN, params={"org": org, "subject": subject})
    return row is not None and row["revoked_at"] is None


async def holds_others(org: str, subject: str, *, ch: Any = None) -> bool:
    """Whether `org` holds a namespace row, in any state and of any owner ('' included),
    that `subject` does not own, or a live grant on a subject other than `subject`: what
    keeps the org from being open to it (docs/architecture/security.md, "An org's
    identity"). An owner does not tell who holds content: a platform admin's, a bot's or a
    minted service account's first write registers its name with owner ''. Two bounded
    reads; a name Postgres cannot store answers True, as an org it cannot read."""
    if pg.enabled():
        if pg.unstorable((org, subject)):
            return True
        owned = f"org = $1 AND NOT {pg_registry.exactly('owner_email', '$2')}"
        if await pg_registry.matches(owned, org, subject):
            return True
        return await pg_grants.exists(f"org = $1 AND subject <> $2 AND {LIVE_GRANT}", org, subject)
    ch = ch or get_client()
    params = {"org": org, "sub": subject}
    with sequential_reads():
        row = await ch.query_one(
            "SELECT 1 AS held FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND owner_email != {sub:String} LIMIT 1",
            params=params,
        )
        if row:
            return True
        row = await ch.query_one(
            "SELECT 1 AS held FROM loom.namespace_grants FINAL WHERE org = {org:String} "
            "AND subject != {sub:String} AND {live} LIMIT 1".replace("{live}", LIVE_GRANT),
            params=params,
        )
    return bool(row)

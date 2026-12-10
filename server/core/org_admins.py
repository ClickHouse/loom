"""A cell's owner claims and org admins (docs/architecture/cells.md, "Owner claims"): the
claim columns of an org's `loom.orgs` row, which the org_directory_sync worker copies from
the router's org directory, and `loom.org_admins`, the subjects a redeemed claim made org
admins. Sign-in reads one row of it per token (`is_admin`).

The claim itself, S, is an HMAC under a key derived from the first cell's root secret, over
the org, its create request's hash and its claim version, so the first cell recomputes it
for a replayed create and stores nothing it could leak. The stored hash also covers the
email a sign-up's own claim was made for: S is 32 bytes of key material, so the hash cannot
be tested against candidate emails.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
from datetime import datetime
from typing import Any

from server.core import pg
from server.settings import settings

_KEY_LABEL = b"loom.org_owner_claim"

_CLAIM = (
    "SELECT org, display_name, origin, owner_claim_sha256, owner_claim_expires_at, "
    "owner_claim_version, claimed_at, now() AS now FROM loom.orgs "
    "WHERE org = $1 AND state = 'active'"
)
_GRANT = (
    "INSERT INTO loom.org_admins (org, subject, granted_at) VALUES ($1, $2, now()) "
    "ON CONFLICT (org, subject) DO UPDATE SET granted_at = now(), revoked_at = NULL"
)
_REVOKE = (
    "UPDATE loom.org_admins SET revoked_at = coalesce(revoked_at, now()) "
    "WHERE org = $1 AND subject = $2 RETURNING revoked_at"
)
_LIVE = (
    "SELECT EXISTS (SELECT 1 FROM loom.org_admins "
    "WHERE org = $1 AND subject = $2 AND revoked_at IS NULL)"
)


def _fields(*parts: bytes) -> bytes:
    return b"".join(len(p).to_bytes(4, "big") + p for p in parts)


def secret(org: str, request_hash: bytes, claim_version: int) -> str:
    """The owner claim of `org` at `claim_version`, in hex: what its owner posts."""
    key = hmac.new(str(settings.jwt_secret).encode(), _KEY_LABEL, hashlib.sha256).digest()
    parts = _fields(org.encode(), request_hash, str(claim_version).encode())
    return hmac.new(key, parts, hashlib.sha256).hexdigest()


def stored_hash(claim: str, org: str, email: str = "") -> bytes:
    """What the directory stores of `claim`: a SHA-256 over it, the org and the email a
    sign-up's own claim was made for ('' for a claim a platform admin issued)."""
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

    @property
    def binds_email(self) -> bool:
        """Whether the claim's hash covers an email: a sign-up's own claim does, a claim a
        platform admin reissued does not."""
        return self.origin == "self_service" and self.claim_version == 1

    def admits(self, claim: str, email: str = "") -> bool:
        """Whether `claim` posted with `email` is this org's live claim."""
        if self.claim_hash is None or self.claimed_at is not None or self.expires_at is None:
            return False
        if self.expires_at <= self.now:
            return False
        return hmac.compare_digest(self.claim_hash, stored_hash(claim, self.org, email))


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


async def grant(org: str, subject: str) -> None:
    """Make `subject` an org admin of `org`, again if it was revoked."""
    await pg.execute(_GRANT, org, subject)


async def revoke(org: str, subject: str) -> datetime | None:
    """Revoke `subject`'s org admin row of `org`. When it was revoked (now, or by an earlier
    call), or None when the subject never held one."""
    revoked_at: datetime | None = await pg.fetchval(_REVOKE, org, subject)
    return revoked_at


async def is_admin(org: str, subject: str) -> bool:
    """Whether `subject` holds a live org admin row of `org`. Off a cell there is none."""
    if not settings.cell:
        return False
    return bool(await pg.fetchval(_LIVE, org, subject))

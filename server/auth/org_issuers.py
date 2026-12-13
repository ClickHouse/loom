"""An org's own end-user token issuers (docs/architecture/security.md, "An org's own
end-user issuers"): rows of Postgres `loom.org_token_issuers`, which the org's admin writes
with org.issuers.set. A token whose `iss` is one of an org's enabled rows and whose `org`
claim is that org verifies with the keys at the row's `jwks_url`, as a token of a
platform end-user issuer (`jwt_end_user_issuers_json`) does. The rows exist under the
Postgres authority only: with ClickHouse alone nothing here reads a store, and end-user
issuers are the deployment's alone, as before.

Each process keeps an org's rows for `org_identity_cache_s` (an org with none too), at most
`org_identity_cache_orgs` orgs, and the set of orgs with an enabled issuer (the org
identity index), read again every half `org_identity_cache_s` with one statement, so a
token naming an org outside the set is refused with no read. Neither is used past
`org_identity_cache_s`: a read that fails then answers 503. A change made by any process is
a row write at version + 1, seen everywhere within that bound.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from server.core import pg
from server.core.errors import BackendUnavailableError
from server.core.polled_copy import PolledCopy
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

NEEDS_POSTGRES = "an org's own token issuers need the Postgres memory authority"

_COLUMNS = "org, issuer, jwks_url, audiences, enabled, version"
_ROWS = f"SELECT {_COLUMNS} FROM loom.org_token_issuers WHERE org = $1 ORDER BY issuer"
# `enabled` is outside the key: this reads every row, one per issuer configured.
_ENABLED_ORGS = "SELECT DISTINCT org FROM loom.org_token_issuers WHERE enabled"


@dataclasses.dataclass(frozen=True)
class OrgIssuer:
    org: str
    issuer: str
    jwks_url: str
    audiences: tuple[str, ...]
    enabled: bool
    version: int

    def signs_for(self, org: str) -> bool:
        """Whether this issuer's tokens may name `org`: its own org alone."""
        return org == self.org

    def audience(self) -> list[str]:
        """The `aud` values its tokens may carry: its own, else the deployment's."""
        return list(self.audiences) or [settings.jwt_audience]


def _issuer(row: Any) -> OrgIssuer:
    return OrgIssuer(
        org=row["org"],
        issuer=row["issuer"],
        jwks_url=row["jwks_url"],
        audiences=tuple(row["audiences"] or ()),
        enabled=bool(row["enabled"]),
        version=int(row["version"]),
    )


_ROWS_CACHE: TtlCache[str, tuple[OrgIssuer, ...]] = TtlCache(
    lambda: settings.org_identity_cache_s,
    name="auth.org_issuers",
    maxsize=lambda: settings.org_identity_cache_orgs,
)


async def rows(org: str) -> tuple[OrgIssuer, ...]:
    """Every issuer of `org`, enabled or not, at most `org_identity_cache_s` old."""
    cached = _ROWS_CACHE.get(org)
    if cached is not None:
        return cached
    found = tuple(_issuer(r) for r in await pg.fetch(_ROWS, org))
    _ROWS_CACHE.put(org, found)
    return found


async def _read_enabled_orgs() -> frozenset[str]:
    orgs = frozenset(str(r["org"]) for r in await pg.fetch(_ENABLED_ORGS))
    from server.observability import metrics

    metrics.record_org_issuer_orgs(len(orgs))
    return orgs


_INDEX: PolledCopy[frozenset[str]] = PolledCopy("org issuer index", _read_enabled_orgs, log)


async def _enabled_orgs() -> frozenset[str]:
    """The orgs with an enabled issuer. Raises 503 when the set is older than
    `org_identity_cache_s`: a stale set never honours an issuer past that bound."""
    ttl = settings.org_identity_cache_s
    orgs = await _INDEX.get(refresh_s=ttl / 2, max_stale_s=ttl)
    if orgs is None:
        raise BackendUnavailableError(
            "the orgs' token issuers could not be read; retry shortly", retry_after_s=5
        )
    return orgs


async def for_token(org: str, issuer: str) -> OrgIssuer | None:
    """`org`'s enabled issuer `issuer`, or None. Reads no row for an org the index does not
    list, and nothing with ClickHouse alone. Raises 503 (BackendUnavailableError, or
    pg's when the rows cannot be read)."""
    if not pg.enabled() or org not in await _enabled_orgs():
        return None
    return next((i for i in await rows(org) if i.enabled and i.issuer == issuer), None)


def note_change(org: str) -> None:
    """A change of `org`'s rows made here: this process reads them again at once."""
    _ROWS_CACHE.pop(org)
    _INDEX.note_change()


# A field sent as NULL keeps the stored value on a change and takes its default on a
# create. A change that names no jwks_url is an UPDATE: a create needs one.
_UPSERT = (
    "INSERT INTO loom.org_token_issuers AS t (org, issuer, jwks_url, audiences, enabled) "
    "VALUES ($1, $2, $3, coalesce($4, '{}'::text[]), coalesce($5, true)) "
    "ON CONFLICT (org, issuer) DO UPDATE SET jwks_url = $3, "
    "audiences = coalesce($4, t.audiences), enabled = coalesce($5, t.enabled), "
    f"version = t.version + 1 RETURNING {_COLUMNS}"
)
_UPDATE = (
    "UPDATE loom.org_token_issuers SET audiences = coalesce($3, audiences), "
    "enabled = coalesce($4, enabled), version = version + 1 "
    f"WHERE org = $1 AND issuer = $2 RETURNING {_COLUMNS}"
)
_DELETE = "DELETE FROM loom.org_token_issuers WHERE org = $1 AND issuer = $2"


async def write(
    org: str,
    issuer: str,
    *,
    jwks_url: str | None,
    audiences: list[str] | None,
    enabled: bool | None,
) -> OrgIssuer | None:
    """Create `org`'s issuer `issuer` or change it; a field given as None keeps its value,
    or takes its default on a create. None when no `jwks_url` is given and the org has no
    such issuer to change."""
    try:
        if jwks_url is None:
            row = await pg.fetchrow(_UPDATE, org, issuer, audiences, enabled)
        else:
            row = await pg.fetchrow(_UPSERT, org, issuer, jwks_url, audiences, enabled)
    finally:
        note_change(org)
    return None if row is None else _issuer(row)


async def delete(org: str, issuer: str) -> bool:
    """Delete `org`'s issuer `issuer`; whether one was there."""
    try:
        done = await pg.execute(_DELETE, org, issuer)
    finally:
        note_change(org)
    return done.endswith(" 1")

"""The org directory of a deployment with no router: LOOM_CELL unset, under the ClickHouse
authority (`org_admins.local`; docs/architecture/cells.md, "With no router"). It holds what
the router's directory holds for a cell, in ClickHouse's `loom.org_directory`, and answers
its rows as the router does, with no cell: the orgs org.create or a verified sign-up made,
each with its owner claim, its owner address and its state. An org with no row serves as the
claim its tokens carry, as before; one a platform admin suspended, or whose deletion
org.delete scheduled or started, is refused by every process's gate and worker pass
(`org_registry.gates_locally`). A deleted org's row stays, as its tombstone, so its name is
never used again.

With auth on, each process gives every org its configuration names a row with no owner claim
when it starts (`configure`), and the host's `loom org admin add` gives one to an org in use
that has none (`register`); a platform admin's org.update or that command's --claim issues
its claim. A platform admin's org.create of another org already in use (it holds a tenant
row) registers it with an owner claim; a sign-up refuses such a name. Each write reads the
org's row and writes its next version under the org's lease, one writer at a time across
replicas, so two redeems never both spend one claim.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from server.auth.directory import directory
from server.core import cell, instances, leases, org_admins, org_names, org_registry, pg
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OrgExistsError,
    OrgNameRetiredError,
    OverloadedError,
    OwnerClaimSpentError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.observability import audit
from server.settings import settings

TABLE = "loom.org_directory"
# The ClickHouse migration that adds the state: a build before it neither refuses a
# suspended org nor keeps the state when it rewrites a row. Tied to the file by
# tests/unit/test_org_suspension.py.
STATE_MIGRATION = 197
# The ClickHouse migration that adds the deletion's columns and the org_delete job's record:
# a build before it would rewrite a deleting org's row with no deletion time. Tied to the
# file by tests/unit/test_org_deletion.py.
DELETE_MIGRATION = 215
_LIST_MAX = 500  # not a setting: rows per org.list page, as the router's

# Every column: each write inserts the whole row (`_write`).
COLUMNS = (
    "org",
    "display_name",
    "origin",
    "request_hash",
    "owner_claim_sha256",
    "owner_claim_expires_at",
    "owner_claim_version",
    "claimed_at",
    "created_at",
    "updated_at",
    "version",
    "state",
    "suspended_at",
    "deleting_at",
    "deleted_at",
    "owner_email",
    "owner_claim_opens_at",
    "delete_after",
    "delete_requested_by",
    "delete_reason",
    "delete_receipt_sha256",
)
_SELECTED = ", ".join(COLUMNS)
_ROW = f"SELECT {_SELECTED} FROM {TABLE} FINAL WHERE org = {{org:String}}"
_LIST = (
    f"SELECT {_SELECTED} FROM {TABLE} FINAL WHERE org > {{after:String}} "
    "AND ({origin:String} = '' OR origin = {origin:String}) "
    "AND ({state:String} = '' OR state = {state:String}) "
    "AND ({unclaimed:UInt8} = 0 OR (origin IN ('admin', 'self_service') "
    "AND claimed_at IS NULL AND owner_claim_expires_at < {before:DateTime64(3)})) "
    "AND ({due:UInt8} = 0 OR (state = 'suspended' AND delete_after <= now64(3))) "
    "ORDER BY org LIMIT {limit:UInt32}"
)
# The orgs holding a namespace registry row, live or not, with no row here: an org with no
# row serves as its tokens' claim, so it is in use and unlisted until org.create registers it.
_UNREGISTERED = (
    f"SELECT DISTINCT org FROM loom.namespaces WHERE org NOT IN (SELECT org FROM {TABLE}) "
    "ORDER BY org LIMIT {limit:UInt32}"
)


# A row's deletion columns while no deletion is scheduled: a reactivation, and a suspension
# of an active org, write them back.
_NO_DELETION = {
    "delete_after": None,
    "delete_requested_by": "",
    "delete_reason": "",
    "delete_receipt_sha256": "",
}


def _now() -> datetime:
    # To the millisecond the table stores, so a write answers the times a read will.
    now = datetime.now(UTC).replace(tzinfo=None)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _iso(value: Any) -> str | None:
    at = as_aware_utc(value)
    return at.isoformat() if at is not None else None


def answer(row: dict[str, Any]) -> dict[str, Any]:
    """A row as the router answers one: times in ISO 8601, hashes in hex, None for a
    column with no value, and no cell."""
    return {
        "org": row["org"],
        "state": row["state"],
        "display_name": row["display_name"],
        "legacy_name": False,
        "origin": row["origin"],
        "version": int(row["version"]),
        "owner_claim_version": int(row["owner_claim_version"]),
        "cell": "",
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "owner_claim_expires_at": _iso(row["owner_claim_expires_at"]),
        "claimed_at": _iso(row["claimed_at"]),
        "suspended_at": _iso(row["suspended_at"]),
        "deleting_at": _iso(row["deleting_at"]),
        "deleted_at": _iso(row["deleted_at"]),
        "request_hash": row["request_hash"] or None,
        "owner_claim_sha256": row["owner_claim_sha256"] or None,
        "owner_email": row["owner_email"],
        "owner_claim_opens_at": _iso(row["owner_claim_opens_at"]),
        "delete_after": _iso(row["delete_after"]),
        "delete_requested_by": row["delete_requested_by"],
        "delete_reason": row["delete_reason"],
        "delete_receipt_sha256": row["delete_receipt_sha256"] or None,
    }


async def _read(org: str) -> dict[str, Any] | None:
    # A change made on another replica a moment ago is read here.
    with sequential_reads():
        row: dict[str, Any] | None = await get_client().query_one(_ROW, params={"org": org})
    return row


async def get(org: str) -> dict[str, Any]:
    """`org`'s row; NotFoundError when it has none."""
    row = await _read(org)
    if row is None:
        raise NotFoundError(f"the org directory has no org {quoted_name(org)}")
    return answer(row)


async def claimable(org: str) -> org_admins.Claimable | None:
    """`org`'s row as a claim is checked against it, or None."""
    row = await _read(org)
    if row is None:
        return None
    digest = row["owner_claim_sha256"]
    return org_admins.Claimable(
        org=row["org"],
        display_name=row["display_name"],
        origin=row["origin"],
        claim_hash=bytes.fromhex(digest) if digest else None,
        expires_at=as_aware_utc(row["owner_claim_expires_at"]),
        claim_version=int(row["owner_claim_version"]),
        claimed_at=as_aware_utc(row["claimed_at"]),
        now=datetime.now(UTC),
        opens_at=as_aware_utc(row["owner_claim_opens_at"]),
    )


def configured() -> set[str]:
    """The orgs this deployment's configuration names, `self_signup_org` included."""
    return cell.configured_orgs_here() | {settings.self_signup_org}


async def in_use(org: str) -> bool:
    """Whether `org` has a row here, a row in any table with an `org` column but the log
    tables (`directory.org_in_use`), or is named by this deployment's configuration: a
    sign-up may not take it. An org whose tokens were minted but have written nothing is
    not seen."""
    if org in configured():
        return True
    if await _read(org) is not None:
        return True
    return await directory().org_in_use(org)


@asynccontextmanager
async def _changing(org: str) -> AsyncIterator[dict[str, Any] | None]:
    """`org`'s row, read under its lease, which is held for the block. The org's admin rows
    are written under the same lease (`org_admins.lease_name`)."""
    async with leases.holding(
        org_admins.lease_name(org), ttl_s=org_admins.LEASE_TTL_S, wait_s=org_admins.LEASE_WAIT_S
    ) as held:
        if not held:
            raise OverloadedError(
                f"another change of org {quoted_name(org)} is running; retry", retry_after_s=1
            )
        yield await _read(org)


async def _write(row: dict[str, Any], actor: str, action: str, **detail: Any) -> dict[str, Any]:
    await get_client().insert(TABLE, [{c: row[c] for c in COLUMNS}])
    org = row["org"]
    await audit.emit(f"org.{action}", org=org, namespace="-", actor=actor, subject=detail)
    return answer(row)


async def create(
    name: str,
    display_name: str,
    origin: org_names.OrgOrigin,
    actor: str,
    *,
    nonce: str,
    claim_hash: bytes,
    claim_ttl_s: int,
    owner_email: str = "",
) -> dict[str, Any]:
    """Create org `name`'s row, with an owner claim at claim version 1 and `owner_email`
    as its owner address ('' for none). The same request answers the row it made, at any
    age; a name with another row answers 409 `ORG_EXISTS`, as a name in use does unless a
    platform admin creates it."""
    digest = org_names.request_hash(name, display_name, origin, nonce, owner_email).hex()
    taken = org_names.reserved()
    if reason := org_names.chosen_refusal(name, taken, reserved_ok=origin == "admin"):
        raise ValidationError(reason)
    async with _changing(name) as row:
        if row is not None:
            if row["state"] in org_names.RETIRED:
                raise OrgNameRetiredError(name)
            if row["request_hash"] == digest:
                return answer(row)
            if not row["request_hash"]:  # a `config` or `backfill` row: no request made it
                why = (
                    "the configuration names it"
                    if row["origin"] == "config"
                    else "it was in use before it had a row"
                )
                raise OrgExistsError(
                    f"org {quoted_name(name)} exists: {why}; "
                    "org.update reissue_owner_claim gives it an owner claim",
                    name,
                )
            raise OrgExistsError(
                f"org {quoted_name(name)} exists: another request created it", name
            )
        if origin != "admin" and await in_use(name):
            raise OrgExistsError(f"org {quoted_name(name)} exists: it is in use", name)
        new = _first_row(
            name,
            display_name,
            origin,
            request_hash=digest,
            claim_hash=claim_hash,
            claim_ttl_s=claim_ttl_s,
            owner_email=owner_email,
        )
        return await _write(new, actor, "create", origin=origin)


def _first_row(
    org: str,
    display_name: str,
    origin: org_names.OrgOrigin,
    *,
    request_hash: str = "",
    claim_hash: bytes = b"",
    claim_ttl_s: int = 0,
    owner_email: str = "",
) -> dict[str, Any]:
    """Version 1 of `org`'s row, active: with `claim_hash` an owner claim at claim version 1
    that expires in `claim_ttl_s` seconds, else no claim, which no redeem matches."""
    now = _now()
    return {
        "org": org,
        "display_name": display_name,
        "origin": origin,
        "request_hash": request_hash,
        "owner_claim_sha256": claim_hash.hex(),
        "owner_claim_expires_at": now + timedelta(seconds=claim_ttl_s) if claim_hash else None,
        "owner_claim_version": 1 if claim_hash else 0,
        "claimed_at": None,
        "created_at": now,
        "updated_at": now,
        "version": 1,
        "state": "active",
        "suspended_at": None,
        "deleting_at": None,
        "deleted_at": None,
        "owner_email": owner_email,
        "owner_claim_opens_at": None,
        **_NO_DELETION,
    }


async def _give_row(org: str, origin: org_names.OrgOrigin, actor: str) -> bool:
    """Write `org` a row with no owner claim unless it has one, under the org's lease, so
    concurrent calls write one. Whether this call wrote it."""
    async with _changing(org) as row:
        if row is not None:
            return False
        new = _first_row(org, org_names.display_for(org), origin)
        await _write(new, actor, "create", origin=origin)
    return True


async def configure(orgs: Iterable[str]) -> list[str]:
    """Give each of `orgs`, the orgs this deployment's configuration names, a row if it has
    none: origin `config`, active, with no owner claim, so no redeem matches it before a
    claim is issued. An existing row is kept. The orgs written, in name order."""
    written = []
    for org in sorted(set(orgs) - cell.ORG_FREE):
        # A read first: once the row exists, a start takes no lease for it.
        if await _read(org) is None and await _give_row(org, "config", "-"):
            written.append(org)
    return written


async def register(org: str, actor: str) -> None:
    """Give `org` a row with no owner claim if it has none, for the host's
    `loom org admin add`: origin `config` where the configuration names it, as a start
    writes, and `backfill` for another org in use here, which was in use before its row.
    NotFoundError for a name in no use: org.create makes a new org."""
    if await _read(org) is not None:
        return
    free = org in cell.ORG_FREE
    if not free and org in configured():
        origin: org_names.OrgOrigin = "config"
    elif not free and await directory().org_in_use(org):
        origin = "backfill"
    else:
        raise NotFoundError(
            f"org {quoted_name(org)} has no row in the org directory and is not in use here: "
            "a platform admin's org.create makes a new org"
        )
    await _give_row(org, origin, actor)


async def update(
    name: str,
    version: int,
    actor: str,
    *,
    display_name: str | None = None,
    claim: tuple[bytes, int, int] | None = None,
    state: org_names.OrgState | None = None,
    opens: bool = False,
) -> dict[str, Any]:
    """Change org `name`'s row if it is at `version` (else 409 `PRECONDITION_FAILED`): its
    display name, with `claim` (hash, claim version, lifetime in seconds) a reissued owner
    claim at the next claim version, which leaves the org unclaimed and, with `opens`, opens
    the org whatever it holds (`owner_claim_opens_at`, the host's claim), or with `state` a
    suspension or a reactivation, which sets or clears `suspended_at` (a repeated suspension
    keeps the first time). A reactivation cancels a scheduled deletion, and a suspension of
    an active org leaves it with none, as the router's directory does. A suspension waits
    (503) while a live replica runs a build before STATE_MIGRATION, which would serve the
    org. The row at the next version."""
    if state == "suspended" and not instances.every_live_replica_at(STATE_MIGRATION):
        raise BackendUnavailableError(
            "a live replica runs a build that does not refuse a suspended org: suspend the "
            "org once the rollout ends",
            operation="org_directory",
            retry_after_s=30,
        )
    async with _changing(name) as row:
        if row is None:
            raise NotFoundError(f"the org directory has no org {quoted_name(name)}")
        if row["version"] != version:
            raise PreconditionFailedError(
                f"org {quoted_name(name)} is at version {row['version']}, not {version}: "
                "read it again",
                reason="version",
            )
        if row["state"] in org_names.RETIRED:
            raise PreconditionFailedError(
                f"org {quoted_name(name)} is {row['state']}: "
                "only an active or suspended org changes",
                reason="state",
            )
        now = _now()
        new = {**row, "version": version + 1, "updated_at": now}
        if display_name is not None:
            new["display_name"] = display_name
        if claim is not None:
            claim_hash, claim_version, ttl_s = claim
            if claim_version != row["owner_claim_version"] + 1:
                raise PreconditionFailedError(
                    f"org {quoted_name(name)} is at claim version {row['owner_claim_version']}, "
                    f"so a reissue is claim version {row['owner_claim_version'] + 1}",
                    reason="version",
                )
            new["owner_claim_sha256"] = claim_hash.hex()
            new["owner_claim_expires_at"] = now + timedelta(seconds=ttl_s)
            new["owner_claim_version"] = claim_version
            new["claimed_at"] = None
            new["owner_claim_opens_at"] = now if opens else None
        detail: dict[str, Any] = {"version": version + 1, "reissued": claim is not None}
        if state is None:
            return await _write(new, actor, "update", **detail)
        new["state"] = state
        new["suspended_at"] = (row["suspended_at"] or now) if state == "suspended" else None
        if state == "active" or row["state"] == "active":
            new.update(_NO_DELETION)
        written = await _write(new, actor, "update", **detail, state=state)
        org_registry.note_local_change()
        return written


async def delete(
    name: str,
    actor: str,
    *,
    grace_s: int,
    immediate: bool = False,
    reason: str = "",
    receipt_sha256: str = "",
    due: bool = False,
) -> dict[str, Any]:
    """Delete org `name` as the router's directory does (`server.router.orgs.delete`): an
    active or suspended org is suspended, keeping its suspension time, and its deletion
    scheduled `grace_s` from now, with who asked (`actor`), the `reason` and the hex sha256
    of the receipt's secret. `immediate` moves it to `deleting` at once instead, from
    active too, as does any call once its `delete_after` has passed. A scheduled org in its
    grace, and one deleting or deleted, answer their row as it is, and the first request's
    facts stay. `due`, the org_delete job's call, moves only an org past its
    `delete_after`. It waits (503) while a live replica runs a build before
    DELETE_MIGRATION. The org_delete job erases a deleting org's rows and moves it to
    `deleted`."""
    if not instances.every_live_replica_at(DELETE_MIGRATION):
        raise BackendUnavailableError(
            "a live replica runs a build that does not know an org's deletion: delete the "
            "org once the rollout ends",
            operation="org_directory",
            retry_after_s=30,
        )
    async with _changing(name) as row:
        if row is None:
            raise NotFoundError(f"the org directory has no org {quoted_name(name)}")
        if row["state"] in org_names.RETIRED:
            return answer(row)
        now = _now()
        after = row["delete_after"]
        past = row["state"] == "suspended" and after is not None and after <= now
        if not past and (due or (after is not None and not immediate)):
            return answer(row)
        new = {**row, "version": row["version"] + 1, "updated_at": now}
        if after is None:
            new.update(
                delete_requested_by=actor,
                delete_reason=reason,
                delete_receipt_sha256=receipt_sha256,
            )
        if past:
            new.update(state=org_names.DELETING, deleting_at=now)
            written = await _write(new, actor, "deleting")
        elif immediate:
            new.update(state=org_names.DELETING, deleting_at=now)
            written = await _write(new, actor, "delete", immediate=True, reason=reason)
        else:
            new.update(
                state="suspended",
                suspended_at=row["suspended_at"] or now,
                delete_after=now + timedelta(seconds=grace_s),
            )
            written = await _write(
                new,
                actor,
                "delete",
                immediate=False,
                reason=reason,
                delete_after=_iso(new["delete_after"]),
            )
        org_registry.note_local_change()
        return written


async def mark_deleted(name: str) -> dict[str, Any]:
    """The org_delete job's close of org `name`, whose rows it erased: a `deleting` row
    becomes `deleted`, with no display name, request hash, owner claim, owner address, or
    who asked for the deletion and why. The row stays as the org's tombstone, with its
    receipt's hash, so the receipt answers the deletion's end. A row already deleted
    answers as it is."""
    async with _changing(name) as row:
        if row is None:
            raise NotFoundError(f"the org directory has no org {quoted_name(name)}")
        if row["state"] == org_names.DELETED:
            return answer(row)
        if row["state"] != org_names.DELETING:
            raise PreconditionFailedError(
                f"org {quoted_name(name)} is {row['state']}, not deleting"
            )
        now = _now()
        new = {
            **row,
            "state": org_names.DELETED,
            "deleted_at": now,
            "display_name": "",
            "request_hash": "",
            "owner_claim_sha256": "",
            "owner_claim_expires_at": None,
            "owner_claim_opens_at": None,
            "owner_email": "",
            "delete_requested_by": "",
            "delete_reason": "",
            "version": row["version"] + 1,
            "updated_at": now,
        }
        # The job writes the deletion's one audit row itself.
        await get_client().insert(TABLE, [{c: new[c] for c in COLUMNS}])
        return answer(new)


async def set_owner(name: str, owner_email: str, actor: str) -> dict[str, Any]:
    """Set org `name`'s owner address, for an org admin's `org.owner.set`: only an active
    or suspended org changes (else 409 `PRECONDITION_FAILED`). The row at the next
    version, with `changed`; an address already set answers the row as it is, `changed`
    false."""
    async with _changing(name) as row:
        if row is None:
            raise NotFoundError(f"the org directory has no org {quoted_name(name)}")
        if row["state"] in org_names.RETIRED:
            raise PreconditionFailedError(
                f"org {quoted_name(name)} is {row['state']}: "
                "only an active or suspended org changes",
                reason="state",
            )
        if row["owner_email"] == owner_email:
            return {**answer(row), "changed": False}
        now = _now()
        new = {**row, "owner_email": owner_email, "version": row["version"] + 1}
        new["updated_at"] = now
        # The address stays out of the audit row, which outlives the org's erasure.
        written = await _write(new, actor, "owner_set", version=new["version"])
        return {**written, "changed": True}


async def claimed(name: str, claim_version: int, claim_hash: bytes) -> dict[str, Any]:
    """Spend org `name`'s owner claim: only while it is unclaimed, unexpired and still the
    claim at `claim_version` with `claim_hash` (else 409 `OWNER_CLAIM_SPENT`, writing
    nothing). The row, claimed, with no claim left, at the next version."""
    async with _changing(name) as row:
        expires = as_aware_utc(row["owner_claim_expires_at"]) if row else None
        if (
            row is None
            or row["claimed_at"] is not None
            or row["owner_claim_version"] != claim_version
            or row["owner_claim_sha256"] != claim_hash.hex()
            or expires is None
            or expires <= datetime.now(UTC)
        ):
            raise OwnerClaimSpentError(
                f"org {quoted_name(name)}'s owner claim is spent, expired or reissued"
            )
        now = _now()
        new = {
            **row,
            "owner_claim_sha256": "",
            "owner_claim_expires_at": None,
            "owner_claim_opens_at": None,
            "claimed_at": now,
            "updated_at": now,
            "version": row["version"] + 1,
        }
        return await _write(new, "-", "claimed")


async def unregistered(limit: int = _LIST_MAX) -> list[str]:
    """The orgs in use with no row here (`_UNREGISTERED`), in name order, at most `limit`.
    Empty under Postgres, where `loom.namespaces` is the registry head's mirror and no org
    directory is kept here."""
    if pg.enabled():
        return []
    rows = await get_client().query_all(_UNREGISTERED, params={"limit": limit})
    return [str(r["org"]) for r in rows]


async def list_rows(
    after: str,
    limit: int,
    *,
    state: str | None = None,
    on_cell: str | None = None,
    origin: str | None = None,
    unclaimed_before: datetime | None = None,
    due: bool = False,
) -> list[dict[str, Any]]:
    """Rows after org `after`, in name order, matching every filter given; `due` keeps the
    suspended orgs whose scheduled deletion's `delete_after` has passed. Every row here is
    on no cell."""
    if on_cell not in (None, ""):
        return []
    params = {
        "after": after,
        "origin": origin or "",
        "state": state or "",
        "unclaimed": int(unclaimed_before is not None),
        "due": int(due),
        "before": (unclaimed_before or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None),
        "limit": min(limit, _LIST_MAX),
    }
    rows = await get_client().query_all(_LIST, params=params)
    return [answer(r) for r in rows]

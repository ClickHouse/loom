"""Registrations (`loom.live_sources`) as every live path reads and writes them.

A read takes the newest row of a registration from a per-process cache of 5 s, which a
write of this process clears and another process's write reaches within that time. A
write holds the namespace's registration claim (`writing`), re-reads its head there with
`fresh=True`, and goes through `write`, the one write path of both live tables: under the
org's writer fence, which the namespace erasure takes too, and refused while an erasure of
the namespace runs or has run since the write started.

`vet` is the one vetting of a registration host: item 1 of every engine's checklist and
`pin` call it, so a host listed in `live_private_hosts` is the only one that may resolve
to a private or loopback address, and no host ever reaches a link-local or metadata one.
It is also the one call for which the outbound host check lists the hosts of the org's
sources whose spec is approved (`server/live/app/egress_hosts.py`).

`pin` is the one vetting of a stored registration's connection for a call: every engine
takes the address of each connection from it, a replica host's too, and refuses on its
refusal. It refuses a host `vet` refuses, and a plain connection of a host one of whose
addresses is not loopback (`checks.plain_off_loopback`, the rule of item 2). A
checklist run's login, and the ClickHouse golden check's, take their address from
`checklist.reach`, which applies the same rule to every address of every host.

`serving_state` is the one rule of whether a registration answers: the broker's classify
step and every listed row read it, so the two never disagree.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import machines
from server.core import lease_writes, leases
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, naive_utc_now_ms
from server.core.errors import OverloadedError
from server.core.hosts import vet_host_addresses
from server.core.secrets_at_rest import unseal
from server.core.ttl_cache import MISS, TtlCache
from server.live.domain import checks, hop_grant
from server.live.domain.checks import CheckResult
from server.live.domain.model import (
    LegFailure,
    Limits,
    Operation,
    Registration,
    ServingState,
    SourceRow,
    Spec,
    instant,
)
from server.live.store import sources, specs
from server.memory.app.provenance import writer_actor
from server.settings import settings

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


# What `pin` refuses a plain connection with: fixed words that name no address.
PLAIN_REFUSED: Final = "a plain connection goes only to a loopback address"


@dataclass(frozen=True, slots=True)
class Pinned:
    """A registration host vetted for one connection: the address to connect to, or the
    refusal ("" when vetted), and every address the host resolved to, `address` first. A
    refused pin holds no address, so it admits none."""

    host: str
    address: str
    refusal: str
    addresses: tuple[str, ...] = ()
    # The checklist item a refusal fails: the host (1), or TLS (2) for a plain connection
    # of a host that resolves off loopback.
    fails: Literal["host", "tls"] = "host"

    def admits(self, address: str) -> bool:
        """Whether a connection to `address` may stay: the host resolves to it now. A
        rotated answer moves `address` alone."""
        return address == self.address or address in self.addresses

    def failed_item(self, engine: str) -> CheckResult:
        """The item of `engine`'s checklist a refused pin fails: the host in the refusal's
        words, or TLS, whose sentence is fixed."""
        detail = self.refusal if self.fails == "host" else ""
        return checks.result(self.fails, False, engine=engine, detail=detail)


# not a setting: how long another process's write may take to reach this one's reads
_HEAD_TTL_S: Final = 5.0
_HEADS: TtlCache[tuple[str, str, str], SourceRow | None] = TtlCache(
    _HEAD_TTL_S, name="live.registration_heads", maxsize=10_000
)
_ROWS: TtlCache[tuple[str, tuple[str, ...]], tuple[SourceRow, ...]] = TtlCache(
    _HEAD_TTL_S, name="live.registration_rows", maxsize=1_000
)
_LEFT_OUT: Final = dict.fromkeys(sources.ROWS_LEFT_OUT, "")
_PINS: TtlCache[tuple[str, int, str, bool], Pinned] = TtlCache(
    _HEAD_TTL_S, name="live.registration_pins", maxsize=10_000
)
# Approved specs by registration and digest, kept as long as a head.
_SPECS: TtlCache[tuple[str, str, str, str], Spec | None] = TtlCache(
    _HEAD_TTL_S, name="live.spec_reads", maxsize=1_000
)
# A worker's or `loom secrets reseal`'s write wait for the namespace's claim, which a write
# holds only for its head read and its insert.
# not a setting: a protocol bound, alike on every deployment
WRITE_WAIT_S: Final = 5.0
# not a setting: a claim outlives a write that holds it by far
_CLAIM_TTL_S: Final = 30


async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> SourceRow | None:
    """The registration's newest row, a removed one included; None when none was written.
    `fresh` reads the store, as every write does under the claim. A store error raises."""
    key = (org, namespace, name)
    if not fresh and (hit := _HEADS.get(key, MISS)) is not MISS:
        return hit
    started = time.monotonic()
    found = await sources.head(org, namespace, name)
    out = None if found is None else SourceRow.of(found)
    _HEADS.put(key, out, started=started)
    return out


async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Registration | None:
    """The registration as a leg sees it; None when missing or removed."""
    found = await row(org, namespace, name, fresh=fresh)
    return None if found is None or found.deleted else found.registration()


def engine_row(found: SourceRow) -> SourceRow:
    """`found` as engine code reads it: the checklist, the golden check, a cards run's
    value reads and a runner. An `obo` row's sealed credential is the key its grants are
    signed with, which only the broker opens (`sealed_key`): it comes without it, so no
    login or upstream request is ever handed the key."""
    return replace(found, credential_enc="") if found.credential_mode == "obo" else found


async def leg_row(reg: Registration) -> SourceRow:
    """A runner's read of the row `reg` was resolved from, as engine code reads it
    (`engine_row`): a missing or removed row, or one another write has since replaced,
    refuses the leg."""
    return engine_row(await _resolved(reg))


async def sealed_key(reg: Registration) -> str:
    """The sealed key an `obo` registration's grants are signed with: the broker's read of
    the row `reg` was resolved from, refused as `leg_row` refuses."""
    return (await _resolved(reg)).credential_enc


def signing_key(sealed: str) -> Ed25519PrivateKey:
    """The key an `obo` registration's sealed credential holds, which its grants are
    signed with; ValueError when it does not open as one, '' included, and
    SealingUnavailable while the key manager has not unwrapped a sealing root it may be
    under."""
    return hop_grant.private_key(unseal(sources.CREDENTIAL_PURPOSE, sealed, warn=False))


async def _resolved(reg: Registration) -> SourceRow:
    found = await row(reg.org, reg.namespace, reg.source_name)
    if (
        found is None
        or found.deleted
        or found.source_id != reg.source_id
        or found.generation != reg.generation
    ):
        raise LegFailure("unavailable", "registration_refused", breaker=False)
    return found


async def rows(org: str, namespaces: Sequence[str]) -> list[SourceRow]:
    """The live registrations of `namespaces`, in key order, in one statement, read
    without their credential and the description of their tables, which both read ''
    (`sources.ROWS_LEFT_OUT`)."""
    key = (org, tuple(sorted(set(namespaces))))
    if (hit := _ROWS.get(key)) is not None:
        return list(hit)
    started = time.monotonic()
    found = tuple(SourceRow.of(r | _LEFT_OUT) for r in await sources.rows_of(org, key[1]))
    _ROWS.put(key, found, started=started)
    return list(found)


async def ready_rows(*, after: tuple[str, str, str] | None, limit: int) -> list[SourceRow]:
    """Every org's ready registrations with an approved spec, by key, after the cursor
    `after`: a worker's read."""
    return [SourceRow.of(r) for r in await sources.ready_after(after, limit)]


async def active_spec(reg: Registration) -> Spec | None:
    """The approved spec of `reg`, kept 5 s by its digest; None with none approved or
    none whole under its digest. A store error raises."""
    if not reg.active_spec:
        return None
    key = (reg.org, reg.namespace, reg.source_name, reg.active_spec)
    if (hit := _SPECS.get(key, MISS)) is not MISS:
        return hit
    started = time.monotonic()
    found = await specs.read(*key)
    _SPECS.put(key, found, started=started)
    return found


async def active_operations(
    org: str, found: Sequence[SourceRow]
) -> dict[tuple[str, str], tuple[Operation, ...]]:
    """The operations of each registration's approved spec, by (namespace, name), in
    operation order, read in one statement; none for a registration with none approved.
    A store error raises."""
    keys = [(r.namespace, r.source_name, r.active_spec) for r in found]
    active = await specs.active_operations(org, keys)
    return {key: tuple(a.operation for a in ops) for key, ops in active.items()}


def serving_state(
    reg: Registration | SourceRow, now: datetime
) -> tuple[ServingState, datetime | None]:
    """Whether `reg`'s checks let it answer at `now`, and until when its last passing check
    stands (`check_expires_at`: that check plus `live_registration_check_max_age_s`; None
    with no passing check). A pending or refused registration reads its check state, any
    state this build does not know reads refused, and a ready one past its check's age, or
    with no passing check, reads `stale`. One held for its tier
    (`registration_tiers.held`) answers nothing, whatever this reads."""
    if isinstance(reg, SourceRow):
        state, passed = reg.check_state, instant(reg.check_ok_at)
    else:
        state, passed = reg.state, reg.check_ok_at
    expires = (
        None
        if passed is None
        else passed + timedelta(seconds=settings.live_registration_check_max_age_s)
    )
    if state != "ready":
        return ("pending" if state == "pending" else "refused"), expires
    if expires is None or as_aware_utc(now) >= as_aware_utc(expires):
        return "stale", expires
    return "ready", expires


async def limits_for(org: str, namespace: str, name: str) -> Limits:
    found = await head(org, namespace, name)
    return found.limits if found is not None else Limits()


async def vet(org: str, host: str) -> tuple[str, tuple[str, ...]]:
    """(refusal, every vetted address, the one to pin first; none when refused) of a
    registration host of `org`, the refusal naming no address. `host` is spelled as
    `ascii_host` spells it, as the add input stores every host and as
    `live_private_hosts` lists them."""
    return await vet_host_addresses(
        host,
        private_listed=host in settings.live_private_host_set(),
        name_address=False,
        live_org=org,
    )


async def pin(source: SourceRow, host: str | None = None) -> Pinned:
    """`host` (the registration's own by default) vetted again for one connection of
    `source`, kept 5 s for the registration's generation and its `secure`, which the
    verdict reads. A plain connection of a host that resolves to an address that is not
    loopback is refused with no address, as item 2 of the checklist refuses it: the host
    may resolve elsewhere than it did when the checklist ran."""
    h = source.host if host is None else host
    # `secure` is a second guard: only an add writes it, under a raised generation or a
    # new source id.
    key = (source.source_id, source.generation, h, source.secure)
    if (hit := _PINS.get(key)) is not None:
        return hit
    started = time.monotonic()
    refusal, addresses = await vet(source.org, h)
    # Every address, as the checklist judges them: a rotated answer moves the connection
    # to any of them.
    if not refusal and any(checks.plain_off_loopback(source.secure, a) for a in addresses):
        out = Pinned(h, "", PLAIN_REFUSED, (), fails="tls")
    else:
        out = Pinned(h, addresses[0] if addresses else "", refusal, addresses)
    _PINS.put(key, out, started=started)
    return out


async def approved_hosts(ch: Any = None) -> dict[str, frozenset[str]]:
    """Per org, the hosts of its registrations whose approved spec passed its golden
    check on the target they name now."""
    return await sources.approved_hosts(ch=ch)


async def require_fleet() -> None:
    """Refuse a registration write until every live replica runs the live source tables,
    so no build that cannot erase them meets a row."""
    await machines.require_fleet(get_client(), sources.M_LV_SOURCES)


def invalidate(org: str, namespace: str, name: str) -> None:
    _HEADS.pop((org, namespace, name))
    _ROWS.pop_where(lambda k, _: k[0] == org and namespace in k[1])


@asynccontextmanager
async def writing(
    org: str, namespace: str, *, wait_s: float = 0.0, settle_writes: bool = False
) -> AsyncIterator[None]:
    """Hold the claim that orders every write of the namespace's registrations, and each
    entity kind's live binding to one of their operations. An admin's write refuses at
    once while another holds it; a worker's write waits up to `WRITE_WAIT_S`, since the
    namespace's registrations share the claim. `settle_writes`, for a write the next
    holder's check must not miss: an insert the server has not answered keeps the claim
    until it can no longer land (`leases.holding`)."""
    async with leases.holding(
        f"live.sources/{org}/{namespace}",
        ttl_s=_CLAIM_TTL_S,
        wait_s=wait_s,
        settle_writes=settle_writes,
    ) as held:
        if not held:
            raise OverloadedError("live sources are being changed", retry_after_s=1)
        yield


async def write(
    org: str,
    namespace: str,
    started: int,
    *,
    source: dict[str, Any] | None = None,
    specs: Sequence[dict[str, Any]] = (),
) -> None:
    """Write a registration row and its spec rows, inside `writing(org, namespace)`.
    Refused with ERASURE_RUNNING while an erasure of the namespace runs or has run since
    `started` (epoch seconds)."""
    # Imported here: the live plane loads no knowledge module at import time.
    from server.knowledge.app.record_writes import refuse_erased

    async with lease_writes.fenced(f"live_sources.writer/{org}") as uncertain:
        await refuse_erased(org, namespace, started, set())
        uncertain(True)
        if specs:
            await sources.insert_specs(specs)
        if source is not None:
            await sources.insert(source)
        uncertain(False)
    if source is not None:
        invalidate(org, namespace, str(source["source_name"]))


async def write_next(
    cur: SourceRow | dict[str, Any],
    started: int,
    *,
    specs: Sequence[dict[str, Any]] = (),
    **changes: Any,
) -> dict[str, Any]:
    """Write the next version of `cur` with `changes`, stamped with the writer and the
    time unless `changes` name them, and `specs` with that version: every spec row is
    written beside a registration row whose version passes all before it, so a spec row
    always replaces the one its key held. The row written."""
    base = cur.columns() if isinstance(cur, SourceRow) else dict(cur)
    org, namespace, name = base["org"], base["namespace"], base["source_name"]
    version = await sources.next_version(org, namespace, name)
    out = {
        **base,
        "actor": writer_actor("explicit"),
        "updated_at": naive_utc_now_ms(),
        **changes,
        "version": version,
    }
    stamped = [{**r, "version": version} for r in specs]
    await write(org, namespace, started, source=out, specs=stamped)
    return out

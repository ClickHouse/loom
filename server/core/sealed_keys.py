"""Deployment keys sealed under the current seal root: the hold key that keys held document
values (`server.knowledge.app.screening.hold_key`) and the entity hash key that keys
entity match values (`server.memory.app.entity_key`).

Each is 32 random bytes in one row (id 0) of its own table, drawn once under a cluster
lease named after its sealing purpose, so every replica keys with the same one, and
loaded by each process. `loom secrets reseal` rewrites the row under the seal target,
holding the same lease, and never changes the key: what was keyed under it stays valid
across a root replacement. A row that opens under none of the roots this process holds is
never replaced, which would orphan everything keyed under it.
"""

from __future__ import annotations

import contextlib
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Final

from server.core import leases
from server.core.ch import own_write_reads, statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.core.secrets_at_rest import seal, unseal

KEY_BYTES: Final = 32
_LEASE_TTL_S: Final = 60  # not a setting: each statement under it is bounded by a share of it


@dataclass(frozen=True, slots=True)
class SealedKey:
    # The secrets-at-rest purpose the row is sealed under, and the name of the cluster
    # lease a draw and a reseal hold.
    purpose: str
    # The key's table: one row, id 0.
    table: str


class KeyUnopened(Exception):
    """The stored row opens under none of the roots this process holds."""


async def stored(key: SealedKey, *, ch: _CHClient | None = None) -> str | None:
    """The sealed key, or None before one was drawn. Read with read-your-writes, so a row
    another replica just wrote is seen."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT sealed FROM {key.table} FINAL WHERE id = 0"
        )
    return str(row["sealed"]) if row else None


async def insert(key: SealedKey, sealed: str, *, ch: _CHClient | None = None) -> None:
    """Store a drawn key; the caller holds the key's lease and found no row under it."""
    await (ch or _default_client()).insert(
        key.table, [{"id": 0, "sealed": sealed, "version": 1}], settings={"async_insert": 0}
    )


@contextlib.asynccontextmanager
async def lease(key: SealedKey, *, wait_s: float, ch: Any = None) -> AsyncIterator[None]:
    """Hold the key's cluster lease for the block, each statement bounded inside it.
    LeaseBusy when another holder keeps it past `wait_s`."""
    async with leases.cluster_lease(key.purpose, ttl_s=_LEASE_TTL_S, wait_s=wait_s, ch=ch):
        with statement_timeout(leases.statement_bound(_LEASE_TTL_S)):
            yield


async def load_or_draw(key: SealedKey, *, wait_s: float) -> bytes:
    """The key: the stored row opened, or with no row one key drawn under the key's
    lease, the table read again inside it. LeaseBusy while another replica keeps the
    lease past `wait_s`; KeyUnopened when the row opens under none of the roots this
    process holds, and nothing is drawn over it."""
    sealed = await stored(key)
    if sealed is None:
        async with lease(key, wait_s=wait_s):
            sealed = await stored(key)
            if sealed is None:
                await insert(key, seal(key.purpose, secrets.token_hex(KEY_BYTES)))
                sealed = await stored(key)
    opened = unseal(key.purpose, sealed or "")
    if len(opened) != 2 * KEY_BYTES:
        raise KeyUnopened(key.table)
    return bytes.fromhex(opened)

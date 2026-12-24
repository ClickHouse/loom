"""The deployment's entity hash key (`loom.entity_hash_key`): drawn once, sealed, loaded
into each process (docs/architecture/entity-identity.md#the-entity-hash-key).

Every entry point that hashes an entity value awaits `ensure()` first; a loaded key
costs one check. A row that opens under none of the roots this process holds refuses and
never draws a new key, which would orphan every stored hash: `loom secrets reseal`, with
the root it was sealed under set as a previous root, fixes it."""

from __future__ import annotations

import asyncio
from typing import Final

from server.core import keyed_hash, leases, sealed_keys
from server.core.sealed_keys import SealedKey
from server.core.secrets_at_rest import root_names

KEY: Final = SealedKey("entity.hash_key", "loom.entity_hash_key")
# not a setting: how long a load waits for another replica's draw before it answers a retry
_DRAW_WAIT_S: Final = 10
_lock = asyncio.Lock()


async def ensure() -> None:
    """Load the entity hash key into this process, drawing it under its cluster lease
    when no replica has. EntityKeyUnavailable while another replica holds the lease, or
    when the stored row opens under none of the roots this process holds; LeaseUnavailable
    when the lease store does not answer."""
    if keyed_hash.entity_key_loaded():
        return
    async with _lock:
        if keyed_hash.entity_key_loaded():
            return
        try:
            keyed_hash.set_entity_key(await sealed_keys.load_or_draw(KEY, wait_s=_DRAW_WAIT_S))
        except leases.LeaseBusy:
            raise keyed_hash.EntityKeyUnavailable(
                "the entity hash key is being drawn; retry", retry_after_s=5
            ) from None
        except sealed_keys.KeyUnopened:
            raise keyed_hash.EntityKeyUnavailable(
                f"the entity hash key does not open with {root_names()} (set the previous "
                "root to the one it was sealed under and run `loom secrets reseal`)",
                retry_after_s=60,
            ) from None

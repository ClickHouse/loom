"""Owner alerts: a direct message to `identity.owner_contact` about something only the
app's owner can fix.

Each alert instance, a kind and a key such as a conversation id or a reason, is sent
once: the replica whose claim in `chat_app_meta` writes the key posts it, and every other
replica finds the key and posts nothing. The claim stands until the cause clears, so a
cause that comes back alerts again. A post that fails or is cancelled drops its claim, so
the next pass tries again. Neither a store nor a platform failure here fails a turn or a
readiness pass: it is logged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
from typing import Final, Literal

from loom_chat_app import inventory, logs
from loom_chat_app.adapters.base import Adapter, PlatformError, Target
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.store.base import Store, StoreUnavailable

Kind = Literal[
    "audience_map_public",
    "audience_group_incomplete",
    "audience_group_unchecked",
    "loom_misconfigured",
]

# How old a claim of a key this replica's config does not name gets before `settle`
# drops it: another config may still raise it, as during a rolling change of config,
# and a key that left every config alerts again once it comes back.
STALE_CLAIM_S: Final = 86_400


def _claim_key(kind: Kind, key: str = "") -> str:
    return f"alerted:{kind}:{key}"


async def owner_alert(
    store: Store,
    adapter: Adapter,
    cfg: ChatAppConfig,
    kind: Kind,
    key: str,
    vars: Mapping[str, str],
) -> None:
    """Send the owner the `owner_<kind>` entry once for (`kind`, `key`). With no
    `identity.owner_contact` nothing is claimed or sent, and `owner_alert_skipped` is
    logged: the metrics and the log are then the only signal."""
    contact = cfg.identity.owner_contact
    if not contact:
        logs.warning("owner_alert_skipped", kind=kind)
        return
    claim = _claim_key(kind, key)
    try:
        if not await store.meta_claim(claim):
            return
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))
        return
    posted = False
    try:
        await inventory.post_untracked(
            adapter, Target.dm(contact), f"owner_{kind}", vars, part="note", place="owner"
        )
        posted = True
    except PlatformError as e:
        logs.error("owner_alert_failed", kind=kind, error=e.code)
    finally:
        if not posted:
            await _drop(store, kind, [claim])


async def settle(
    store: Store, kind: Kind, *, raised: Collection[str], active: Collection[str]
) -> None:
    """Drop the claims of `kind` whose cause cleared, so it alerts again when it comes
    back: those of the keys this replica's config may raise (`raised`) that are not
    `active`. A claim of another key is left to the replica whose config raises it, and
    dropped once `STALE_CLAIM_S` old."""
    kept = set(active)
    if cleared := [_claim_key(kind, key) for key in raised if key not in kept]:
        await _drop(store, kind, cleared)
    raisable = [_claim_key(kind, key) for key in raised]
    try:
        await store.meta_release(_claim_key(kind), raisable, older_than_s=STALE_CLAIM_S)
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))


async def release(store: Store, kind: Kind) -> None:
    """Drop every claim of `kind`, as once an answer got through after Loom refused
    answers as misconfigured."""
    try:
        await store.meta_release(_claim_key(kind))
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))


async def _drop(store: Store, kind: Kind, claims: Collection[str]) -> None:
    """Delete `claims`, shielded so a cancelled post still drops its own."""
    try:
        await asyncio.shield(store.meta_delete(claims))
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))

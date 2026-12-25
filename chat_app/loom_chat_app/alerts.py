"""Owner alerts: a direct message to `identity.owner_contact` about something only the
app's owner can fix.

Each alert instance, a kind and a key such as a conversation id or a reason, is sent
once: the replica whose claim in `chat_app_meta` writes the key posts it, and every other
replica finds the key and posts nothing. The claim stands until the cause clears, so a
cause that comes back alerts again. A failed post drops its claim, so the next pass
tries again. Neither a store nor a platform failure here fails a turn or a readiness
pass: it is logged.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Literal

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
        try:
            target = Target.dm(contact)
            await inventory.post_untracked(
                adapter, target, f"owner_{kind}", vars, part="note", place="owner"
            )
        except PlatformError as e:
            logs.error("owner_alert_failed", kind=kind, error=e.code)
            await store.meta_delete(claim)
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))


async def settle(store: Store, kind: Kind, active: Collection[str] = ()) -> None:
    """Drop the claims of `kind` whose key is not `active`: their cause cleared, so it
    alerts again when it comes back."""
    try:
        await store.meta_release(_claim_key(kind), [_claim_key(kind, key) for key in active])
    except StoreUnavailable as e:
        logs.warning("owner_alert_failed", kind=kind, error=str(e))

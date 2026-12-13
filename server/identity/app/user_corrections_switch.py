"""Whether captures in a namespace count user corrections: the deployment's
`memory_user_corrections_enabled` and the namespace's `user_corrections` column, which a
namespace administrator sets through `namespace.register`."""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.ttl_cache import MISS, TtlCache
from server.identity.api.models import NamespaceRegisterInput
from server.identity.store import namespaces as namespaces_repo
from server.memory.domain.user_corrections import MIGRATION
from server.settings import settings

log = logging.getLogger(__name__)

# (org, namespace) -> whether the switch reads on, kept 60 s from its read's start; not a
# setting: a privacy switch read per capture, which a change reaches within a minute, and
# at once on the replica that served its `namespace.register` (`forget`).
_switch: TtlCache[tuple[str, str], bool] = TtlCache(
    60, name="identity.user_corrections", maxsize=5000
)


async def counting(org: str, namespace: str) -> bool:
    """Whether captures in the namespace that declare it count user corrections: the
    setting on and the namespace's switch not false. An unread switch counts nothing."""
    if not settings.memory_user_corrections_enabled:
        return False
    key = (org, namespace)
    hit = _switch.get(key, MISS)
    if hit is not MISS:
        return hit
    started = time.monotonic()
    try:
        on = await namespaces_repo.user_corrections_switch(org, namespace) is not False
    except Exception as e:  # noqa: BLE001 — an unread switch counts nothing, and the capture goes on
        log.warning("user_corrections switch unread for %s/%s: %s", org, namespace, e)
        return False
    _switch.put(key, on, started=started)
    return on


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's cached switch, so this replica's next capture reads it."""
    _switch.pop((org, namespace), None)


async def admit_user_corrections_change(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, ch: Any
) -> None:
    """Refuse turning the namespace's `user_corrections` switch off until every live replica
    runs the migration that adds the column: an older build's rewrite of the row resets it
    to NULL, which counts. A `true` is taken at once, as that reset keeps it. The caller
    has passed the admin check of an existing namespace."""
    from server.auth.machines import fleet_at
    from server.core.errors import OverloadedError

    stored = (existing or {}).get("user_corrections")
    if input.user_corrections is not False or (stored is not None and not stored):
        return
    if not await fleet_at(ch, MIGRATION):
        raise OverloadedError(
            "not every replica keeps the user_corrections switch; retry after the rollout",
            retry_after_s=30,
        )

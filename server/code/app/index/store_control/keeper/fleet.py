"""Whether the fleet reads multi-branch repositories (the rolling-upgrade gate), and whether
it has read a store's key at a revision.

A build below the stores migration (`stores.STORES_MIGRATION`) reads no store: it maps a
member by the registry of an earlier build, which this build neither reads nor writes. A store
is therefore created, and a member made shared-only (unpinned, its chunks only in the store),
pinned or moved, only while every live process, in every deployment sharing this ClickHouse,
runs a build that reads the keys. The answer is the platform's own fleet check
(`server.auth.machines.fleet_at`).
"""

from __future__ import annotations

from typing import Any

from server.code.domain.index.stores import STORES_MIGRATION
from server.code.store.index.store_control import READS_PREFIX
from server.core import control_state


async def fleet_reads_stores(ch: Any) -> bool:
    """Every live process sharing this ClickHouse runs a build that reads stores: False
    while any live process's schema version (`loom.instances`) is below the stores
    migration, before a heartbeat has been read and when the fleet cannot be read. A
    process that writes no heartbeat (a CLI command) is not counted."""
    from server.auth.machines import fleet_at

    return await fleet_at(ch, STORES_MIGRATION)


async def require_fleet_reads_stores(ch: Any) -> None:
    """OVERLOADED (retry) unless every live process reads stores: the guard on creating a
    store and on making a member shared-only, whose rows an older build reads as a
    namespace with no chunks, and on pinning or moving a member (`pin.pin`,
    `move.move_out`), whose lease hand-off waits for every live process to report
    the key's revision, which a build below the stores migration never does."""
    from server.core.errors import OverloadedError

    if not await fleet_reads_stores(ch):
        raise OverloadedError(
            "not every process reads multi-branch repositories yet; retry once the rollout is done",
            retry_after_s=30,
        )


async def reached(repo: Any, key: str, rev: int) -> bool:
    """Every live process of every deployment has read `key` at `rev` or later (the
    `code_store_reads/` document it reported): False when a live process reported none,
    when no heartbeat has been read and when the fleet cannot be read."""
    from server.core import instances

    live = await instances.read_live(repo._ch, all_deployments=True)
    if not live:
        return False
    reads = await repo.store_reads()
    return all(reads.get(str(r["instance_id"]), {}).get(key, 0) >= rev for r in live)


# A process that reported its reads and has not been seen for an hour is gone: its document
# is swept (`control_state.sweep_dead`, run by the leader's heartbeat sweep).
_READS_GONE_AFTER_S = 3600.0  # not a setting: the age past which an unreported process is gone


async def _reads_are_dead(doc: Any) -> bool:
    import time

    from server.core import instances
    from server.core.ch import get_client

    if time.time() - float(doc.body.get("at") or 0) < _READS_GONE_AFTER_S:
        return False
    live = await instances.read_live(get_client(), all_deployments=True)
    return doc.key.removeprefix(READS_PREFIX) not in {str(r["instance_id"]) for r in live}


control_state.register_dead(READS_PREFIX, _reads_are_dead)

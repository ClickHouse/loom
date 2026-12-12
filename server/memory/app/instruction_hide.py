"""Per-replica caches of the instruction-file refs a request may read.

`org_has_refs_cached` answers whether an org holds any ref, so an org that never synced
reads nothing on `memory.get`. A sync calls `forget` for its org, so this replica serves what
it just wrote; another replica catches up within the TTL.
"""

from __future__ import annotations

from server.core.ttl_cache import TtlCache
from server.memory.store import instructions as store

# A memory as the hide matches a served hit: namespace, agent, user, session, key and the
# hash prefix its marker carries.
StatedKey = tuple[str, str, str, str, str, str]

# (org, repo_id) → the present and kept refs of the repository, each with the bits of the
# clients that load its file.
_PRESENT: TtlCache[tuple[str, str], dict[StatedKey, int]] = TtlCache(
    60.0, name="memory.instruction_refs_present", maxsize=4096, weigh=len, maxweight=500_000
)
# org → whether it holds any ref.
_ORG: TtlCache[str, bool] = TtlCache(60.0, name="memory.instruction_refs_org", maxsize=4096)


async def org_has_refs_cached(org: str) -> bool:
    """Whether the org holds any ref, cached 60 s per replica (raises on a failed read)."""
    has = _ORG.get(org)
    if has is None:
        has = await store.org_has_refs(org)
        _ORG.put(org, has)
    return has


def forget(org: str) -> None:
    """After a sync wrote refs for `org`: drop this replica's cached refs of the org."""
    _PRESENT.pop_where(lambda key, _value: key[0] == org)
    _ORG.put(org, True)

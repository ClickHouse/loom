"""Statements over the store control state: the keys of loom.control_state under the
`code_store/` prefix (one per repository's store, holding its whole control state),
its `code_store_reads/` keys (the revisions of those keys each live process has read) and
loom.code_store_intents (a writer's pin on a path of a store).

They are the lower half of the Keeper implementation of `CodeStoreControl`
(`server/code/app/index/store_control/keeper`): the code that decides when to run them is
there, and no other module names these tables (`tests/unit/test_store_control_guard.py`).
Kept a `CodeRepo` mixin, as every statement family is, so the state machine reaches them
through the repository it is handed. The key statements are `server.core.control_state`'s
(a strict compare-and-set per key); what a body holds is this feature's.
"""

from __future__ import annotations

import time
from typing import Any, Literal

from server.code.store.index.base import CodeRepoBase
from server.core.ch import sequential_reads
from server.core.control_state import ControlStore, Versioned, control_state, mutate, write
from server.core.datetimes import naive_utc_now

# The keys of the stores in loom.control_state (migration 261; the store state lives in
# the control-state table, server/core/control_state.py).
STORE_KEY_PREFIX = "code_store/"
# The key revisions each live process has read: one document per process in loom.control_state.
READS_PREFIX = "code_store_reads/"
# The writers' pins on a store's paths (migration 263).
INTENTS_TABLE = "loom.code_store_intents"
# The registry an earlier build kept (migration 263), read once to load the keys; its
# loom.code_registry_versions (migration 265) is read by nobody.
EARLIER_REGISTRY_TABLE = "loom.code_stores"
# The registry versions an earlier build's processes reported (migration 265): read by nobody.
EARLIER_VERSIONS_TABLE = "loom.code_registry_versions"

# A store row on a path no intent younger than the grace pins, as a `WHERE` term (binds
# `org`, `store`, `pinned_after`).
PATH_NOT_PINNED_BY_INTENT = f"""path NOT IN (
    SELECT path FROM {INTENTS_TABLE} FINAL
    WHERE org = {{org:String}} AND store = {{store:String}}
      AND at > {{pinned_after:DateTime64(3)}})"""

StoreKey = Versioned


class StoreControlStatements(CodeRepoBase):
    """The statements over the store control tables."""

    def _keys(self) -> ControlStore:
        return control_state(self._ch)

    async def store_keys(self) -> list[StoreKey]:
        """Every key of a store, one statement (a key per repository)."""
        return await self._keys().read_prefix(STORE_KEY_PREFIX)

    async def store_key(self, key: str) -> StoreKey | None:
        """One key as it reads now, None when it holds none."""
        return await self._keys().read(key)

    async def create_store_key(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """Create the key and answer the revision written, False when there is one."""
        return await self._keys().create(key, body)

    async def cas_store_key(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Replace the body of `key` while it is at `rev` and `gen`; True when this write landed."""
        return await self._keys().cas(key, rev, gen, body)

    async def report_store_reads(self, instance_id: str, reads: dict[str, int]) -> None:
        """The key revisions this process has read: one document per process."""

        async def decide(_cur: Versioned | None) -> Any:
            return write({"reads": {k: int(v) for k, v in reads.items()}, "at": time.time()}, None)

        await mutate(self._keys(), READS_PREFIX + instance_id, decide)

    async def store_reads(self) -> dict[str, dict[str, int]]:
        """instance id -> the key revisions that process last reported reading."""
        return {
            d.key.removeprefix(READS_PREFIX): {str(k): int(v) for k, v in d.body["reads"].items()}
            for d in await self._keys().read_prefix(READS_PREFIX)
        }

    async def earlier_registry_rows(self) -> list[dict[str, Any]]:
        """Every row of loom.code_stores, the registry an earlier build kept (migration 263):
        the source of the one-time load into the keys (`keeper.legacy`)."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            f"""
            SELECT org, namespace, row_kind, store, repository, repo_key, git_remote,
                   trunk_namespace, id_seed, profile_digest, rho_admit, rho_evict,
                   external, pinned, active, updated_at
            FROM {EARLIER_REGISTRY_TABLE} FINAL
            ORDER BY org, namespace
            """
        )
        return rows

    async def pin_store_paths(self, org: str, store: str, paths: list[str]) -> None:
        """An intent per path: the writer is about to adopt or write the path's chunks
        in `store`. A pin younger than the grace keeps every store row on the path."""
        if not paths:
            return
        at = naive_utc_now()
        await self._ch.insert(
            INTENTS_TABLE,
            [{"org": org, "store": store, "path": p, "at": at} for p in sorted(set(paths))],
        )

    async def delete_store_intents(self, org: str, store: str) -> int:
        """Every intent of `store` (the store's purge; the TTL reaps them otherwise)."""
        params = {"org": org, "store": store}
        with sequential_reads():
            row = await self._ch.query_one(
                f"SELECT count() AS n FROM {INTENTS_TABLE} "
                "WHERE org = {org:String} AND store = {store:String}",
                params,
            )
        n = int((row or {}).get("n") or 0)
        if n:
            where = "org = {org:String} AND store = {store:String}"
            await self._ch.execute(f"DELETE FROM {INTENTS_TABLE} WHERE {where}", params)
            await self._require_intents_gone(where, params)
        return n

    async def _require_intents_gone(self, where: str, params: dict[str, Any]) -> None:
        """The delete of intents did not take if any row is left: the step fails, and runs
        again, never recorded as done over rows that stay."""
        from server.code.store.index.store_reclaim import StoreRowsRemain

        with sequential_reads():
            row = await self._ch.query_one(
                f"SELECT count() AS n FROM {INTENTS_TABLE} WHERE {where}", params
            )
        if int((row or {}).get("n") or 0):
            raise StoreRowsRemain([INTENTS_TABLE])

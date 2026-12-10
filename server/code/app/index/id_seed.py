"""The seed a namespace's chunk ids are computed with (`chunker.Chunk.chunk_id`).

A namespace's seed is its own name, unless it was built from a base: it then keeps
the base's seed (`code_index_state` key `chunk_id_seed`), so the chunk rows it copied
keep their ids and an unchanged chunk of a file it ingests later keeps its id and its
vector. The seed is fixed when the build from a base starts and never moves.

The ingest pass loads every namespace's seed once per run (`refresh`); a read that fails
keeps the seeds already loaded and fails the pass when none was ever loaded, and a
namespace with no row uses its name.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("loom.code_index.id_seed")

SEED_KEY = "chunk_id_seed"

# (org, namespace) -> seed, for the namespaces whose seed is not their own name.
_SEEDS: dict[tuple[str, str], str] = {}
# Whether a read has ever filled `_SEEDS`: before it, a failed read leaves every seed at
# its own name, so the pass is an error.
_loaded = False


def seed_for(org: str, ns: str) -> str:
    """The seed `ns` computes its chunk ids with."""
    return _SEEDS.get((org, ns)) or ns


def remember(org: str, ns: str, seed: str) -> None:
    """Use `seed` for `ns` in this process from now on (the build that wrote it)."""
    if seed and seed != ns:
        _SEEDS[(org, ns)] = seed
    else:
        _SEEDS.pop((org, ns), None)


async def refresh(repo: Any) -> None:
    """Load every namespace's seed row in one read, with the two rows that say whether the
    seed is still the build's. A namespace whose row is gone (its erasure purged it) goes
    back to its own name. A namespace that carries a head and a seed cursor was finished by
    a build that is not the seed's — an N-1 replica after a rollout reads no seed row,
    builds the branch in full under the namespace's own name and writes no clear — so its
    seed state goes here, where the read already is (`seed.clear`): left armed over those
    rows it would send the next ingest of every file it touches into the base's namespace
    (rolling-upgrades rule 4). No gate on the fleet stands between the two: the branch is
    seeded whatever the replicas read, and the residue is what the mixed window costs.

    A read that fails fails the pass when no seed was ever loaded: every namespace would be
    at its own name and a branch's copied chunks would be re-chunked under new ids. With
    seeds loaded the failure keeps them, and the map the read builds replaces the loaded
    one whole, never cleared first."""
    global _loaded
    from server.code.app.index.seed import CURSOR_KEY as SEED_CURSOR_KEY
    from server.code.app.index.seed import clear

    try:
        rows = await repo.state_values_for_keys([SEED_KEY, "git_head", SEED_CURSOR_KEY])
        fresh = {
            (org, ns): seed for (org, ns), seed in rows[SEED_KEY].items() if seed and seed != ns
        }
        settled = [
            key for key in fresh if rows["git_head"].get(key) and rows[SEED_CURSOR_KEY].get(key)
        ]
    except Exception as e:  # the seeds already loaded stand until the next run
        if not _loaded:
            raise
        logger.warning("chunk id seeds not read: %s", e)
        return
    for org, ns in settled:
        logger.info(
            "chunk id seed: %s/%s was finished by another build; its seed state goes", org, ns
        )
        await clear(repo, org, ns)
        fresh.pop((org, ns))
    _SEEDS.clear()
    _SEEDS.update(fresh)
    _loaded = True


def reset() -> None:
    """Test hook: forget every loaded seed."""
    global _loaded
    _SEEDS.clear()
    _loaded = False

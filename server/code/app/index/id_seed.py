"""The seed a namespace's chunk ids are computed with (`chunker.Chunk.chunk_id`).

A namespace's seed is its own name, unless it was built from a base: it then keeps
the base's seed (`code_index_state` key `chunk_id_seed`), so the chunk rows it copied
keep their ids and an unchanged chunk of a file it ingests later keeps its id and its
vector. The seed is fixed when the build from a base starts and never moves.

The ingest pass loads every namespace's seed once per run (`refresh`); a read that fails
logs a warning and keeps the seeds already loaded, and a namespace with no row uses its
name. A process that has never read the seeds does not know which namespaces have one:
after a failed first read `unknown()` says so, and the pass writes no entry until a read
succeeds.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("loom.code_index.id_seed")

SEED_KEY = "chunk_id_seed"

# (org, namespace) -> seed, for the namespaces whose seed is not their own name.
_SEEDS: dict[tuple[str, str], str] = {}

# Whether a read of the seed rows has ever succeeded in this process, and whether the last
# read failed before any had: then which namespaces hold a seed is not known.
_loaded = False
_unknown = False


def unknown() -> bool:
    """True while this process has never read the seed rows and its last read failed: an
    entry written now would take its chunk ids from its own name, and lose a copied
    chunk's inherited id."""
    return _unknown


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
    (rolling-upgrades rule 4). The cursor alone finds the namespace, not the seed row: a
    `clear` that stopped after the seed row went and before the cursor did leaves a cursor
    with a head, and the next refresh settles it again. No gate on the fleet stands between
    the two: the branch is seeded whatever the replicas read, and the residue is what the
    mixed window costs.

    A cursor of `finish` is the seed's own build publishing only when the head was written
    by that build (`seed.publishing`): its cursor goes and its seed stays. An older build
    that took the branch after the cursor was written and built it in full looks the same
    from the cursor, so the writer of the head tells them apart. The map is built aside and
    swapped in, with the loaded flag, as the last step, after every awaited write has
    finished. A read or a write that fails logs a warning and leaves the in-memory state as
    it was: the seeds already loaded stand, and a process that has loaded none is still
    unknown. A write that already landed stays: `clear` writes the cursor last, so a
    failure before it leaves the head and the cursor in place. A cursor of `giving_up` is a
    phase like any other here."""
    from server.code.app.index.seed import CHOOSE, FINISH, clear, publishing
    from server.code.app.index.seed import CURSOR_KEY as SEED_CURSOR_KEY

    global _loaded, _unknown
    try:
        rows = await repo.state_values_for_keys([SEED_KEY, "git_head", SEED_CURSOR_KEY])
        fresh = {
            (org, ns): seed for (org, ns), seed in rows[SEED_KEY].items() if seed and seed != ns
        }
        # A `choose` cursor holds no seed yet: a namespace that has a head is not the seed's.
        settled = [
            key
            for key, cursor in rows[SEED_CURSOR_KEY].items()
            if cursor and cursor != CHOOSE and rows["git_head"].get(key)
        ]
        for org, ns in settled:
            if rows[SEED_CURSOR_KEY][(org, ns)] == FINISH and await publishing(repo, org, ns):
                await repo.set_state(org, ns, SEED_CURSOR_KEY, "")
                continue
            logger.info(
                "chunk id seed: %s/%s was finished by another build; its seed state goes", org, ns
            )
            await clear(repo, org, ns)
            fresh.pop((org, ns), None)
    except Exception as e:  # noqa: BLE001 — the seeds already loaded stand until the next run
        logger.warning("chunk id seeds not read: %s", e)
        _unknown = not _loaded
        return
    _SEEDS.clear()
    _SEEDS.update(fresh)
    _loaded, _unknown = True, False


def reset(*, loaded: bool = False) -> None:
    """Test hook: forget every loaded seed; `loaded` says a read has succeeded."""
    global _loaded, _unknown
    _SEEDS.clear()
    _loaded, _unknown = loaded, False

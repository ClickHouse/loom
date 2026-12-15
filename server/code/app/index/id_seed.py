"""The seed a namespace's chunk ids are computed with (`chunker.Chunk.chunk_id`).

A namespace's seed is its own name, unless it was built from a base: it then keeps
the base's seed (`chunk_id_seed` in the namespace's seed document, `seed_state`), so the
chunk rows it copied keep their ids and an unchanged chunk of a file it ingests later keeps
its id and its vector. The seed is fixed when the build from a base starts and never moves.

The ingest pass loads every namespace's seed once per run (`refresh`); a read that fails
logs a warning and keeps the seeds already loaded, and a namespace with no document uses its
name. A process that has never read the seeds does not know which namespaces have one:
after a failed first read `unknown()` says so, and the pass writes no entry until a read
succeeds.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

logger = logging.getLogger("loom.code_index.id_seed")

# (org, namespace) -> seed, for the namespaces whose seed is not their own name.
_SEEDS: dict[tuple[str, str], str] = {}

# Whether a read of the seed documents has ever succeeded in this process, and whether the last
# read failed before any had: then which namespaces hold a seed is not known.
_loaded = False
_unknown = False

# A `remember` call made while a refresh is awaiting: its sequence number, key and seed,
# applied after the refresh swaps its snapshot in so a build's seed is never lost.
_SEQ = 0
_REMEMBERED: list[tuple[int, tuple[str, str], str]] = []


def unknown() -> bool:
    """True while this process has never read the seed documents and its last read failed: an
    entry written now would take its chunk ids from its own name, and lose a copied
    chunk's inherited id."""
    return _unknown


def seed_for(org: str, ns: str) -> str:
    """The seed `ns` computes its chunk ids with."""
    return _SEEDS.get((org, ns)) or ns


def remember(org: str, ns: str, seed: str) -> None:
    """Use `seed` for `ns` in this process from now on (the build that wrote it)."""
    global _SEQ
    _SEQ += 1
    _REMEMBERED.append((_SEQ, (org, ns), seed))
    if len(_REMEMBERED) > 4096:
        del _REMEMBERED[:-2048]
    if seed and seed != ns:
        _SEEDS[(org, ns)] = seed
    else:
        _SEEDS.pop((org, ns), None)


async def refresh(repo: Any) -> None:
    """Load every namespace's seed in one read of the seed documents, with the heads that
    say whether the seed is still the build's. A namespace whose document is gone (its
    erasure deleted it) goes back to its own name. The first refresh of a process brings the
    seed state an earlier build kept in `code_index_state` rows into documents
    (`seed_state.load_earlier`).

    A namespace that carries a head and a phase that holds copied rows was finished by a
    build that is not the seed's — an N-1 replica after a rollout reads no seed document,
    builds the branch in full under the namespace's own name and ends none — so its seed state
    goes here, where the read already is (`seed.clear`, one write): left armed over those rows
    it would send the next ingest of every file it touches into the base's namespace
    (rolling-upgrades rule 4). No gate on the fleet stands between the two: the branch is
    seeded whatever the replicas read, and the residue is what the mixed window costs.

    A phase of `finish` is the seed's own build publishing only when the head was written
    by that build (`seed.publishing`): the document completes and its seed stays. An older
    build that took the branch after the phase was written and built it in full looks the
    same from the phase, so the writer of the head tells them apart. The map is built aside
    and swapped in, with the loaded flag, as the last step, after every awaited write has
    finished. A read or a write that fails logs a warning and leaves the in-memory state as
    it was: the seeds already loaded stand, and a process that has loaded none is still
    unknown."""
    from server.code.app.index import seed_state
    from server.code.app.index.seed import clear, publishing

    global _loaded, _unknown
    snapshot = _SEQ
    try:
        await seed_state.load_earlier(repo)
        docs = await seed_state.read_all()
        heads = (await repo.state_values_for_keys(["git_head"]))["git_head"]
        fresh = {
            key: str(doc["chunk_id_seed"])
            for key, doc in docs.items()
            if doc.get("chunk_id_seed") and doc["chunk_id_seed"] != key[1]
        }
        for (org, ns), doc in docs.items():
            if doc.get("phase") not in seed_state.UNPUBLISHED or not heads.get((org, ns)):
                continue
            if doc["phase"] == seed_state.FINISH and await publishing(repo, org, ns):
                with contextlib.suppress(seed_state.SeedMoved):
                    await seed_state.complete(org, ns, built_from=str(doc.get("base") or ""))
                continue
            logger.info(
                "chunk id seed: %s/%s was finished by another build; its seed state goes", org, ns
            )
            await clear(org, ns)
            fresh.pop((org, ns), None)
    except Exception as e:  # noqa: BLE001 — the seeds already loaded stand until the next run
        logger.warning("chunk id seeds not read: %s", e)
        _unknown = not _loaded
        return
    overlay: dict[tuple[str, str], str] = {}
    for seq, key, seed in _REMEMBERED:
        if seq > snapshot:
            overlay[key] = seed
    _SEEDS.clear()
    _SEEDS.update(fresh)
    for (org, ns), seed in overlay.items():
        if seed and seed != ns:
            _SEEDS[(org, ns)] = seed
        else:
            _SEEDS.pop((org, ns), None)
    _REMEMBERED.clear()
    _loaded, _unknown = True, False


def reset(*, loaded: bool = False) -> None:
    """Test hook: forget every loaded seed; `loaded` says a read has succeeded."""
    global _loaded, _unknown, _SEQ
    _SEEDS.clear()
    _REMEMBERED.clear()
    _SEQ = 0
    _loaded, _unknown = loaded, False

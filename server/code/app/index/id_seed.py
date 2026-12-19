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

import asyncio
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
# Snapshots of the refreshes in flight, so a remember made while one awaits survives every
# refresh that started before it; a per-loop lock serializes the reads and installs.
_REFRESH_ACTIVE: list[int] = []
_REFRESH_LOCK: asyncio.Lock | None = None
_REFRESH_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


def _refresh_lock() -> asyncio.Lock:
    """The per-loop lock serializing refreshes, so one install cannot overtake another."""
    global _REFRESH_LOCK, _REFRESH_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _REFRESH_LOCK is None or _REFRESH_LOCK_LOOP is not loop:
        _REFRESH_LOCK = asyncio.Lock()
        _REFRESH_LOCK_LOOP = loop
    return _REFRESH_LOCK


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
    erasure deleted it) goes back to its own name.

    A `finish` document whose head was written is a publication the seed's finish did not
    complete: the call died between `git_head` and the document's completion. The refresh
    completes it (`seed_state.complete`) only when the document is still the one it read
    (`(epoch, rev)`), carries a head and that head is the namespace's `git_head`: a document
    another writer moved, or a publication the document did not record, is left alone. A
    document left in another running phase while the namespace already has a head was
    finished by a build that is not the seed's (an N-1 replica's full build): the refresh
    settles its copied residue and inherited seed (`seed_state.settle`), at the generation
    it read. A `heal` document whose recorded head differs from the namespace's `git_head`
    is a live rewind (the document advanced to `heal` at the moved head before the
    watermark is cleared): it stays unpublished and is not settled.

    The map is built aside and swapped in, with the loaded flag, as the last step, after
    every awaited write has finished. A read or a write that fails logs a warning and
    leaves the in-memory state as it was: the seeds already loaded stand, and a process
    that has loaded none is still unknown."""
    from server.code.app.index import seed_state

    global _loaded, _unknown
    snapshot = _SEQ
    _REFRESH_ACTIVE.append(snapshot)
    try:
        async with _refresh_lock():
            try:
                docs = await seed_state.read_all_versioned()
                # The head and the detail that says whether a build or a manual writer
                # moved it are one row version, read in one statement: two reads could
                # pair a head of one version with the detail of the next.
                head_rows = (await repo.state_rows_for_keys(["git_head"]))[0]["git_head"]
                fresh = {
                    key: str(doc.body["chunk_id_seed"])
                    for key, doc in docs.items()
                    if doc.body.get("chunk_id_seed") and doc.body["chunk_id_seed"] != key[1]
                }
                from server.code.app.common import head_is_publication

                settled: set[tuple[str, str]] = set()
                for (org, ns), doc in docs.items():
                    body = doc.body
                    phase = body.get("phase")
                    head_row = head_rows.get((org, ns))
                    head = str(head_row.get("value") or "") if head_row is not None else ""
                    # A head under an open phase is a publication only when a build wrote
                    # it (`common.head_is_publication`); an operator's `code.reindex`
                    # detail keeps the seed open, as `common._publication` reads it.
                    published = (
                        bool(head)
                        and head_row is not None
                        and head_is_publication(phase, str(head_row.get("detail") or ""))
                    )
                    if phase == seed_state.FINISH:
                        if not published or head != str(body.get("head") or ""):
                            continue
                        with contextlib.suppress(seed_state.SeedMoved):
                            await seed_state.complete(
                                org,
                                ns,
                                expect_generation=seed_state.generation(doc),
                                built_from=str(body.get("base") or ""),
                            )
                    elif phase in seed_state.RUNNING and phase != seed_state.FINISH and published:
                        moved_head = str(body.get("head") or "")
                        rewinding = (
                            phase == seed_state.HEAL and bool(moved_head) and moved_head != head
                        )
                        # A seed document left in a running phase while the namespace has a
                        # head was finished by a build that is not the seed's (an N-1
                        # replica's full build): its copy residue and inherited seed go. A
                        # live rewind is not that: its heal document names the moved head
                        # while the old watermark is still there until the rewind clears it,
                        # and settling it would drop the seed and publish copied rows.
                        if not rewinding and await seed_state.settle(
                            org, ns, expect_generation=seed_state.generation(doc)
                        ):
                            settled.add((org, ns))
                for key in settled:
                    fresh.pop(key, None)
            except Exception as e:  # noqa: BLE001 — the seeds already loaded stand until next run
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
            _loaded, _unknown = True, False
    finally:
        _REFRESH_ACTIVE.remove(snapshot)
        oldest = min(_REFRESH_ACTIVE) if _REFRESH_ACTIVE else _SEQ
        _REMEMBERED[:] = [entry for entry in _REMEMBERED if entry[0] > oldest]


async def confirm(org: str, ns: str) -> None:
    """Read the seed `ns` computes its chunk ids with from its own document, and use it:
    the entry's owner calls this before the pass writes the entry. `refresh`'s snapshot
    is per pass and per process: another process that finished the branch after it was
    read, or a read that failed and left the older map standing, would have the entry
    written with its own name and lose the ids its copied chunks carry. A document with
    no inherited seed (none, or a settled one) puts the entry back on its name. A read
    that fails raises: the caller defers the entry."""
    from server.code.app.index import seed_state

    body = await seed_state.body(org, ns)
    seed = str(body.get("chunk_id_seed") or "")
    remember(org, ns, seed if seed != ns else "")


def reset(*, loaded: bool = False) -> None:
    """Test hook: forget every loaded seed; `loaded` says a read has succeeded."""
    global _loaded, _unknown, _SEQ, _REFRESH_LOCK, _REFRESH_LOCK_LOOP
    _SEEDS.clear()
    _REMEMBERED.clear()
    _REFRESH_ACTIVE.clear()
    _REFRESH_LOCK = None
    _REFRESH_LOCK_LOOP = None
    _SEQ = 0
    _loaded, _unknown = loaded, False

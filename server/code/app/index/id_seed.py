"""The seed a namespace's chunk ids are computed with (`chunker.Chunk.chunk_id`).

A namespace's seed is its own name, unless it was built from a base: it then keeps
the base's seed (`chunk_id_seed` in the namespace's seed document, `seed_state`), so the
chunk rows it copied keep their ids and an unchanged chunk of a file it ingests later keeps
its id and its vector. The seed is fixed when the build from a base starts and never moves.

Whoever writes a namespace's chunks reads its seed first (`confirm`): the ingest pass once
per entry, `loom code backfill` and `loom code reconcile --heal` for the branch they run on.
"""

from __future__ import annotations

# (org, namespace) -> seed, for the namespaces whose seed is not their own name.
_SEEDS: dict[tuple[str, str], str] = {}


def seed_for(org: str, ns: str) -> str:
    """The seed `ns` computes its chunk ids with."""
    return _SEEDS.get((org, ns)) or ns


def remember(org: str, ns: str, seed: str) -> None:
    """Use `seed` for `ns` in this process from now on, its own name for ''."""
    if seed and seed != ns:
        _SEEDS[(org, ns)] = seed
    else:
        _SEEDS.pop((org, ns), None)


async def confirm(org: str, ns: str) -> None:
    """Read the seed `ns` computes its chunk ids with from its own document, and use it.
    A document left at `finish` is completed first when the branch is published. A read
    that fails raises, and so does a completion another pass holds: the caller writes
    nothing of `ns`."""
    from server.code.app.index import seed_state

    body = await seed_state.body(org, ns)
    if body.get("phase") == seed_state.FINISH:
        await _complete_published(org, ns)
    remember(org, ns, str(body.get("chunk_id_seed") or ""))


async def _complete_published(org: str, ns: str) -> None:
    """Complete a build that died between `git_head` and the document's completion. Such a
    branch is read and walked as published, so no step of its build runs again, and its
    next commit would move the head off the build's own. Any other head under `finish` is
    the build's to replace (`seed.build_step`)."""
    from server.code.app.index import seed_state
    from server.code.app.index.entry_lock import pass_lease
    from server.code.store.index import CodeRepo

    async with pass_lease("code_seed", org, ns):
        body = await seed_state.body(org, ns)
        rows, _now = await CodeRepo().state_rows_for_keys(["git_head"], pairs=[(org, ns)])
        head = rows["git_head"].get((org, ns))
        if (
            body.get("phase") == seed_state.FINISH
            and head is not None
            and head["detail"] == "seeded"
            and head["value"] == body.get("head")
        ):
            await seed_state.complete(org, ns, built_from=str(body.get("base") or ""))


def reset() -> None:
    """Test hook: forget every seed."""
    _SEEDS.clear()

"""The seed a namespace's chunk ids are computed with (`chunker.Chunk.chunk_id`).

A namespace's seed is its own name, unless it was built from a base: it then keeps
the base's seed (`chunk_id_seed` in the namespace's seed document, `seed_state`), so the
chunk rows it copied keep their ids and an unchanged chunk of a file it ingests later keeps
its id and its vector. The seed is fixed when the build from a base starts and never moves.

Whoever writes a namespace's chunks reads its seed first (`confirm`): the ingest pass once
per entry, `loom code backfill` and `loom code reconcile --heal` for the branch they run on.
"""

from __future__ import annotations

from typing import Any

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


async def confirm(org: str, ns: str) -> dict[str, Any]:
    """Read the seed `ns` computes its chunk ids with from its own document, and use it;
    the document's body. A read that fails raises: the caller writes nothing of `ns`."""
    from server.code.app.index import seed_state

    body = await seed_state.body(org, ns)
    remember(org, ns, str(body.get("chunk_id_seed") or ""))
    return body


def reset() -> None:
    """Test hook: forget every seed."""
    _SEEDS.clear()

"""The one embed entry point of knowledge writes: an embedding input whose vector the
namespace's live chunks already hold under the embedder's model keeps that vector, and
only the others reach the embedder, in one call.

The key is the sha256 of the embedding input (`chunking.embed_input_digest`), the chunk
row's `embed_input_sha256`, read under the write's own org, namespace, model and width: no
namespace, org or model reuses another's vector, and a retired, erased or held chunk's
vector is never read. The vectors are read from the namespace's coded copy, and from the
chunks of a readable shadow, whose copy may lack one (`vector_copy.complete`).
The lookup reads first the write's own addresses that hold a document, which answers a
re-send, a revision, an edit and a re-chunk, then the namespace for the few inputs still
missing (a text moved to another address), where that read stays under
`vector_copy.PROBE_ROWS_READ`. In a mirror, the first read also takes the copies the
namespace's other mirrored sources keep of the write's items, whatever the number of inputs
missing, so a later source's copy of an item reuses an earlier copy's vectors. A lookup
that fails embeds what it did not find, as a write with nothing stored does.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from server.core.error_summary import error_summary
from server.core.naming import is_mirror_name
from server.knowledge.app import dependency_holds
from server.knowledge.domain import vector_copy
from server.knowledge.domain.chunking import embed_input_digest
from server.knowledge.domain.sources import same_address_copies
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store import source_access as access_repo
from server.knowledge.store import vector_copy as copy_repo
from server.llm import embedding_route
from server.observability import metrics

if TYPE_CHECKING:
    from server.embedding import Embedder

log = logging.getLogger(__name__)

# The write path, a metric label.
ReusePath = Literal[
    "upsert",
    "bulk_add",
    "worker_put",
    "worker_put_batch",
    "sync",
    "discussion",
    "ingest",
    "rechunk",
]

# Past this many digests the bloom filter on `embed_input_sha256` skips few granules, so a
# namespace-wide probe would read the namespace's whole range for the model.
PROBE_MAX = 16  # not a setting: the bloom filter's false-positive rate fixes it


@dataclass(frozen=True, slots=True)
class Embedded:
    # One per input text, in order.
    vectors: list[list[float]]
    # Inputs answered by a stored vector.
    reused: int
    # Distinct inputs sent to the embedder.
    embedded: int


@dataclass(slots=True)
class Tally:
    """The inputs every `embed_reusing` call inside a `tally()` block answered from a stored
    vector and sent to the embedder, summed as `Embedded` counts them."""

    reused: int = 0
    embedded: int = 0


_tally: ContextVar[Tally | None] = ContextVar("vector_reuse_tally", default=None)


@contextmanager
def tally() -> Iterator[Tally]:
    """Count the reused and the embedded inputs of the block's `embed_reusing` calls, for a
    caller that reports them per write (`loom rechunk`), whatever write path embeds."""
    counted = Tally()
    token = _tally.set(counted)
    try:
        yield counted
    finally:
        _tally.reset(token)


async def embed_reusing(
    org: str,
    namespace: str,
    embedder: Embedder,
    texts: Sequence[str],
    *,
    source_uris: Sequence[str],
    copies_of: Sequence[str],
    path: ReusePath,
    reuse: bool | Sequence[bool] = True,
) -> Embedded:
    """A vector per text by `embedder`, each input the namespace's live chunks hold under
    `embedder.model_name` reused. `source_uris`: the addresses the write stores these
    inputs at that may hold a document, whose live chunks are read first. `copies_of`:
    every address the write stores at, live or not; in a mirror, the copies the
    namespace's other mirrored sources keep of those items are read with `source_uris`,
    and outside one nothing more is. Then at most `PROBE_MAX` digests still missing are
    read namespace-wide, in a namespace small enough for that read, and more are embedded
    without it. `reuse` says whether a stored vector may stand for an input, of every
    input at once (False for a writer that must re-derive) or of each in turn: an input it
    is False for is embedded, with every input of the same text. Identical inputs are
    embedded once, by the org's embedding route when it carries the namespace's text. The
    embedder's errors propagate; the deployment embedder's answer ends a hold of it
    (`dependency_holds.answered`)."""
    if not texts:
        return Embedded([], 0, 0)
    digests = [embed_input_digest(t) for t in texts]
    each = [reuse] * len(digests) if isinstance(reuse, bool) else reuse
    anew = {d for d, r in zip(digests, each, strict=True) if not r}
    reusable = [d for d in digests if d not in anew]
    stored = (
        await _lookup(org, namespace, embedder, reusable, source_uris, copies_of, path)
        if reusable
        else {}
    )
    missing = list(dict.fromkeys(d for d in digests if d not in stored))
    vectors = dict(stored)
    if missing:
        text_of = dict(zip(digests, texts, strict=True))
        with embedding_route.storing(org, namespace), embedding_route.noting() as routed:
            fresh = await embedder.embed_many([text_of[d] for d in missing])
        # The deployment's embedder answered: a hold of it ends. A write whose vectors were
        # all reused, or that its org's route embedded, asked it nothing, so it ends none.
        if not routed:
            dependency_holds.answered("embedder")
        vectors.update(zip(missing, fresh, strict=True))
    reused = sum(d in stored for d in digests)
    if (counted := _tally.get()) is not None:
        counted.reused += reused
        counted.embedded += len(missing)
    return Embedded([vectors[d] for d in digests], reused=reused, embedded=len(missing))


async def _lookup(
    org: str,
    namespace: str,
    embedder: Embedder,
    digests: list[str],
    source_uris: Sequence[str],
    copies_of: Sequence[str],
    path: ReusePath,
) -> dict[str, list[float]]:
    """The stored vectors of `digests`, counted by outcome. A failed lookup keeps what the
    lookups before it found."""
    model, dim = embedder.model_name, embedder.dim
    wanted = sorted(set(digests))
    found: dict[str, list[float]] = {}
    failed = False
    try:
        # A readable shadow keeps its chunks' vectors; every other namespace's are its copy's.
        from_copy = vector_copy.complete(namespace)
        listed = set(source_uris)
        if copies_of and is_mirror_name(namespace):
            # The other sources' copies are read in the statement of the write's own
            # address: in the chunks they sort beside it, in the copy its address bloom
            # filter finds them.
            listed.update(same_address_copies(copies_of, await _registrations(org, namespace)))
        if listed:
            found = await copy_repo.vectors_by_input(
                org, namespace, model, dim, wanted, from_copy=from_copy, source_uris=sorted(listed)
            )
        missing = [d for d in wanted if d not in found]
        if 0 < len(missing) <= PROBE_MAX:
            found |= await copy_repo.vectors_by_input(
                org, namespace, model, dim, missing, from_copy=from_copy
            )
    except Exception as e:  # noqa: BLE001 — a lookup that cannot answer embeds what it did not find
        failed = True
        log.warning(
            "vector reuse lookup failed on %s (%s); embedding the rest", path, error_summary(e)
        )
    hits = sum(d in found for d in digests)
    metrics.record_embed_reuse(
        path=path, model=model, hits=hits, misses=len(digests) - hits, lookup_failed=failed
    )
    return found


async def _registrations(org: str, mirror: str) -> list[str]:
    """The ids of the active mirrored sources of the namespace that holds `mirror`, worker
    copies included, read where the storage authority keeps them and never cached: a
    source added a moment ago is seen on its first write."""
    owner = (await mirrors_repo.owners_of([(org, mirror)])).get((org, mirror))
    if owner is None:
        return []
    rows = await access_repo.active_sources(org, [owner], workers=True)
    return [str(r["source_id"]) for r in rows]

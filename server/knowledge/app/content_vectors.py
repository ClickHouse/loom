"""A content writer's vectors (docs/architecture/content-shards.md#vectors-of-record): the
chunks of a new version whose embedding inputs the document's live version already
embedded keep those vectors, so an edited document keeps vector search for its unchanged
chunks and only the others are queued. The writer's batch calls `reuse` with the version's
document keys it unwrapped.

Each `vectors` row a batch inserts gets its `vector_codes` row in the same batch, and so
does each stored vector of a version the batch codes again (a narrowing, a widening, a
restore), under the index the batch's bucket gives its version's group (`to_code`). Each
code row joins its nearest list of its model's newest complete generation on the shard,
read just before the batch sends its code rows (`code_rows`), so a batch that codes into
one generation alone was sent before the next one's centres were visible, and while a
training builds the next generation each row is coded into both
(docs/architecture/content-shards.md#code-rows). A restore's replay of a batch log, which
carries no code rows, codes its batches with the same two calls, and so does a writer's
close of a batch that did not land, for the versions it left coded under a group their
heads do not name.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import numpy as np

from server.core import ch
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_seal import DocumentKey, input_digest
from server.knowledge.domain.content_vectors import match
from server.knowledge.domain.vector_lists import Centres, ChunkVector, Generation
from server.knowledge.store import content_vectors as store
from server.knowledge.store import vector_codes as code_store


@dataclass(frozen=True)
class NewChunk:
    """A chunk of the new version: its number, its embedding input and its hidden flag and
    passage."""

    chunk: int
    embed_input: str
    hidden: bool = False
    hidden_passage: int = 0


@dataclass(frozen=True)
class Version:
    """A version of a document under the namespace's model, with its document key."""

    content_version: int
    key: DocumentKey


async def reuse(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    model: str,
    *,
    live: Version | None,
    new: Version,
    chunks: Sequence[NewChunk],
) -> list[dict[str, Any] | None]:
    """For each of `chunks`, the `vectors` row of the new version that reuses the `live`
    version's vector embedded from the same input, its digest taken under the new
    version's key, or None for a chunk to embed. One read of the live version's vectors,
    by its key prefix, and none for a document with no live version: no other document's
    or version's vector is read."""
    if live is None or not chunks:
        return [None] * len(chunks)
    stored = await store.of_version(client, org_id, ns_id, doc_key, live.content_version, model)
    found = match(stored, [input_digest(live.key, c.embed_input) for c in chunks])
    return [
        None
        if s is None
        else store.vector_row(
            org_id,
            ns_id,
            doc_key,
            new.content_version,
            c.chunk,
            model,
            s.vector.values.tolist(),
            s.vector.scale,
            input_digest(new.key, c.embed_input),
            hidden=c.hidden,
            hidden_passage=c.hidden_passage,
        )
        for c, s in zip(chunks, found, strict=True)
    ]


class ToCode(NamedTuple):
    """A chunk version's vector that a batch inserts a code row for, and its version's
    access-group index in the batch's bucket."""

    vector: ChunkVector
    group_index: int


async def to_code(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    models: Sequence[str],
    rows: Mapping[str, Sequence[Mapping[str, Any]]],
    again: Collection[tuple[bytes, int]],
    groups: Mapping[tuple[bytes, int], bytes],
) -> list[ToCode]:
    """What a batch whose rows are `rows` codes: each `vectors` row it inserts, and each
    stored vector under `models` of the versions `again` (doc_key, content_version) that it
    codes again, one keyed read for them all. Each takes the index the batch's
    `access_groups` rows give its version's group, as `groups` names it; a version whose
    group the batch does not intern, one the shard does not hold and which admits nobody,
    gets no code row. A batch, and a replay of its log, codes again
    `vector_lists.recoded` of its heads and the heads before it, under
    `vector_lists.group_of` of the same."""
    index = {bytes(r["access_group"]): int(r["group_index"]) for r in rows.get("access_groups", ())}
    found: dict[tuple[bytes, int, int, str], ChunkVector] = {}
    if again:
        for v in await code_store.vectors_of(client, org_id, ns_id, again, models):
            found[(v.doc_key, v.content_version, v.chunk, v.model)] = v
    for r in rows.get("vectors", ()):
        v = ChunkVector(
            bytes(r["doc_key"]),
            int(r["content_version"]),
            int(r["chunk"]),
            str(r["model"]),
            np.asarray(r["vector"], dtype=np.int8),
        )
        found[(v.doc_key, v.content_version, v.chunk, v.model)] = v
    out = []
    for v in found.values():
        group = groups.get((v.doc_key, v.content_version))
        if group is not None and group in index:
            out.append(ToCode(v, index[group]))
    return out


@dataclass
class SliceLists:
    """A writer bucket's slice centres: under each model, the generations its batches code
    into and their centres, each loaded again once that generation or its newest `ins_time`
    changes, so a centre the compaction pass recomputed replaces the one held."""

    loaded: dict[tuple[str, int], tuple[Generation, Centres]] = field(default_factory=dict)

    async def current(
        self, client: ch.ContentShardClient, org_id: int, ns_id: int, models: Sequence[str]
    ) -> dict[str, list[Centres | None]]:
        """Each of `models`' generations a batch codes into as the shard holds them now: the
        newest complete one's centres, None for a space with none (its one list), then those
        of the generation a training builds, when one does (`vector_lists.training`). One
        read of the generations, and a read of a generation's centres only when they
        changed."""
        found = await code_store.generations(client, org_id, ns_id)
        kept: dict[tuple[str, int], tuple[Generation, Centres]] = {}

        async def load(g: Generation) -> Centres:
            held = self.loaded.get((g.model, g.generation))
            if held is None or held[0] != g:
                held = (g, await code_store.centres(client, org_id, ns_id, g.model, g.generation))
            kept[(g.model, g.generation)] = held
            return held[1]

        out: dict[str, list[Centres | None]] = {}
        for model in models:
            done = vector_lists.newest_complete(found, model)
            into: list[Centres | None] = [None if done is None else await load(done)]
            building = vector_lists.training(found, model)
            if building is not None:
                into.append(await load(building))
            out[model] = into
        self.loaded = kept
        return out


async def code_rows(
    lists: SliceLists,
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    chunks: Sequence[ToCode],
) -> list[dict[str, Any]]:
    """The code rows of `chunks`: each one's sign code, in its nearest list of its model's
    newest complete generation on the shard as `lists` reads it now, or the one list of a
    space with no complete generation, and while a training builds the next generation in
    its nearest list of that one too. The assignment runs off the event loop: a batch of a
    few thousand chunks against a trained slice's lists takes seconds of CPU."""
    if not chunks:
        return []
    models = sorted({c.vector.model for c in chunks})
    centres = await lists.current(client, org_id, ns_id, models)
    out = []
    for model in models:
        mine = [c for c in chunks if c.vector.model == model]
        values = np.stack([c.vector.values for c in mine])
        for into in centres[model]:
            listed = await asyncio.to_thread(vector_lists.assign, into, values)
            out += [
                code_store.code_row(org_id, ns_id, c.vector, list_=list_, group_index=c.group_index)
                for c, list_ in zip(mine, listed, strict=True)
            ]
    return out


__all__ = ["NewChunk", "SliceLists", "ToCode", "Version", "code_rows", "reuse", "to_code"]

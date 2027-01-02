"""Checked semantic knowledge for a stack, with complete ordinary selections."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from server import embedding
from server.core.field_classes import Cut
from server.core.label_scope import LabelScope
from server.core.read_envelope import LegCoverage
from server.embedding.bound import fit_search_query
from server.embedding.embedder import Embedder
from server.knowledge.app import (
    content_hit_documents,
    content_search,
    field_masking,
    hit_documents,
    pg_serving,
    search,
    source_search,
)
from server.knowledge.app.knowledge_search import not_noise
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.knowledge.app.search_legs import LegPools, Serving, read_fusion
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_corpus import LostCorpus
from server.knowledge.app.source_ranking import ordinary_families
from server.knowledge.app.source_search_passes import SearchPasses
from server.knowledge.app.source_search_proofs import SearchProofs
from server.llm import embedding_route
from server.llm.embedding_route import Reads
from server.memory.app.agent_rules import request_rule_agent, served_hits
from server.memory.domain.assistant_rules import hits_to_ask
from server.memory.domain.provenance import fenced_class
from server.observability import degradations


@dataclass
class StackKnowledge:
    hits: list[ChunkHit]
    _ordinary: list[ChunkHit]
    proofs: SearchProofs | None
    lost: bool = False
    # Whether the source of each hit that may be a worker's copy is syncing, by the
    # `(namespace, source_uri)` that stores it (`hit_documents.source_states`).
    source_states: dict[tuple[str, str], str] = field(default_factory=dict)

    def ordinary(self) -> list[ChunkHit]:
        if self.proofs is not None:
            self.proofs, self.lost = None, True
            self.hits = self._ordinary
        return self.hits

    def fresh(self) -> bool:
        return self.proofs is None or self.proofs.fresh()

    async def current(self) -> list[ChunkHit]:
        if self.proofs is not None:
            proof = self.proofs
            try:
                await proof.check()
                if not proof.fresh():
                    raise LostCorpus()
            except LostCorpus:
                return self.ordinary()
        return self.hits


async def _select(
    hits: list[ChunkHit], wider: list[ChunkHit] | None, agent: str, top_k: int
) -> tuple[list[ChunkHit], bool]:
    used_wide = False

    async def saved(_width: int) -> list[ChunkHit]:
        nonlocal used_wide
        used_wide = True
        if wider is None:
            raise LostCorpus()
        return wider

    selected = await served_hits(hits, saved, lambda hit: hit.tags, agent, top_k, keep=not_noise())
    return selected, used_wide


async def _masked(org: str, hits: Sequence[ChunkHit]) -> list[ChunkHit]:
    """`hits` with the values of a field class hidden from the request masked in each
    one's text, under the item that stores it and cut on both sides, as a search hit's
    `content` is (`field_masking.mask_texts`). A text is masked once however many of
    `hits` hold it, so a hit two selections hold is counted once; a hit the masking leaves
    whole is the one passed in. Called once the hits are chosen: selection reads the
    stored text."""

    def text_of(hit: ChunkHit) -> tuple[tuple[str, str], int, str]:
        return hit.stored_at or (hit.namespace, hit.source_uri), hit.chunk_idx, hit.content

    texts = list(dict.fromkeys(text_of(hit) for hit in hits))
    masked = await field_masking.mask_texts(
        org, [(item, (content,)) for item, _, content in texts], "search", cut=Cut.BOTH
    )
    shown = {text: content for text, (content,) in zip(texts, masked, strict=True)}
    return [
        hit if (content := shown[text_of(hit)]) == hit.content else replace(hit, content=content)
        for hit in hits
    ]


async def _seed_vector(
    embedder: Embedder, org: str, namespace: str, seed: str, plan: ReadPlan
) -> list[float]:
    """The vector of `seed`. Mirrored copies are a mirror's text: a plan that reads them
    names no single namespace, and no org's route carries the seed."""
    reads = Reads.unnamed(org) if plan.marked else Reads.of(org, (namespace,))
    with embedding_route.reading(reads):
        return await embedder.embed(await fit_search_query(embedder, seed))


def content_chunk_hits(answer: content_search.ContentAnswer) -> list[ChunkHit]:
    """A content search's page as the stack's knowledge hits, in its order: each passage a
    chunk hit of its document's version at its head's revision, scored by the fused score,
    with the class its text is read by (`fenced_class`, as `search._provenance` names it)
    and its section's noise label. A content search keeps no vector distance, so each
    distance is 1, as a hit no leg measured reads."""
    return [
        ChunkHit(
            namespace=h.namespace,
            source_uri=h.source_uri,
            chunk_idx=h.chunk,
            content=h.text,
            tags=list(h.tags),
            distance=1.0,
            doc_version=h.content_version,
            score=h.score,
            source_class=fenced_class(h.source_class),
            revision=h.revision,
            noise=h.noise,
        )
        for h in answer.hits
    ]


async def content_ranked(
    org: str,
    namespace: str,
    seed: str,
    width: int,
    principals: frozenset[bytes],
    *,
    labels: LabelScope | None = None,
) -> tuple[list[ChunkHit], list[LegCoverage]]:
    """The stack's ordinary knowledge read of a content namespace: a page of `width`
    passages of `content_search.search` for `seed`, as a caller of `principals` reads them,
    with the search's coverage, which names a shard it lost or a namespace it left out.
    The stack's read is semantic alone, so the search ranks by its vector leg alone: no
    lexical or glossary leg runs, and a passage with no vector is not served. The search
    checks each passage's head, so what it answers is served (`pg_serving.served_search`
    reads the heads of main's chunks). The summary reads the coverage's `unembedded` entry
    in a hybrid search's words ("searched by its words alone"), which do not describe this
    read: it reads no term. No path calls it until the content tier's cutover routes the
    stack's read here."""
    answer = await content_search.search(
        org,
        [namespace],
        seed,
        principals,
        limit=width,
        lexical_weight=0.0,
        labels=labels,
        vector_only=True,
    )
    return content_chunk_hits(answer), answer.coverage


async def content_collect(
    org: str,
    namespace: str,
    agent: str,
    seed: str,
    top_k: int,
    plan: ReadPlan,
    principals: frozenset[bytes],
    *,
    labels: LabelScope | None = None,
) -> tuple[StackKnowledge, list[LegCoverage]]:
    """`collect` of a content namespace, with the search's coverage: the passages of the
    namespace and, under a marked plan, of the mirrors its sources' copies are in
    (`ReadPlan.sources`), each ranked by `content_ranked`'s vector leg alone and chosen as
    `collect` chooses them, widening to the rule hits' width when the first page is short
    of them. The search judges each mirrored copy by the plan as it reads it
    (`access_scope.shown_sources`), so no proof is kept to check again, and, as a content
    search counts none, nothing counts the copies of the sources the plan leaves out. Each
    copy's source state is read off its head
    (`content_hit_documents.content_source_states`). No path calls it until the content
    tier's cutover routes the stack's read here."""
    if plan.org != org:
        raise ValueError("document read scope changed")
    mirrors = sorted({mirror for mirror, _ in plan.sources}) if plan.marked else []
    agent = request_rule_agent(agent)
    coverage: list[LegCoverage] = []

    async def ordinary(width: int) -> list[ChunkHit]:
        answer = await content_search.search(
            org,
            [namespace, *mirrors],
            seed,
            principals,
            limit=width,
            lexical_weight=0.0,
            labels=labels,
            mirrors=dict.fromkeys(mirrors, plan),
            vector_only=True,
        )
        coverage[:] = answer.coverage
        return content_chunk_hits(answer)

    first = await ordinary(top_k)
    selected = await _masked(
        org,
        await served_hits(first, ordinary, lambda hit: hit.tags, agent, top_k, keep=not_noise()),
    )
    states = await content_hit_documents.content_source_states(org, selected)
    return StackKnowledge(selected, selected, None, source_states=states), coverage


async def collect(
    org: str, namespace: str, agent: str, seed: str, top_k: int, plan: ReadPlan
) -> StackKnowledge:
    """Keep semantic widths distinct; marked readers collect each width once. Under a
    plan whose sources the request's per-item scope leaves out, all of them or those a
    collection limit refuses, the first width counts the copies of theirs its pass would
    have served (`source_search.count_left_out`); the caller wraps the whole read in
    `ReadPlan.counting`."""
    if plan.org != org:
        raise ValueError("document read scope changed")
    embedder = embedding.get_embedder()
    vector = await _seed_vector(embedder, org, namespace, seed, plan)
    agent = request_rule_agent(agent)

    def query(width: int) -> HybridSearchQuery:
        return HybridSearchQuery(org, (namespace,), embedder.model_name, vector, width)

    captured: list[LegPools] = []
    fusion = read_fusion(1.0)

    async def ordinary(width: int) -> list[ChunkHit]:
        async def ranked(size: int) -> list[ChunkHit]:
            actual = query(size)
            hits = await search.hybrid_search(actual)
            captured[:] = [LegPools(actual, {"semantic": hits}, size, fusion)]
            return hits

        return (await pg_serving.served_search(org, ranked, width))[0]

    async def collect_pass(width: int, served: Serving) -> None:
        serving, fallback = served
        await passes.collect(
            captured[0].query,
            serving,
            legs=("semantic",),
            fallback=fallback,
            top_k=width,
            fusion=fusion,
        )

    first = await ordinary(top_k)

    async def unmarked() -> StackKnowledge:
        selected = await _masked(
            org,
            await served_hits(
                first, ordinary, lambda hit: hit.tags, agent, top_k, keep=not_noise()
            ),
        )
        states = await hit_documents.source_states(org, selected)
        return StackKnowledge(selected, selected, None, source_states=states)

    if not (plan.left_out_sources or plan.marked):
        return await unmarked()
    legs = captured[0]
    # The count and the first served pass share one read of the serving heads.
    served = await legs.serving(first)
    if plan.left_out_sources:
        # A served pass is shadowed only by the ordinary heads it reads beside the copies.
        await source_search.count_left_out(
            plan, legs.query, legs=("semantic",), ordinary=ordinary_families(served[0])
        )
    if not plan.marked:
        return await unmarked()
    passes = SearchPasses(plan)
    await collect_pass(top_k, served)
    width = hits_to_ask(top_k)
    wider = None
    if width > top_k:
        try:
            wider = await ordinary(width)
            await collect_pass(width, await captured[0].serving(wider))
        except Exception as err:  # noqa: BLE001 — a wider ordinary failure must preserve the usable first pass
            degradations.partial("memory.stack", "knowledge_short", err)
            wider = None
    pools = await passes.finish()
    mixed = [[ranked.chunk for ranked in pool] for pool in pools]
    fallback = [[ranked.chunk for ranked in pool] for pool in passes.ordinary()]
    mixed_wide = mixed[1] if len(mixed) > 1 else None
    ordinary_wide = fallback[1] if len(fallback) > 1 else None
    output, used_wide = await _select(mixed[0], mixed_wide, agent, top_k)
    passes.restrict_proofs(pools[:2] if used_wide else pools[:1])
    baseline, _ = await _select(fallback[0], ordinary_wide, agent, top_k)
    # One masking and one read for both selections: the ordinary one is served after a
    # lost proof.
    shown = await _masked(org, [*output, *baseline])
    result = StackKnowledge(
        shown[: len(output)],
        shown[len(output) :],
        passes.proofs if passes.proofs.mirrored else None,
        source_states=await hit_documents.source_states(org, shown),
    )
    await result.current()
    return result

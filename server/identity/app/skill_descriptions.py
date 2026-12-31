"""Read peer listing descriptions and compare a checked or saved skill against them.

A published skill is shown to sessions as its 96-character listing description. This
module reads the served, listed skills of the checked namespace (gated on the caller's
`viewer` reach and the request's label scope), combines them with the server's built-in
skills, and delegates to `server.identity.domain.skill_descriptions.description_findings`.

Exact matching uses the instruction sync's word normalization and always runs. Semantic
matching runs only when the server has a semantic embedder and the namespace's (or
cluster's) calibration holds a positive `instruction_close_threshold`; otherwise, or if
embedding fails or times out, it falls back to exact matching alone.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import numpy as np

from server.core.ch import own_write_reads
from server.core.naming import target_of
from server.embedding.documents import fit_inputs
from server.embedding.embedder import get_embedder, no_semantic_embedder
from server.identity.domain.skill_descriptions import (
    ListedSkill,
    description_findings,
    peer_order,
    same_listing_words,
)
from server.identity.domain.skill_drafts import by_skill
from server.identity.domain.skill_format import Note, listing_description
from server.identity.domain.skill_state import NEVER_DECIDE, VOIDING, fold
from server.identity.store import skills as repo
from server.llm import embedding_route
from server.memory.app.embedder_calibration import resolve_calibration
from server.observability import degradations
from server.observability.otel import traced

# not a setting: fits inside the check's latency budget, matching instructions_plan.EMBED_TIMEOUT_S
EMBED_TIMEOUT_S = 3.0


async def _served_peers(org: str, namespace: str, self_name: str) -> list[ListedSkill]:
    """The published, listed skills of `namespace` other than `self_name`, read only when
    the caller may list `namespace`."""
    from server.identity.app.skills import reach

    readable, _writable, _ = await reach(org, [namespace])
    if not readable:
        return []
    with own_write_reads():
        acts = await repo.last_acts_but(org, readable, NEVER_DECIDE, every=VOIDING)
    peers: list[ListedSkill] = []
    for (ns, name), rows in by_skill(acts).items():
        if ns == namespace and name == self_name:
            continue
        served = fold(rows).served
        if served is None or not bool(served.row["listed"]):
            continue
        desc = str(served.row["description"])
        if listing_description(desc):
            peers.append(ListedSkill(namespace=ns, name=name, description=desc, builtin=False))
    return peers


async def _similarities(
    org: str, namespace: str, draft_shown: str, peers: Sequence[ListedSkill]
) -> dict[ListedSkill, float] | None:
    """Cosine similarity of `draft_shown` against each peer's listing description, or None
    if the embedder fails or times out. The peers are `namespace`'s skills and the built-in
    ones, so an org's embedding route judges the call as text stored in `namespace`, the
    draft and the built-in descriptions with it."""
    texts = [draft_shown, *(listing_description(p.description) for p in peers)]
    try:
        with traced("skills.description_embed"), embedding_route.storing(org, namespace):
            embedder = get_embedder()
            vectors = await asyncio.wait_for(
                embedder.embed_many(await fit_inputs(embedder, texts, path="memory")),
                timeout=EMBED_TIMEOUT_S,
            )
    except Exception as e:  # noqa: BLE001 — semantic check is additive; exact matching stands
        degradations.partial("identity", "skill_description_close_embed_unavailable", e)
        return None
    if len(vectors) != len(texts):
        return None
    arr = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    unit = np.divide(arr, norms, out=np.zeros_like(arr), where=norms > 0)
    sims = unit[0] @ unit[1:].T
    return {peer: float(sims[i]) for i, peer in enumerate(peers)}


async def close_description_findings(
    org: str,
    namespace: str,
    name: str,
    description: str,
    *,
    listed: bool,
    builtins: Sequence[ListedSkill],
) -> list[Note]:
    """`description_close` findings for a checked or saved skill package."""
    draft_shown = listing_description(description)
    if not (listed and name and draft_shown):
        return []
    team_peers = await _served_peers(org, namespace, name)
    peers = peer_order([*team_peers, *builtins])
    if not peers:
        return []
    unmatched = [
        p for p in peers if not same_listing_words(draft_shown, listing_description(p.description))
    ]
    close_scores: dict[ListedSkill, float] | None = None
    threshold: float | None = None
    if unmatched and not no_semantic_embedder():
        calibration = await resolve_calibration(org, target_of(namespace))
        if calibration is not None and calibration.instruction_close_threshold > 0:
            threshold = calibration.instruction_close_threshold
            close_scores = await _similarities(org, namespace, draft_shown, unmatched)
    return description_findings(
        namespace,
        name,
        description,
        peers,
        listed=listed,
        close_scores=close_scores,
        threshold=threshold,
    )

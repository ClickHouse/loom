"""The rolling window a source's copies are kept under
(docs/architecture/source-governance.md#rolling-sources), for every caller that decides by
it: a native source's from its kind and options (`rolling.rolling_of`), and a source a
worker feeds from its terms in force, its spec's declared contract tightened by its card's
terms (`conformance.worker_terms`, `rolling.worker_window`). A caller that reads the window
here never takes a worker-fed source as unbounded for want of its terms.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.ch import decision_reads
from server.knowledge.app import conformance
from server.knowledge.domain import rolling
from server.knowledge.domain.contract_choice import CardContract, card_contract
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source, json_object
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store

Fed = tuple[KnowledgeSource, Mapping[str, Any]]  # a worker-fed source and its sync state


def window(
    src: KnowledgeSource, detail: Mapping[str, Any], card: CardContract
) -> rolling.Rolling | None:
    """The window `src`'s copies are kept under: a native source's (`rolling.rolling_of`),
    a worker-fed source's from its terms in force under its sync state `detail` and its
    card's contract columns `card`. None for a source no window bounds."""
    if not is_worker_source(src):
        return rolling.rolling_of(src)
    return rolling.worker_window(conformance.worker_terms(src, detail, card.terms))


async def card_of(src: KnowledgeSource) -> CardContract:
    """The contract columns of `src`'s card, the blank contract for none; a decision read,
    which raises when the card cannot be read."""
    key = (src.namespace, src.name, src.source_id)
    with decision_reads():
        rows = await catalog_store.read_cards(src.org, [key])
    return card_contract(rows.get(key))


async def fed_windows(org: str, fed: Sequence[Fed]) -> dict[str, rolling.Rolling | None]:
    """{source id: `window`} of worker-fed sources of `org`, each with its sync state, their
    cards read at once as a decision read, which raises when they cannot be read."""
    if not fed:
        return {}
    keys = [(s.namespace, s.name, s.source_id) for s, _ in fed]
    with decision_reads():
        rows = await catalog_store.read_cards(org, keys)
    return {
        s.source_id: window(s, detail, card_contract(rows.get(key)))
        for (s, detail), key in zip(fed, keys, strict=True)
    }


async def windows(srcs: Sequence[KnowledgeSource]) -> dict[str, rolling.Rolling | None]:
    """{source id: `window`} of `srcs`: a native source's with no read, the worker-fed ones'
    from their sync states and then their cards, one read of each an org, as decision
    reads, which raise when they cannot be read."""
    out = {s.source_id: rolling.rolling_of(s) for s in srcs if not is_worker_source(s)}
    fed = [s for s in srcs if is_worker_source(s)]
    if not fed:
        return out
    with decision_reads():
        states = await store.read_states_across(
            {(s.org, s.namespace, s.name): s.source_id for s in fed}
        )
    by_org: dict[str, list[Fed]] = defaultdict(list)
    for s in fed:
        detail = json_object(states.get((s.org, s.namespace, s.name), {}).get("detail", ""))
        by_org[s.org].append((s, detail))
    for org, some in sorted(by_org.items()):
        out |= await fed_windows(org, some)
    return out


__all__ = ["Fed", "card_of", "fed_windows", "window", "windows"]

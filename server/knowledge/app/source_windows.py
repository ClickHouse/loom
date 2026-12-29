"""The rolling window a source's copies are kept under
(docs/architecture/source-governance.md#rolling-sources), for every caller that decides by
it: a native source's from its kind and options (`rolling.rolling_of`), and a source a
worker feeds (`is_assigned`) from its terms in force, its spec's declared contract
tightened by its card's terms (`conformance.worker_terms`, `rolling.worker_window`). A
caller that reads the window here never takes a worker-fed source as unbounded for want of
its terms, and every caller splits the two kinds of source alike (`split`). The sync states
and cards are decision reads at sequential consistency: a caller decides on the latest
ones, whichever replica wrote them.

A copy's window (`resolve_rolling`) is read from the source its `source_name` names, for
each reader that decides by it: a copy at a worker-fed source's addresses that neither
its stamp nor its kind marks (`rolling.unresolved_at`) is rolling only under its source's
terms in force.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core.ch import decision_reads, sequential_reads
from server.knowledge.app import conformance
from server.knowledge.domain import rolling
from server.knowledge.domain.contract_choice import CardContract, card_contract
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, json_object
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store

Fed = tuple[KnowledgeSource, Mapping[str, Any]]  # a worker-fed source and its sync state
# A copy whose window is read: the namespace its source is registered in, the address it
# is stored at and its metadata, whose `source_name` names the source.
Copy = tuple[str, str, Mapping[str, Any]]


def window(
    src: KnowledgeSource, detail: Mapping[str, Any], card: CardContract
) -> rolling.Rolling | None:
    """The window `src`'s copies are kept under: a native source's (`rolling.rolling_of`),
    a worker-fed source's from its terms in force under its sync state `detail` and its
    card's contract columns `card`. None for a source no window bounds."""
    if not is_assigned(src):
        return rolling.rolling_of(src)
    return rolling.worker_window(conformance.worker_terms(src, detail, card.terms))


async def card_of(src: KnowledgeSource) -> CardContract:
    """The contract columns of `src`'s card, the blank contract for none; a sequential
    decision read, which raises when the card cannot be read."""
    key = (src.namespace, src.name, src.source_id)
    with sequential_reads(), decision_reads():
        rows = await catalog_store.read_cards(src.org, [key])
    return card_contract(rows.get(key))


async def fed_windows(org: str, fed: Sequence[Fed]) -> dict[str, rolling.Rolling | None]:
    """{source id: `window`} of worker-fed sources of `org`, each with its sync state, their
    cards read at once as a sequential decision read, which raises when they cannot be
    read."""
    if not fed:
        return {}
    keys = [(s.namespace, s.name, s.source_id) for s, _ in fed]
    with sequential_reads(), decision_reads():
        rows = await catalog_store.read_cards(org, keys)
    return {
        s.source_id: window(s, detail, card_contract(rows.get(key)))
        for (s, detail), key in zip(fed, keys, strict=True)
    }


def split(
    details: Sequence[tuple[KnowledgeSource, Mapping[str, Any]]],
) -> tuple[dict[str, rolling.Rolling | None], dict[str, list[Fed]]]:
    """Sources, each with its sync state, split as `window` reads them: {source id:
    window} of the native ones, read with no I/O, and the worker-fed ones by org, whose
    windows wait for their cards (`fed_windows`)."""
    native = {s.source_id: rolling.rolling_of(s) for s, _ in details if not is_assigned(s)}
    fed: dict[str, list[Fed]] = defaultdict(list)
    for s, detail in details:
        if is_assigned(s):
            fed[s.org].append((s, detail))
    return native, fed


async def windows(srcs: Sequence[KnowledgeSource]) -> dict[str, rolling.Rolling | None]:
    """{source id: `window`} of `srcs`: a native source's with no read, the worker-fed ones'
    from their sync states and then their cards, one read of each per org, as sequential
    decision reads, which raise when they cannot be read."""
    fed = [s for s in srcs if is_assigned(s)]
    states: Mapping[tuple[str, str, str], Mapping[str, Any]] = {}
    if fed:
        with sequential_reads(), decision_reads():
            states = await store.read_states_across(
                {(s.org, s.namespace, s.name): s.source_id for s in fed}
            )
    out, by_org = split(
        [
            (s, json_object(states.get((s.org, s.namespace, s.name), {}).get("detail", "")))
            for s in srcs
        ]
    )
    for org, some in sorted(by_org.items()):
        out |= await fed_windows(org, some)
    return out


async def named_windows(
    org: str, names: Collection[tuple[str, str]]
) -> dict[tuple[str, str], tuple[KnowledgeSource, rolling.Rolling | None]]:
    """Each source of `org` that `names`, its `(namespace, name)` pairs, names, with its
    `window`: one registry read per pair, then one read of the worker-fed ones' sync
    states and one of their cards (`windows`); none for no names. A name no active source
    holds has no entry. A failed read raises."""
    found: dict[tuple[str, str], KnowledgeSource] = {}
    for namespace, name in sorted(names):
        if (src := await store.get_source(org, namespace, name)) is not None:
            found[namespace, name] = src
    own = await windows(list(found.values())) if found else {}
    return {key: (src, own[src.source_id]) for key, src in found.items()}


def _name(metadata: Mapping[str, Any]) -> str:
    return str(metadata.get("source_name") or "")


async def resolve_rolling[K](org: str, copies: Mapping[K, Copy]) -> dict[K, rolling.Rolling | None]:
    """The window each of `copies` is under (`rolling.document_rolling`), from the source
    its `source_name` names in the namespace given and that source's window
    (`named_windows`): one registry read per distinct source named, and one read of the
    worker-fed ones' sync states and cards. A failed read raises, and a caller that keeps
    text past a request then counts every copy as rolling."""
    held = await named_windows(
        org, {(ns, name) for ns, _, m in copies.values() if (name := _name(m))}
    )
    out: dict[K, rolling.Rolling | None] = {}
    for key, (namespace, uri, metadata) in copies.items():
        src, own = held.get((namespace, _name(metadata)), (None, None))
        out[key] = rolling.document_rolling(uri, metadata, src, own)
    return out


__all__ = [
    "Copy",
    "Fed",
    "card_of",
    "fed_windows",
    "named_windows",
    "resolve_rolling",
    "split",
    "window",
    "windows",
]

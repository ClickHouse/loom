"""The rolling window a source's copies are kept under
(docs/architecture/source-governance.md#rolling-sources), for every caller that decides by
it: a native source's from its kind and options (`rolling.rolling_of`), and a source a
worker feeds (`is_assigned`) from its terms in force, its spec's declared contract
tightened by its card's terms (`conformance.worker_terms`, `rolling.worker_window`). A
caller that reads the window here never takes a worker-fed source as unbounded for want of
its terms, and every caller splits the two kinds of source alike (`split`). The registry
rows, sync states and cards are decision reads at sequential consistency: a caller decides
on the latest ones, whichever replica wrote them.

A copy's window (`resolve_rolling`) is read from the active source that wrote it: for a
copy at an assigned source's addresses the source its address names, whose terms in force
decide (`rolling.document_rolling`), so a copy that neither its stamp nor its kind marks
(`rolling.unresolved_at`) is rolling only under those terms. A removed source is not
found: its removal blanked its card, so its terms would read as its declared ones alone,
and each copy it left is under the default window until the copy is purged. A suite pin,
`loom decisions extract` and the decision mining worker judge a stamped copy by that
window too. The ask and the curator read it only for a copy its row does not mark, and
the restatement check of a mined decision takes the window its run read; all three count
a copy its row marks as rolling with no read (`rolling.marked`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core.ch import decision_reads, sequential_reads
from server.knowledge.app import conformance
from server.knowledge.domain import rolling
from server.knowledge.domain.assigned_source import copy_source_id, is_copy_address
from server.knowledge.domain.contract_choice import CardContract, card_contract
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, json_object
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store

Fed = tuple[KnowledgeSource, Mapping[str, Any]]  # a worker-fed source and its sync state
Held = tuple[KnowledgeSource, rolling.Rolling | None]  # a source and its `window`
# A copy whose window is read: the namespace its source is registered in (for a mirrored
# copy the namespace the mirror serves, not the mirror's), the address it is stored at and
# its metadata, whose `source_name` names the source.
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
    from their sync states, one read per namespace on ClickHouse (`read_states_across`),
    and then their cards, one read per org, as sequential decision reads, which raise
    when they cannot be read."""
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


async def _held(
    org: str, names: Collection[tuple[str, str]], ids: Collection[tuple[str, str]]
) -> tuple[dict[tuple[str, str], Held], dict[tuple[str, str], Held]]:
    """The active source of `org` each `(namespace, name)` of `names` names, one registry
    read per pair, and the active source each `(namespace, source id)` of `ids` names, one
    registry read for them all; each with its `window` (`windows`). A name no active
    source holds, a removed source's id, an id whose name was assigned again since and an
    id registered in another namespace have no entry, and no window is read for them. A
    failed read raises."""
    by_name: dict[tuple[str, str], KnowledgeSource] = {}
    with sequential_reads(), decision_reads():
        for namespace, name in sorted(names):
            if (src := await store.get_source(org, namespace, name)) is not None:
                by_name[namespace, name] = src
        # The latest row of each id, so a name assigned again since never decides; a
        # removed one is dropped, as its blanked card would leave its window to its
        # declared terms.
        latest = await store.latest_by_id(org, sorted({i for _, i in ids})) if ids else []
    by_id = {
        (s.namespace, s.source_id): s
        for s in latest
        if s.active and (s.namespace, s.source_id) in ids
    }
    found = {s.source_id: s for s in (*by_name.values(), *by_id.values())}
    own = await windows(list(found.values())) if found else {}
    return (
        {key: (src, own[src.source_id]) for key, src in by_name.items()},
        {key: (src, own[src.source_id]) for key, src in by_id.items()},
    )


async def named_windows(
    org: str, names: Collection[tuple[str, str]]
) -> dict[tuple[str, str], Held]:
    """Each active source of `org` that `names`, its `(namespace, name)` pairs, names, with
    its `window` (`_held`); none for no names."""
    return (await _held(org, names, ()))[0]


def _name(metadata: Mapping[str, Any]) -> str:
    return str(metadata.get("source_name") or "")


async def resolve_rolling[K](org: str, copies: Mapping[K, Copy]) -> dict[K, rolling.Rolling | None]:
    """The window each of `copies` is under (`rolling.document_rolling`), from the active
    source that wrote it and that source's window (`_held`): for a copy at an assigned
    source's addresses the source the address names, when it is registered in the
    namespace given, all of them in one registry read; for any other copy the source its
    `source_name` names in that namespace, one registry read per distinct name; then for
    the worker-fed ones found one read of their sync states per namespace on ClickHouse
    and one of their cards. A copy whose writer is not found, a removed one included, is
    under the default window. None of these reads for no copies. A failed read raises,
    and a caller that keeps text past a request then counts every copy as rolling."""
    ids = {(ns, owner) for ns, uri, _ in copies.values() if (owner := copy_source_id(uri))}
    names = {
        (ns, name)
        for ns, uri, m in copies.values()
        if not is_copy_address(uri) and (name := _name(m))
    }
    by_name, by_id = await _held(org, names, ids)
    out: dict[K, rolling.Rolling | None] = {}
    for key, (namespace, uri, metadata) in copies.items():
        if is_copy_address(uri):
            src, own = by_id.get((namespace, copy_source_id(uri)), (None, None))
        else:
            src, own = by_name.get((namespace, _name(metadata)), (None, None))
        out[key] = rolling.document_rolling(uri, metadata, src, own)
    return out


__all__ = [
    "Copy",
    "Fed",
    "Held",
    "card_of",
    "fed_windows",
    "named_windows",
    "resolve_rolling",
    "split",
    "window",
    "windows",
]

"""Sources by name: the active source a document's `source_name` names, the names
`cost.summary` shows beside its source rows, and the sources whose work on their items it
withholds."""

from __future__ import annotations

from collections.abc import Sequence

from server.auth.context import OrgScopeFilter, admitted
from server.knowledge.domain import mining
from server.knowledge.domain.source_passes import counts_shown
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import sources as store


async def source_named(org: str, namespace: str, name: str) -> KnowledgeSource | None:
    """The active source registered as `name` in `namespace`; None for an empty name or
    a name no active source holds. A failed read raises."""
    return await store.get_source(org, namespace, name) if name else None


async def names_of(
    org: str, source_ids: Sequence[str], *, namespace: str | None, scope: OrgScopeFilter | None
) -> dict[str, str]:
    """The name of each of `source_ids` whose source lives in a namespace the summary
    reads: `namespace` when it names one, else what the org-wide `scope` admits. A removed
    source keeps its name, since its registry row stays; an id the registry no longer
    holds (its namespace erased, or its name taken by a newer source) or never held, and
    a source that lives elsewhere, have no entry. A namespace's uploads, which the mining
    worker books as a source of their own (`mining.uploads_source_id`), are named
    "Uploaded files in <namespace>"."""
    if namespace:
        found = await _found(org, source_ids, namespace)
        readable = {namespace}
    elif scope is not None:
        found = await _found(org, source_ids, None)
        readable = set(await admitted(scope, [ns for _, ns, _ in found]))
    else:
        return {}
    return {source_id: name for source_id, ns, name in found if ns in readable}


def spend_marked(src: KnowledgeSource) -> bool:
    """Whether work on `src`'s items books marked rows, whose spend goes only where a
    marked request's goes: a source whose counts no caller is shown (`counts_shown`: a
    per-item source, whose copies each item's list lets some readers read). Its decision
    mining runs and re-derivation calls write a marked worker row
    (`cost_event.write_marked_cost_event_for`), and a source worker's call that proves its
    turn is marked (`request_work.mark_mirrored`). A namespace's uploads, which the mining
    worker mines as a source of their own, are not."""
    return src.source_id != mining.uploads_source_id(src.org, src.namespace) and not (
        counts_shown(src)
    )


async def spend_kept(org: str, namespaces: Sequence[str]) -> list[tuple[str, str]]:
    """(namespace, source id) of each source among `namespaces` whose rows of
    `mining.ITEM_WORK_OPERATIONS` a summary reads when its caller is not an org admin: each
    source the registry holds as one of theirs, active or not, whose counts are shown (not
    `spend_marked`), and each namespace's uploads, which the mining worker mines as a source
    of their own. Every other row of those operations goes only where marked spend goes:
    one booked to a per-item source, whose copies each item's list lets some readers read,
    since a row booked before its rows were marked is unmarked; to an id the registry does
    not hold as that namespace's source, such as one whose name a newer source took; or to
    no source, as a row booked before the ledger named sources and a source worker's call
    that proved no turn are. One read of the registry, whatever the ledger holds and for no
    namespace too (`sources.registered_in`); a failed read raises."""
    held = await store.registered_in(org, namespaces)
    kept = {(ns, mining.uploads_source_id(org, ns)) for ns in namespaces}
    kept |= {(src.namespace, src.source_id) for src in held if not spend_marked(src)}
    return sorted(kept)


async def rederive_kept(org: str, source_ids: Sequence[str]) -> list[str]:
    """Of `source_ids`, those the window's re-derivation rows book to, each whose rows a
    summary reads when its caller is not an org admin: a source the registry holds,
    wherever it is registered, whose counts are shown (not `spend_marked`), and an id the
    registry does not hold that is a namespace's uploads id (`mining.may_be_uploads_id`:
    a registered source's id is random). A re-derivation is booked in the decision's
    namespace to a source of the namespace its documents are in, which may be another, so
    its row is judged by the id alone. Every other id's rows go only where marked spend
    goes, an empty id's included. One read of the registry over the ids, of the columns
    a source is judged by (`judged_by_id`); a failed read raises."""
    ids = sorted({s for s in source_ids if s})
    found = {src.source_id: src for src in await store.judged_by_id(org, ids)} if ids else {}
    return [
        s
        for s in ids
        if ((src := found.get(s)) is not None and not spend_marked(src))
        or (src is None and mining.may_be_uploads_id(s))
    ]


async def _found(
    org: str, source_ids: Sequence[str], namespace: str | None
) -> list[tuple[str, str, str]]:
    """(source id, its namespace, its name) for each of `source_ids` the registry names
    or that is a namespace's uploads."""
    ids = sorted({s for s in source_ids if s})
    found = await store.names_by_id(org, ids)
    named = {source_id for source_id, _, _ in found}
    return found + [
        (source_id, ns, mining.uploads_label(ns))
        for source_id, ns in (await _uploads_homes(org, ids, named, namespace)).items()
    ]


async def _uploads_homes(
    org: str, ids: Sequence[str], named: set[str], namespace: str | None
) -> dict[str, str]:
    """uploads id -> its namespace, for each of `ids` the registry does not name that is
    a namespace's uploads: `namespace`'s when the summary names one, else each read from
    its mining rows and checked against the id that namespace's uploads take."""
    left = [s for s in ids if s not in named and mining.may_be_uploads_id(s)]
    if not left:
        return {}
    if namespace:
        own = mining.uploads_source_id(org, namespace)
        return {own: namespace} if own in left else {}
    homes = await mining_store.namespaces_of(org, left)
    return {s: ns for s, ns in homes.items() if mining.uploads_source_id(org, ns) == s}

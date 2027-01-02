"""The possibly stale vocabulary entries of one namespace, as the namespace's worklist
lists them to its admins (`stale_term`)."""

from __future__ import annotations

from datetime import datetime
from typing import Final

from server.core.ch import own_write_reads
from server.identity.app.namespace_ontology import ref_view, row_refs_live
from server.identity.domain.ontology_refs import by_entry
from server.identity.store import ontology as ontology_store
from server.identity.store import ontology_refs as store
from server.memory.domain.worklist import STALE_TERM, Caller, Entry

# not a setting: past it the worklist says "1000+", as a stale section's count does
STALE_TERM_COUNT_CAP: Final = 1000


async def stale_terms(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's possibly stale entries: the count up to the cap and at most
    `limit` entries. An entry names the vocabulary entry and the worst state of its stale
    refs in repositories the caller reads (`ref_view`, failing closed), since the oldest
    of their flags, never a path, symbol or repository. An entry whose stale refs all lie
    in other repositories reads `stale_hidden` at the entry's last write, which tells of
    those refs only what `namespace.list_ontology`'s `stale_hidden` does, and comes after
    the others; so the count is the same for every admin, and the order and states are
    each caller's. Only rows of accepted entries (`namespace_ontology.row_refs_live`)
    that still store their ref count, so a retired or hidden entry, a follow of a term the
    org retired, or a removed ref leaves the list at once."""
    # a confirmation or an edit just made is seen, on any replica
    with own_write_reads():
        stored = await ontology_store.stored_refs(org, namespace)
        rows = await store.stale_rows(org, namespace)
    held = [
        r
        for r in rows
        if (e := stored.get((r["kind"], r["name"])))
        and r["declared"] in e.refs
        and await row_refs_live(org, namespace, r["kind"], r["name"], e.status)
    ]
    view = await ref_view(org, [r["declared"] for r in held])
    stale = by_entry(held, view.readable)

    def since(key: tuple[str, str]) -> datetime:
        # no readable stale ref: the entry's last write, never a time of a hidden ref
        return stale[key].since or stored[key].updated_at

    # the entries the caller can settle first, the oldest flag first
    page = sorted(stale, key=lambda k: (stale[k].since is None, since(k), k))[:limit]
    return (
        min(len(stale), STALE_TERM_COUNT_CAP),
        len(stale) > STALE_TERM_COUNT_CAP,
        [
            Entry(
                kind=STALE_TERM,
                target_kind="ontology",
                target_key=f"{kind}/{name}",
                agent="-",
                ref=f"{kind}/{name}",
                revision=None,
                state=stale[kind, name].worst,
                label=name,
                waiting_since=since((kind, name)),
            )
            for kind, name in page
        ],
    )

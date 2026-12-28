"""How many rows are kept in the caller's person's own scope: `context.pack`'s `kept`, which
a coding-agent plugin's session start asks for (`kept_count`).

A write drawn from items only some readers of its target may open is kept for its person:
stored in a shadow under a label set that holds the person's kept entry
(`label_scope.kept_entry`), whoever wrote it, a bot acting for the person included. The
count finds those label sets (`namespace_labels.kept_sets`), keeps the ones in the targets
the caller reads that the request's scope over those targets still admits, each item's list
checked as a read checks it, and counts the shadows' served rows under them in one
statement, less those the scope's removal entries leave out, stopping past `KEPT_COUNT_MAX`. A
person no list admits any more counts none of its rows; a kept row its person deleted, or
one a later version superseded, is not served. The scope is read apart from the request
(`namespace_labels.scope_apart`): it loads and checks the sets' items in a memo of its own,
so the count neither spends the item rows the request's other reads load nor depends on how
many they loaded first.

A count short of what the person reads is never answered. Where a target's grant, or a check
the scope needed, could not be verified, the scope could not read its shadows' label sets
(`shadows_unread`), or a kept set's items could not be read (`items_unchecked`), the count
raises `LabelStateUnavailable` and the pack answers no `kept`. Past a bound on the sets it
reads it raises `LabelSetsPastBound`, as it will again while they stay past it: more of the
person's sets than one read loads (`namespace_labels.SETS_READ_MAX`), more of them in the
shadow of a target the caller reads than one item check takes
(`label_scope.SHADOW_IDS_BOUND_MAX`), more label sets, every person's, in the shadows that
hold them than one read of a scope loads (`SETS_READ_MAX` again, `capped`), or more item
rows in the person's sets of the targets the caller reads than one count loads
(`label_scope.LABEL_ITEM_ROWS_LOADED_MAX`, `items_past_bound`).

The count serves no row: none of what its scope lets in is noted as served, so the run's
record of the request's reads takes none of it, its item checks mark no mirrored read and
leave the request's own per-item count as it was, a check it could not verify is heard by
the count alone, so the request's answer stays verified, and the count names no item and no
row. A request read for an audience counts none, since a kept row is read by its person
alone.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Final
from urllib.parse import urlencode

from server.auth import authz, namespace_labels, reach
from server.core import label_scope, naming
from server.knowledge.app.drafts import dashboard_origin
from server.memory.api.models_context import KeptCount
from server.memory.app import labels
from server.memory.store import reads

# not a setting: the session-start line names at most this many, and more as "10,000+"
KEPT_COUNT_MAX: Final = 10_000

_SHORT = "The rows kept in the person's own scope could not all be counted."
_PAST = "A namespace holds more label sets of the person's kept rows than one count checks."
_PAST_SHADOWS = "The namespaces of the person's kept rows hold more label sets than one read loads."
_PAST_ITEMS = "The label sets of the person's kept rows carry more items than one count checks."


async def kept_count(org: str) -> KeptCount:
    """The caller's person's kept rows in `org` that the caller still reads, at most
    `KEPT_COUNT_MAX` (`capped` when there are more), with the dashboard page that lists
    them. 0 for a request that reads as no person or for an audience. Raises
    `LabelStateUnavailable` where the count would be short (`LabelSetsPastBound` past a
    bound on the sets it reads), and what a read raises."""
    person = labels.request_person()
    if not person or reach.narrowed():
        return KeptCount(link=_link(()))
    found = await namespace_labels.kept_sets(org, person)
    readable = await authz.reach_among(org, map(naming.target_of, found))
    if readable is None:
        raise namespace_labels.LabelStateUnavailable(_SHORT)
    sets = {s: ids for s, ids in found.items() if naming.target_of(s) in readable}
    if not sets:
        return KeptCount(link=_link(()))
    if any(len(ids) > label_scope.SHADOW_IDS_BOUND_MAX for ids in sets.values()):
        raise namespace_labels.LabelSetsPastBound(_PAST)
    scope, unverified = await namespace_labels.scope_apart(org, sets)
    if unverified or scope.shadows_unread or scope.items_unchecked:
        raise namespace_labels.LabelStateUnavailable(_SHORT)
    # a cut read caches the shadow as capped, and one past it is cut again when re-read
    if not scope.capped.isdisjoint(sets):
        raise namespace_labels.LabelSetsPastBound(_PAST_SHADOWS)
    if scope.items_past_bound:
        raise namespace_labels.LabelSetsPastBound(_PAST_ITEMS)
    admitted = {s: ids.intersection(scope.shadows.get(s, ())) for s, ids in sets.items()}
    # one row past the bound, so that exactly `KEPT_COUNT_MAX` rows are not `capped`
    counted = await reads.set_row_counts(org, admitted, label=scope, cap=KEPT_COUNT_MAX + 1)
    count = sum(counted.values())
    capped = count > KEPT_COUNT_MAX
    if capped:  # the count may have stopped before a shadow that holds an admitted set
        homes = {naming.target_of(s) for s, ids in admitted.items() if ids}
    else:
        homes = {naming.target_of(s) for s in counted}
    return KeptCount(count=min(count, KEPT_COUNT_MAX), capped=capped, link=_link(homes))


def _link(homes: Collection[str]) -> str:
    """The dashboard's Memories page, in the namespace when `homes`, the namespaces that may
    hold a counted row, name one. The page has no filter for kept rows, so the link narrows
    the list no further than that namespace."""
    query = f"?{urlencode({'namespace': next(iter(homes))})}" if len(homes) == 1 else ""
    return f"{dashboard_origin()}/memories{query}"

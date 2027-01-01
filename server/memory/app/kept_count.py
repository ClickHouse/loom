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
reads it raises `LabelSetsPastBound`: more of the person's sets than one read loads
(`namespace_labels.SETS_READ_MAX`), more of them in the shadow of a target the caller reads
than one item check takes (`label_scope.SHADOW_IDS_BOUND_MAX`), more label sets, every
person's, in the shadows that hold them than one read of a scope loads (`SETS_READ_MAX`
again, `capped`), or more item rows in the person's sets of the targets the caller reads
than one count loads (`label_scope.LABEL_ITEM_ROWS_LOADED_MAX`, `items_past_bound`). It
raises it again while a bound on the person's sets, on one shadow or on the item rows holds.
A cut across several shadows is not kept: a later request reads again the cut shadow whose
own sets did not fill the read, and every shadow after it, and may load them whole.

The count serves no row: none of what its scope lets in is noted as served, so the run's
record of the request's reads takes none of it, its item checks mark no mirrored read and
leave the request's own per-item count as it was, a check it could not verify is heard by
the count alone, so the request's answer stays verified, and the count names no item and no
row. A request read for an audience counts none, since a kept row is read by its person
alone.

The count links the dashboard's Memories page on its Kept status, which lists one
namespace's kept rows (`memory.list` `kept_only`, through `kept_list_sets`), in the
namespace that holds the most counted rows, and says how many namespaces hold them. The
list serves its rows, so it cuts the person's sets by the request's own scope, whose reads
note what they serve, and refuses where it would be short as the count does. Its reads check
the items of the person's sets alone (`checking_only`), so the other sets of the shadow
neither bound nor fail it.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from typing import Final
from urllib.parse import urlencode

from server.auth import authz, namespace_labels, reach
from server.auth.fail_closed import keeping_unverified
from server.core import label_scope, naming, per_item_scope
from server.knowledge.app.drafts import dashboard_origin
from server.memory.api.models_context import KeptCount
from server.memory.app import labels
from server.memory.store import reads

# not a setting: the session-start line names at most this many, and more as "10,000+"
KEPT_COUNT_MAX: Final = 10_000

_SHORT = "The rows kept in the person's own scope could not all be read."
_PAST = "A namespace holds more label sets of the person's kept rows than one read checks."
_PAST_SHADOWS = "The namespaces of the person's kept rows hold more label sets than one read loads."
_PAST_ITEMS = "The label sets of the person's kept rows carry more items than one read checks."


async def kept_count(org: str) -> KeptCount:
    """The caller's person's kept rows in `org` that the caller still reads, at most
    `KEPT_COUNT_MAX` (`capped` when there are more), with how many namespaces hold them and
    the dashboard page that lists them. 0 for a request that reads as no person or for an
    audience. Raises `LabelStateUnavailable` where the count would be short
    (`LabelSetsPastBound` past a bound on the sets it reads), and what a read raises."""
    person = labels.request_person()
    if not person or reach.narrowed():
        return KeptCount(link=_link(""))
    found = await namespace_labels.kept_sets(org, person)
    with keeping_unverified():
        readable = await authz.reach_among(org, map(naming.target_of, found))
    if readable is None:
        raise namespace_labels.LabelStateUnavailable(_SHORT)
    sets = {s: ids for s, ids in found.items() if naming.target_of(s) in readable}
    if not sets:
        return KeptCount(link=_link(""))
    if any(len(ids) > label_scope.SHADOW_IDS_BOUND_MAX for ids in sets.values()):
        raise namespace_labels.LabelSetsPastBound(_PAST)
    scope, unverified = await namespace_labels.scope_apart(org, sets)
    if unverified or scope.shadows_unread or scope.items_unchecked:
        raise namespace_labels.LabelStateUnavailable(_SHORT)
    # a shadow whose own sets filled a read stays capped in this process's copy; a cut
    # shadow whose own sets did not fill the read is read again by the next request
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
    held = {naming.target_of(s): n for s, n in counted.items()}
    most = max(sorted(homes), key=lambda home: held.get(home, 0), default="")
    return KeptCount(
        count=min(count, KEPT_COUNT_MAX), capped=capped, namespaces=len(homes), link=_link(most)
    )


async def kept_ids(org: str, namespace: str) -> frozenset[int]:
    """The ids of the label sets of `namespace`'s derived shadow that hold the caller's
    person's kept entry: the sets `memory.list` `kept_only` may list there, whose items alone
    its reads check (`checking_only`). None for a request that reads as no person or for an
    audience. Raises `LabelSetsPastBound` past the sets one item check takes, and what the
    read raises."""
    person = labels.request_person()
    if not person or reach.narrowed():
        return frozenset()
    found = await namespace_labels.kept_sets(org, person)
    ids = found.get(naming.shadow_of(namespace), frozenset())
    if len(ids) > label_scope.SHADOW_IDS_BOUND_MAX:
        raise namespace_labels.LabelSetsPastBound(_PAST)
    return ids


def checking_only(namespace: str, ids: frozenset[int]) -> AbstractContextManager[None]:
    """Around the reads of a kept list of `namespace`, which lists the rows of the label sets
    `ids` of its shadow alone (`kept_ids`): their scopes check the items of those sets and
    read no other set that carries items (`PerItemScope.checked_sets`), so the shadow's other
    sets, other people's kept ones among them, neither bound nor fail the list. Nothing for
    no set, a list of no row."""
    if not ids:
        return nullcontext()
    checked = frozenset((naming.shadow_of(namespace), i) for i in ids)
    return per_item_scope.bound(replace(per_item_scope.current(), checked_sets=checked))


async def kept_list_sets(org: str, namespace: str) -> tuple[int, ...]:
    """The ids of the label sets of `namespace`'s derived shadow whose rows `memory.list`
    `kept_only` lists, in id order: of the person's kept sets there (`kept_ids`), those the
    request's scope of `namespace` reads, cut as `kept_count` cuts them. Read inside
    `checking_only` of those sets, as the list's reads are. None for a request that reads as
    no person or for an audience. Raises `LabelStateUnavailable` where the list would be
    short, as the count does: the scope could not read the shadow's label sets whole or check
    every item of those sets (`LabelSetsPastBound` past the label sets one read loads, the
    sets one item check takes or the item rows one read loads), and what a read raises."""
    ids = await kept_ids(org, namespace)
    if not ids:
        return ()
    shadow = naming.shadow_of(namespace)
    # The list's own scope, which its reads take: a set read on the reader's own rows alone
    # (`own_only`) is listed on those rows, as the list of every row reads it.
    scope = await label_scope.scope(org, [namespace])
    if scope.shadows_unread or scope.items_unchecked:
        raise namespace_labels.LabelStateUnavailable(_SHORT)
    if shadow in scope.capped:
        raise namespace_labels.LabelSetsPastBound(_PAST_SHADOWS)
    if scope.items_past_bound:
        raise namespace_labels.LabelSetsPastBound(_PAST_ITEMS)
    return tuple(sorted(ids.intersection(scope.readable_sets.get(shadow, ()))))


def _link(namespace: str) -> str:
    """The dashboard's Memories page on its Kept status, in `namespace` when one is named."""
    query = {"namespace": namespace, "status": "kept"} if namespace else {"status": "kept"}
    return f"{dashboard_origin()}/memories?{urlencode(query)}"

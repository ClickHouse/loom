"""The per-item check a label's items are read through (docs/architecture/labels.md,
"Per-item entries"): whether each item's current list admits the request, as a read of
the item's mirror judges its copy.

An item names a mirror and a source URI. Each live mirror maps to the namespace it mirrors
(`mirrors.owners_of`); the request must reach that namespace (`authz.row_reach`, asked
for every namespace at once), and one read plan over the namespaces left then checks every
item as a fetch of a copy by its address checks it (`source_access.ReadPlan.check`): its
document still serves it, its source's listing is current, and its list admits the
reader. A copy shared with the whole org or by link is admitted to every reader its entry
admits, though search and listing show it only to a reader its list names
(`ReadPlan.discoverable`): a row derived from it is read by whoever may fetch it. An
audience-narrowed request gets a plain plan, which admits no item. The check is installed
by `server.wiring` and run by `namespace_labels.items_admitted`, once per distinct item
per request.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Final

from server.auth import authz
from server.core import ch
from server.core.background import bounded_gather
from server.core.label_scope import ItemRef
from server.knowledge.app import source_access
from server.knowledge.store import mirrors as mirrors_repo

# The items one plan check reads, as a mirror read's bounded batch.
# not a setting: the statement size of one plan check, the same on every deployment
CHECK_BATCH: Final = 500
# The namespaces whose reach one check asks the gate about at once.
# not a setting: one request's fan-out; the client pools bound the total
REACH_CHECKS_AT_ONCE: Final = 16


async def check(org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef] | None:
    """The items of `items` whose current list admits the current request; None when an
    answer could not be verified (a namespace's reach unverified, a plan unread or a
    failed read), which admits none."""
    by_mirror: dict[str, list[ItemRef]] = defaultdict(list)
    for item in dict.fromkeys(items):
        by_mirror[item.mirror].append(item)
    if not by_mirror:
        return frozenset()
    # Which namespace's reach an item is checked against decides access: a decision read.
    with ch.decision_reads(), ch.sequential_reads():
        named = await mirrors_repo.owners_of([(org, m) for m in by_mirror], live_only=True)
    owners = {mirror: namespace for (_, mirror), namespace in named.items()}
    names = sorted(set(owners.values()))
    reach = await bounded_gather(REACH_CHECKS_AT_ONCE, (authz.row_reach(org, n) for n in names))
    if None in reach:
        return None
    readable = {n for n, reached in zip(names, reach, strict=True) if reached}
    wanted = [i for m, held in sorted(by_mirror.items()) if owners.get(m) in readable for i in held]
    if not wanted:
        return frozenset()
    plan = await source_access.prepare(org, sorted(readable))
    admitted: set[ItemRef] = set()
    for start in range(0, len(wanted), CHECK_BATCH):
        batch = wanted[start : start + CHECK_BATCH]
        found = await plan.check(
            [{"namespace": i.mirror, "source_uri": i.source_uri, "revision": 0} for i in batch],
            chunks=False,
        )
        if plan.failed or plan.unread:
            return None
        admitted.update(ItemRef(a.document["namespace"], a.document["source_uri"]) for a in found)
    return frozenset(admitted)

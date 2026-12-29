"""Per-item decisions as a reader of their collection reads them
(docs/architecture/decision-lineage.md, Per-item decisions).

A decision mined from a per-item item lives in the collection's mirror, which opens to no
token. A read of the collection folds it in only for a caller the current list of the item
it governs from admits, for the request's audience, decided by the collection's per-item
read plan (`source_access.prepare`), prepared once for the read, and serves it under the
collection's name with `access: per_item`, never the mirror's. Admission comes before the
read's limit: the mirror's ranking is widened until enough decisions are admitted or it
runs out (`first_admitted`), with no ranking read while the plan admits none or the mirror
holds no decision record (`Admission.holds_decisions`), as when no source of the
collection mined its items. A refused decision answers as missing and is never counted.
Each decision served is noted as a read of its governing item (`Admission.note_served`),
so what its reader writes from it reaches only the people that item's list admits. A read
that folds them in and fails serves its own answer alone, noted `item_decisions_dropped`
(`DROPPED`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final, Protocol

from server.core import request_work
from server.core.ch import get_client
from server.core.naming import is_mirror_name
from server.knowledge.app import mirrors, source_access, source_documents
from server.knowledge.app.source_access import ReadPlan
from server.memory.api.models_search import SEARCH_TOP_K_MAX
from server.memory.app import decision_gates
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_scope import scope_value
from server.memory.domain.lineage import citation_prefix
from server.memory.store import DecisionRecord, active_decision_records, any_decision_record

# The `access` a per-item decision is served with.
PER_ITEM: Final = "per_item"
# The degradation a read notes when its per-item pass did not answer.
DROPPED: Final = "item_decisions_dropped"
# How far the mirror's ranking is widened, each round, while too few of its decisions are
# admitted, and the widest it reads: the wire bound of a memory search.
POOL_GROWTH: Final = 4
POOL_MAX: Final = SEARCH_TOP_K_MAX


class _Keyed(Protocol):
    @property
    def memory_key(self) -> str: ...


async def item_mirrors(org: str, collections: Iterable[str]) -> dict[str, str]:
    """Each of `collections` whose per-item decisions a read folds in -> its one live
    mirror, in one read, once every live server reads a decision there through its item's
    list; none for a collection with no mirror or several, before then, and for a mirror
    itself."""
    names = [c for c in collections if not is_mirror_name(c)]
    if not names or not await decision_gates.per_item_ready():
        return {}
    return await mirrors.single_live_mirrors(org, names)


async def item_admission(org: str, collection: str) -> Admission | None:
    """The admission of the per-item decisions a caller's own read of `collection` folds
    in, held in its one live mirror (`item_mirrors`), for a read that may be served a
    mirrored copy (`source_access.serves_copies`); None, with no read, for any other read,
    and for a collection with no live mirror or several. Its plan is prepared at its first
    check (`Admission.opens`)."""
    if not source_access.serves_copies([collection]):
        return None
    mirror = (await item_mirrors(org, [collection])).get(collection, "")
    return Admission(org, collection, mirror) if mirror else None


def governing_item(record: Mapping[str, Any]) -> str:
    """The address in the mirror of the item a per-item decision is read through: its
    record's `origin_item`. '' for a decision of the whole namespace and for an orphaned
    one, whose items are all gone: no reader is admitted to either."""
    return str(record.get("origin_item") or "") if scope_value(record) else ""


def served_address(stored: str) -> str:
    """The address a reader of the collection names a copy by: its address in the mirror
    before the last `#`, which names the copy's source (`sources.mirror_uri`)."""
    return stored.rpartition("#")[0]


def served_citation(resource_id: str, mirror: str, collection: str, item: str) -> str:
    """A per-item decision's citation as a reader of `collection` reads it: a section of
    its governing `item` cited in the collection under the item's served address, and ''
    for a citation of any other document, which the caller was not checked for."""
    prefix = citation_prefix(mirror, item)
    if not item or not resource_id.startswith(prefix):
        return ""
    return citation_prefix(collection, served_address(item)) + resource_id.removeprefix(prefix)


class Admission:
    """Who reads the per-item decisions of `collection` held in `mirror`, for one read: the
    collection's per-item read plan, prepared once and kept for the read, and the keys
    judged so far, each with its active record and governing item. Every check fails
    closed: once one fails, the read admits none, those admitted by an earlier check
    included."""

    def __init__(self, org: str, collection: str, mirror: str) -> None:
        self.org, self.collection, self.mirror = org, collection, mirror
        self._plan: ReadPlan | None = None
        self._judged: set[str] = set()
        self._records: dict[str, DecisionRecord] = {}
        self._items: dict[str, str] = {}
        self._admitted: set[str] = set()

    def item(self, key: str) -> str:
        """The governing item of the judged decision at `key`; '' for none."""
        return self._items.get(key, "")

    def records(self, keys: Iterable[str]) -> list[DecisionRecord]:
        """The active records `admit` read of the judged decisions among `keys`."""
        return [r for k in keys if (r := self._records.get(k)) is not None]

    async def opens(self) -> bool:
        """Whether the read may still admit a decision: the plan, prepared at the first
        call whatever the mirror's ranking finds, serves the request mirrored copies
        (`marked`), and none of its reads failed or went unread. Preparing it marks the
        answer `mirrored`: a mark made only once a decision matched would tell a caller no
        list admits that one did. False for an audience and a request of no per-item scope.
        A service token's plan opens as any caller's, and its check admits only a decision
        whose item's list is open to anyone or, for a bot, admits what its mappings
        name."""
        return _opens(await self._prepared())

    async def undecided(self) -> bool:
        """Whether the read cannot decide who its lists admit: the plan serves the request
        mirrored copies (`marked`), but one of its reads failed or went unread, so it
        admits none (`opens`) where the caller's lists may admit some. A read that must
        not answer short for that, a stratum's draw, refuses then; a request of no
        per-item scope is not undecided, it is admitted none."""
        plan = await self._prepared()
        return plan.marked and (plan.failed or plan.unread)

    async def holds_decisions(self) -> bool:
        """Whether the mirror holds a decision record at all, in one read: `admit` admits
        no key without an active record, so a mirror no decision was mined into is never
        ranked."""
        return await any_decision_record(self.org, self.mirror, ch=get_client())

    async def admit(self, keys: Sequence[str]) -> set[str]:
        """The keys of `keys` whose decision in the mirror the caller may read: its active
        record's governing item's copy the caller's access list admits now, for the
        request's audience, from metadata alone (no text is read), the records of keys not
        judged yet read in one statement. None, with no read, while the read admits none
        (`opens`), and none once a check of the read failed."""
        plan = await self._prepared()
        if not _opens(plan):
            return set()
        fresh = sorted({k for k in keys if k not in self._judged})
        if fresh:
            rows = await active_decision_records(self.org, self.mirror, fresh, ch=get_client())
            self._judged.update(fresh)
            asked: dict[str, str] = {}
            for r in rows:
                if item := governing_item(parse_record_json(r.record_json)):
                    asked[r.memory_key], self._records[r.memory_key] = item, r
            self._items |= asked
            if asked:
                await self._check(plan, asked)
        return {k for k in keys if k in self._admitted} if _opens(plan) else set()

    def note_served(self, keys: Iterable[str]) -> None:
        """Note the governing item of each admitted decision among `keys`, those the read
        serves, as a mirrored document the read serves (`request_work.note_served_item`),
        as a read of the item's copy notes it: a write the reader draws from the decision
        is then attributed to that item, and stored only for the people its list admits.
        The item alone: noted as a namespace, the mirror would stand in place of the
        namespaces the answer names in the run's record of a read of several
        (`run_reads.served_names`)."""
        for key in keys:
            if key in self._admitted:
                request_work.note_served_item(self.mirror, self._items[key])

    async def _prepared(self) -> ReadPlan:
        """The collection's per-item read plan, prepared at the first call."""
        if self._plan is None:
            self._plan = await source_access.prepare(self.org, [self.collection])
        return self._plan

    async def _check(self, plan: ReadPlan, items: Mapping[str, str]) -> None:
        """Admit each key of `items` (key -> its governing item) whose item's copy `plan`
        admits."""
        copies = sorted({(self.mirror, item) for item in items.values()})
        found = await source_documents.admitted_copies(plan, self.collection, copies)
        opened = {
            str(a.document["source_uri"]) for a in found if a.document["namespace"] == self.mirror
        }
        self._admitted |= {key for key, item in items.items() if item in opened}


def _opens(plan: ReadPlan) -> bool:
    """Whether `plan` may admit a copy: it serves mirrored copies, and no read failed."""
    return plan.marked and not (plan.failed or plan.unread)


async def first_admitted[H: _Keyed](
    admission: Admission, rank: Callable[[int], Awaitable[Sequence[H]]], want: int
) -> list[H]:
    """The first `want` of the hits `rank(pool)` ranks in the mirror (at most `pool`, one
    per key, best first) that `admission` admits, admitted before the limit: the pool
    starts at `want` and grows POOL_GROWTH-fold, up to POOL_MAX, while fewer are admitted
    and the ranking filled it. None, with no ranking read, while the read admits none
    (`Admission.opens`) or the mirror holds no decision (`Admission.holds_decisions`), read
    once the plan is prepared, so the plan's `mirrored` mark tells no caller whether the
    mirror holds one."""
    pool = min(want, POOL_MAX)
    kept: list[H] = []
    if not (await admission.opens() and await admission.holds_decisions()):
        return kept
    while await admission.opens():
        hits = await rank(pool)
        admitted = await admission.admit([h.memory_key for h in hits])
        kept = [h for h in hits if h.memory_key in admitted]
        if len(kept) >= want or len(hits) < pool or pool >= POOL_MAX:
            break
        pool = min(pool * POOL_GROWTH, POOL_MAX)
    return kept[:want]


__all__ = [
    "DROPPED",
    "PER_ITEM",
    "POOL_MAX",
    "Admission",
    "first_admitted",
    "governing_item",
    "item_admission",
    "item_mirrors",
    "served_address",
    "served_citation",
]

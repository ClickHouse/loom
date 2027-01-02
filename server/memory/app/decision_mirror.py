"""Per-item decisions as a reader of their collection reads them
(docs/architecture/decision-lineage.md, Per-item decisions).

A decision mined from a per-item item lives in the collection's mirror, which opens to no
token. A read of the collection folds it in only for a caller the current list of the item
it governs from admits, for the request's audience, decided by the collection's per-item
read plan (`source_access.prepare`), and serves it under the collection's name with
`access: per_item`, never the mirror's. A refused decision answers as missing and is never
counted. Only a caller's own read under no audience reads one
(`source_access.serves_copies`), and each decision served is noted as a read of its
governing item (`request_work.note_served_item`), so what its reader writes from it
reaches only the people that item's list admits.

`decision.precedents` and `search.query` judge through an `Admission`, whose plan is
prepared once for the read. Admission comes before the read's limit: the mirror's ranking
is widened until enough decisions are admitted or it runs out (`first_admitted`), with no
ranking read while the plan admits none or the mirror holds no decision record
(`Admission.holds_decisions`), as when no source of the collection mined its items. A
read that folds them in and fails serves its own answer alone, noted
`item_decisions_dropped` (`DROPPED`).

The collection's other reads check through `admit`. A listing reads the collection's page,
then a bounded leg of the mirror's decisions in the same order (`read_leg`: `leg_size`
rows from the request's mirror position), admits the leg in one batched check, and merges
the two by the listing's order before its limit (`fold`). A refused decision takes no
place and sets no `more`. A page that reaches past a leg that came back full, or that
would end the listing short of it, reads the leg on (`reads_on`, `read_on`), since a row
past it may place on the page or follow it, at least quadrupling it each time up to
`MIRROR_FETCH_MAX` rows a page, in three reads on at most, never a scan: below that, a
page is the one of a mirror without the refused decisions, and a caller admitted to none
gets the page of a collection without them. A caller whose read plan binds no source
reads no leg, and a leg under a plan whose read failed raises (`read_leg`) rather than
answer an empty one, as does a check that counts (`counting_plan`, `counted_copies`,
`counted_records`). A list that reads the mirror only to admit its rows reads nothing for
a request no per-item decision can be served to (`serves_items`), and its check raises the
same way (`admit`'s `listing`). A check that counts admits no copy past its source's
recheck age that gets no live answer, and says so rather than read it as refused: the
report's checks name it unconfirmed, and a listing's count of a leg that holds one names
no number (`read_leg`).

A per-item decision is served with the words of its governing item alone, the one document
its check admitted: its outcome quote and check flags only when the quote was read said
there, and a source's title, speaker, link and place in a recording only for a source
there (`said_in_item`, `withhold_words`; `decision_trust.keep_item_words` for a read that
serves its quote and its proposed revision).

Every read made for that check runs as private work (`diagnostics.private_work`), its
statements counted nowhere. Outside private work, a request that finds a collection's
one live mirror leaves the store parts out of its `Server-Timing`
(`request_work.withhold_store_parts`), since the collection's own statements read more
bytes where a refused decision passes their skip indexes. So the `Server-Timing` and the
marks of an answer that serves no per-item decision are the same whether refused decisions
match the read or not: the request is marked as one that read a mirror only once a
decision is admitted. Its content need not be: a draw that takes an origin's share before
the check leaves a refused decision out after it, so that origin reads short (the decision
precision sample, `decision_strata`).

The audit row of a read or a review of a per-item decision names the item it governs from
by a keyed hash of its address (`item_hmac`), never the address, and the audit readers
serve the row only to a caller the decision's own check admits while the decision governs
from that item (`admitted_item_hmacs`, installed by `server.wiring`).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, Protocol

from server.auth import namespace_labels, reach
from server.core import audit_label, per_item_scope, request_work
from server.core.ch import get_client
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError
from server.core.naming import is_mirror_name
from server.knowledge.app import coverage_tally, mirrors, source_access, source_documents
from server.knowledge.app.source_access import ReadPlan
from server.memory.api.models_search import SEARCH_TOP_K_MAX
from server.memory.app import decision_gates
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_schema import is_item_key
from server.memory.domain.decision_scope import scope_value
from server.memory.domain.lineage import citation_prefix
from server.memory.store import DecisionRecord, active_decision_records, any_decision_record
from server.observability import audit
from server.operations.base import Role

# The `access` a per-item decision is served with.
PER_ITEM: Final = "per_item"
# The degradation a read notes when its per-item pass did not answer.
DROPPED: Final = "item_decisions_dropped"
# How far the mirror's ranking is widened, each round, while too few of its decisions are
# admitted, and the widest it reads: the wire bound of a memory search.
POOL_GROWTH: Final = 4
POOL_MAX: Final = SEARCH_TOP_K_MAX
# not a setting: the most mirror rows one page of a listing reads, whatever its limit
MIRROR_FETCH_MAX: Final = 1_000
# not a setting: the fewest mirror rows a read on reads (`read_on_size`), so a page of a
# small limit reaches `MIRROR_FETCH_MAX` in three reads on at most
READ_ON_MIN: Final = 64
# The label of the keyed hash the audit row of a per-item decision's read names the item it
# governs from by (`item_hmac`): a protocol constant, since another label gives every stored
# row another value and every row written before matches no item.
ITEM_AUDIT_LABEL: Final = b"per-item-read-audit"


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
    found = await mirrors.single_live_mirrors(org, names)
    if found:
        request_work.withhold_store_parts()
    return found


async def item_mirror(org: str, collection: str) -> str:
    """The mirror whose per-item decisions a read of `collection` folds in: its one live
    mirror (`mirrors.single_live_mirror`, kept for seconds, as most collections have none),
    once every live server reads a decision there through its item's list; '' with none or
    several, before then, and for a mirror itself."""
    if is_mirror_name(collection) or not await decision_gates.per_item_ready():
        return ""
    mirror = await mirrors.single_live_mirror(org, collection)
    # A private check, such as the one for an audit row, withholds nothing
    # (`request_work.withhold_store_parts`).
    if mirror:
        request_work.withhold_store_parts()
    return mirror


async def item_admission(org: str, collection: str) -> Admission | None:
    """The admission of the per-item decisions a caller's own read of `collection` folds
    in, held in its one live mirror (`item_mirror`), for a read that may be served a
    mirrored copy (`source_access.serves_copies`); None, with no read, for any other read,
    and for a collection with no live mirror or several. Its plan is prepared at its first
    check (`Admission.opens`)."""
    if not source_access.serves_copies([collection]):
        return None
    mirror = await item_mirror(org, collection)
    return Admission(org, collection, mirror) if mirror else None


async def collection_of(org: str, mirror: str) -> str:
    """The collection `mirror` mirrors (`mirrors.home_of`; `mirror` itself for a namespace
    that is no mirror), read once per request as private work: the review rights, the
    trust fields and a read by id each judge a mirror's decisions by it."""
    memo = request_work.memo("decision_mirror.collection_of")
    if (org, mirror) not in memo:
        with private_work():
            memo[(org, mirror)] = await mirrors.home_of(org, mirror)
    collection: str = memo[(org, mirror)]
    return collection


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


def said_in_item(address: tuple[str, str] | None, mirror: str, item: str) -> bool:
    """Whether words a per-item decision's source quotes, said in the document at `address`
    (its namespace and address; None where it was not read), were said in `item`, the item
    of `mirror` it governs from: the one document its check admitted the caller to. Only
    those are served with it: its outcome quote and the check flags that carry its words
    and its recording's times, a source's title, speaker, link and place in a recording,
    and a proposed revision's source title, link and text."""
    return bool(item) and address == (mirror, item)


def withhold_words(model: Any) -> None:
    """Clear the outcome quote, the other quotes beside it and the check flags `model`
    serves for a per-item decision whose quote was not read said in its governing item
    (`said_in_item`), as a listing's row, whose read reads no quoted document."""
    if getattr(model, "quote", None) is not None:
        model.quote = None
    if getattr(model, "more_quotes_count", 0):
        model.more_quotes_count, model.more_quotes = 0, []
    if getattr(model, "check_flags", None):
        model.check_flags = []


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
                self._admitted |= await _open_keys(plan, self.collection, self.mirror, asked)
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


async def _open_keys(
    plan: ReadPlan, collection: str, mirror: str, items: Mapping[str, str]
) -> set[str]:
    """The keys of `items` (key -> its governing item in `mirror`) whose item's copy `plan`
    admits, from metadata alone. A read that fails during the check leaves `plan` unread
    (`_unread`), and its caller then admits none. The tags the check sets for its own
    statements end with it (`source_documents.admitted_copies`)."""
    copies = sorted({(mirror, item) for item in items.values()})
    found = await source_documents.admitted_copies(plan, collection, copies)
    opened = {
        str(a.document["source_uri"]) for a in found if str(a.document["namespace"]) == mirror
    }
    return {key for key, item in items.items() if item in opened}


def _opens(plan: ReadPlan) -> bool:
    """Whether `plan` may admit a copy: it serves mirrored copies, and no read failed."""
    return plan.marked and not _unread(plan)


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


async def admit(
    org: str,
    collection: str,
    mirror: str,
    records: Mapping[str, Mapping[str, Any]],
    *,
    listing: bool = False,
) -> set[str]:
    """The keys of `records` (key -> its active record in `mirror`, the live mirror of
    `collection`) whose governing item's copy the caller's access list admits now, for the
    request's audience, from metadata alone: no text is read. None for a request the plan
    serves no copy (an audience, a request of no per-item scope), and none when the plan's
    read failed, as every mirror read fails closed; the check of a list (`listing`) then
    raises BackendUnavailableError instead, as `read_leg` does, so no list that left out
    the decisions it could not check reads as one that holds none. Each item is checked
    once per principal of the request (`namespace_labels.principal_memo`), under its
    per-item scope and audience: the worklist's listers and a request's other reads judge
    the same items, and a failed check is made again.

    The check itself marks nothing (`PerItemScope.checks_rows`) and its reads are counted
    nowhere (`_plan`): the request is marked as one that read a mirror
    (`request_work.mark_mirrored`) only once a key is admitted, so a refused or orphaned
    decision leaves the answer as a key nobody holds leaves it."""
    items = _items(records)
    if not items:
        return set()
    known: dict[str, bool] = namespace_labels.principal_memo("decision_mirror.admit").setdefault(
        (org, collection, mirror, namespace_labels.item_view(), reach.narrowed()), {}
    )
    asked = {key: item for key, item in items.items() if item not in known}
    opened: set[str] = set()
    if asked:
        plan = await _plan(org, collection, counting=False)
        if listing and plan is not None and _unread(plan):
            raise _unchecked()
        if plan is None or _unread(plan) or not plan.sources:
            return set()
        if (found := await _admitted(plan, collection, mirror, asked, counting=False)) is None:
            if listing:
                raise _unchecked()
            return set()
        known.update({item: key in found for key, item in asked.items()})
        opened = found
    judged = {key: item for key, item in items.items() if key not in asked and known[item]}
    return opened | _marked(mirror, judged)


def serves_items(collection: str) -> bool:
    """Whether the request's own read may be admitted to any per-item decision of
    `collection`, decided before any read as `admit` decides it (`_plan`,
    `source_access.serves_copies`): a reader that reads the mirror only to admit its rows
    reads nothing of it while this is false, so its answer is the same whatever the mirror
    holds. False under an audience, under a scope that serves no per-item content and
    outside a request."""
    return source_access.serves_copies([collection])


def _items(records: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """{key: its governing item} for each of `records` read through an item."""
    return {key: item for key, record in records.items() if (item := governing_item(record))}


async def _plan(org: str, collection: str, *, counting: bool) -> ReadPlan | None:
    """The collection's per-item read plan for a check that marks nothing: of a read that
    counts the decisions it admits (`counting`), whatever the request's per-item scope
    serves, else of one that serves them, under a scope that serves per-item content.
    None when the scope serves none, and for any read but the caller's own under no
    audience (`source_access.serves_copies`): a bot's read under a group audience, served
    copies through its bindings, reads no per-item decision. A plan that binds no source
    admits no decision, nor does one whose read failed (`_unread`). Its reads are private
    work, as the check's own are. Each caller checks under it as soon as it has read the
    decisions to check, so its first check takes the evidence the plan was prepared from
    (`read_at_once`) rather than reading it again."""
    if counting:
        checking = per_item_scope.checking_rows(serves=False)
    elif (scope := per_item_scope.current()).items is per_item_scope.Items.ADMITTED:
        checking = per_item_scope.bound(replace(scope, checks_rows=True))
    else:
        return None
    with checking, private_work():
        if not source_access.serves_copies([collection]):
            return None
        return await source_access.prepare(org, [collection], read_at_once=True)


def _unread(plan: ReadPlan) -> bool:
    """Whether a read of `plan` failed, so it admits nothing and a count under it was never
    taken."""
    return plan.failed or plan.unread


async def _admitted(
    plan: ReadPlan, collection: str, mirror: str, items: Mapping[str, str], *, counting: bool
) -> set[str] | None:
    """The keys of `items` (key -> its governing item in `mirror`) whose copy `plan`
    admits; None when the plan's read failed during the check, which admits none. A check
    that serves them marks the request once one is admitted, and serves none outside a
    request, where no answer can be marked; one that counts, or whose caller marks the ones
    it serves once it has cut its answer (`serve_admitted`), marks nothing. Each key a check
    that serves them admits is noted as a read of its governing item
    (`request_work.note_served_item`), as `Admission.note_served` notes it, so what the
    reader writes from it reaches only the people that item's list admits; a listing notes
    those of its leg before its page is cut, a leg its page sizes."""
    keys = await _open_keys(plan, collection, mirror, items)
    if _unread(plan):
        return None
    return keys if counting else _marked(mirror, {key: items[key] for key in keys})


def _marked(mirror: str, admitted: Mapping[str, str]) -> set[str]:
    """The keys of `admitted` (key -> its governing item in `mirror`), each admitted by a
    check that serves them: the request is marked once one is, and none is served outside
    a request, where no answer can be marked."""
    if not (admitted and request_work.mark_mirrored()):
        return set()
    for item in admitted.values():
        request_work.note_served_item(mirror, item)
    return set(admitted)


def serve_admitted(mirror: str, leg: Leg[Any], keys: Iterable[str]) -> set[str]:
    """The keys of `keys` among those `leg` admitted, a leg checked with no marks
    (`read_leg` with `marks` false), that its read now serves, each noted as a read of its
    governing item (`leg.records`) and the request marked once one is, as a check that
    serves marks them (`_marked`): what the reader writes from them reaches only the people
    those items' lists admit, and a decision the read left out notes nothing. None outside
    a request, where no answer can be marked, so its caller then serves none of them."""
    served = {key: governing_item(leg.records[key]) for key in keys if key in leg.admitted}
    return _marked(mirror, served)


def leg_size(limit: int) -> int:
    """The mirror rows one page of a listing of `limit` reads."""
    return min(2 * limit, MIRROR_FETCH_MAX)


def read_on_size(read: int) -> int:
    """The mirror rows a read on past `read` rows reads: three times as many, at least
    `READ_ON_MIN`, `MIRROR_FETCH_MAX` in all. Each read on at least quadruples the rows
    read, so three reach the cap from any leg."""
    return min(max(3 * read, READ_ON_MIN), MIRROR_FETCH_MAX - read)


async def counting_plan(org: str, collection: str) -> ReadPlan | None:
    """The per-item read plan of `collection` for a read that counts the per-item content
    the caller is admitted to and serves none of it (`_plan`, with `counting`), prepared
    once for each of that read's checks (`counted_copies`, `counted_records`). None for a
    caller whose plan binds no source, or that has none: such a caller is admitted to
    nothing. Raises BackendUnavailableError when its read failed, so no caller reads a
    count it never took as a refusal."""
    plan = await _plan(org, collection, counting=True)
    if plan is not None and _unread(plan):
        raise _unchecked()
    return plan if plan is not None and plan.sources else None


@dataclass(frozen=True)
class CountedCopies:
    """What `counted_copies` found of the copies it was asked: those the caller's access
    list admits now, and those it left out unconfirmed (`_unconfirmed`), each a (mirror,
    stored address) pair."""

    admitted: frozenset[tuple[str, str]] = frozenset()
    unconfirmed: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class CountedRecords:
    """What `counted_records` found of the keys it was asked: the active records of the
    decisions the caller is admitted to, and the keys of those it left out because their
    governing item's copy went unconfirmed (`_unconfirmed`)."""

    admitted: list[DecisionRecord] = field(default_factory=list)
    unconfirmed: frozenset[str] = frozenset()


async def counted_copies(
    plan: ReadPlan | None, collection: str, copies: Sequence[tuple[str, str]]
) -> CountedCopies:
    """Of `copies`, (mirror, stored address) pairs of the mirrored copies `collection`
    reads through their own lists, those the caller's access list admits now under `plan`
    (`counting_plan`), from metadata alone: the check marks nothing, notes no item as
    served, and its reads are private work. A copy past its source's recheck age that no
    live recheck answered for is admitted nowhere and named `unconfirmed` (`_unconfirmed`), so
    its caller can say it left it out. None, with no read, under no plan. Raises
    BackendUnavailableError when a read of the check failed, so no caller reads a count it
    never took as a refusal."""
    if plan is None or not copies:
        return CountedCopies()
    with coverage_tally.collect() as tally:
        found = await source_documents.admitted_copies(plan, collection, sorted(set(copies)))
    if _unread(plan):
        raise _unchecked()
    return CountedCopies(
        frozenset((str(a.document["namespace"]), str(a.document["source_uri"])) for a in found),
        _unconfirmed(tally),
    )


async def counted_records(
    plan: ReadPlan | None, org: str, collection: str, mirror: str, keys: Sequence[str]
) -> CountedRecords:
    """Of `keys`, the active records of the per-item decisions of `mirror` the caller is
    admitted to under `plan` (`counting_plan`), checked as `counted_copies` checks a copy:
    the records are read once, in one statement as private work, so a caller that reads
    what they state reads nothing more of the mirror, and the check serves and marks
    nothing. A decision whose governing item's copy went unconfirmed is named
    `unconfirmed`. None, with no read, under no plan. Raises BackendUnavailableError when
    a read of the check failed."""
    if plan is None:
        return CountedRecords()
    held = await _held(org, mirror, keys)
    items = _items({key: parse_record_json(r.record_json) for key, r in held.items()})
    if not items:
        return CountedRecords()
    with coverage_tally.collect() as tally:
        admitted = await _admitted(plan, collection, mirror, items, counting=True)
    if admitted is None:
        raise _unchecked()
    withheld = _unconfirmed(tally)
    return CountedRecords(
        [held[key] for key in sorted(admitted)],
        frozenset(key for key, item in items.items() if (mirror, item) in withheld),
    )


def _unconfirmed(tally: coverage_tally.Tally) -> frozenset[tuple[str, str]]:
    """The copies a check that counts, run under `tally`, withheld past their source's
    recheck age with no live answer from the source (`ReadPlan.confirm` counts them
    `recheck_unavailable`), by (mirror, stored address): the caller's list may admit them,
    so they are neither admitted nor refused. The check's tally is its own, as it serves
    nothing: what it withholds counts in no answer's coverage."""
    return frozenset(tally.withheld.get("recheck_unavailable", ()))


async def _held(org: str, mirror: str, keys: Sequence[str]) -> dict[str, DecisionRecord]:
    """{key: its active record} for each of `keys` that is a decision of `mirror`, read in
    one statement as private work; none read for no key."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    with private_work():
        held = await active_decision_records(org, mirror, wanted, ch=get_client())
    return {r.memory_key: r for r in held}


async def _records(org: str, mirror: str, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
    """{key: its parsed active record} for each of `keys` that is a decision of `mirror`
    (`_held`)."""
    return {
        key: parse_record_json(r.record_json) for key, r in (await _held(org, mirror, keys)).items()
    }


@dataclass(frozen=True)
class Leg[R]:
    """A bounded read of a collection's mirror in a listing's order (`read_leg`): its rows,
    whether more follow them, the keys of the per-item decisions among them the caller is
    admitted to, the active record of each of those, and the plan that checked them, which
    a read past them reuses (`read_on`)."""

    rows: Sequence[R] = ()
    full: bool = False
    admitted: frozenset[str] = frozenset()
    plan: ReadPlan | None = field(default=None, repr=False, compare=False)
    records: Mapping[str, Mapping[str, Any]] = field(
        default_factory=dict, repr=False, compare=False
    )


class ListsUnread(BackendUnavailableError):
    """503: a check of a collection's per-item content could not read the access lists it
    asks, so it decided nothing; resend the call."""


def _unchecked() -> ListsUnread:
    """The error of a check whose plan's read failed: a listing would serve, or count, a
    leg it did not check, and a count would read what it did not check as refused."""
    return ListsUnread(
        "the access check of the collection's per-item content failed; resend the call"
    )


async def read_leg[R](
    org: str,
    collection: str,
    mirror: str,
    read: Callable[[int], Awaitable[Sequence[R]]],
    key_of: Callable[[R], str],
    *,
    size: int,
    counting: bool = False,
    marks: bool = True,
) -> Leg[R]:
    """A leg of at most `size` decisions of `mirror`, the live mirror of `collection`, by
    `read(n)`, which reads at most `n` of them in the reader's order (one past the leg, to
    tell a full read), and the keys (`key_of`) of those the caller is admitted to, checked
    in one batch under one plan (`_admitted`, with `counting`): a listing's page reads
    `leg_size(limit)`, a read that counts or merges every match `MIRROR_FETCH_MAX`. A check
    that serves marks the request and notes each admitted decision's item as served, unless
    `marks` is false: its caller then marks those it serves (`serve_admitted`). A caller
    whose plan binds no source, or that has none (a request cut to an audience, a scope
    that serves no per-item content), reads nothing: it is admitted none, so its answer is
    the same whatever the mirror holds. Raises BackendUnavailableError when the plan's
    read failed, before the check or during it, so no caller mistakes an unchecked leg for
    one that admits nothing. A leg that counts and whose check withheld a copy past its
    source's recheck age with no live answer names no count (`_read_past`)."""
    plan = await _plan(org, collection, counting=counting)
    if plan is not None and _unread(plan):
        raise _unchecked()
    if plan is None or not plan.sources:
        return Leg()
    return await _read_past(
        org,
        collection,
        mirror,
        plan,
        Leg(),
        read,
        key_of,
        size=size,
        counting=counting,
        marks=marks,
    )


async def read_on[R](
    org: str,
    collection: str,
    mirror: str,
    read: Callable[[int], Awaitable[Sequence[R]]],
    key_of: Callable[[R], str],
    leg: Leg[R],
) -> Leg[R]:
    """`leg`, the leg of a listing that folds them in and that `reads_on` says to read on,
    with `read_on_size` more rows by `read(n)`, which reads past `leg`'s rows, checked under
    the plan that checked `leg`: a page reads on three times at most before it no longer
    reaches past its leg, the mirror ends or it read `MIRROR_FETCH_MAX` rows."""
    assert leg.plan is not None  # `reads_on` reads on only a leg read under a plan
    size = read_on_size(len(leg.rows))
    return await _read_past(org, collection, mirror, leg.plan, leg, read, key_of, size=size)


async def _read_past[R](
    org: str,
    collection: str,
    mirror: str,
    plan: ReadPlan,
    leg: Leg[R],
    read: Callable[[int], Awaitable[Sequence[R]]],
    key_of: Callable[[R], str],
    *,
    size: int,
    counting: bool = False,
    marks: bool = True,
) -> Leg[R]:
    """`leg` and at most `size` more rows by `read(n)`, one past them telling a full read,
    with the keys of those the caller is admitted to, checked under `plan` (`_admitted`,
    with `counting`; a check that serves and does not `marks` marks nothing, as one that
    counts). The rows and their records are read as private work. A check that
    counts reads what it withholds into a tally of its own (`_unconfirmed`), and a copy
    it withheld leaves the request's count unstated
    (`per_item_scope.note_uncounted`): the decisions governed from it are neither admitted
    nor refused, so a count that left them out would read as exact."""
    with private_work():
        rows = await read(size + 1)
    full, rows = len(rows) > size, rows[:size]
    records = await _records(org, mirror, [k for r in rows if (k := key_of(r))])
    items = _items(records)
    if not items:
        admitted: set[str] | None = set()
    elif counting:
        with coverage_tally.collect() as tally:
            admitted = await _admitted(plan, collection, mirror, items, counting=True)
        if _unconfirmed(tally):
            per_item_scope.note_uncounted()
    else:
        admitted = await _admitted(plan, collection, mirror, items, counting=not marks)
    if admitted is None:
        raise _unchecked()
    held = {**leg.records, **{key: records[key] for key in admitted}}
    return Leg([*leg.rows, *rows], full, leg.admitted | admitted, plan, held)


async def mirror_for_key(org: str, collection: str, memory_key: str) -> str:
    """The live mirror to check for a per-item key, or '' outside a scope that
    serves per-item content or for any other key. This reads no decision and
    grants no access to the mirror's rows."""
    if per_item_scope.current().items is not per_item_scope.Items.ADMITTED:
        return ""
    if not is_item_key(memory_key):
        return ""
    return await item_mirror(org, collection)


async def by_key(org: str, collection: str, memory_key: str) -> tuple[str, str] | None:
    """The mirror and governing item of the per-item decision the caller may read
    at `memory_key`, if any. `memory.get` asks once the collection holds no row at
    the key. A decision moved into the collection keeps its key there."""
    mirror = await mirror_for_key(org, collection, memory_key)
    if not mirror:
        return None
    item = await admitted_item(org, collection, mirror, memory_key)
    return (mirror, item) if item else None


async def admitted_item(org: str, collection: str, mirror: str, memory_key: str) -> str:
    """The item of `mirror` the per-item decision at `memory_key` governs from, when the
    caller is admitted to it (`admitted_items`); '' for any other key."""
    return (await admitted_items(org, collection, mirror, [memory_key])).get(memory_key, "")


async def admitted_items(
    org: str, collection: str, mirror: str, keys: Sequence[str], *, listing: bool = False
) -> dict[str, str]:
    """{key: the item of `mirror` its decision governs from} for each of `keys` whose
    per-item decision in `mirror`, the live mirror of `collection`, the caller is admitted
    to (`admit`, with `listing`), every key's record read in one statement as private
    work."""
    records = await _records(org, mirror, keys)
    admitted = await admit(org, collection, mirror, records, listing=listing)
    return {key: governing_item(records[key]) for key in sorted(admitted)}


def item_hmac(mirror: str, item: str) -> str:
    """The keyed hash the audit row of a read of a per-item decision names `item`, the
    address in `mirror` of the item it governs from, by (`audit_label.item_entry`):
    `audit.keyed` of the compact JSON `[mirror, item]` under the label `ITEM_AUDIT_LABEL`.
    An address can end in an upstream title's words, a person's name among them, and the
    row outlives the item and every erasure, so it holds no address; without the root
    secret a reader of the row can neither reverse the value nor confirm a guessed
    address. No op answers the value (`audit_label.without_labels`) and no caller chooses
    the item, so the value binds no org: an absorb under another org name keeps the row's
    item when the deployment it comes from has the same root secret. A rotated root
    secret gives every item another value, so a row written before the rotation, like one
    an absorb brings from a deployment under another root secret, matches no item and is
    served to nobody. '' for no item."""
    if not item:
        return ""
    scoped = json.dumps([mirror, item], separators=(",", ":"), ensure_ascii=False)
    return audit.keyed(ITEM_AUDIT_LABEL, scoped)


async def admitted_item_hmacs(
    org: str, collection: str, mirror: str, keys: Sequence[str]
) -> dict[str, str]:
    """{key: `item_hmac` of the item its decision governs from} for each of `keys` whose
    per-item decision in `mirror` a read of `collection` serves the caller now: `mirror` is
    the collection's one live mirror read through its items (`item_mirror`), as `by_key`
    and `collection_of_id` find it, and the decision's own check admits the caller
    (`admitted_items`). What the audit row of a read of one is served by
    (`audit_label.install_decision_items`); none, with no record read, for a mirror the
    collection's reads no longer fold in. A check that could not verify its answer (its
    plan's read failed, as for a list, or a read it needed failed) marks the answer the
    server's (`note_answered_unverified`) and raises: an audit row it leaves out may be
    one the caller is served."""
    from server.auth.fail_closed import note_answered_unverified

    try:
        if await item_mirror(org, collection) != mirror:
            return {}
        items = await admitted_items(org, collection, mirror, keys, listing=True)
    except Exception:
        # Re-raised: the audit filter logs the failure and serves none of these rows.
        note_answered_unverified()
        raise
    return {key: item_hmac(mirror, item) for key, item in items.items()}


async def collection_of_id(org: str, memory_id: str) -> tuple[str, str] | None:
    """(collection, mirror) for an id whose live head is a per-item decision in the
    collection's live mirror: the collection the caller reads as a viewer, as any id's
    holder is reached (`id_namespace.one_reached_holder`: a soft-deleted collection, or
    an unverified verdict, refuses), and the mirror read through its items. The id's
    holders are those the request's `namespace_for_id` of it read
    (`id_namespace.read_holders`). None for any other id, and for every refusal, so a
    caller answers as for an id no namespace holds. Its reads are private work, as the
    caller's read of the row in the mirror is until it admits the row (`admitted_item`):
    an id no namespace holds reads none of them.

    Before its viewer check, the access rows the call leaves under each such collection
    are given an entry no reader's scope admits (`request_work.note_access_item`,
    `audit_label.unread_entry`), which the caller's handler replaces with the item's once
    the list of the item admits the caller (`note_admitted_item`): the
    `namespace.restricted_access` and `namespace.platform_access` rows of a call refused or
    failed before then are listed to no reader, since the collection was reached through a
    row its readers may not read."""
    from server.memory.app.id_namespace import one_reached_holder, read_holders

    with private_work():
        for mirror in [n for n in await read_holders(org, memory_id) if is_mirror_name(n)]:
            collection = await collection_of(org, mirror)
            if collection == mirror or await item_mirror(org, collection) != mirror:
                continue
            unread = {audit_label.FIELD: [audit_label.unread_entry(collection)]}
            request_work.note_access_item(org, collection, unread)
            if await one_reached_holder(org, [collection], Role.VIEWER):
                return collection, mirror
    return None


def note_admitted_item(
    org: str, collection: str, mirror: str, memory_key: str, item: str, row: object = None
) -> None:
    """Note, once the list of `item` admits the caller, what the access rows a call by the
    id of the per-item decision at `memory_key` in `mirror` leaves under `collection` carry
    (`request_work.note_access_item`, in place of `collection_of_id`'s): the decision's key
    and the entry of the item it governs from by the keyed hash of its address, beside the
    decision's own label where the call read its head as `row` (`audit_label.per_item_field`),
    so the `namespace.restricted_access` and `namespace.platform_access` rows are listed only
    to a reader the decision is served to, as its `memory.sensitive_read` row is, whatever
    the call answers after."""
    digest = item_hmac(mirror, item)
    labels = (
        audit_label.per_item_field(row, collection, mirror, digest)
        if row is not None
        else {audit_label.FIELD: [audit_label.item_entry(collection, mirror, digest)]}
    )
    request_work.note_access_item(org, collection, {"memory_key": memory_key, **labels})


@dataclass(frozen=True)
class Folded[R]:
    """One page of a listing with the collection's per-item decisions folded in: the rows
    served in the listing's order, of which `per_item` came from the mirror (each the
    row's index in `rows`), how many rows of each leg the page read (the next page's
    positions advance by them, the refused mirror rows included), whether a later page
    may serve more (a collection row or an admitted mirror row left over), and whether the
    page reached past the mirror rows its leg read (`past_leg`): it took every one of them
    and then a collection row, or ended short of its limit, so a mirror row past them may
    place on it."""

    rows: list[R]
    per_item: frozenset[int]
    collection_read: int
    mirror_read: int
    more: bool
    past_leg: bool


def fold[R](
    collection_rows: Sequence[R],
    mirror_rows: Sequence[R],
    admitted: Callable[[R], bool],
    limit: int,
    at: Callable[[R], datetime],
) -> Folded[R]:
    """Merge a page of the collection (`collection_rows`, newest first, read one past
    `limit` so a row left over says more follow) with a leg of its mirror read in the same
    order (`mirror_rows`), serving the mirror rows `admitted` passes, newest first by `at`,
    a collection row first on a tie, at most `limit`.

    Neither the page nor `more` depends on a refused row: a refused row takes no place on
    the page, and one left over says nothing follows. A page that reaches past a full leg
    (`Folded.past_leg`), or that ends the listing short of it, reads on past it before it
    is served (`reads_on`), so it is the page of a mirror without the refused rows, and a
    caller admitted to none gets the page of a collection without them, whatever its
    limit. An admitted row past `MIRROR_FETCH_MAX` mirror rows a page comes on a later
    page, after collection rows older than it, or on none once the collection's rows end
    first."""
    served = [admitted(r) for r in mirror_rows]
    # Newest first. The sort is stable, so on a tie a collection row comes first and each
    # leg keeps its own order.
    merged = sorted(
        [(at(r), 0, i, r) for i, r in enumerate(collection_rows)]
        + [(at(r), 1, j, r) for j, r in enumerate(mirror_rows)],
        key=lambda t: t[0],
        reverse=True,
    )
    rows: list[R] = []
    per_item: set[int] = set()
    read = [0, 0]
    past_leg = False
    for _, leg, index, row in merged:
        if len(rows) == limit:
            break
        read[leg] += 1
        if leg == 0:
            # A collection row after every mirror row read: an unread one may come first.
            past_leg = past_leg or read[1] == len(mirror_rows)
            rows.append(row)
        elif served[index]:
            per_item.add(len(rows))
            rows.append(row)
    more = read[0] < len(collection_rows) or any(served[read[1] :])
    past_leg = past_leg or len(rows) < limit
    return Folded(rows, frozenset(per_item), read[0], read[1], more, past_leg)


def reads_on(leg: Leg[Any], folded: Folded[Any]) -> bool:
    """Whether a page that folded `leg` in reads the mirror on past it before it is served
    (`read_on`): the leg was read under a plan and came back full, and the page reached
    past it (`Folded.past_leg`), so a row past it may place on the page, or says no more
    follow, so an admitted row past it would come on no page; never past
    `MIRROR_FETCH_MAX` rows a page."""
    return (
        leg.plan is not None
        and leg.full
        and (folded.past_leg or not folded.more)
        and len(leg.rows) < MIRROR_FETCH_MAX
    )


__all__ = [
    "DROPPED",
    "ITEM_AUDIT_LABEL",
    "MIRROR_FETCH_MAX",
    "PER_ITEM",
    "POOL_MAX",
    "READ_ON_MIN",
    "Admission",
    "CountedCopies",
    "CountedRecords",
    "Folded",
    "Leg",
    "ListsUnread",
    "admit",
    "admitted_item",
    "admitted_item_hmacs",
    "admitted_items",
    "by_key",
    "collection_of_id",
    "counted_copies",
    "counted_records",
    "counting_plan",
    "first_admitted",
    "fold",
    "governing_item",
    "item_admission",
    "item_hmac",
    "item_mirror",
    "item_mirrors",
    "leg_size",
    "mirror_for_key",
    "note_admitted_item",
    "read_leg",
    "read_on",
    "read_on_size",
    "reads_on",
    "said_in_item",
    "serve_admitted",
    "served_address",
    "served_citation",
    "serves_items",
    "withhold_words",
]

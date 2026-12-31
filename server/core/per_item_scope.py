"""One resolution per request of the per-item content a read serves.

A per-item item is a document read through its own access list: a copy in a mirror. A
per-item row is a stored row whose label carries such an item, or one kept in a person's
own scope. A content read's `include_per_item` asks for them: `false` for none, `"own"`
for the caller's own rows, `true` for every one the caller's per-item check admits. The
transport resolves the request once (`resolve`), from the op's census class
(`server.operations.content.CENSUS`), the field, the client's build
(`server.core.client_build`) and the automatic mark, and binds the answer for the call
(`bind`). Every read takes it from `current()` and never reads the field itself, and
every label scope render of the request is bounded by its rows (`rows_served`).

| sent    | bulk               | read                   | recall             |
|---------|--------------------|------------------------|--------------------|
| absent  | none, own; counts  | admitted, admitted (1) | none, none; counts |
| `false` | none, none; counts | none, none; counts     | none, none; counts |
| `"own"` | none, own; counts  | none, own; counts      | none, own; counts  |
| `true`  | admitted, admitted | admitted, admitted     | admitted, admitted |

Each cell is (items, rows). (1) An HTTP request that names no build at or above its
client's entry, on an op of `client_build.EARLIER_AUTOMATIC_READS`, serves items as the
check admits and only the caller's own rows, and counts. A rendered op takes no field and
serves neither. An op with no class serves no content and takes no field: what it reads
to check the target of a write (a report's document) it reads as a read does, under each
item's check, and counts nothing. `true` names the collection limits that bound it
(`clamp`): `bulk_per_item` on a bulk read, `recall_per_item` on a recall read and on any
read the client marks automatic, none on a dashboard session's read or a person's export
(`RequestFacts.persons_export`); a scope a limit bounds counts, so its answer reads the
same whether or not the limit left anything out. A collection's limit (`limit_of`: its
own, else the deployment default) is `any`, `people` or `off`, and a read the limit
refuses (`refusing`, `admits`) leaves out that collection's per-item content, which the
answer's entry then names as `clamped` with the limit's name (`note_clamped`).

An automatic read that serves the caller's own per-item rows (`Rows.OWN`, as `"own"`
does, or `Rows.ADMITTED`, as `true` does) by a caller that reads as a person carries that
person's kept rows of the caller's writer actor (`PerItemScope.own_kept`): a write kept
for its person is filed under the person's user, so a framework store that reads under
another user, or under none, would not read its own save back. A `memory.get`,
`memory.list` or `memory.bulk_get` that sends no field over HTTP from no build at or
above its client's entry carries them too (`client_build.EARLIER_STORE_READS`): an
earlier release's stores send such reads, and mark none. A dashboard session's read
never carries them that way, as no store reads through one. A kept row's label carries
the items it was drawn from, so a read that serves no per-item row could serve no such
row. `memory.get`, `memory.bulk_get` and `memory.list` read those rows of the namespace's
derived shadow whatever user they name, and so do the reads built on them
(`procedure.list`, a procedure's value) under an automatic request; every other read
leaves the field unread.

Under a scope that counts, each read that counts what it leaves out says so
(`note_left_out`), and the answer then carries one `include_per_item` entry in its
`applied`: the items and rows it served, and how many the caller's per-item check admits
that it left out, 0 when none, so an answer reads the same whether or not unreadable
content matched (`applied_entry`), and no number when a count failed or a read that
counts did not finish (`note_uncounted`, `counting`). A row a label scope leaves out is
counted by the documents it carries (`note_rows_left_out`, `left_out_key`), which reach
the answer of a read that counts those rows (`counting_rows`) or of any other read of the
request that counts; a listing that serves no document counts the rows it leaves out
themselves (`note_left_out`'s `rows`). The entry also names the caller's own profile
sections that carry per-item entries and that the request served (`note_own_sections`):
serving one is a per-item read, whose items the caller's later writes carry. The
transport binds whether the op's answer carries the entry
(`server.operations.content.PER_ITEM_ENTRY`, `answers_entry`): only then does a label
scope check items just to count them.
Outside a request the transport bound (a route outside the op endpoint, the MCP primer's
resources and prompts, a worker), `current()` serves neither and counts nothing. The
profile the primer inlines binds a scope of its own (`primer_scope`): a recall read the
server makes on its own, under the field the connection names on its URL
(`?include_per_item=`, read by `connection_value` and bound for each message by
`bind_connection`). A tool call on the connection reads its own field.

No I/O.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final, Literal

from server.core import client_build
from server.core.client_build import ClientBuild
from server.core.read_envelope import Applied

# The field's values: None when the request did not send it.
Sent = bool | Literal["own"] | None
# Who the token speaks for: a person's dashboard sign-in, any other person (a sign-in, a
# personal token), or anyone else (an agent, a bot, a service token).
CallerKind = Literal["dashboard", "people", "other"]

# The collection limits that may bound a scope that admits per-item content, by the name
# of the collection setting (and of the `loom.namespaces` column) that holds each.
RECALL_LIMIT: Final = "recall_per_item"
BULK_LIMIT: Final = "bulk_per_item"
# In the order an answer names the one that left content out.
LIMIT_NAMES: Final = (RECALL_LIMIT, BULK_LIMIT)
FIELD: Final = "include_per_item"

# What a limit lets a clamped read serve: every caller, a person's own calls only (a
# sign-in, a personal token, or a root token that acts for nobody else), or no caller. A
# clamp never binds a person's dashboard session, which `admits` lets through all the same.
Limit = Literal["any", "people", "off"]
LIMIT_ANY: Final = "any"
LIMIT_PEOPLE: Final = "people"
LIMIT_OFF: Final = "off"
# The values a limit takes, least access first.
LIMIT_ORDER: Final[tuple[Limit, ...]] = (LIMIT_OFF, LIMIT_PEOPLE, LIMIT_ANY)
# A collection's own limit as stored and served: '' when it sets none, so the deployment's
# default applies.
StoredLimit = Literal["", "any", "people", "off"]
# schemas/migrations/467_collection_per_item_limits.sql, which adds a collection's limits. A
# build before it serves per-item content with no limit, so a collection's limit, and a
# deployment default narrower than `any`, is stored only once every live process runs it.
LIMITS_MIGRATION: Final = 467  # not a setting: a migration's number


class CensusClass(StrEnum):
    # Pages, fetches or exports a scope's rows without a question.
    BULK = "bulk"
    # A question, an answer or a keyed read.
    READ = "read"
    # What a client recalls into a session: served per-item content only when asked.
    RECALL = "recall"
    # A block rendered for readers Loom cannot check one by one: no field, and no
    # per-item content whatever the request says.
    RENDERED = "rendered"


class Items(StrEnum):
    """Which per-item documents a read serves."""

    NONE = "none"
    ADMITTED = "admitted"


class Rows(StrEnum):
    """Which rows carrying a per-item item or a kept person entry a read serves."""

    NONE = "none"
    OWN = "own"
    ADMITTED = "admitted"


@dataclass(frozen=True, slots=True)
class OwnKept:
    """The rows a caller's writes kept for its person leave in a target's derived shadow:
    written by `actor`, with the person's kept entry in their label
    (`label_scope.kept_entry`), whatever user the write named."""

    person: str
    actor: str


@dataclass(frozen=True, slots=True)
class RequestFacts:
    """What a request says beside its body."""

    op: str
    transport: Literal["http", "mcp"]
    # `X-Loom-SDK`, parsed; None for no build.
    build: ClientBuild | None = None
    # The client marked the read as one it made on its own (`X-Loom-Read: automatic`).
    automatic: bool = False
    caller_kind: CallerKind = "other"
    # The caller's writer actor: a row it wrote is its own.
    own_actor: str = ""
    # An export of the data held about one person, which no collection limit bounds.
    persons_export: bool = False
    # The rows the caller's writes kept for the person it reads as leave; None for a caller
    # that reads as no person or has no writer actor.
    own_kept: OwnKept | None = None


@dataclass(frozen=True, slots=True)
class PerItemScope:
    items: Items
    rows: Rows
    # The collection limits that bound `ADMITTED`.
    clamp: frozenset[str] = frozenset()
    caller_kind: CallerKind = "other"
    own_actor: str = ""
    # The answer carries the `include_per_item` entry of `applied`.
    counts: bool = False
    requested: Sent = None
    # The caller's own kept rows, carried by every automatic read, and every earlier store
    # read that sends no field (`_reads_back_own_saves`), that serves the caller's own
    # per-item rows (`Rows.OWN` or `Rows.ADMITTED`); None for any other read.
    own_kept: OwnKept | None = None
    # True while a read checks its rows' items where no document is served, as its request
    # serves none or it serves no row (`checking_rows`), while a count of an assistant
    # answer's cut reads the rows its request serves (`coverage_tally.apart`), or while a
    # request that serves its own per-item rows alone (`Rows.OWN`) checks the items of the
    # label sets it reads (`namespace_labels._readable_item_sets`): `source_access.prepare`
    # marks no mirror, and `namespace_labels._note_taken` notes only the sets that carry no
    # items; the read notes what it serves.
    checks_rows: bool = False
    # The `(shadow, label set id)` pairs a read under `checking_rows` checks the items of;
    # None for every set.
    checked_sets: frozenset[tuple[str, int]] | None = None


# Outside a bound request: no per-item content, and nothing counted.
UNBOUND: Final = PerItemScope(Items.NONE, Rows.NONE)


def resolve(cls: CensusClass | None, sent: Sent, facts: RequestFacts) -> PerItemScope:
    """The scope of a request to an op of census class `cls` (None: unclassified) that
    sent `include_per_item` as `sent`."""

    def scope(
        items: Items, rows: Rows, *, counts: bool, clamp: frozenset[str] = frozenset()
    ) -> PerItemScope:
        reads_back = rows is not Rows.NONE and _reads_back_own_saves(sent, facts)
        return PerItemScope(
            items=items,
            rows=rows,
            clamp=clamp,
            caller_kind=facts.caller_kind,
            own_actor=facts.own_actor,
            counts=counts,
            requested=sent,
            own_kept=facts.own_kept if reads_back else None,
        )

    if cls is CensusClass.RENDERED:
        return scope(Items.NONE, Rows.NONE, counts=False)
    if sent is True:
        limits = {RECALL_LIMIT} if facts.automatic or cls is CensusClass.RECALL else set()
        if cls is CensusClass.BULK:
            limits.add(BULK_LIMIT)
        unclamped = facts.caller_kind == "dashboard" or facts.persons_export
        clamp = frozenset() if unclamped else frozenset(limits)
        return scope(Items.ADMITTED, Rows.ADMITTED, counts=bool(clamp), clamp=clamp)
    if sent == "own":
        return scope(Items.NONE, Rows.OWN, counts=True)
    if sent is False:
        return scope(Items.NONE, Rows.NONE, counts=True)
    if cls is CensusClass.BULK:
        return scope(Items.NONE, Rows.OWN, counts=True)
    if cls is CensusClass.RECALL:
        return scope(Items.NONE, Rows.NONE, counts=True)
    if cls is CensusClass.READ and _earlier_client(facts):
        return scope(Items.ADMITTED, Rows.OWN, counts=True)
    return scope(Items.ADMITTED, Rows.ADMITTED, counts=False)


def primer_scope(sent: Sent, facts: RequestFacts) -> PerItemScope:
    """The scope of the profile the MCP primer inlines, for a connection that names
    `include_per_item` as `sent`: a recall read the server makes on its own, so `true` is
    bounded by `recall_per_item`, and one whose connection names nothing serves the
    caller's own rows, as `"own"` does."""
    return resolve(CensusClass.RECALL, "own" if sent is None else sent, facts)


def _earlier_client(facts: RequestFacts) -> bool:
    """An HTTP read an earlier release's client makes on its own, by its op and build.
    An MCP tool call is a deliberate read, never one of them."""
    return facts.op in client_build.EARLIER_AUTOMATIC_READS and _earlier_build(facts)


def _earlier_build(facts: RequestFacts) -> bool:
    """An HTTP request that names no build at or above its client's entry."""
    return facts.transport == "http" and not client_build.at_least(facts.build)


def _reads_back_own_saves(sent: Sent, facts: RequestFacts) -> bool:
    """An automatic read, or an earlier store's read: one of
    `client_build.EARLIER_STORE_READS` sent over HTTP with no field from no build at or
    above its client's entry, by a caller other than a dashboard session, through which no
    store reads."""
    return facts.automatic or (
        sent is None
        and facts.caller_kind != "dashboard"
        and facts.op in client_build.EARLIER_STORE_READS
        and _earlier_build(facts)
    )


def served_limit(stored: object) -> StoredLimit:
    """A collection's stored limit as it is served: '' for none, `off` for a value this
    build does not know, so an unread word never serves more."""
    if stored == "":
        return ""
    return stored if stored in LIMIT_ORDER else LIMIT_OFF


def limit_of(stored: object, default: Limit) -> Limit:
    """The limit a collection's stored value sets: its own (`served_limit`), else
    `default`, the deployment's."""
    return served_limit(stored) or default


def admits(limit: str, caller_kind: CallerKind) -> bool:
    """Whether `limit` lets a clamped read serve per-item content to a caller of
    `caller_kind`: `any` every caller, `people` a person and a person's dashboard
    session, `off` the dashboard session alone. Any other value admits as `off`."""
    if limit == LIMIT_ANY:
        return True
    return caller_kind == "dashboard" or (limit == LIMIT_PEOPLE and caller_kind == "people")


def refusing(scope: PerItemScope, limits: Mapping[str, Limit]) -> str | None:
    """The first limit of the scope's clamp, the recall limit before the bulk one, that
    refuses its caller, given one collection's `limits` by name (`RECALL_LIMIT`,
    `BULK_LIMIT`); None when every one admits it."""
    for name in LIMIT_NAMES:
        if name in scope.clamp and not admits(limits[name], scope.caller_kind):
            return name
    return None


# One read of the limits of some collections: {collection: {limit name: its limit}}.
type LimitsRead = asyncio.Future[Mapping[str, Mapping[str, Limit]]]


@dataclass(slots=True)
class _Bound:
    scope: PerItemScope
    # A read of the request counted what the scope leaves out (`note_left_out`).
    counted: bool = False
    # The clamp limits that left a collection's per-item content out (`note_clamped`).
    clamped: set[str] = field(default_factory=set)
    # A count of the request failed (`note_uncounted`).
    uncounted: bool = False
    # What the request left out that the caller's per-item check admits, each once: in
    # the answer once a read of the request counts (`counted`).
    left_out: set[Hashable] = field(default_factory=set)
    # The rows a count left out that the caller's per-item check admits, which no other
    # read of the request finds (`note_left_out`'s `rows`).
    left_out_rows: int = 0
    # The read of each collection's limits the request made, by (org, collection)
    # (`limits_read`).
    limits: dict[tuple[str, str], LimitsRead] = field(default_factory=dict)
    # The labels of the caller's own profile sections with per-item entries it served.
    own_sections: set[str] = field(default_factory=set)
    # The sets of documents label scopes left out that `left_out` holds already
    # (`note_rows_left_out`).
    noted: set[frozenset[Hashable]] = field(default_factory=set)
    # The running op's answer carries the entry (`bind`'s `answers`).
    answers: bool = True


_bound: ContextVar[_Bound | None] = ContextVar("loom_per_item_scope", default=None)
# Inside a read whose answer counts the per-item rows its label scopes leave out
# (`counting_rows`).
_rows_counted: ContextVar[bool] = ContextVar("loom_per_item_rows_counted", default=False)
# Inside a listing that counts the per-item rows it leaves out themselves
# (`counting_listed_rows`).
_rows_listed: ContextVar[bool] = ContextVar("loom_per_item_rows_listed", default=False)


def bind(scope: PerItemScope, *, answers: bool = True) -> None:
    """Bind `scope` for the rest of the request, with nothing left out yet. `answers`
    false for an op whose answer carries no entry: no label scope of the request then
    checks items only to count them (`answers_entry`)."""
    _bound.set(_Bound(scope, answers=answers))


def clear() -> None:
    """Drop the binding: an MCP batch runs its entries in one context, so neither an entry
    nor a call refused before its scope is resolved reads under an earlier call's."""
    _bound.set(None)


@contextmanager
def bound(
    scope: PerItemScope, *, carries: bool = True, limits_apart: bool = False
) -> Iterator[None]:
    """Bind `scope` inside the block only. What the block counted or left out, the limits it
    named and a count of it that failed carry to the binding around it, as that binding
    counts: a read a request makes under a scope of its own (a profile's sections, a
    snapshot) counts for the request's answer. With `carries` False none of it does, for a
    block whose reads answer nothing of the request's (a count that serves no row). The
    block reads the collection limits the binding around it read, and keeps what it reads
    there, so a request reads each once; with `limits_apart`, it keeps what it reads in a
    copy of its own (`limits_apart`). It answers the entry where that binding does
    (`answers_entry`); with none around it, as for the MCP primer's profile, the block
    answers it."""
    outer = _bound.get()
    held = (
        _Bound(scope)
        if outer is None
        else _Bound(
            scope,
            limits=dict(outer.limits) if limits_apart else outer.limits,
            answers=outer.answers,
        )
    )
    token = _bound.set(held)
    try:
        yield
    finally:
        _bound.reset(token)
        if carries and (outer := _bound.get()) is not None:
            outer.uncounted |= held.uncounted
            if outer.scope.counts:
                outer.counted |= held.counted
                outer.left_out |= held.left_out
                outer.left_out_rows += held.left_out_rows
                outer.clamped |= held.clamped & outer.scope.clamp


@contextmanager
def limits_apart() -> Iterator[None]:
    """Inside the block, the request's scope, whose reads of collection limits start from
    the request's and go to a copy of its own (`limits_read`), and whose counts carry as
    `bound`'s do: for work whose reads rows the caller may not read decide (a write's
    citation, read in `namespace_labels._apart_from_request`), so no later plan of the
    request takes a read made inside, or fails on one that failed there, and runs fewer
    statements for it. Nothing changes outside a bound request. The lookup of an id's
    holders, which also keeps its counts apart, enters `bound` with `limits_apart`
    itself."""
    if _bound.get() is None:
        yield
        return
    with bound(current(), limits_apart=True):
        yield


@contextmanager
def deciding(*, serves_nothing: bool = False) -> Iterator[None]:
    """Inside the block, what the reads count or leave out and the limits they name carry to
    no answer: for a step that decides which of the rows it reads an answer serves, whose
    answer notes what the rows it serves need (`audit_label.answered`). A count left
    incomplete inside still marks the request (`note_uncounted`), so the answer names no
    count rather than one too exact. The block reads under the request's scope and the
    limits it read. With `serves_nothing`, for reads of which the request serves nothing,
    which only rows the caller may not read bring in (`namespace_labels.judged_apart`),
    nothing of the block reaches the request: a count it left incomplete marks none, since
    the answer's count covers none of its rows, so no label scope it builds checks items
    only to count them (`answers_entry`), and it reads a copy of the request's limits, so
    the reads of limits it makes stay in the copy and no later read of the request skips a
    statement, or fails, for one of them. Nothing changes outside a bound request."""
    outer = _bound.get()
    if outer is None:
        yield
        return
    limits = dict(outer.limits) if serves_nothing else outer.limits
    held = _Bound(outer.scope, limits=limits, answers=outer.answers and not serves_nothing)
    token = _bound.set(held)
    try:
        yield
    finally:
        _bound.reset(token)
        if held.uncounted and not serves_nothing:
            note_uncounted()


def current() -> PerItemScope:
    """The request's scope; `UNBOUND` outside one."""
    held = _bound.get()
    return held.scope if held is not None else UNBOUND


def answers_entry() -> bool:
    """Whether the running op's answer carries the scope's entry (`bind`'s `answers`): a
    check of items that only counts what the request leaves out runs for no other
    (`namespace_labels._counts_items`). False outside a bound request, which counts
    nothing."""
    held = _bound.get()
    return held is not None and held.answers


@contextmanager
def checking_rows(
    sets: frozenset[tuple[str, int]] | None = None, *, serves: bool = True
) -> Iterator[None]:
    """Inside the block, check every admitted item under no collection limit, read every
    row the check admits (`rows_served`) and count nothing: for a read that then serves its
    rows as the request's scope says, or with `serves` False for one that serves none of
    them (a count), whose block carries nothing it notes to the request's answer (`bound`).
    Where the block serves no document, under a scope that serves none or with `serves`
    False, this sets `PerItemScope.checks_rows`; `sets`, when given, limits the check to
    those label sets."""
    scope = current()
    checked = replace(
        scope,
        items=Items.ADMITTED,
        rows=Rows.ADMITTED,
        clamp=frozenset(),
        counts=False,
        checks_rows=scope.items is Items.NONE or not serves,
        checked_sets=sets,
    )
    with bound(checked, carries=serves):
        yield


def rows_served() -> Rows:
    """The per-item rows the bound request serves (`PerItemScope.rows`), which bounds every
    label scope render of the request; `ADMITTED` outside one, where a render reads as its
    own `per_item` asks."""
    held = _bound.get()
    return held.scope.rows if held is not None else Rows.ADMITTED


def limits_read() -> dict[tuple[str, str], LimitsRead]:
    """The reads of collection limits the request made, by (org, collection), which its
    later plans take instead of reading again; outside a request a new one kept nowhere,
    so each caller reads. Kept with the request's binding, so no read outlives the
    request."""
    held = _bound.get()
    return held.limits if held is not None else {}


def note_left_out(items: Iterable[Hashable] = (), *, rows: int = 0) -> None:
    """Record that a read of this request counts what its scope leaves out, and count
    `items` among it, which the caller's per-item check admits: each one once, however
    many reads find it; and `rows` more, rows a count found that no other read of the
    request counts (a listing's total). A read that counts calls it before it knows what
    it will find, so the answer's entry does not depend on what matched. Nothing when the
    scope does not count."""
    held = _bound.get()
    if held is not None and held.scope.counts:
        held.counted = True
        held.left_out.update(items)
        held.left_out_rows += rows


def note_rows_left_out(items: frozenset[Hashable]) -> None:
    """Count `items` among what this request leaves out: the documents of the label sets
    whose rows a read's label scope leaves out, which the caller's per-item check admits
    (`namespace_labels._note_taken`). Inside a read whose answer counts those rows
    (`counting_rows`) as `note_left_out` counts them; elsewhere they join the count only
    when another read of the request counts, so a read that counts nothing (`knowledge.get`)
    answers no entry, and the count of one that does (a search's documents) holds them.
    A scope's set is added once however many reads take it. Nothing when the scope does
    not count."""
    held = _bound.get()
    if held is None or not held.scope.counts:
        return
    held.counted |= _rows_counted.get()
    # A frozenset keeps its hash, and a set finds the same object by identity first: a
    # repeat costs no pass over its items.
    if items not in held.noted:
        held.noted.add(items)
        held.left_out |= items


@contextmanager
def counting_rows() -> Iterator[None]:
    """Around a read whose answer counts the per-item rows its label scopes leave out
    (`note_rows_left_out`), or names no count when one left rows out unchecked
    (`note_uncounted`): `memory.get`, `memory.search`, `memory.list`, `memory.keys`,
    `memory.bulk_get`, `memory.export_evidence` and `context.pack`."""
    token = _rows_counted.set(True)
    try:
        yield
    finally:
        _rows_counted.reset(token)


@contextmanager
def counting_listed_rows() -> Iterator[None]:
    """Around a listing whose answer counts the per-item rows it leaves out under `own` and
    `none` themselves (`note_left_out`'s `rows`): `memory.list`. A label scope it loads
    does not check items only to count the documents of the rows it leaves out
    (`lists_rows`), so no left-out row is counted twice."""
    token = _rows_listed.set(True)
    try:
        yield
    finally:
        _rows_listed.reset(token)


def lists_rows() -> bool:
    """Whether the running read is a listing that counts the per-item rows it leaves out
    themselves (`counting_listed_rows`)."""
    return _rows_listed.get()


def left_out_key(mirror: str, source_uri: str) -> tuple[str, str]:
    """The key a per-item document is counted by among what a request leaves out, its
    copy's mirror and source URI: the same whether its copy or a row that carries it was
    left out, so each counts once."""
    return (mirror, source_uri)


@contextmanager
def counting() -> Iterator[None]:
    """Around a read that counts what the request's scope leaves out, from its start
    (`note_left_out`): one that does not finish, failed or cancelled (a pack section its
    deadline cuts), names no count (`note_uncounted`), since what it counted by then is
    partial."""
    note_left_out()
    try:
        yield
    except BaseException:
        note_uncounted()
        raise


def counted[I, O](handler: Callable[[I], Awaitable[O]]) -> Callable[[I], Awaitable[O]]:
    """`handler` as an op whose answer counts what the request's scope leaves out from its
    start (`counting`): the documents of the per-item rows each label scope it loads leaves
    out (`note_rows_left_out`), so its answer carries the entry whether or not it read a
    labelled row. For an op that reads labelled rows beside its own answer (a code read's
    lessons, a check's samples, a tracker's records) and keeps no count of its own."""

    # Name and doc only: a `WithLessons` handler's __dict__ (handler, paths_of) is not copied.
    @functools.wraps(handler, updated=())
    async def handle(input: I) -> O:
        with counting():
            return await handler(input)

    return handle


def note_clamped(limit: str) -> None:
    """Record that `limit`, one of the scope's clamp, left a collection's per-item content
    out of this request. A read decides it by the collections it reads, never by the items
    it finds, so the answer's entry names the clamp whether or not anything matched."""
    held = _bound.get()
    if held is not None and limit in held.scope.clamp:
        held.clamped.add(limit)


def note_uncounted() -> None:
    """Record that a count of what this request's scope leaves out failed, or that a read
    left per-item content out without counting it: the answer's entry then names no count,
    since a partial one would read as exact. Inside a read whose answer counts the rows its
    label scopes leave out (`counting_rows`) it marks the request counted too: a label
    scope whose load left rows out unchecked gives that answer an entry with no count,
    never no entry. A scope that does not count answers no entry, and records it all the
    same for the binding around it (`bound`)."""
    held = _bound.get()
    if held is not None:
        held.uncounted = True
        if held.scope.counts:
            held.counted |= _rows_counted.get()


def note_own_sections(labels: Iterable[str]) -> None:
    """Record the labels of the caller's own profile sections, rows it wrote, that carry
    per-item entries and that this request served."""
    held = _bound.get()
    if held is not None:
        held.own_sections.update(labels)


def own_sections() -> list[str]:
    """The labels `note_own_sections` recorded for this request, sorted; none outside a
    bound request."""
    held = _bound.get()
    return sorted(held.own_sections) if held is not None else []


def uncounted() -> bool:
    """Whether a count of this request failed (`note_uncounted`)."""
    held = _bound.get()
    return held is not None and held.uncounted


def applied_entry() -> Applied | None:
    """The answer's `include_per_item` entry: the items and rows the scope served, with
    the caller's own profile sections it served that carry per-item entries
    (`own_sections`, when there are any), and the count, None when a count failed
    (`note_uncounted`); `clamped` with the limit's name when a collection limit left
    content out (`note_clamped`), the recall limit first. None when the scope does not
    count or no read of the request counted."""
    held = _bound.get()
    if held is None or not held.counted:
        return None
    scope = held.scope
    setting = next((n for n in LIMIT_NAMES if n in held.clamped), None)
    served: dict[str, object] = {"items": scope.items.value, "rows": scope.rows.value}
    if held.own_sections:
        served["own_sections"] = sorted(held.own_sections)
    return Applied(
        field=FIELD,
        requested=scope.requested,
        served=served,
        setting=setting,
        reason="clamped" if setting else "left_out",
        left_out=None if held.uncounted else len(held.left_out) + held.left_out_rows,
    )


# The words a connection's `?include_per_item=` spells `true` and `false` with, in any case.
_TRUE_WORDS: Final = frozenset({"true", "on", "yes", "1"})
_FALSE_WORDS: Final = frozenset({"false", "off", "no", "0"})

# The connection's `?include_per_item=`, bound for each message it sends.
_connection: ContextVar[Sent] = ContextVar("loom_per_item_connection", default=None)


def connection_value(raw: str | None) -> Sent:
    """A connection's `?include_per_item=` as the field's value: `"own"`, true (`true`,
    `on`, `yes`, `1`) or false (`false`, `off`, `no`, `0`), in any case. None for no value
    and for any other, so a typo reads as a URL that names none, neither wider nor
    narrower."""
    word = (raw or "").strip().lower()
    if word == "own":
        return "own"
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    return None


def bind_connection(sent: Sent) -> None:
    """Bind the connection's `?include_per_item=` (`connection_value`) for the rest of the
    message."""
    _connection.set(sent)


def connection() -> Sent:
    """The connection's `?include_per_item=` bound for the message; None when it names
    none, and outside an MCP message."""
    return _connection.get()

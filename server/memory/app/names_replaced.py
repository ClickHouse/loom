"""Which memories name something a replaced decision was about.

"Sessions live in Redis" becomes "Sessions live in Postgres"; the older memory "Export
`REDIS_URL` before the integration tests" was never linked to it. A read of that memory
says so (`marks`), as a fact: it changes no rank and no visibility, and nothing is stored.

Each process keeps, per namespace, a list of the decisions that were replaced and the names
each replacement dropped (`listed`, `replaced_names.dropped`). A read looks a memory's words
up in it, so a memory that names none of them costs no statement. The list only proposes:
the same request confirms each mark by key through the upstream rule, as the note the memory
would carry had it declared `depends_on` the decision (`upstream.still_changed`), so an undo,
an erasure or a confirmation of the memory clears it at the next read, whatever the list
holds. A stale list misses a replacement: for about a minute, or for `REJUDGE_S` when what
changed is the text of a memory that superseded a decision and is none itself.

A name marks nothing while many memories use it, or while another decision, written or
confirmed after the replacement, still does: the word then says little about what was
replaced.

The list is built behind the reads, never on a request's path: at most once a minute a
process and namespace, from the whole namespace, in its own context. The caller waits
`COLD_WAIT_S` for the first one. `marks` never raises, and takes at most half of what is left
before the caller cuts the read (`cut_deadline`): a first list that is late, failed or
still being built marks by what it holds, a confirmation that fails or outruns its slice
marks none of its own rows, and a mark that needs a name or a text the request did not read,
or a row past the `ROWS_MAX` it confirms, is left out. Each names `names_replaced_unread` in
`degraded`.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import logging
import math
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, NamedTuple

from server.auth.authz import Role
from server.auth.context import current_auth
from server.core import cut_deadline, tenant_pool
from server.core.ch import plain_reads, set_query_tag, set_quota_key, statement_timeout
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_replaced import NamesReplaced
from server.memory.app import past_time, private_notes, upstream
from server.memory.app.upstream import Answer, Ask, RowRef
from server.memory.domain.decision_schema import CONSTRAINT_TAG
from server.memory.domain.fact_scope import REPO_PREFIX, is_scoped, private_to, same_repository
from server.memory.domain.memory_stage import RULE_TYPES, row_stage, stage_of
from server.memory.domain.record_kinds import state_value
from server.memory.domain.replaced_names import (
    NOTE,
    PART,
    SHORT,
    Name,
    ReplacementChange,
    dropped,
    named,
    note_text,
    printed,
    searched_text,
    sentence,
    tokens_of,
)
from server.memory.domain.upstream import (
    Change,
    Successor,
    Version,
    alive,
    anonymized,
    counted,
    standing,
    state_run_start,
    version_ref,
)
from server.memory.store import names_replaced as store
from server.memory.store import operator_edges
from server.memory.store.names_replaced import NamingRow, ReplacedRow
from server.memory.store.past_time import KeyId
from server.memory.store.rows import MemoryRow, version_time
from server.observability import degradations, metrics
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: how long a list answers before it is refreshed, the minute
# history-and-provenance.md gives a new replacement to show
REFRESH_S: Final = 60.0
# not a setting: the hour provenance-and-conflicts.md gives a refresh to see a new text of a
# successor that is no decision itself, and how often a build pays for judging every listed
# row again, up to `ROWS_READ` of them
REJUDGE_S: Final = 3600.0
# not a setting: the life of a list nobody refreshes, and of what `_read_uses` read of a name
KEEP_S: Final = 600.0
# not a setting: what a request waits for its namespace's first list
COLD_WAIT_S: Final = 0.25
# not a setting: what confirming a page may take, times `latency_budget_multiplier`
SLICE_S: Final = 0.1
# not a setting: the longest statement of a build
STATEMENT_S: Final = 2.0
# not a setting: the rows a build lists, the 4,000 provenance-and-conflicts.md states
ROWS_READ: Final = 4_000
# not a setting: the rows one slice of a build judges, which sizes one round's statements
# and how often a running build caches what it reached; the build ends with the same rows
# at any size, as each row is judged on its own
BUILD_SLICE: Final = 300
# not a setting: the newest replaced decisions that dropped a name a list keeps, the 2,000
# provenance-and-conflicts.md states; an older one marks nothing
REPLACEMENTS_MAX: Final = 2_000
# not a setting: the newest replaced texts of one row, and the pairs of texts one thread
# hop compares
TEXTS_PER_KEY: Final = 4
_PAIRS_TOGETHER: Final = 50
# not a setting: the live memories a name may be in before it is too general to mark one
GENERAL_OVER: Final = 20
# not a setting: the most names whose uses in the namespace one read looks up, the eight
# history-and-provenance.md states
NAMING_MAX: Final = 8
# not a setting: the rows of a page one confirmation reads, so it fits the slice `SLICE_S`
# gives; provenance-and-conflicts.md states the 20
ROWS_MAX: Final = 20
# not a setting: the newest candidates of one row a confirmation checks; `names_replaced_more`
# counts those confirmed past the `SHOWN_MAX` shown (history-and-provenance.md), so changing
# it changes what a client reads
CANDIDATES_MAX: Final = 20
# not a setting: the marks `names_replaced` carries, at most 3 as the op reference states
SHOWN_MAX: Final = 3

# The `degraded` effect of marks that could not be read.
UNREAD: Final = "names_replaced_unread"
# Its reason while a namespace's first list is late, failed or still being built.
NOT_LISTED: Final = "the namespace's replaced decisions are not all listed yet"
# Types that record what happened, which a later decision does not make out of date.
_EVENT_TYPES: Final = frozenset({"episodic", "experiment"})


@dataclass(frozen=True, slots=True)
class Replacement:
    """One replaced text of a decision and the names its replacement dropped."""

    decision: RowRef
    memory_id: str
    # The first version of the replaced text, and when it was written.
    version: int
    stood: datetime
    at: datetime
    change: ReplacementChange
    # The memory to open: what superseded the decision, or the decision itself.
    stands: RowRef
    stands_id: str
    # The content hash of its text as the list judged it.
    stands_sha: str
    repos: tuple[str, ...]
    names: tuple[Name, ...]


class Judged(NamedTuple):
    """What a build found in one row, the row as it was then, and the id of the memory that
    superseded it, "" for none."""

    row: ReplacedRow
    found: tuple[Replacement, ...]
    superseded_by: str = ""


_RowId = tuple[KeyId, str]


class _Decided(NamedTuple):
    """A live decision that uses a name as in force: its key, when it was last written or
    confirmed, and its `repo:` tags."""

    key: KeyId
    at: datetime
    repos: tuple[str, ...]


class Uses(NamedTuple):
    """What the live memories of the namespace say of one name."""

    general: bool  # it is in too many of them to mark one
    decided: tuple[_Decided, ...] = ()


@dataclass(slots=True)
class Listed:
    """One namespace's list. Its rows are fixed once it is cached, which weighs them; `due`
    and `uses` move."""

    rows: dict[_RowId, Judged]  # newest replacement first
    # When the next refresh starts, and when every row was last judged, on the monotonic
    # clock.
    due: float
    judged_at: float = -math.inf
    # How the namespace uses a name, and when that was read.
    uses: dict[Name, tuple[Uses, float]] = field(default_factory=dict)
    by_probe: dict[str, list[tuple[Replacement, Name]]] = field(init=False)

    def __post_init__(self) -> None:
        self.by_probe = {}
        for judged in self.rows.values():
            for replacement in judged.found:
                for name in replacement.names:
                    self.by_probe.setdefault(name.probe, []).append((replacement, name))

    @property
    def partial(self) -> bool:
        """Whether no build has judged every row yet, so a decision it lacks may mark too."""
        return self.judged_at == -math.inf

    @property
    def weight(self) -> int:
        return 1 + len(self.rows) + sum(map(len, self.by_probe.values()))


_LISTS: TtlCache[tuple[str, str], Listed] = TtlCache(
    KEEP_S,
    name="memory.names_replaced",
    maxsize=256,
    weigh=lambda held: held.weight,
    maxweight=200_000,
)
_BUILDING: SingleFlight[tuple[str, str], None] = SingleFlight()


def prepare(org: str, namespace: str) -> Listed | None:
    """The namespace's list, None before its first build listed anything. A missing or due
    one starts a build behind the caller, which `listed` joins."""
    key = (org, namespace)
    held = _LISTS.get(key)
    if held is None or time.monotonic() >= held.due:
        # Every reader of the namespace shares it: no caller's context.
        _BUILDING.start(key, functools.partial(_refresh, key), context=contextvars.Context())
    return held


async def listed(org: str, namespace: str) -> Listed | None:
    """The namespace's list; without one, what its first build has listed once it ends or
    `COLD_WAIT_S` passed. The build runs on."""
    if (held := prepare(org, namespace)) is not None:
        return held
    key = (org, namespace)
    if (build := _BUILDING.running(key)) is not None:
        await asyncio.wait([build], timeout=COLD_WAIT_S)
    return _LISTS.get(key)


async def _refresh(key: tuple[str, str]) -> None:
    """Build the namespace's list again and cache it. A failed build is due again after
    `REFRESH_S`: the list held then still answers, and without one an empty partial one
    does."""
    from server.auth.context import org_quota_key

    set_query_tag("memory.names_replaced")
    # The org's work, as a call's own statement is: its quota key and its key in the pools'
    # tenant reserve.
    set_quota_key(org_quota_key(key[0]))
    tenant_pool.set_key(key[0])
    try:
        with statement_timeout(STATEMENT_S):
            await _build(key)
    except Exception as e:  # noqa: BLE001 — a list nobody can read marks nothing, never fails a read
        log.warning("names_replaced: a list was not built: %s", type(e).__name__)
        due = time.monotonic() + REFRESH_S
        if (held := _LISTS.get(key)) is not None:
            held.due = due
        else:
            _LISTS.put(key, Listed({}, due))


async def _build(key: tuple[str, str]) -> None:
    """List the namespace's replaced decisions again. A row is judged again when its history
    moved, or that of the memory that superseded it, and every row is after `REJUDGE_S`. A
    build of several slices caches each: what it reached so far, then what the list before
    held of the unmoved rows it has not reached."""
    org, namespace = key
    started = time.monotonic()
    before = _LISTS.get(key) or Listed({}, 0.0)
    listing = await store.replaced_rows(org, namespace, limit=ROWS_READ + 1)
    rows = {(row.key, row.memory_id): row for row in listing[:ROWS_READ]}
    unmoved = {i: j for i, row in rows.items() if (j := before.rows.get(i)) and j.row == row}
    moved = {memory_id for _, memory_id in rows.keys() - unmoved.keys()}
    whole = started - before.judged_at >= REJUDGE_S
    kept = {
        row_id: judged
        for row_id, judged in unmoved.items()
        if not whole and judged.superseded_by not in moved
    }
    walked: dict[_RowId, Judged] = {}
    holding = 0
    for part in _slices(rows, kept):
        if walked:
            unreached = {i: j for i, j in unmoved.items() if i not in walked}
            _cache(key, Listed(walked | unreached, 0.0, before.judged_at), started)
        fresh = await _judge(org, namespace, [rows[i] for i in part if i not in kept])
        for row_id in part:
            if holding == REPLACEMENTS_MAX:
                break
            walked[row_id] = kept.get(row_id) or fresh[row_id]
            holding += bool(walked[row_id].found)
        if holding == REPLACEMENTS_MAX:
            break
    due = time.monotonic() + REFRESH_S
    _cache(key, Listed(walked, due, started if whole else before.judged_at), started)
    if len(listing) > ROWS_READ or len(walked) < len(rows):
        metrics.record_names_replaced_cut()


def _slices(rows: Iterable[_RowId], kept: Mapping[_RowId, Judged]) -> Iterator[list[_RowId]]:
    """`rows` in order, in parts of at most `BUILD_SLICE` rows that are not `kept`, up to the
    row where the `kept` ones fill the list: a row after it would be judged for nothing."""
    part: list[_RowId] = []
    asked = holding = 0
    for row_id in rows:
        part.append(row_id)
        if judged := kept.get(row_id):
            holding += bool(judged.found)
            if holding == REPLACEMENTS_MAX:
                break
        else:
            asked += 1
            if asked == BUILD_SLICE:
                yield part
                part, asked = [], 0
    if part:
        yield part


def _cache(key: tuple[str, str], built: Listed, started: float) -> None:
    """Cache `built` with the young answers about names it still holds: a name an erasure
    took leaves with its text."""
    if (held := _LISTS.get(key)) is not None:
        names = {name for found in built.by_probe.values() for _, name in found}
        since = time.monotonic() - KEEP_S
        built.uses = {
            name: answer
            for name, answer in held.uses.items()
            if name in names and answer[1] > since
        }
    _LISTS.put(key, built, started=started)


class _Pair(NamedTuple):
    """A replaced text of a decision (its first version `old`), and the row that stands in
    its place since `at`: another one, or the decision itself."""

    row_id: _RowId
    old: Version
    at: datetime
    change: ReplacementChange
    stands: Successor


async def _judge(org: str, namespace: str, rows: Sequence[ReplacedRow]) -> dict[_RowId, Judged]:
    """The replacements of each of `rows` that dropped a name: none in a row whose newest
    version the history does not hold yet."""
    if not rows:
        return {}
    started_s, now = int(time.time()), datetime.now(UTC)
    keys = sorted({row.key[3] for row in rows})
    read = await upstream.read_keys(org, namespace, keys, scope=WHOLE_NAMESPACE)
    lagging = upstream.lagging_ids(read.versions, read.heads)
    # On the clock of `still_changed`: a redaction replaces no text.
    at_key = {key: upstream.key_rows(read, key, now=now, redactions=False) for key in keys}
    histories = {
        (row.key, row.memory_id): states
        for row in rows
        if row.key not in lagging and (states := at_key[row.key[3]].get(row.memory_id))
    }
    named_by = {
        row_id: states[-1].superseded_by
        for row_id, states in histories.items()
        if states[-1].status == "superseded"
    }
    chains = await upstream.successor_chains(
        org, namespace, set(named_by.values()) - {""}, scope=WHOLE_NAMESPACE, now=now
    )
    successors = {memory_id: row for memory_id, (row, _) in chains.items() if row}
    pairs = [
        pair
        for row_id, states in histories.items()
        for pair in _pairs(row_id, states, successors, now)
    ]
    found = await _replacements(org, namespace, pairs, started_s) if pairs else {}
    judged = {}
    for row in rows:
        row_id = (row.key, row.memory_id)
        by = named_by.get(row_id, "")
        if by in successors:
            by = successors[by].memory_id  # the live end of a chain of supersessions
        judged[row_id] = Judged(row, found.get(row_id, ()), by)
    return judged


async def _replacements(
    org: str, namespace: str, pairs: Sequence[_Pair], started_s: int
) -> dict[_RowId, tuple[Replacement, ...]]:
    """The texts of `pairs` read and compared: the replacements that dropped a name, by the
    row of the decision, newest first."""
    olds = await past_time.read_versions(
        org, namespace, [version_ref(p.old) for p in pairs], started_s=started_s
    )
    today = await past_time.rows_today(
        org, namespace, list({_key_id(pair.stands) for pair in pairs})
    )
    texts = [
        (pair, old, new)
        for pair in pairs
        if (answer := olds.answers.get(version_ref(pair.old)))
        and answer.serves_value
        and (old := answer.row)
        and answer.sensitivity != "high"
        and (new := today.get(_key_id(pair.stands)))
        and _compares(pair, old, new)
    ]
    general = frozenset(PART.findall(namespace.lower()))
    found: dict[_RowId, tuple[Replacement, ...]] = {}
    for batch in itertools.batched(texts, _PAIRS_TOGETHER):
        for (pair, old, _), names in zip(
            batch, await asyncio.to_thread(_dropped, batch, general), strict=True
        ):
            newer = found.get(pair.row_id, ())
            seen = {name.key for replacement in newer for name in replacement.names}
            left = tuple(name for name in names if name.key not in seen)
            if left:
                found[pair.row_id] = (*newer, _replacement(namespace, pair, old, left))
    return found


def _pairs(
    row_id: _RowId, states: Sequence[Version], successors: Mapping[str, Successor], now: datetime
) -> list[_Pair]:
    """The newest `TEXTS_PER_KEY` replaced texts of one decision, newest first. A decision set
    aside replaces its last text only. One that left without a live successor (deleted,
    expired, rejected, moved away) replaces nothing."""
    readable = (v for v in states if standing(v) and v.redacted_at is None and not anonymized(v))
    # The first version of each run of versions that hold one text.
    runs = [next(run) for _, run in itertools.groupby(readable, key=lambda v: v.content_sha256)]
    head = states[-1]
    itself = Successor(
        head.memory_key,
        head.memory_id,
        head.agent,
        head.user_id,
        head.session_id,
        head.content_sha256,
    )
    if not runs:
        return []
    if head.status == "superseded":
        if (stands := successors.get(head.superseded_by)) is None:
            return []
        # What came after its last standing version: a departure before that was undone.
        stood = max(v.version for v in states if standing(v))
        left = next(v for v in states if v.version > stood)
        ends = [*runs[1:], left]
        return [
            _Pair(row_id, old, end.at, "replaced", stands)
            for old, end in reversed(list(zip(runs, ends, strict=True))[-TEXTS_PER_KEY:])
        ]
    if not alive(head, now):
        return []
    if head.state == "set_aside" and (start := state_run_start(states)):
        return [_Pair(row_id, runs[-1], start.stamped_at, "set_aside", itself)]
    return [
        _Pair(row_id, old, new.at, "replaced", itself)
        for old, new in reversed(list(itertools.pairwise(runs))[-TEXTS_PER_KEY:])
    ]


def _key_id(row: Successor) -> KeyId:
    return (row.agent, row.user_id, row.session_id, row.memory_key)


def _decides(memory_type: str, tags: Sequence[str]) -> bool:
    """Whether a row of this type and tags is a decision for the whole namespace: not one kept
    for a session, a branch or a person, nor a private note about a team."""
    return (
        (memory_type in RULE_TYPES or CONSTRAINT_TAG in tags)
        and not is_scoped(tags)
        and not private_to(tags)
    )


def _compares(pair: _Pair, old: MemoryRow, new: MemoryRow) -> bool:
    """Whether the two texts say what a decision for the whole namespace was replaced with:
    `old` was one, neither was only floated or is sensitive, and `new` is the row that
    stands, with the text it had when the pair was made."""
    return (
        _decides(old.memory_type, old.tags)
        and row_stage(old) != "undecided"
        and row_stage(new) != "undecided"
        and new.sensitivity != "high"
        and str(new.memory_id) == pair.stands.memory_id
        and new.content_sha256 == pair.stands.content_sha256
    )


def _dropped(
    batch: Sequence[tuple[_Pair, MemoryRow, MemoryRow]], general: frozenset[str]
) -> list[list[Name]]:
    return [
        dropped(
            searched_text(old.value_text),
            None if pair.change == "set_aside" else searched_text(new.value_text),
            general=general,
        )
        for pair, old, new in batch
    ]


def _repos(tags: Iterable[str]) -> tuple[str, ...]:
    return tuple(tag for tag in tags if tag.startswith(REPO_PREFIX))


def _replacement(
    namespace: str, pair: _Pair, old: MemoryRow, names: tuple[Name, ...]
) -> Replacement:
    return Replacement(
        decision=RowRef(namespace, *pair.old.identity),
        memory_id=pair.old.memory_id,
        version=version_ref(pair.old)[1],
        stood=pair.old.at,
        at=pair.at,
        change=pair.change,
        stands=RowRef(namespace, *_key_id(pair.stands)),
        stands_id=pair.stands.memory_id,
        stands_sha=pair.stands.content_sha256,
        repos=_repos(old.tags),
        names=names,
    )


class Noted(NamedTuple):
    """A memory a read serves, as its marks are read: its stored value or its excerpt, and
    whether it is about a stated time (`temporal_anchor`)."""

    ref: RowRef
    text: str
    memory_type: str
    tags: Sequence[str]
    stage: str
    dated: bool


class RowMarks(NamedTuple):
    """A memory's marks, newest replacement first, and how many more there are."""

    marks: tuple[NamesReplaced, ...] = ()
    more: int = 0


class Candidate(NamedTuple):
    """A name of a replaced decision that a memory uses, and how it writes it."""

    row: Noted
    replacement: Replacement
    name: Name
    shown: str


def _can_be_marked(row: Noted) -> bool:
    """Whether the memory says what holds: it was not only floated, and records nothing that
    happened."""
    return row.stage != "undecided" and not row.dated and row.memory_type not in _EVENT_TYPES


def candidates(row: Noted, held: Listed) -> list[Candidate]:
    """The names of `held` that `row` uses as in force, newest replacement first."""
    if not _can_be_marked(row):
        return []
    text = note_text(row.text, row.ref.memory_key)
    # Many decisions may have dropped one name: the text is searched for it once.
    written = functools.cache(functools.partial(named, text))
    found = [
        Candidate(row, replacement, name, shown)
        for probe in held.by_probe.keys() & tokens_of(text)
        for replacement, name in held.by_probe[probe]
        if row.ref.memory_key
        not in (replacement.decision.memory_key, replacement.stands.memory_key)
        and same_repository(row.tags, replacement.repos)
        and (shown := written(name))
    ]
    return sorted(found, key=lambda c: (c.replacement.at, c.name.key), reverse=True)


async def marks(
    org: str, rows: Sequence[Noted], *, scope: ReadFilters, op: str, short: bool = False
) -> dict[RowRef, RowMarks]:
    """The marks of each of `rows`, at most `SHOWN_MAX` a row; a row with none is absent. A
    decision that dropped several names a row uses marks it once. `short`, for a row among
    others: its newest mark alone, in the form its line opens with. A private note is marked
    by the decisions of the team it is about, never by those of the namespace that holds it.
    A row stored in a derived shadow (a labelled row, or a person's kept version beside the
    shared one) is marked by the list of the shadow's target, and its history and links are
    read under the target's name and label scope (`RowRef.under_target`). No list is built
    for a shadow, which would hold its decisions of every label set. Each row is answered
    under its own ref with the marks of its own text, so a kept version and the shared one
    at one key are marked apart.
    Never raises: what cannot be read marks nothing and is named in `op`'s `degraded`."""
    judged_by: dict[tuple[str, str], list[Noted]] = {}
    for row in filter(_can_be_marked, rows):
        home = row.ref.under_target().namespace
        judged_by.setdefault((home, private_to(row.tags) or home), []).append(row)
    form, shown = (SHORT, 1) if short else (NOTE, SHOWN_MAX)

    async def marked(decided_in: str, page: Sequence[Noted]) -> dict[RowRef, RowMarks]:
        try:
            # Past the cut the read answers nothing at all; half leaves it time to answer.
            async with asyncio.timeout(cut_deadline.left_s() / 2):
                found = await _page_marks(org, decided_in, page, scope, op)
            return {
                ref: RowMarks(
                    tuple(mark(c, form) for c in confirmed[:shown]), max(0, len(confirmed) - shown)
                )
                for ref, confirmed in found.items()
            }
        except Exception as e:  # noqa: BLE001 — an unread mark is left out, never fails the read or another namespace's marks
            log.debug("names_replaced: marks not confirmed: %s", type(e).__name__)
            degradations.partial(op, UNREAD, e)
            return {}

    parts = await asyncio.gather(
        *(marked(decided_in, page) for (_, decided_in), page in judged_by.items())
    )
    return {ref: served for part in parts for ref, served in part.items()}


async def _page_marks(
    org: str, namespace: str, rows: Sequence[Noted], scope: ReadFilters, op: str
) -> dict[RowRef, list[Candidate]]:
    """The candidates that mark each of `rows`, all held by one namespace or its derived
    shadow, by the decisions of `namespace`: that one, or the team they are private notes
    about, which marks nothing for a caller who may not read it. The first `ROWS_MAX` rows
    that name something are confirmed."""
    if rows[0].ref.under_target().namespace != namespace and not await private_notes.allowed(
        current_auth(), Role.VIEWER, org, namespace
    ):
        return {}
    held = await listed(org, namespace)
    if held is None or held.partial:
        degradations.partial(op, UNREAD, NOT_LISTED)
    if held is None:
        return {}
    named_in = {row.ref: found for row in rows if (found := _to_confirm(row, held))}
    if len(named_in) > ROWS_MAX:
        degradations.partial(op, UNREAD, "more rows than one confirmation reads")
    asked = dict(itertools.islice(named_in.items(), ROWS_MAX))
    if not asked:
        return {}
    budget = SLICE_S * settings.latency_budget_multiplier
    with plain_reads(), statement_timeout(budget):
        async with asyncio.timeout(budget):
            confirmed, unread = await confirm(org, namespace, asked, held, scope=scope)
    if unread:
        degradations.partial(op, UNREAD, "a name or a text was not read")
    return confirmed


async def confirm(
    org: str,
    namespace: str,
    asked: Mapping[RowRef, Sequence[Candidate]],
    held: Listed,
    *,
    scope: ReadFilters,
) -> tuple[dict[RowRef, list[Candidate]], bool]:
    """The candidates that mark each row of `asked` (`_confirmed`) by `held`, the list of
    `namespace`; a row with none is absent. And whether a name or a text was left unread.
    A row stored in a derived shadow is read under the shadow's target, where its edges are
    stored (`_ask`). Reads as its caller reads and raises a failed read."""
    answers, edges, _ = await asyncio.gather(
        upstream.still_changed(
            org,
            {_ask(ref, c.replacement) for ref, found in asked.items() for c in found},
            scope=scope,
        ),
        # No edge leaves its namespace, so a private note has none to its team's decision.
        operator_edges.counted_edges(
            org,
            namespace,
            [ref.memory_key for ref in asked if ref.under_target().namespace == namespace],
        ),
        _read_uses(org, namespace, held, itertools.chain(*asked.values())),
    )
    linked: dict[str, set[str]] = {}
    for edge in filter(counted, edges):
        linked.setdefault(edge.from_key, set()).add(edge.to_key)
    out: dict[RowRef, list[Candidate]] = {}
    left = False
    for ref, found in asked.items():
        confirmed, unread = _confirmed(ref, found, answers, linked.get(ref.memory_key, set()), held)
        left |= unread
        if confirmed:
            out[ref] = confirmed
    return out, left


def _to_confirm(row: Noted, held: Listed) -> list[Candidate]:
    """The newest `CANDIDATES_MAX` candidates of `row`, less those a young answer of
    `_read_uses` already rules out: a general name is in many memories, and each read of one
    would confirm it for nothing."""
    found = (
        c for c in candidates(row, held) if (use := uses_of(held, c.name)) is None or tells(c, use)
    )
    return list(itertools.islice(found, CANDIDATES_MAX))


async def _read_uses(org: str, namespace: str, held: Listed, asked: Iterable[Candidate]) -> None:
    """Read into `held` how the namespace uses each name of `asked` that has no young
    answer: at most `NAMING_MAX` names, newest replacement first. The next read takes the
    names after them."""
    newest_first = sorted(asked, key=lambda c: c.replacement.at, reverse=True)
    names = dict.fromkeys(c.name for c in newest_first if uses_of(held, c.name) is None)
    await asyncio.gather(
        *(read_use(org, namespace, held, name) for name in itertools.islice(names, NAMING_MAX))
    )


async def read_use(org: str, namespace: str, held: Listed, name: Name) -> list[KeyId]:
    """Read into `held` how the namespace uses `name`, and answer the live memories that may
    use it: none of a general name."""
    rows, more = await store.rows_naming(org, namespace, name)
    use = uses(name, rows, more=more)
    held.uses[name] = (use, time.monotonic())
    return [] if use.general else [row.key for row in rows]


def uses(name: Name, rows: Iterable[NamingRow], *, more: bool = False) -> Uses:
    """What `rows`, the live memories that may use `name`, say of it; `more`: they were too
    many to read."""
    using = [row for row in rows if named(note_text(row.excerpt, row.key[3]), name)]
    return Uses(
        more or len(using) > GENERAL_OVER,
        tuple(
            _Decided(row.key, version_time(row.version).replace(tzinfo=UTC), _repos(row.tags))
            for row in using
            if _decides(row.memory_type, row.tags)
            and stage_of(row.memory_type, row.tags, person_attested=False) != "undecided"
            and not state_value(row.memory_type, row.tags)
        ),
    )


def uses_of(held: Listed, name: Name) -> Uses | None:
    """What was read of `name` in the last `KEEP_S`, None for nothing."""
    answer = held.uses.get(name)
    return answer[0] if answer and answer[1] > time.monotonic() - KEEP_S else None


def tells(c: Candidate, use: Uses) -> bool:
    """Whether the candidate's name still says that its memory is about what was replaced:
    few memories use it, and no other decision for the memory's repository, written or
    confirmed after the replacement, does."""
    return not use.general and not any(
        decided.at > c.replacement.at
        and RowRef(c.replacement.decision.namespace, *decided.key) != c.row.ref
        and same_repository(c.row.tags, decided.repos)
        for decided in use.decided
    )


def _ask(ref: RowRef, r: Replacement) -> Ask:
    """The ask of a row read under its target (`RowRef.under_target`): a read of the target
    reads the key under both names and judges each version by the request's label scope."""
    return Ask(ref.under_target(), r.decision, r.memory_id, r.version, since=r.stood)


def _confirmed(
    ref: RowRef,
    found: Iterable[Candidate],
    answers: Mapping[Ask, Answer | None],
    linked: Collection[str],
    held: Listed,
) -> tuple[list[Candidate], bool]:
    """The candidates of one memory that mark it, one a decision: the name `tells`, the
    memory is older than the replacement and nobody confirmed it since, it is not linked to
    the decision (which has its own note), and the replacement still stands. And whether
    another may mark it, whose name or texts were not read."""
    out: dict[str, Candidate] = {}
    unread = False
    for c in found:
        r = c.replacement
        ask = _ask(ref, r)
        if r.memory_id in out or ask not in answers:
            continue
        if r.decision.memory_key in linked or r.stands.memory_key in linked:
            continue
        use, answer = uses_of(held, c.name), answers[ask]
        if use is not None and not tells(c, use):
            continue
        if answer is not None and not (answer.stood < r.at and _stands(r, answer.change)):
            continue
        if use is None or answer is None:
            unread = True
        else:
            out[r.memory_id] = c
    return list(out.values()), unread


def _stands(r: Replacement, change: Change | None) -> bool:
    """Whether the decision is still replaced as the list judged it: not undone, deleted or
    redacted, and with the same text or memory in its place."""
    if change is None or change.row.tombstoned_at or change.row.redacted_at:
        return False
    if change.kind == "revised":
        return change.row.content_sha256 == r.stands_sha
    if change.kind == "superseded":
        by = change.successor
        return by is not None and (by.memory_id, by.content_sha256) == (r.stands_id, r.stands_sha)
    return True


def mark(c: Candidate, form: str) -> NamesReplaced:
    """The candidate as a read serves it, its `text` in `form` (`NOTE` or `SHORT`)."""
    r, name, about = c.replacement, printed(c.shown), printed(c.name.shown)
    return NamesReplaced(
        name=name,
        about=about,
        change=r.change,
        changed_at=r.at,
        **r.stands._asdict(),
        memory_id=r.stands_id,
        text=sentence(
            form,
            name=name,
            about=about,
            change=r.change,
            at=r.at,
            now=datetime.now(UTC),
            namespace=r.stands.namespace,
            memory_key=r.stands.memory_key,
        ),
    )


def noted(row: MemoryRow) -> Noted:
    return Noted(
        RowRef(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key),
        row.value_text,
        row.memory_type,
        row.tags,
        row_stage(row),
        dated=row.temporal_anchor is not None,
    )


async def row_marks(org: str, row: MemoryRow, *, op: str) -> RowMarks:
    """The marks of the one memory a read serves, in the request's scope."""
    asked = noted(row)
    found = await marks(org, [asked], scope=request_scope(), op=op)
    return found.get(asked.ref, RowMarks())

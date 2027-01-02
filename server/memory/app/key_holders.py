"""Which memory keys a namespace holds now, for a caller that serves a key only while
the namespace holds a row at it, and which hits a search's trace row lists a request is
served (`trace_hits_read`), for a read that lists the keys a search served, a page at a
time when it reads them by run (`run_keys_served`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime
from functools import partial
from typing import Any, Final, NamedTuple

import server.memory.store as memory_repo
from server.auth import namespace_labels
from server.core import label_scope, naming, pg, request_work
from server.core.background import gather_or_cancel
from server.core.ch import op_named
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.label_scope import LabelScope
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, row_in_read_scope
from server.memory.app import link_ends
from server.memory.app.digest_chain import DIGEST_KEY_PREFIX
from server.memory.app.search import pg_validation
from server.memory.domain.search_types import TraceHit, split_chunk_key
from server.memory.store import pg_memory
from server.memory.store import shared as shared_store
from server.memory.store.reads import SHADOW_ROW_TABLES, HiddenKeys, ReadChunk, WriterKey

# The keys of the hits a search computes from the rows it read, which name no row
# (`search.evidence`).
COMPUTED_KEYS: Final = frozenset({"derived_aggregate", "temporal_diff"})
# A current-state hit's key: the prefix, then the key of the row it quotes
# (`fetch_current_state_observation`).
OBSERVATION_PREFIX: Final = "observation:"
# An entity summary hit's key: the prefix, then the entity (`fetch_entity_summaries`).
ENTITY_SUMMARY_PREFIX: Final = "entity_summary:"
# The hits one read of a run's trace rows takes (`run_keys_served`), judged together between
# awaits: the judgment's longest stall of the event loop was about 45 ms at 5,000 hits on a
# loaded machine, and 100 ms at 10,000. It sets how many pages a run takes, never which keys
# are served.
TRACE_KEYS_PAGE: Final = 5_000  # not a setting: a scale bound


def names_memory_row(key: str) -> bool:
    """Whether a search hit's key can name a memory row: not a chunk's id, an observation's
    or an entity summary's hit key, nor a computed hit's. A session digest's key
    (`summary:<session>`) can."""
    return not (
        key.startswith(("chunk:", OBSERVATION_PREFIX, ENTITY_SUMMARY_PREFIX))
        or key in COMPUTED_KEYS
    )


async def keys_held(org: str, namespace: str, memory_keys: Sequence[str]) -> set[str]:
    """The keys among `memory_keys` at which the namespace holds a row that is not
    deleted, under any agent, user or session, and that the request's label condition
    admits. Under the Postgres authority the read starts once ClickHouse holds every
    revision the namespace committed that the caller's label scope admits, or fails
    (`published_reads`). No key, no statement."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return set()
    label = await label_scope.scope(org, [namespace])
    async with pg_validation.published_reads(org, [namespace], scope=label):
        rows = await memory_repo.rows_at_keys(org, namespace, keys, label=label)
    return {str(r["memory_key"]) for r in rows if r["tombstoned_at"] is None}


class ChunkParents(NamedTuple):
    """What decides whether a request is served the chunks cut from some memory rows: the
    judgment of those rows' keys, and of any other keys asked beside them (`keys`,
    `hidden_keys`), and the parents of which the request does not read each row of the
    chunk's writer at the key (`withheld`, `withheld_writer_keys`)."""

    keys: HiddenKeys
    withheld: set[WriterKey]

    def follows(self, parent: WriterKey) -> bool:
        """Whether a chunk cut from `parent` is served: one cut from no memory row, a
        transcript's, is judged by its own labels alone; any other while its row's key is
        not hidden from the request and the request reads each row of the chunk's writer
        at the key."""
        return not parent.memory_key or (
            parent.memory_key not in self.keys.hidden and parent not in self.withheld
        )


async def chunk_parents(
    org: str, namespace: str, parents: Collection[WriterKey], keys: Collection[str] = ()
) -> ChunkParents:
    """`ChunkParents` of `parents`, with `keys` judged beside their keys in the same read.
    Both reads run side by side."""
    named = {p for p in parents if p.memory_key}
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Awaitable[Any], ...] = (
        memory_repo.hidden_keys(org, namespace, ({p.memory_key for p in named} | set(keys)) - {""}),
        memory_repo.withheld_writer_keys(org, namespace, named),
    )
    judged: HiddenKeys
    withheld: set[WriterKey]
    judged, withheld = await gather_or_cancel(*reads)
    return ChunkParents(judged, withheld)


def _row_key(key: str) -> str:
    """The key of the memory row a hit at `key` reads: the key itself, or the key a
    current-state hit quotes; '' for a hit no memory row stands behind (a chunk, an entity
    summary, a computed hit)."""
    if key.startswith(OBSERVATION_PREFIX):
        return key.removeprefix(OBSERVATION_PREFIX)
    if key.startswith(("chunk:", ENTITY_SUMMARY_PREFIX)) or key in COMPUTED_KEYS:
        return ""
    return key


def _stored(flags: Mapping[tuple[str, str], bool], at: str, names: Sequence[str]) -> list[bool]:
    """Of each name among `names` under which a row is stored at `at`, whether the request
    reads every such row there (`flags`, by (namespace, key or entity))."""
    return [flags[(n, at)] for n in names if (n, at) in flags]


# The user and session a shared copy lies under: none.
_SHARED_IDENTITY: Final = ("-", "-")


class _NameReads(NamedTuple):
    """What the reads of `trace_hits_read` found of the hits judged by their names: the
    chunks by the (session, index) pair they are stored at, so a hit looks up its own."""

    chunks: Mapping[tuple[str, int], list[ReadChunk]]
    parents: ChunkParents
    digests: set[str]
    summaries: dict[tuple[str, str], bool]
    # The (namespace, key) of each shared copy the request reads (`_shared_copies`).
    shared: set[tuple[str, str]]

    @property
    def keys(self) -> HiddenKeys:
        return self.parents.keys

    def whole(self, key: str, names: Sequence[str]) -> bool:
        """Whether a memory row is stored at `key` under `names`, live or deleted, or a
        shared copy the request reads, and the request reads every memory row there."""
        held = _stored(self.keys.whole, key, names)
        return all(held) and (bool(held) or any((n, key) in self.shared for n in names))

    def chunk(self, session_id: str, index: int | None, names: Sequence[str]) -> bool:
        """Whether a chunk is stored at the pair under `names`, live or deleted, and the
        request reads every such chunk and each follows the row it was cut from."""
        if index is None:
            return False
        at = [c for c in self.chunks.get((session_id, index), ()) if c.namespace in names]
        return bool(at) and all(c.read and self.parents.follows(c.parent) for c in at)

    def summary(self, entity: str, names: Sequence[str]) -> bool:
        """Whether a summary of `entity` is stored under `names`, live or deleted, and the
        request reads every such summary."""
        held = _stored(self.summaries, entity, names)
        return bool(held) and all(held)

    def digest(self, key: str, names: Sequence[str]) -> bool:
        """Whether a session digest's key is served: the request reads every row stored at
        the key under `names`, if any, and is served the session's latest digest or a live
        row holds the key, since a `summary:` key names a digest only when none does."""
        rows = _stored(self.keys.whole, key, names)
        return all(rows) and (key not in self.digests or key in self.keys.live)


async def trace_hits_read(
    org: str, namespace: str, hits: Collection[TraceHit], *, live_only: Collection[str] = ()
) -> set[TraceHit]:
    """Of `hits`, as a search's trace row lists them, each a key with the row it came from
    where the trace names one (`TraceHit`), those the request's label scope serves. A key
    a caller holds with no row, such as one a run's row stores, is passed as a hit that
    names none (`TraceHit(key)`) and judged as such:

    - a hit from a row of a namespace other than `namespace` and its derived shadow is
      not served;
    - a hit whose row the trace names by its id, of a memory key or of a current-state
      hit's key (`observation:<key>`, the row it quotes), while the scope reads that row,
      live or deleted, and every other row of that id at the key there
      (`reads.rows_read`), whatever it reads of the other rows at the key;
    - any other hit, which names no row (a chunk, a digest, an entity summary, a computed
      hit, a memory or current-state hit whose row's head the search did not find or could
      not read, one a build before rows were named logged, a key a run's row stores), only
      while the scope hides no row of the namespace and its shadow
      (`label_scope.keeps_every_row`), so whether a request is served one follows its own
      scope, never which rows are stored at the key. To such a
      request, by every row its name could mean, under the namespace the trace names for
      it, else under the namespace and its shadow, live or deleted: a memory key, or the
      key a current-state hit quotes, while a row is stored at it, or the namespace holds
      a live shared copy at it the request reads (`_shared_copies`, as a copy promoted
      under another key is), and the scope reads every row stored there
      (`HiddenKeys.whole`); a chunk's id, `chunk:<session>:<index>`, while
      a chunk is stored there and the scope reads every such chunk (`read_chunks`) and
      each follows the row it was cut from (`ChunkParents.follows`), as an evidence export
      judges a chunk; `entity_summary:<entity>` while a summary of the entity is stored
      and the scope reads every one (`read_entity_summaries`); `summary:<session>` while
      the scope reads every row stored at the key and is served the session's latest
      digest or a live row holds the key (`link_ends.withheld_digests`); a computed hit's
      key (`COMPUTED_KEYS`), figured from several rows, while the scope reads every row
      stored at it, if any. With nothing hidden these read whether a memory key's, a
      chunk's or a summary's rows are still stored. After them the shadow's live label
      sets are read again, past the scope's cached copy (`namespace_labels.live_set_ids`):
      a set is stored before its rows, so one stored since the copy was cached, which the
      request does not read, or a shadow too large to list, leaves every such hit
      unserved. That read runs whenever a hit is judged by its name, which follows the hits
      listed and the scope alone. When the request reads each of those sets, one more
      statement asks whether the shadow holds a row of any other set in the tables those
      hits are judged by (`reads.shadow_holds_other_sets`): a user's erasure takes the
      label sets that hold the user's person entry and leaves the rows that carry them,
      which no request reads, so such a row leaves every such hit unserved too. Under the
      Postgres authority, when loom.memory is among those tables, a statement before it
      asks whether the shadow holds a revision of any other set, or whose journal row is
      not found, that ClickHouse may not show yet (owed, parked or unconfirmed), or an
      unconfirmed direct write to one of those tables, which names no set
      (`pg_memory.other_sets_unpublished`). The wait leaves out the revisions the request
      does not read and confirms no direct write, and an erasure deletes sets without
      waiting for their rows, so either leaves every such hit unserved as well: on a
      replicated ClickHouse a judgment with a chunk's hit among its hits is refused after
      a chunk is written to the shadow, until its markers are confirmed. Whether either
      statement runs follows the hits listed, the scope and the shadow's live sets, never
      the rows.

    A hit whose key is also among `live_only` is served only while the namespace holds a
    live row at the key that the request reads, too (`keys_held`), as a per-item
    decision's key is.

    It fails closed: a hit no row holds now is not served, since nothing tells whether
    the row retention or an erasure removed was labelled, nor is any hit once a read
    fails. Under the Postgres authority the reads start once ClickHouse holds every
    revision committed in the namespace and its shadow that the request's label scope
    admits, or fail (`published_reads`). A session's digest is proved over the whole
    namespace (`WHOLE_NAMESPACE`): every op that lists the keys refuses a request bound
    below it, and run.complete names none. The chunks are read first, then the rest side
    by side, as private work (`diagnostics.private_work`), with the op in each statement's
    `log_comment` (`ch.op_named`) and its log records kept: which reads run, and what they
    read, follow the kinds of key listed, the rows named and the rows hidden from the
    request, so none of it reaches the request's `Server-Timing`. The label scope is taken
    first, where its notes reach the request, and the wait for Postgres runs next, as
    private work: both run with or without a hit, so neither the scope's notes nor a
    refusal while ClickHouse lags tell a list of hits all hidden from the request from an
    empty one. No hit, no other statement; no hit judged by its name for a scope that may
    hide a row, no read of them."""
    # The scope is taken here, where its notes reach the request; the reads use it.
    label = await label_scope.scope(org, [namespace])
    shadow = naming.shadow_of(namespace)
    ours = {h for h in hits if h.memory_key and h.namespace in ("", namespace, shadow)}
    by_row = {h for h in ours if h.memory_id and h.namespace and _row_key(h.memory_key)}
    # A hit that names no row may have come from any row at its name: a scope that may
    # hide one is served none, whichever rows are stored there.
    by_name = ours - by_row if label_scope.keeps_every_row(label, namespace) else set()
    keys = {h.memory_key for h in by_name}
    chunk_at = {k: split_chunk_key(k) for k in keys if k.startswith("chunk:")}
    entity_of = {
        k: k.removeprefix(ENTITY_SUMMARY_PREFIX)
        for k in keys
        if k.startswith(ENTITY_SUMMARY_PREFIX)
    }
    rows = {k: _row_key(k) for k in keys - chunk_at.keys() - entity_of.keys()}
    named = {k for k in rows.values() if k}
    # A computed hit's key is judged by the rows a key of its name holds.
    judged_keys = named | (COMPUTED_KEYS & keys)
    pairs = {(sid, idx) for sid, idx in chunk_at.values() if idx is not None}
    # Only a hit that may be served is read for a live row: a scope that may hide a row
    # reads none for the hits that name no row.
    live = {h.memory_key for h in by_row | by_name}.intersection(live_only)
    with private_work(logs_after=True), op_named():
        async with pg_validation.published_reads(org, [namespace, shadow], scope=label):
            if not ours:
                return set()
            found = await memory_repo.read_chunks(org, namespace, pairs)
            # `gather_or_cancel` takes awaitables of one type: the results are typed here.
            reads: tuple[Awaitable[Any], ...] = (
                chunk_parents(org, namespace, {c.parent for c in found}, judged_keys),
                link_ends.withheld_digests(org, namespace, named, scope=WHOLE_NAMESPACE),
                memory_repo.read_entity_summaries(org, namespace, set(entity_of.values())),
                memory_repo.rows_read(
                    org,
                    namespace,
                    {(h.namespace, h.memory_id, _row_key(h.memory_key)) for h in by_row},
                ),
                keys_held(org, namespace, sorted(live)),
                _shared_copies(org, namespace, named),
            )
            parents: ChunkParents
            digests: set[str]
            summaries: dict[tuple[str, str], bool]
            read_rows: set[tuple[str, str, str]]
            held: set[str]
            shared: set[str]
            parents, digests, summaries, read_rows, held, shared = await gather_or_cancel(*reads)
            # A set is stored before its rows: every live set of a row the reads above
            # found is listed now, whatever the scope's cached copy of the sets holds.
            if by_name and not await _reads_every_set(
                org, namespace, label, _judged_tables(keys, chunk_at, entity_of)
            ):
                by_name = set()
    at_pair: dict[tuple[str, int], list[ReadChunk]] = {}
    for c in found:
        at_pair.setdefault((c.session_id, c.chunk_index), []).append(c)
    judged = _NameReads(at_pair, parents, digests, summaries, {(namespace, k) for k in shared})
    served = {h for h in by_row if (h.namespace, h.memory_id, _row_key(h.memory_key)) in read_rows}
    for h in by_name:
        names = (h.namespace,) if h.namespace else (namespace, shadow)
        key = h.memory_key
        if key in chunk_at:
            ok = judged.chunk(*chunk_at[key], names)
        elif key in entity_of:
            ok = judged.summary(entity_of[key], names)
        elif key in COMPUTED_KEYS:
            # Figured from several rows: none need be stored at its key.
            ok = all(_stored(judged.keys.whole, key, names))
        elif key.startswith(DIGEST_KEY_PREFIX):
            ok = judged.digest(key, names)
        else:
            ok = judged.whole(rows[key], names)
        if ok:
            served.add(h)
    return {h for h in served if h.memory_key not in live - held}


async def _shared_copies(org: str, namespace: str, keys: Collection[str]) -> set[str]:
    """Of `keys`, those at which `namespace` holds a live shared copy the request reads
    (`shared.live_keys`, under the Postgres authority each live head's). A copy carries
    no label and lies under no user or session, so every read scope of the namespace
    reads it but one narrowed to a user or a session, which reads none, as a read of
    shared copies at a past time answers it; a scope that does not resolve reads none
    either. Nothing is read for no key or for a scope that reads no copy."""
    if not keys:
        return set()
    try:
        reads = row_in_read_scope(request_scope(), *_SHARED_IDENTITY)
    except (AuthInsufficientError, IdentityIncompleteError):
        reads = False
    if not reads:
        return set()
    return await shared_store.live_keys(org, namespace, sorted(keys))


async def _other_sets_in_shadow(
    org: str, shadow: str, live_sets: frozenset[int], tables: Collection[str]
) -> bool:
    """Whether `shadow` holds a row of a label set other than `live_sets`, in ClickHouse in
    `tables` (`reads.shadow_holds_other_sets`) or, under the Postgres authority, one
    ClickHouse may not show yet, an unconfirmed direct write's marker counting as one
    (`pg_memory.other_sets_unpublished`): the wait before the judgment leaves out the
    revisions the caller does not read, waits for no parked delivery and confirms no
    direct write, and a user's erasure deletes sets without waiting for the rows that
    carry them. Postgres is asked first, so a row it no longer holds as owed, parked or
    unconfirmed is one ClickHouse shows by the time it is asked. Both are asked whatever
    the first answers, so which statements run follows the hits, the scope and the live
    sets alone."""
    unpublished = pg.enabled() and await pg_memory.other_sets_unpublished(
        org, shadow, live_sets, tables
    )
    stored = await memory_repo.shadow_holds_other_sets(org, shadow, live_sets, tables)
    return unpublished or stored


async def names_served(org: str, namespace: str) -> bool:
    """Whether the request may be served any memory key that names no row, such as one a
    run's row stores, by `trace_hits_read`'s rule before any key's rows are read: its
    label scope hides no row of `namespace` and its shadow
    (`label_scope.keeps_every_row`), reads each of the shadow's live label sets, read
    now past the scope's cached copy, and the shadow holds no memory row
    (`SHADOW_ROW_TABLES["key"]`) of any other set, nor, under the Postgres authority,
    one ClickHouse may not show yet (`_reads_every_set`). The answer is the same for
    every such key of the namespace.

    The scope is taken first, where its notes reach the request. For a scope that hides
    no row the reads follow as private work, with the op in each statement's
    `log_comment` (`ch.op_named`), once ClickHouse holds every revision committed in the
    namespace and its shadow that the scope admits under the Postgres authority
    (`published_reads`, which a caller that waited for them already does not repeat): a
    scope that hides no row of the namespace waits for all of it, and a revision of the
    shadow it leaves out is of a set it does not read, which `_reads_every_set` finds.
    Whether the reads run follows the scope; whether the Postgres statement and the
    ClickHouse read of other sets run follows the shadow's live sets too. Raises what
    the wait or a read raises (`pg_validation.UNPUBLISHED_ERRORS` among them, a busy
    pool's on the live-set read too): the caller decides what a failure answers."""
    label = await label_scope.scope(org, [namespace])
    if not label_scope.keeps_every_row(label, namespace):
        return False
    shadow = naming.shadow_of(namespace)
    tables = {SHADOW_ROW_TABLES["key"]}
    with private_work(logs_after=True), op_named():
        async with pg_validation.published_reads(org, [namespace, shadow], scope=label):
            return await _reads_every_set(org, namespace, label, tables)


# The request's memos of what `reads_every_memory_set_in` reads of a shadow: its live label
# sets, and whether it holds a memory row of a set other than those.
_LIVE_SETS: Final = "key_holders.live_sets"
_OTHER_MEMORY_SETS: Final = "key_holders.other_memory_sets"


async def reads_every_memory_set_in(
    org: str, namespaces: Collection[str], label: LabelScope
) -> set[str]:
    """Of `namespaces`, those whose derived shadow's memory rows `label` reads whole, for a
    count of memory keys that treats a namespace as one `label` hides no row of once
    `label_scope.keeps_every_row` holds (`session_memory.judged_in`): `label` reads each of
    the shadow's live label sets, read now past its cached copy, and the shadow holds no
    memory row of any other set, in ClickHouse or, under the Postgres authority, still in
    flight (`_reads_every_set`'s rule over `SHADOW_ROW_TABLES["key"]`). Each shadow is read
    once a request (`request_work.memo`), in one batch for each call that finds shadows not
    yet read: one read of the live sets, then, of the shadows whose sets `label` reads, one
    statement in Postgres under its authority and one in ClickHouse. So which statements run
    follows the shadows, their live sets and the scope, never the rows. Raises what a read
    raises."""
    shadows = {ns: naming.shadow_of(ns) for ns in namespaces}
    live = await _live_sets(org, shadows.values())
    read = {
        ns: sets
        for ns, shadow in shadows.items()
        if (sets := live[shadow]) is not None and label_scope.keeps_every_row(label, ns, sets)
    }
    other = await _other_memory_sets(org, {shadows[ns]: sets for ns, sets in read.items()})
    return {ns for ns in read if shadows[ns] not in other}


async def _live_sets(org: str, shadows: Collection[str]) -> dict[str, frozenset[int] | None]:
    """`namespace_labels.live_set_ids` of each of `shadows`, those the request has not read
    in one read."""
    memo = request_work.memo(_LIVE_SETS)
    if unread := sorted({shadow for shadow in shadows if (org, shadow) not in memo}):
        for shadow, sets in (await namespace_labels.live_set_ids_of(org, unread)).items():
            memo[(org, shadow)] = sets
    return {shadow: memo[(org, shadow)] for shadow in shadows}


async def _other_memory_sets(org: str, sets_by_shadow: Mapping[str, frozenset[int]]) -> set[str]:
    """Those of the shadows of `sets_by_shadow` holding a memory row of a set other than
    their own, those the request has not asked about asked at once: Postgres first under its
    authority, then ClickHouse, both whatever the first answers (`_other_sets_in_shadow`)."""
    memo = request_work.memo(_OTHER_MEMORY_SETS)
    if unread := {s: sets for s, sets in sets_by_shadow.items() if (org, s, sets) not in memo}:
        tables = {SHADOW_ROW_TABLES["key"]}
        unpublished = (
            await pg_memory.shadows_with_other_sets_unpublished(org, unread, tables)
            if pg.enabled()
            else set()
        )
        stored = await memory_repo.memory_shadows_holding_other_sets(org, unread)
        for shadow, sets in unread.items():
            memo[(org, shadow, sets)] = shadow in unpublished or shadow in stored
    return {shadow for shadow, sets in sets_by_shadow.items() if memo[(org, shadow, sets)]}


async def _reads_every_set(
    org: str, namespace: str, label: LabelScope, tables: Collection[str]
) -> bool:
    """Whether `label` reads each live label set of `namespace`'s shadow, read now past
    its cached copy (`namespace_labels.live_set_ids`; a shadow with more sets than one read
    lists reads as one it does not), and the shadow holds no row of any other set in
    `tables`, values of `SHADOW_ROW_TABLES`, in ClickHouse or, under the Postgres
    authority, still in flight (`_other_sets_in_shadow`): a user's erasure takes the sets
    that hold the user's person entry and leaves the rows that carry them, which no
    request reads. Those reads run only once the first finds every set read, so whether
    they run follows the scope and the shadow's live sets, never the rows."""
    shadow = naming.shadow_of(namespace)
    live_sets = await namespace_labels.live_set_ids(org, shadow)
    return (
        live_sets is not None
        and label_scope.keeps_every_row(label, namespace, live_sets)
        and not await _other_sets_in_shadow(org, shadow, live_sets, tables)
    )


def _judged_tables(
    keys: Collection[str], chunk_at: Mapping[str, Any], entity_of: Mapping[str, str]
) -> set[str]:
    """The tables whose shadow rows the hits of `keys`, judged by their names, are judged
    by (`SHADOW_ROW_TABLES`): a key's memory rows, a chunk's parent's included; a chunk's
    rows; an entity's summaries."""
    kinds = {"chunk"} if chunk_at else set()
    if entity_of:
        kinds.add("entity_summary")
    if set(keys) - entity_of.keys():
        kinds.add("key")
    return {SHADOW_ROW_TABLES[kind] for kind in kinds}


class RunKeys(NamedTuple):
    """What a run's trace serves a request (`run_keys_served`): its keys in key order, the
    keys of `also` served, and each hit of those keys served, a key with the row it came
    from (`TraceHit`)."""

    keys: list[str]
    also: set[str]
    hits: list[TraceHit]


async def run_keys_served(
    org: str,
    namespace: str,
    run_id: str,
    cut: int,
    *,
    since: datetime | None = None,
    judge: Callable[[set[TraceHit]], Awaitable[AbstractSet[TraceHit]]] | None = None,
    also: Collection[str] = (),
    ch: Any = None,
) -> RunKeys:
    """The distinct keys memory.search returned under `run_id` in `namespace` of which
    `judge` serves a hit (default `trace_hits_read`), in key order, at most `cut`, every
    served hit of those keys, and the keys of `also` it serves, each judged as a hit that
    names no row, with the first page. The trace log is read `TRACE_KEYS_PAGE` hits a page
    (`run_trace_keys`), each a key with the row it came from, each page judged before the
    next is read, until a page comes back short or `cut` keys are served and the page ends
    past the last of them, so a key left out takes no place in the cut, the last key's
    hits on the next page are read too, and no bound but the keys' own decides which
    served keys are read. A page past the first is read only because hits left out made
    the cut short or the last key's hits ran past the page, so it and its judgment are
    private work. So is the first: its statement runs on every call, but the bytes it
    reads include those of hits hidden from the request. Each runs with the op in its
    statements' `log_comment` and its log records kept (`ch.op_named`, `private_work`'s
    `logs_after`). The label scope is taken first, on the request, then the wait for
    Postgres (`published_reads` of the revisions of the namespace and its shadow that the
    request's label scope admits), once for the run, before its first page, which each
    page's judgment finds taken; each page is judged even when it lists no hit. So neither
    the scope's notes nor a refusal while ClickHouse lags tell a run whose hits are all
    hidden from one that recalled none, nor a run of one page from one of more. `since`, a
    time before the run began, lets each read skip the rows logged before it; with none,
    each page reads every row the namespace's log keeps."""
    judged_by = judge or partial(trace_hits_read, org, namespace)
    label = await label_scope.scope(org, [namespace])
    keys: list[str] = []
    hits: list[TraceHit] = []
    pending = {TraceHit(k) for k in also if k}
    held: set[str] = set()
    after = TraceHit("")
    with private_work(logs_after=True), op_named():
        # One wait for the whole run, before its first page; each page's judgment finds it
        # taken. Whether it fails follows the lag alone, not how many pages hits left out
        # took.
        names = [namespace, naming.shadow_of(namespace)]
        async with pg_validation.published_reads(org, names, scope=label):
            while True:
                page = await memory_repo.run_trace_keys(
                    org, namespace, run_id, after, TRACE_KEYS_PAGE, since=since, ch=ch
                )
                judged = await judged_by(set(page) | pending)
                held |= {h.memory_key for h in pending if h in judged}
                pending = set()
                for h in page:
                    if h not in judged:
                        continue
                    hits.append(h)
                    # A page is in key order, and so is each page after it.
                    if not keys or keys[-1] != h.memory_key:
                        keys.append(h.memory_key)
                # Hits come in key order: once the page ends past the cut's last key, every
                # hit of that key has been read.
                if len(page) < TRACE_KEYS_PAGE or (
                    len(keys) >= cut and (cut < 1 or page[-1].memory_key != keys[cut - 1])
                ):
                    kept = keys[:cut]
                    inside = set(kept)
                    return RunKeys(kept, held, [h for h in hits if h.memory_key in inside])
                after = page[-1]

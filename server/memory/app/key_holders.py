"""Which memory keys a namespace holds now, for a caller that serves a key only while
the namespace holds a row at it, and which keys a search hit names a request is served
(`keys_read`), for a read that lists the keys a search served, a page at a time when it
reads them by run (`run_keys_served`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime
from functools import partial
from typing import Any, Final, NamedTuple

import server.memory.store as memory_repo
from server.core import label_scope, naming
from server.core.background import gather_or_cancel
from server.core.ch import op_named
from server.core.diagnostics import private_work
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import link_ends
from server.memory.app.digest_chain import DIGEST_KEY_PREFIX
from server.memory.app.search import pg_validation
from server.memory.domain.search_types import split_chunk_key
from server.memory.store.reads import HiddenKeys, WriterKey

# The keys of the hits a search computes from the rows it read, which name no row
# (`search.evidence`).
COMPUTED_KEYS: Final = frozenset({"derived_aggregate", "temporal_diff"})
# A current-state hit's key: the prefix, then the key of the row it quotes
# (`fetch_current_state_observation`).
OBSERVATION_PREFIX: Final = "observation:"
# An entity summary hit's key: the prefix, then the entity (`fetch_entity_summaries`).
ENTITY_SUMMARY_PREFIX: Final = "entity_summary:"
# The keys one read of a run's trace rows takes (`run_keys_served`).
TRACE_KEYS_PAGE: Final = 10_000  # not a setting: a scale bound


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


async def keys_read(
    org: str, namespace: str, keys: Collection[str], *, live_only: Collection[str] = ()
) -> set[str]:
    """Of `keys`, as a search's hits name them, those the request's label scope serves:

    - a memory key while it reads a row there in the namespace or its derived shadow
      (`HiddenKeys.read`: a live row, else the newest deleted one);
    - `observation:<key>` while it reads a row at the key, the row the hit quotes;
    - `summary:<session>` while no row at the key is hidden from it and it is served the
      session's latest digest or reads a live row at the key (`link_ends.unserved_of`);
    - `entity_summary:<entity>` while it reads a live summary of the entity
      (`read_entity_summaries`);
    - a chunk's id, `chunk:<session>:<index>`, while it reads a live chunk there
      (`read_chunks`) that follows the row it was cut from (`ChunkParents.follows`), as
      an evidence export judges a chunk;
    - a computed hit's key (`COMPUTED_KEYS`), which names no row, unless the rows a key of
      that name holds are hidden from it.

    A key also among `live_only` is served only while the namespace holds a live row at it
    that the request reads, too (`keys_held`), as a per-item decision's key is.

    A key is judged by its name, not by the row its hit was read from: one at which the
    request reads any row is served. It fails closed: a key no row holds now is not
    served, since nothing tells whether the row retention or an erasure removed was
    labelled, nor is any key once a read fails. Under the Postgres authority the reads
    start once ClickHouse holds every revision committed in the namespace and its shadow
    that the request's label scope admits, or fail (`published_reads`). A session's digest
    is proved over the whole namespace (`WHOLE_NAMESPACE`): every op that lists the keys
    refuses a request bound below it, and run.complete names none. The chunks are read
    first, then the rest side by side, as private work (`diagnostics.private_work`), with
    the op in each statement's `log_comment` (`ch.op_named`) and its log records kept: which
    reads run, and what they read, follow the kinds of key listed and the rows hidden from
    the request, so none of it reaches the request's `Server-Timing`. The label scope is
    taken first, where its notes reach the request, and the wait for Postgres runs next, as
    private work: both run with or without a key, so neither the scope's notes nor a refusal
    while ClickHouse lags tell a list of keys all hidden from the request from an empty one.
    No key, no other statement."""
    # The scope is taken here, where its notes reach the request; the reads use it.
    scope = await label_scope.scope(org, [namespace])
    asked = {k for k in keys if k}
    chunk_at = {k: split_chunk_key(k) for k in asked if k.startswith("chunk:")}
    observed = {
        k: k.removeprefix(OBSERVATION_PREFIX) for k in asked if k.startswith(OBSERVATION_PREFIX)
    }
    entity_of = {
        k: k.removeprefix(ENTITY_SUMMARY_PREFIX)
        for k in asked
        if k.startswith(ENTITY_SUMMARY_PREFIX)
    }
    named = asked - chunk_at.keys() - observed.keys() - entity_of.keys()
    pairs = {(sid, idx) for sid, idx in chunk_at.values() if idx is not None}
    live = asked.intersection(live_only)
    shadow = naming.shadow_of(namespace)
    with private_work(logs_after=True), op_named():
        async with pg_validation.published_reads(org, [namespace, shadow], scope=scope):
            if not asked:
                return set()
            found = await memory_repo.read_chunks(org, namespace, pairs)
            # `gather_or_cancel` takes awaitables of one type: the results are typed here.
            reads: tuple[Awaitable[Any], ...] = (
                chunk_parents(
                    org, namespace, {c.parent for c in found}, named | set(observed.values())
                ),
                link_ends.withheld_digests(org, namespace, named, scope=WHOLE_NAMESPACE),
                memory_repo.read_entity_summaries(org, namespace, set(entity_of.values())),
                keys_held(org, namespace, sorted(live)),
            )
            parents: ChunkParents
            digests: set[str]
            summarised: set[str]
            held: set[str]
            parents, digests, summarised, held = await gather_or_cancel(*reads)
    judged = parents.keys
    unserved = link_ends.unserved_of(judged, digests)
    chunks = {(c.session_id, c.chunk_index) for c in found if parents.follows(c.parent)}
    digest_keys = {k for k in named if k.startswith(DIGEST_KEY_PREFIX)}
    served = {k for k in named - digest_keys - COMPUTED_KEYS if k in judged.read}
    served |= digest_keys - unserved
    served |= (named & COMPUTED_KEYS) - judged.hidden
    served |= {k for k, at in observed.items() if at in judged.read}
    served |= {k for k, entity in entity_of.items() if entity in summarised}
    served |= {k for k, pair in chunk_at.items() if pair in chunks}
    return served - (live - held)


async def run_keys_served(
    org: str,
    namespace: str,
    run_id: str,
    cut: int,
    *,
    since: datetime | None = None,
    judge: Callable[[set[str]], Awaitable[AbstractSet[str]]] | None = None,
    also: Collection[str] = (),
    ch: Any = None,
) -> tuple[list[str], set[str]]:
    """The distinct keys memory.search returned under `run_id` in `namespace` that `judge`
    serves (default `keys_read`), in key order, at most `cut`, and the keys of `also` it
    serves, judged with the first page. The trace log is read `TRACE_KEYS_PAGE` keys a page
    (`run_trace_keys`), each page judged before the next is read, until `cut` keys are
    served or a page comes back short, so a key left out takes no place in the cut, and no
    bound but the keys' own decides which served keys are read. A page past the first is
    read only because keys left out made the cut short, so it and its judgment are private
    work. So is the first: its statement runs on every call, but the bytes it reads include
    those of keys hidden from the request. Each runs with the op in its statements'
    `log_comment` and its log records kept (`ch.op_named`, `private_work`'s `logs_after`).
    The label scope is taken first, on the request, then the wait for Postgres
    (`published_reads` of the revisions of the namespace and its shadow that the request's
    label scope admits), once for the run, before its first page, which each page's judgment
    finds taken; each page is judged even when it lists no key. So neither the scope's notes
    nor a refusal while ClickHouse lags tell a run whose keys are all hidden from one that
    recalled none, nor a run of one page from one of more. `since`, a time before the run
    began, lets each read skip the rows logged before it; with none, each page reads every
    row the namespace's log keeps."""
    judged_by = judge or partial(keys_read, org, namespace)
    scope = await label_scope.scope(org, [namespace])
    served: list[str] = []
    pending = {k for k in also if k}
    held: set[str] = set()
    after = ""
    with private_work(logs_after=True), op_named():
        # One wait for the whole run, before its first page; each page's judgment finds it
        # taken. Whether it fails follows the lag alone, not how many pages keys left out took.
        names = [namespace, naming.shadow_of(namespace)]
        async with pg_validation.published_reads(org, names, scope=scope):
            while True:
                page = await memory_repo.run_trace_keys(
                    org, namespace, run_id, after, TRACE_KEYS_PAGE, since=since, ch=ch
                )
                judged = await judged_by(set(page) | pending)
                held |= pending & set(judged)
                pending = set()
                served += [k for k in page if k in judged]
                if len(served) >= cut or len(page) < TRACE_KEYS_PAGE:
                    return served[:cut], held
                after = page[-1]

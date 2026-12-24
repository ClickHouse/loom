"""The worklist's `names_replaced` kind: the memories of a namespace that name something a
replaced or set-aside decision was about, each as `memory.get` marks it
(`server.memory.app.names_replaced`).

The walk starts from the names the namespace's list keeps, those of the newest replacement
first, and reads the memories that use each, `NAMING_MAX` names a round. A memory is one
entry, under the newest decision that marks it. The walk stops at the end of the names, at
its slice, at `NAMES_MAX` names or at `COUNT_STOP` memories; one that stopped early, or found
no list whose first build ended, is `capped`, and its counts are floors. It reads as
`upstream_changed` does, so a list read after a settle answered shows it settled on any
replica.

A person's private notes are not listed: the decisions of the team they are about mark them,
which the reads that serve them say."""

from __future__ import annotations

import asyncio
import heapq
import itertools
from collections.abc import Sequence
from typing import Final, NamedTuple

from server.core.ch import statement_timeout, stops_when_cut
from server.core.datetimes import to_naive_utc
from server.identity.app.request_scope import request_scope
from server.memory.app import past_time
from server.memory.app.names_replaced import (
    NAMING_MAX,
    NOT_LISTED,
    UNREAD,
    Candidate,
    Listed,
    candidates,
    confirm,
    listed,
    mark,
    noted,
    read_use,
    uses_of,
)
from server.memory.app.upstream import RowRef
from server.memory.app.upstream_worklist import (
    COUNT_STOP,
    MARGIN_S,
    UpstreamRead,
    out_of_time,
    reads,
)
from server.memory.domain.fact_scope import private_to
from server.memory.domain.replaced_names import SHORT, Name
from server.memory.domain.worklist import NAMES_REPLACED, Caller, Entry
from server.observability import degradations
from server.observability.budgets import request_time_left_s

_OP: Final = "namespace.worklist"
# not a setting: the lister's longest slice of namespace.worklist's budget, a third of it
SLICE_S: Final = 1.0
# not a setting: the names one walk reads the uses of
NAMES_MAX: Final = 100


class _Marked(NamedTuple):
    """A memory the kind lists: its id, the newest candidate that marks it and its class."""

    memory_id: str
    by: Candidate
    source_class: str


async def list_names_replaced(org: str, namespace: str, limit: int, caller: Caller) -> UpstreamRead:
    """The marked memories of the namespace: how many, whether the walk was capped, and at
    most `limit` entries; `groups` is the number of decisions they are under."""
    marked: dict[RowRef, _Marked] = {}
    slice_s = min(SLICE_S, request_time_left_s(_OP) - MARGIN_S)
    try:
        with reads("list" if limit else "count"), stops_when_cut(), statement_timeout(slice_s):
            async with asyncio.timeout(slice_s):
                capped = await _walk(org, namespace, marked)
    except Exception as e:
        if not out_of_time(e):
            raise
        capped = True
    answer = UpstreamRead((len(marked), capped, _entries(marked, limit)))
    answer.groups = len({m.by.replacement.stands_id for m in marked.values()})
    return answer


async def _walk(org: str, namespace: str, marked: dict[RowRef, _Marked]) -> bool:
    """Add the namespace's marked memories to `marked`, a round of names after another;
    whether it stopped before the last name, or the list may lack some."""
    held = await listed(org, namespace)
    if held is None or held.partial:
        degradations.partial(_OP, UNREAD, NOT_LISTED)
    if held is None:
        return True
    names = [n for n in _newest_first(held) if not ((use := uses_of(held, n)) and use.general)]
    for asked in itertools.batched(names[:NAMES_MAX], NAMING_MAX):
        await _round(org, namespace, held, asked, marked)
        if len(marked) >= COUNT_STOP:
            return True
    return held.partial or len(names) > NAMES_MAX


def _newest_first(held: Listed) -> list[Name]:
    """The names of `held`, each once, those of the newest replacement first."""
    found = sorted(
        (r for judged in held.rows.values() for r in judged.found), key=lambda r: r.at, reverse=True
    )
    return list(dict.fromkeys(name for r in found for name in r.names))


async def _round(
    org: str, namespace: str, held: Listed, names: Sequence[Name], marked: dict[RowRef, _Marked]
) -> None:
    """Judge the memories that use one of `names`, which no name of a round before marked
    under a newer replacement."""
    using = await asyncio.gather(*(read_use(org, namespace, held, name) for name in names))
    keys = sorted(set(itertools.chain(*using)))
    ids: dict[RowRef, tuple[str, str]] = {}
    asked: dict[RowRef, list[Candidate]] = {}
    for row in (await past_time.rows_today(org, namespace, keys)).values():
        if private_to(row.tags):
            continue
        memory = noted(row)
        before = marked.get(memory.ref)
        if found := [
            c
            for c in candidates(memory, held)
            if c.name in names and (not before or c.replacement.at > before.by.replacement.at)
        ]:
            ids[memory.ref] = (str(row.memory_id), row.source_class)
            asked[memory.ref] = found
    if not asked:
        return
    confirmed, unread = await confirm(org, namespace, asked, held, scope=request_scope())
    if unread:
        degradations.partial(_OP, UNREAD, "a text was not read")
    for ref, (newest, *_) in confirmed.items():
        memory_id, source_class = ids[ref]
        marked[ref] = _Marked(memory_id, newest, source_class)


def _entries(marked: dict[RowRef, _Marked], limit: int) -> list[Entry]:
    """The first `limit` entries, one a memory, those under one decision together: the
    decisions by their newest replacement, then by key; a decision's memories by key."""
    newest: dict[str, float] = {}
    for m in marked.values():
        r = m.by.replacement
        newest[r.stands_id] = max(newest.get(r.stands_id, 0.0), r.at.timestamp())

    def place(item: tuple[RowRef, _Marked]) -> tuple[float, str, str, str, RowRef]:
        ref, m = item
        r = m.by.replacement
        return -newest[r.stands_id], r.stands.memory_key, r.stands_id, ref.memory_key, ref

    return [_entry(ref, m) for ref, m in heapq.nsmallest(limit, marked.items(), key=place)]


def _entry(ref: RowRef, m: _Marked) -> Entry:
    r = m.by.replacement
    return Entry(
        kind=NAMES_REPLACED,
        target_kind="memory",
        target_key=ref.memory_key,
        agent=ref.agent,
        ref=m.memory_id,
        revision=None,
        state=r.change,
        label=ref.memory_key,
        waiting_since=to_naive_utc(r.at),
        user_id=ref.user_id,
        session_id=ref.session_id,
        replaced=mark(m.by, SHORT).model_dump(),
        source_class=m.source_class,
    )

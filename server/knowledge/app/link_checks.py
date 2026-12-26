"""The link target check pass (`link_target_check`; docs/architecture/links.md#target-checks):
one check row per link a source's item asserts, saying whether its target resolves.

A pass walks the namespaces of the active sources read in their own namespace, from the
one the last pass stopped at, and gives each a turn of at most the pages left of
`PASS_PAGES`. A page is one read with the lookup of up to CHECK_PAGE of its rows; each
further lookup batch of a read is a page of its own and runs only while the turn has one
left, so a read cut short leaves its step's cursor before it (the tail's after the last
batch written):

1. a recheck rotation first, for a quarter of the turn (`RECHECK_SHARE`): the current
   check rows in key order, the unresolved ones older than `RECHECK_AFTER_S` looked up
   again. A lap that ended less than `RECHECK_AFTER_S` ago left nothing due, so the
   rotation rests and an idle namespace costs one page;
2. a reconcile walk, only when a source's declared unresolvable schemes changed or a
   walk is under way: rows that moved into a declared scheme become `unresolvable` with
   no lookup, and rows that left one are looked up now;
3. the new links: on the namespace's first visit a key-order walk of the live links it
   already holds, then a tail of the raw link versions in version order, older than
   `SETTLE_NS`, which alone writes the check row of a retracted link as a tombstone;
4. the rotation again, with the pages steps 2 and 3 left, one lap a turn at most.

A link to a scheme its source declares unresolvable is stored `unresolvable` and never
looked up. Resolved rows are not rechecked: a target removed after it resolved counts
again when its link is next written. Every write is a new row of the check row's key,
behind the erasure fence (`_commit`), at the version of the link it checks: a first
check or a tombstone at its link version's (`check_row`), so a link's later version
wins whatever clock its insert meets, and a rewrite of a row a page read at the version
read (`_rewrite`), which wins as the later insert of the tie. Each step's cursor is
written after its page's insert and fence, so a pass cut anywhere repeats a page and
writes the same rows.

A check row is derived from its link row alone: it carries the link's removals, and only a
link row `labels.derivable` keeps derives one. Each cursor write is stamped (`_stamp`); a
cursor a build without the check rows' label columns wrote last walks its namespace's
links once more and then replays the tail from where that build left it
(`_rewalk`), so every row it wrote is rebuilt with its removals.

`fill_unresolved` reads the rows back for `knowledge.source.list`: a namespace admin's
report of each source's links whose target no namespace the admin reads holds
(docs/architecture/links.md#coverage-unresolved-references). A check row the admin's label
scope hides is in no count, and a link resolves only through holding rows that scope does
not hide.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any, Final

from server.auth import authz, machines
from server.code.app.anchor_reads import Cursor
from server.core import governance_journal, label_scope, org_registry
from server.core.ch import get_client, quorum_writes, sequential_reads, set_query_tag
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendUnavailableError
from server.core.naming import is_reserved_name
from server.core.read_envelope import Applied
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_sources import (
    KnowledgeSourceEntry,
    KnowledgeSourceUnresolved,
    UnresolvedGroup,
)
from server.knowledge.app import gaps, item_links_read, item_links_write, source_profile
from server.knowledge.app.item_links_read import TargetEnd
from server.knowledge.domain.link_checks import (
    CHECK_KEY_ZERO,
    CURSOR_NS,
    LINK_CHECK_LABELS_MIGRATION,
    LINK_CHECK_OUTCOMES,
    LINK_KEY_ZERO,
    REPORT_CACHE_S,
    REPORT_GROUPS,
    CheckKey,
    LinkEnd,
    address_parts,
    check_key,
    check_row,
    checked_target,
    cursor_key,
    fence_key,
    fence_keys,
    fence_value,
    lapped_at,
    settle,
    stored_check_key,
    stored_link_key,
    stored_tail_key,
    tombstone_row,
    walked,
)
from server.knowledge.domain.source_profile import ProfileUnreadable
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import link_checks as store
from server.knowledge.store import sources as source_store
from server.memory.domain import labels
from server.observability import metrics
from server.observability.budget_shape import note_budget_shape
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "link_target_check"
CHECK_PAGE: Final = 1_000  # not a setting: links per backfill read, per lookup and per insert
# not a setting: raw link rows one tail read takes, looked up in CHECK_PAGE batches; a
# backlog costs a tail read the same granules whatever its size
TAIL_PAGE: Final = 10_000
# not a setting: check rows one rotation or reconcile read takes; the rows it looks up go
# in CHECK_PAGE batches
RECHECK_PAGE: Final = 10_000
# not a setting: the age of an unresolved row before its next lookup, and how long a
# namespace's rotation rests after a lap
RECHECK_AFTER_S: Final = 15 * 60
# not a setting: the rotation runs first for 1/RECHECK_SHARE of a turn's pages, so a
# backfill never starves it
RECHECK_SHARE: Final = 4
PASS_PAGES: Final = 50  # not a setting: pages per pass, over every namespace
# not a setting: a link row younger than this waits for a later pass, so a write that
# lands late never falls behind the tail's cursor
SETTLE_NS: Final = 300 * 10**9
# not a setting: no page starts with less than this left of the pass, so the deadline
# rarely cuts one; a cut page is repeated whole, so the margin only saves that work
_MARGIN_S: Final = 5.0
_ATTEMPTS: Final = 3  # not a setting: tries of one namespace on a transient store error
_BACKOFF_S: Final = 1.0  # not a setting: the pause before each further try grows by it


def _now_s() -> float:
    """The clock every step reads, in epoch seconds."""
    return time.time()


def _at(now_s: float) -> datetime:
    """`now_s` as a check row's `checked_at`: naive UTC to the millisecond."""
    at = datetime.fromtimestamp(now_s, UTC).replace(tzinfo=None)
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


class _Fenced(Exception):
    """An erasure began or ended while a page was written: the turn ends there."""


@dataclass
class Counts:
    """What one pass did. `first_by_relation` holds [unresolved, checked] of the first
    checks of each relation; `pages` the pages its turns used; `turned` the namespaces
    whose turn ran, each once however often it was tried."""

    resolved: int = 0
    unresolved: int = 0
    unresolvable_skipped: int = 0
    rechecked: int = 0
    retracted: int = 0
    failed: int = 0
    profile_unreadable: int = 0
    erasure_waits: int = 0
    fenced: int = 0
    pages: int = 0
    first_by_relation: dict[str, list[int]] = field(default_factory=dict)
    turned: set[tuple[str, str]] = field(default_factory=set)

    def checked(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Count the rows of a new-links batch the cursor moved past: a tombstone, a
        declared scheme's row with no lookup, or a link's first check."""
        for r in rows:
            if r["removed"]:
                self.retracted += 1
            elif r["state"] == "unresolvable":
                self.unresolvable_skipped += 1
            else:
                seen = self.first_by_relation.setdefault(r["relation"], [0, 0])
                seen[1] += 1
                if r["state"] == "unresolved":
                    seen[0] += 1
                    self.unresolved += 1
                else:
                    self.resolved += 1

    def written(self) -> dict[str, int]:
        """The rows written, by outcome (`LINK_CHECK_OUTCOMES`)."""
        return {k: getattr(self, k) for k in LINK_CHECK_OUTCOMES}

    def public(self) -> dict[str, int]:
        """The counts of the worker's status row (`status.PUBLIC_COUNTS`)."""
        return self.written() | {"failed": self.failed, "namespaces": len(self.turned)}

    def outcome(self) -> dict[str, int]:
        """The pass's outcome on its status row: the public counts, the namespaces skipped
        for an open erasure or for a profile that does not decode, the rows the fence
        withdrew and the pages the turns used."""
        return self.public() | {
            "profile_unreadable": self.profile_unreadable,
            "erasure_waits": self.erasure_waits,
            "fenced": self.fenced,
            "pages": self.pages,
        }


@dataclass
class _Turn:
    """One namespace's turn: its cursor state, its fence, its sources' declared schemes,
    and the pages it used of those it was given."""

    org: str
    ns: str
    cur: Cursor[dict[str, Any]]
    fence: Cursor[list[list[Any]]]
    state: dict[str, Any]
    declared: Mapping[str, tuple[str, ...]]
    pages_left: int
    counts: Counts
    now_s: float
    used: int = 0
    fence_written: bool = False  # the fence holds the keys of a page of this turn

    def page(self) -> None:
        """Count a page read or a lookup batch, for the turn and the pass."""
        self.used += 1
        self.counts.pages += 1

    def room(self, until: int) -> bool:
        """Whether another page may start below `until` pages, with time left."""
        return self.used < until and pass_context.time_left() >= _MARGIN_S

    def declares(self, row: Mapping[str, Any]) -> bool:
        """Whether a check row's source declares its scheme unresolvable."""
        return row["scheme"] in self.declared.get(row["source_name"], ())

    async def save(self) -> None:
        """Write the cursor state, stamped (`_stamp`)."""
        self.state["labels"] = _stamp(self.state)
        await self.cur.write(self.state)


def _stamp(state: Mapping[str, Any]) -> str:
    """The digest this build's cursor write stores beside the state (`labels`). A build
    without the check rows' label columns rewrites the state and keeps the old digest, so
    the next turn here sees it stale (`_rewalk`)."""
    body = json.dumps({k: v for k, v in state.items() if k != "labels"}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _rewalk(state: dict[str, Any], settled: int) -> bool:
    """Restart the walk of a namespace's links when a build without the check rows' label
    columns wrote its cursor last (a stale stamp), since the rows it wrote lack their
    link's removals: the backfill again from the zero key below `settled`, then the tail
    from where that build left it (`resume_after`: its tail position, or its unfinished
    backfill's bound), not from the backfill's bound, since the backfill reads live links
    alone and a link retracted since must still be tombstoned. An earlier re-walk's resume
    point is older and is kept, as are the rotation's and the reconcile walk's. An empty
    cursor is a first visit, which walks anyway. True when it restarted the walk."""
    if state.get("labels") == _stamp(state) or not (state.get("after") or state.get("backfill")):
        return False
    old = state.pop("after", None) or [int(state["backfill"]["to"]), "", "", "", 0, 0]
    state.setdefault("resume_after", old)
    state["backfill"] = {"to": settled, "key": list(LINK_KEY_ZERO)}
    return True


async def run_pass() -> dict[str, int]:
    """One pass: idle until every live replica runs the migration of the check rows' label
    columns, which follows the check table's (an older build's erasure has no step for the
    table, and its rewrite of a check row drops the label columns), and the link writers;
    then each namespace from where the last pass stopped, until PASS_PAGES pages or the
    pass's time."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        if not await machines.fleet_at(get_client(), LINK_CHECK_LABELS_MIGRATION):
            pass_context.mark_idle()
            return {}
        if not await item_links_write.links_open():
            pass_context.mark_idle()
            return {}
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            pass_context.mark_idle()
            return {}
        sources: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for s in await source_store.all_active_sources():
            if s.access == NAMESPACE_ACCESS and not is_reserved_name(s.namespace):
                sources[(s.org, s.namespace)][s.name] = s.source_id
        counts = Counts()
        for org, ns in pass_context.walk_from(sorted(sources), pass_context.resume_pair()):
            pass_context.check_stop()
            if counts.pages >= PASS_PAGES or pass_context.time_left() < _MARGIN_S:
                # the walk resumes here; a failed namespace did not hold it back
                pass_context.mark_behind(despite_failures=True)
                break
            if org_registry.takes_work(org, refused):
                pass_context.set_namespace(ns)
                await _retried(org, ns, sources[(org, ns)], counts)
            pass_context.set_cursor(json.dumps([org, ns]))
        else:
            pass_context.set_cursor("[]")  # the walk is done: the next one starts over
            if not any(counts.written().values()):
                pass_context.mark_idle()
        metrics.record_link_target_checks(counts.written())
        metrics.set_links_unresolved_ratio(counts.first_by_relation)
        pass_context.public_counts(**counts.public())
        rec.outcome = counts.outcome()
    return counts.public()


async def _retried(org: str, ns: str, sources: Mapping[str, str], counts: Counts) -> None:
    """`_namespace_turn`, tried again on a transient store error while the pass has time
    and pages left; a failure is noted and counted, and the walk goes on."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            await _namespace_turn(org, ns, sources, PASS_PAGES - counts.pages, counts)
            return
        except BackendUnavailableError as e:
            if (
                attempt < _ATTEMPTS
                and counts.pages < PASS_PAGES
                and pass_context.time_left() > _MARGIN_S + _BACKOFF_S * attempt
            ):
                await asyncio.sleep(_BACKOFF_S * attempt)
                continue
            _failed(org, ns, e, counts)
            return
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            _failed(org, ns, e, counts)
            return


def _failed(org: str, ns: str, e: BaseException, counts: Counts) -> None:
    log.warning("link_target_check: %s/%s failed: %s", org, ns, type(e).__name__)
    pass_context.note_failure(e, "link_target_check.namespace")
    counts.failed += 1


async def _namespace_turn(
    org: str, ns: str, sources: Mapping[str, str], pages_left: int, counts: Counts
) -> None:
    """One namespace's turn, the steps of the module docstring in their order, once the
    fence a cut turn left is finished (`_finish_fence`) and a cursor an older build wrote
    last restarts the walk (`_rewalk`). Reads and writes nothing more while an erasure that
    reaches the namespace is open, or while a source's profile does not decode."""
    fence: Cursor[list[list[Any]]] = Cursor(fence_key(org, ns), [], namespace=CURSOR_NS)
    await _finish_fence(org, ns, fence, counts)
    now_s = _now_s()
    if await gaps.erasure_since(org, ns, int(now_s), None, links=True):
        counts.erasure_waits += 1
        return
    try:
        declared = await _declared(org, ns, sources)
    except ProfileUnreadable:
        log.warning("link_target_check: %s/%s: a source profile does not decode", org, ns)
        counts.profile_unreadable += 1
        return
    counts.turned.add((org, ns))
    cur: Cursor[dict[str, Any]] = Cursor(cursor_key(org, ns), {}, namespace=CURSOR_NS)
    with sequential_reads():  # a retry right after a cursor write reads that write
        state = await cur.read()
    t = _Turn(org, ns, cur, fence, state, declared, pages_left, counts, now_s)
    if _rewalk(t.state, int(now_s * 10**9) - SETTLE_NS):
        await t.save()
    resting = now_s - float(t.state.get("lap_at", 0)) < RECHECK_AFTER_S
    try:
        lapped = resting or await _rotate(t, until=max(1, pages_left // RECHECK_SHARE))
        await _reconcile(t)
        await _new_links(t)
        if not lapped:
            await _rotate(t, until=pages_left)
    except _Fenced:
        pass  # the erasure fence ended the turn; each step's cursor is where it was
    if t.fence_written:
        await fence.clear()  # each insert of the turn passed its check or was withdrawn


async def _finish_fence(org: str, ns: str, fence: Cursor[list[list[Any]]], counts: Counts) -> None:
    """Finish the fence of an insert a cut turn (a failed statement, a stopped process)
    left before its check: the rows of its keys whose link `item_links` no longer holds
    are deleted, whether or not an erasure ran, and the keys are cleared."""
    with sequential_reads():  # a replica behind the fence's write would answer none
        keys = fence_keys(await fence.read())
    if keys:
        await _withdraw(org, ns, keys, counts)
        await fence.clear()


async def _declared(org: str, ns: str, sources: Mapping[str, str]) -> dict[str, tuple[str, ...]]:
    """source name -> the schemes it declares unresolvable, for the sources that declare
    any: from the profile rows of each source's own id, read with sequential consistency,
    since a replica behind a profile apply would answer the schemes before it. Raises
    ProfileUnreadable."""
    keys = {(ns, name): source_id for name, source_id in sources.items()}
    with sequential_reads():
        found = await source_profile.for_sources(org, keys, ids=keys)
    return {
        name: tuple(p.profile.unresolvable_schemes)
        for (_, name), p in found.items()
        if p.profile.unresolvable_schemes
    }


def _canon(declared: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """The declared sets as the cursor keeps them."""
    return {name: sorted(schemes) for name, schemes in sorted(declared.items()) if schemes}


async def _reconcile(t: _Turn) -> None:
    """Apply a change of the declared sets to the stored rows of the sources whose set
    changed, in key order, resumed across turns. A walk under way has rewritten rows
    already, so a change of the sets during it, back to the sets last applied included,
    restarts it over its sources and those whose set changed since. A new or restarted
    walk is kept in the cursor before its first page, so a turn cut anywhere in it, a
    page whose lookups run out of pages included, leaves the walk's key before that
    page: the rows the page rewrote no longer differ from the sets."""
    applied = t.state.get("schemes") or {}
    target = _canon(t.declared)
    rec = t.state.get("reconcile")
    if rec is None and applied == target:
        return
    if rec is not None and rec["sets"] == target:
        sources, key = rec["sources"], stored_check_key(rec["key"])
    else:
        changed = {n for n in applied.keys() | target.keys() if applied.get(n) != target.get(n)}
        sources, key = sorted(changed.union(rec["sources"] if rec else ())), CHECK_KEY_ZERO
        t.state["reconcile"] = {"sets": target, "sources": sources, "key": list(key)}
        await t.save()
    at = _at(t.now_s)
    while t.room(t.pages_left):
        started = int(_now_s())
        with sequential_reads():  # never a version older than the tail's tombstone
            page = await store.check_page(t.org, t.ns, after=key, n=RECHECK_PAGE, sources=sources)
        t.page()
        live = [c for c in page if not c["removed"]]
        into = [
            _rewrite(
                c, state="unresolvable", holders=[], mirrored=0, holder_removed=[], checked_at=at
            )
            for c in live
            if c["state"] != "unresolvable" and t.declares(c)
        ]
        looked_up, whole = await _resolved(
            t,
            [c for c in live if c["state"] == "unresolvable" and not t.declares(c)],
            at,
            until=t.pages_left,
        )
        await _commit(t, into + looked_up, started)
        t.counts.unresolvable_skipped += len(into)
        t.counts.rechecked += len(looked_up)
        if not whole:
            return
        if len(page) < RECHECK_PAGE:
            t.state["schemes"] = target
            t.state.pop("reconcile", None)
            await t.save()
            return
        key = check_key(page[-1])
        t.state["reconcile"] = {"sets": target, "sources": sources, "key": list(key)}
        await t.save()


async def _new_links(t: _Turn) -> None:
    """Check the links written since the last turn: a key-order backfill of the live
    links on the namespace's first visit, then the version tail from the backfill's bound
    (or from where a re-walk's older build left it, `_rewalk`). Each batch derives from
    the link rows `labels.derivable` keeps, each carrying its row's removals
    (`_derivable`)."""
    settled = int(t.now_s * 10**9) - SETTLE_NS
    if not t.state.get("after") and not t.state.get("backfill"):
        t.state["backfill"] = {"to": settled, "key": list(LINK_KEY_ZERO)}
    while t.room(t.pages_left):
        started = int(_now_s())
        bf = t.state.get("backfill")
        # Both cursors are high-water marks: a replica behind a link write would answer a
        # page without it, and no later page reads behind the cursor.
        with sequential_reads():
            if bf is not None:
                links = await store.backfill_links(
                    t.org,
                    t.ns,
                    after=stored_link_key(bf["key"]),
                    before=int(bf["to"]),
                    n=CHECK_PAGE,
                )
            else:
                links = await store.new_links(
                    t.org,
                    t.ns,
                    after=stored_tail_key(t.state["after"]),
                    settled=settled,
                    n=TAIL_PAGE,
                )
        t.page()
        if bf is not None:  # a backfill page is one batch
            rows = await _checked(t, _derivable(links, tail=False))
            await _commit(t, rows, started)
            if len(links) < CHECK_PAGE:
                # the walk is done: the tail starts at its bound, or a re-walk's tail where
                # the older build left it
                t.state.pop("backfill")
                resume = t.state.pop("resume_after", None)
                t.state["after"] = resume or [int(bf["to"]), "", "", "", 0, 0]
            else:
                bf["key"] = list(links[-1].link_key())
            await t.save()
            t.counts.checked(rows)
            continue
        for i, batch in enumerate(batched(links, CHECK_PAGE)):
            if i:  # each further batch of a tail page is a page of its own
                if not t.room(t.pages_left):
                    return  # the tail's cursor stands after the last batch written
                t.page()
            rows = await _checked(t, _derivable(batch, tail=True))
            await _commit(t, rows, started)
            t.state["after"] = list(batch[-1].cursor())
            await t.save()
            t.counts.checked(rows)
        if len(links) < TAIL_PAGE:
            return


def _derivable(links: Sequence[LinkEnd], *, tail: bool) -> list[LinkEnd]:
    """The links of a batch a check row may derive from (`labels.derivable`), each carrying
    its row's removals (`labels.removals_of`). A link row in a shadow or carrying a label
    set derives none, and is counted in `loom.labels.derivation_skipped`: the tail handles
    it as a retracted link, whose tombstone withdraws a row an earlier version derived, and
    the backfill leaves it out. The pass visits no shadow, so none is left out today."""
    rows = [
        {"namespace": e.namespace, "label_set_id": e.label_set_id, "reach_removed": e.reach_removed}
        for e in links
    ]
    kept, skipped = labels.derivable(rows, gated=True)
    if skipped:
        metrics.count_labels_derivation_skipped(WORKER, skipped)
    held = {id(r) for r in kept}
    out: list[LinkEnd] = []
    for e, r in zip(links, rows, strict=True):
        carried = replace(e, reach_removed=labels.removals_of([r]))
        if id(r) in held:
            out.append(carried)
        elif tail:
            out.append(replace(carried, removed=True))
    return out


async def _checked(t: _Turn, batch: Sequence[LinkEnd]) -> list[dict[str, Any]]:
    """The check rows of one batch of link versions: none for an item no source wrote or
    a link to a person; a tombstone for a retracted link; `unresolvable` with no lookup
    for a scheme the source declares; the rest looked up in one `resolve_keys` call. The
    caller counts them once its cursor moved past them (`Counts.checked`), so a turn tried
    again after a failed insert, fence check or cursor write counts them once."""
    at = _at(t.now_s)
    # An owner whose record a replica lacks would get no row, and the cursor moves past it.
    with sequential_reads():
        owners = await store.owner_sources(t.org, t.ns, sorted({e.owner_uri for e in batch}))
    rows: list[dict[str, Any]] = []
    ask: list[tuple[LinkEnd, str]] = []
    for e in batch:
        src = owners.get(e.owner_uri, "")
        if not src or not checked_target(e.to_address):
            continue
        if e.removed:
            rows.append(tombstone_row(e, source_name=src, at=at))
        elif address_parts(e.to_address)[0] in t.declared.get(src, ()):
            rows.append(
                check_row(
                    e, source_name=src, state="unresolvable", holders=(), mirrored=False, at=at
                )
            )
        else:
            ask.append((e, src))
    if ask:
        found = await item_links_read.resolve_keys(
            t.org, [TargetEnd(t.ns, e.to_address, e.to_key) for e, _ in ask]
        )
        for e, src in ask:
            state, holders, mirrored, removed = settle(found.get(e.to_key, ()))
            rows.append(
                check_row(
                    e,
                    source_name=src,
                    state=state,
                    holders=holders,
                    mirrored=mirrored,
                    holder_removed=removed,
                    at=at,
                )
            )
    return rows


async def _rotate(t: _Turn, *, until: int) -> bool:
    """Look up again the due unresolved rows of the next pages in key order, below
    `until` pages of the turn; True when the lap ended in this call, which wraps the
    cursor and starts the rest. A page whose lookups run out of pages keeps the cursor
    before it: the rows it rewrote are no longer due."""
    rotation = stored_check_key(t.state["recheck"]) if t.state.get("recheck") else CHECK_KEY_ZERO
    at = _at(t.now_s)
    due_before = at - timedelta(seconds=RECHECK_AFTER_S)
    while t.room(until):
        started = int(_now_s())
        with sequential_reads():  # never a version older than the tail's tombstone
            page = await store.check_page(t.org, t.ns, after=rotation, n=RECHECK_PAGE)
        t.page()
        due = [
            c
            for c in page
            if c["state"] == "unresolved"
            and not c["removed"]
            and to_naive_utc(c["checked_at"]) < due_before
            and not t.declares(c)  # a declared scheme is never looked up
        ]
        rows, whole = await _resolved(t, due, at, until=until)
        await _commit(t, rows, started)
        t.counts.rechecked += len(rows)
        if not whole:
            return False
        rotation = check_key(page[-1]) if len(page) == RECHECK_PAGE else CHECK_KEY_ZERO
        t.state["recheck"] = list(rotation)
        if rotation == CHECK_KEY_ZERO:
            t.state["lap_at"] = int(_now_s())
        await t.save()
        if rotation == CHECK_KEY_ZERO:
            return True  # one lap a turn at most
    return False


async def _resolved(
    t: _Turn, rows: Sequence[dict[str, Any]], at: datetime, *, until: int
) -> tuple[list[dict[str, Any]], bool]:
    """`rows` looked up again, `resolved` or `unresolved` at `at`, one `resolve_keys` call
    per CHECK_PAGE of them: the first within the page that read them, each further one a
    page below `until` pages of the turn. With whether every row was looked up: the
    rows of the batches that ran when the pages run out."""
    out: list[dict[str, Any]] = []
    for i, batch in enumerate(batched(rows, CHECK_PAGE)):
        if i:
            if not t.room(until):
                return out, False
            t.page()
        found = await item_links_read.resolve_keys(
            t.org, [TargetEnd(t.ns, c["to_address"], c["to_key"]) for c in batch]
        )
        for c in batch:
            state, holders, mirrored, removed = settle(found.get(c["to_key"], ()))
            out.append(
                _rewrite(
                    c,
                    state=state,
                    holders=list(holders),
                    mirrored=int(mirrored),
                    holder_removed=list(removed),
                    checked_at=at,
                )
            )
    return out, True


def _rewrite(row: Mapping[str, Any], **change: Any) -> dict[str, Any]:
    """`row`, as a check page read it, with `change`, at the version read: inserted after
    that row, it wins their tie, and the row of a later link version is above it however
    many rewrites came before, so a tombstone the tail writes while another copy of the
    pass rechecks the row stays, one nanosecond above the version read included."""
    return {**row, **change}


async def _commit(t: _Turn, rows: Sequence[dict[str, Any]], started: int) -> None:
    """Insert `rows`, read by a page that started at `started`, behind the erasure fence,
    before the page's step writes its cursor. When an erasure that may have removed what
    the page read began or ended since `started` (the namespace's, any user erasure of
    the org, a speaker erasure whose entity step reaches the namespace), its step may
    have run before the insert, so the rows whose link `item_links` no longer holds are
    deleted by key and `_Fenced` ends the turn, each step's cursor where it was. The keys
    of the page's rows are in the fence before its first insert, in one write
    (`fence_value`), so a turn cut before a check has the namespace's next turn finish it
    (`_finish_fence`). A key whose insert passed its check is withdrawn there only when
    its link is gone, and the erasure that removed the link deletes its row too. A page
    with no rows asks too: no cursor, which names the keys the page read, is written
    while an erasure that deletes it may run."""
    if rows:
        await t.fence.write(fence_value(check_key(r) for r in rows))
        t.fence_written = True
    for part in batched(rows, CHECK_PAGE):
        await store.insert(part)
        if await gaps.erasure_since(t.org, t.ns, started, None, links=True):
            await _withdraw(t.org, t.ns, [check_key(r) for r in part], t.counts)
            raise _Fenced
    if not rows and await gaps.erasure_since(t.org, t.ns, started, None, links=True):
        raise _Fenced


async def _withdraw(org: str, ns: str, keys: Sequence[CheckKey], counts: Counts) -> None:
    """Delete the check rows of `keys` whose link `item_links` no longer holds: an
    erasure step that ran before their insert would leave them. The delete records
    nothing (`erasure.fence`) and counts as done once every active replica applied it, so
    a replica that is down holds back no turn of the namespace."""
    with sequential_reads():  # sees the erasure step's delete of the links
        alive = await store.linked_keys(org, ns, [k[1:] for k in keys])
    gone = [k for k in keys if k[1:] not in alive]
    if gone:
        with governance_journal.not_journalled("erasure.fence"), quorum_writes():
            await store.delete_keys(org, ns, gone)
    counts.fenced += len(gone)
    log.info(
        "link_target_check: %s/%s: the erasure fence withdrew %d check rows", org, ns, len(gone)
    )


# (org, namespace) -> the holder namespaces its check rows name: the same for every caller
# whose label scope hides no check row of the namespace, so one read a minute serves them
# all; reach is judged from it on every call.
_HOLDERS: TtlCache[tuple[str, str], list[str]] = TtlCache(
    REPORT_CACHE_S, name="knowledge.unresolved_holders", maxsize=256
)
_HOLDER_READS: SingleFlight[tuple[str, str], list[str]] = SingleFlight()


@dataclass(frozen=True, kw_only=True)
class _ReportKey:
    """A report's cache key. Reach and the worker's cursor are read before the report, so
    callers with different reach never share an answer and no report states a cursor newer
    than its counts. Only a report read under a label scope that hides nothing of the
    namespace or its readable holders is kept, since the key holds no scope."""

    org: str
    namespace: str
    sources: tuple[str, ...]
    readable: tuple[str, ...]  # the namespace and the holders the caller reads
    samples: int
    complete: bool  # the worker's first walk of the namespace is done
    lap: datetime | None  # when its recheck rotation last ended a lap


type _Reports = dict[str, KnowledgeSourceUnresolved]  # source name -> its report
# not a setting: a memory bound on the reports the minute keeps, by about the bytes their
# groups and samples hold; a miss only reads again
REPORT_CACHE_BYTES: Final = 32 << 20
_GROUP_BYTES: Final = 512  # about one group's model with its counts
_SAMPLE_BYTES: Final = 64  # about one sample's str, past its characters
# key -> (about the bytes its reports hold, the reports)
_REPORTS: TtlCache[_ReportKey, tuple[int, _Reports]] = TtlCache(
    REPORT_CACHE_S,
    name="knowledge.unresolved_reports",
    maxsize=256,
    weigh=lambda held: held[0],
    maxweight=REPORT_CACHE_BYTES,
)
_REPORT_READS: SingleFlight[_ReportKey, tuple[int, _Reports]] = SingleFlight()


async def fill_unresolved(
    org: str,
    namespace: str,
    found: Sequence[KnowledgeSource],
    entries: Sequence[KnowledgeSourceEntry],
) -> Applied | None:
    """Give each entry of a source read in its own namespace its unresolved-reference
    report, for a namespace admin; for anyone else, read nothing more and answer the
    `applied` entry that names the field. A link counts unresolved when its target is in
    no namespace the caller reads (a holder whose grant cannot be verified counts as
    unread), and a mirror never counts as a holder; a mirrored source has no check rows
    and keeps no report. A check row the caller's label scope hides is in no count, and a
    holder resolves a link only when the rows holding its target carry no removal that
    scope hides on a readable holder (`store.report`'s `hidden` and `strict`): the caller
    never learns that a row hidden from it holds a target. The holder candidates are
    cached only under a scope that hides no check row of the namespace, and the report
    only under one that also hides nothing of its readable holders. A list that reads a
    report is priced as the `unresolved` shape."""
    from server.knowledge.app import source_controls  # it imports sources, which imports this

    if not await source_controls.is_admin(org, namespace):
        return Applied(field="unresolved", requested=True, served=False, reason="admin_only")
    names = tuple(s.name for s in found if s.access == NAMESPACE_ACCESS)
    if not names:
        return None
    note_budget_shape("unresolved")
    # Hides no check row of the namespace, so its holder candidates are every caller's.
    plain = not (await label_scope.scope(org, [namespace])).leaves_out(namespace)
    # Uncached, so `complete` turns true on the first list after the first walk ends.
    cur: Cursor[dict[str, Any]] = Cursor(cursor_key(org, namespace), {}, namespace=CURSOR_NS)
    readable, state = await asyncio.gather(_readable(org, namespace, shared=plain), cur.read())
    held = await label_scope.scope(org, readable)
    hidden = tuple(sorted({e for h in readable for e in held.unheld.get(h, ())}))
    strict = held.summary_unread
    samples = int(settings.knowledge_unresolved_samples_max)
    key = _ReportKey(
        org=org,
        namespace=namespace,
        sources=names,
        readable=tuple(readable),
        samples=samples,
        complete=walked(state),
        lap=lapped_at(state),
    )
    if plain and not hidden and not strict:
        reports = await _reports(key)
    else:
        reports = (await _read_reports(key, hidden=hidden, strict=strict))[1]
    for s, entry in zip(found, entries, strict=True):
        if s.access == NAMESPACE_ACCESS:
            entry.unresolved = reports[s.name]
    return None


async def _readable(org: str, namespace: str, *, shared: bool) -> list[str]:
    """The namespace and those of its holders the caller reads, sorted; the holders from
    the cache only when `shared` (`_holders`)."""
    holders = await _holders(org, namespace) if shared else await _read_holders(org, namespace)
    return await authz.readable_among(
        org, {*holders, namespace}, unverified="unresolved_reach_unverified"
    )


async def _holders(org: str, namespace: str) -> list[str]:
    """The namespace's holder namespaces, cached, else read once for every caller that asks
    while the read runs (`_read_holders`)."""
    held = _HOLDERS.get((org, namespace))
    if held is None:
        held = await _HOLDER_READS.run((org, namespace), lambda: _kept_holders(org, namespace))
    return held


async def _kept_holders(org: str, namespace: str) -> list[str]:
    """`_read_holders`, kept for the minute."""
    started = time.monotonic()
    held = await _read_holders(org, namespace)
    _HOLDERS.put((org, namespace), held, started=started)
    return held


async def _read_holders(org: str, namespace: str) -> list[str]:
    """The namespace's holder namespaces, of the check rows the caller's label scope
    admits, HOLDER_SCAN_MAX at most: past it the rest are dropped, so a target held only
    there counts unresolved, and a warning says so."""
    held = await store.holder_namespaces(org, namespace, n=store.HOLDER_SCAN_MAX + 1)
    if len(held) > store.HOLDER_SCAN_MAX:
        log.warning(
            "unresolved report: %s/%s has more than %d holder namespaces; targets held "
            "only past them count unresolved",
            org,
            namespace,
            store.HOLDER_SCAN_MAX,
        )
        held = held[: store.HOLDER_SCAN_MAX]
    return held


async def _reports(key: _ReportKey) -> _Reports:
    """The reports of `key`, cached, else read once for every caller that asks while the
    read runs (`_read_reports`)."""
    held = _REPORTS.get(key)
    if held is None:
        held = await _REPORT_READS.run(key, lambda: _kept_reports(key))
    return held[1]


async def _kept_reports(key: _ReportKey) -> tuple[int, _Reports]:
    """`_read_reports` of `key`, kept for the minute with about the bytes it holds."""
    started = time.monotonic()
    held = await _read_reports(key)
    _REPORTS.put(key, held, started=started)
    return held


async def _read_reports(
    key: _ReportKey, *, hidden: Sequence[str] = (), strict: bool = False
) -> tuple[int, _Reports]:
    """Each source's report of `key` from one `store.report` under the caller's label
    scope, with `hidden` and `strict` judging the holders' removals, and about the bytes
    it holds; zeros for a source with no check rows."""
    rows = await store.report(
        key.org,
        key.namespace,
        key.sources,
        key.readable,
        hidden=hidden,
        strict=strict,
        samples=key.samples,
        groups=REPORT_GROUPS,
    )
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_source[str(row["source_name"])].append(row)
    reports = {
        name: _report(by_source.get(name, []), key.complete, key.lap) for name in key.sources
    }
    weight = sum(
        _GROUP_BYTES + sum(_SAMPLE_BYTES + len(a) for a in g.samples)
        for r in reports.values()
        for g in r.groups
    )
    return weight, reports


def _report(
    rows: Sequence[Mapping[str, Any]], complete: bool, lap: datetime | None
) -> KnowledgeSourceUnresolved:
    """One source's report from its rows of `store.report`, with the cursor's `complete`
    and its last lap as the check time; zeros and no check time for a source with none."""
    if not rows:
        return KnowledgeSourceUnresolved(links=0, unresolved=0, unresolvable=0, complete=complete)
    first = rows[0]
    return KnowledgeSourceUnresolved(
        links=int(first["s_links"]),
        unresolved=int(first["s_unresolved"]),
        unresolvable=int(first["s_unresolvable"]),
        groups=[
            UnresolvedGroup(
                relation=str(r["relation"]),
                scheme=str(r["scheme"]),
                container=str(r["container"]),
                links=int(r["links"]),
                unresolved=int(r["unresolved"]),
                unresolvable=int(r["unresolvable"]),
                samples=[str(a) for a in r["samples"]],
            )
            for r in rows
        ],
        truncated=int(first["s_groups"]) > len(rows),
        checked_at=lap,
        complete=complete,
    )

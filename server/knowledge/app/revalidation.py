"""Revalidation: the last phase of a source's sync turn that reads the upstream, which
hands a kind's revalidator the stored copies its listing cannot vouch for, oldest-checked
first (docs/architecture/document-sources.md#revalidation).

Some kinds list or feed changes in a way that cannot report a deletion, a move, or an edit
to a child record that leaves the parent's stamp alone. Such a kind names the module that
holds its `Revalidator` (`_MODULES`), which is imported when first asked for. After each
turn of one of its sources that ended ok, while the pass's bounds are not reached and the
revalidator reads the source, the pass reads the source's copies in address order from
where the last pass stopped, picks up to `LOOM_KNOWLEDGE_REVALIDATE_ITEMS_PER_PASS` that the
revalidator selects among those last checked or written at least
`LOOM_KNOWLEDGE_REVALIDATE_AGE_DAYS` ago, and hands them over inside the turn's sync gate,
in an upstream budget scope of its own on the turn's budget: a budget store outage during
the pass ends the pass and leaves the turn's status as it was. The revalidator writes a
changed child record as a new version through its kind's write path. Once it has gone
through every copy, the pass retires each one it reported gone and, once the new address
of each one it reported moved holds its `moved` aliases, the address that one left
(`_apply`). A pass it stopped early applies neither: its report may follow a failure it
misread, so the cursor stays before the first copy it reported, and the next pass reads
that copy again. A stopped pass hands fewer copies next time
(`domain.revalidation.next_take`), so a later one completes.

Where the rotation stands is kept in the source's sync state under `revalidate`
(`server/knowledge/domain/revalidation.py`), over the entry the turn read, so a key a
later build adds survives. A mirrored source runs no pass.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, NamedTuple, Protocol

from server.clients import upstream_draw
from server.core.ch import query_step_tag
from server.core.datetimes import as_aware_utc
from server.core.datetimes import utc_now as _now
from server.knowledge.app import item_links_write, source_draw, source_sync
from server.knowledge.app.source_sync import Pass, TurnResult
from server.knowledge.domain.revalidation import (
    PAGE,
    SCAN_PAGES,
    STATE_KEY,
    Rotation,
    Stop,
    advance,
    due,
    iso,
    next_take,
    resting,
    rotation_of,
    taken,
)
from server.knowledge.domain.sources import KnowledgeSource, home, json_object
from server.knowledge.store import sources as store
from server.observability.metrics import record_revalidation
from server.settings import settings

log = logging.getLogger("loom.knowledge.revalidation")

# Appended to the turn's `log_comment`, so the pass's statements group under the turn.
QUERY_TAG = "knowledge.revalidation"


@dataclass(frozen=True, slots=True)
class RevalidationCopy:
    """A stored copy the pass hands a revalidator: its address, the item id its listing
    names (`ingested_from`), its revision, its link, when its live version's text was
    written, and the string values of its metadata. Never its text."""

    source_uri: str
    file_id: str
    revision: str
    link: str
    written_at: datetime
    metadata: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Moved:
    """A copy the upstream moved: the revalidator wrote it at `new_uri` before it
    reported the move."""

    file_id: str
    new_uri: str


@dataclass
class RevalidateResult:
    """How far a revalidator got through the copies it was handed, from the first:
    `checked + skipped + len(gone) + len(moved)` of them. `changed` counts the checked
    copies it wrote again, and `stopped` says why it ended before the last copy: the
    turn's bounds (`deadline`) or the upstream's rate (`rate_limited`). `gone` and `moved`
    name copies by item id, not by count, so that the pass can find each copy it applies
    them to; it applies them only when `stopped` is empty."""

    checked: int = 0
    changed: int = 0
    skipped: int = 0
    gone: list[str] = field(default_factory=list)
    moved: list[Moved] = field(default_factory=list)
    stopped: Literal["", "deadline", "rate_limited"] = ""


@dataclass
class RevalidationRun:
    """What a revalidator takes from the turn it runs in: `turn`, which the kind's write
    path records each write in, and the turn's bounds (`cut_by`)."""

    turn: TurnResult
    _pass: Pass = field(repr=False)

    def cut_by(self) -> str:
        """Which bound of the turn's pass is reached, the document bound
        (`CUT_DOCUMENTS`) or its time (`CUT_TIME`); '' while neither is."""
        return self._pass.cut_by()


class Revalidator(Protocol):
    """A kind's re-read of the copies its listing cannot vouch for, one per kind, which
    the module `_MODULES` names for the kind holds. `reads` says whether a source's
    items ask for any re-read, so a pass that could select nothing reads no copy.
    `selects` says which copies it re-reads. `revalidate` re-reads the copies it is
    handed, in that order, and answers how far it got:

    - It draws each upstream call from the pass's open budget scope
      (`upstream_draw.draw`), and checks `run.cut_by()` before each copy, ending with
      `stopped="deadline"` once it is set. A rate limit, a budget refusal past the
      scope's wait and a budget store that cannot answer end it with
      `stopped="rate_limited"`.
    - It names a copy in `gone` only when the upstream answered 404 or 410 for it; a
      401, a 403, a 5xx, a timeout or a rate limit is never `gone`, nor is absence
      from a listing.
    - It writes a changed child record through its kind's write path with `run.turn`,
      which writes a new version whenever it is called, and counts it in `changed` as
      well as `checked`. A write refused for that copy alone (another writer took the
      address, the exclusion list names it, a required suite holds the new text, the
      write is invalid) is mapped as the sync maps it per item and counted in
      `skipped`, so one copy cannot hold the rotation in place; only a failure that is
      not about one copy, such as a store failure, propagates.
    """

    kind: str

    def reads(self, src: KnowledgeSource) -> bool: ...

    def selects(self, copy: RevalidationCopy) -> bool: ...

    async def revalidate(
        self, src: KnowledgeSource, copies: Sequence[RevalidationCopy], run: RevalidationRun
    ) -> RevalidateResult: ...


# The module that holds each kind's revalidator as `REVALIDATOR`, by kind: imported when
# first asked for, so no import order decides whether a kind has one.
_MODULES: Mapping[str, str] = MappingProxyType(
    {"github": "server.knowledge.app.revalidation_github"}
)


def revalidator_for(kind: str) -> Revalidator | None:
    """The revalidator of `kind`, which its module holds (`_MODULES`); None for a kind
    with none."""
    module = _MODULES.get(kind)
    return importlib.import_module(module).REVALIDATOR if module else None


async def run_phase(
    src: KnowledgeSource, state: Mapping[str, str], run: Pass, turn: TurnResult
) -> None:
    """The source's revalidation pass, the last phase of its turn that reads the upstream,
    from the sync state `state` the turn started on: hand up to the rotation's `take` of
    due copies (the setting's count at most) to the kind's revalidator, retire what a pass
    it went all through reported gone or moved (`_apply`), and record the rotation in
    `turn.kind_state`. Nothing runs for a kind with no revalidator, for a source it does
    not read, with the setting at 0, for a mirrored source, after a turn that does not end
    ok or once the pass's bounds are reached. A failure records the pass as `error`, with
    what it did before, and leaves the rotation as stored; the turn's status stands, a
    budget store outage during the pass included."""
    rv = revalidator_for(src.kind)
    limit = settings.knowledge_revalidate_items_per_pass
    if rv is None or limit == 0 or source_sync._mirrored(src) or not _ends_ok(turn):
        return
    if not rv.reads(src) or run.cut_by():
        return
    stored = json_object(state.get("detail", "")).get(STATE_KEY)
    r = rotation_of(stored)
    now = _now()
    age = timedelta(days=settings.knowledge_revalidate_age_days)
    if resting(r, now=now, age=age):
        return
    if not r.after and not r.rotation_started_at:
        r = replace(r, rotation_started_at=iso(now))
    take = taken(r, limit)
    result, applied = RevalidateResult(), _Applied()
    try:
        # A scope of its own on the turn's budget: a store outage it meets sticks to this
        # scope, so it ends the pass and never the turn (`source_sync._budget_ending`).
        with (
            source_draw.sync_scope(src, deadline=source_sync._pass_end(run)),
            query_step_tag(QUERY_TAG),
        ):
            scan = await _pick(src, rv, r, run, now=now, age=age, limit=take)
            if scan.picked:
                result = await rv.revalidate(src, scan.picked, RevalidationRun(turn, run))
                if not result.stopped:
                    await _apply(src, scan.picked, result, run, turn, applied)
    except source_sync.SourceGone:
        raise  # the turn stops and records nothing
    except Exception as e:  # noqa: BLE001 — the turn's own work is recorded; the pass retries next turn
        log.warning("knowledge_revalidation: %s: %s", src.source_id, type(e).__name__)
        counts = _counts(result, applied)  # what it did before the failure
        record_revalidation(src.kind, {**counts, "error": 1})
        _record(turn, stored, None, "error", counts)
        return
    picked = scan.picked
    if result.stopped:
        # Done with the copies the revalidator got through up to the first it reported,
        # which only a complete pass applies.
        reached, done = _processed(picked, result), _checked_prefix(picked, result)
    else:
        # It got through all of them; done with all unless `_apply` stopped before one.
        reached, done = len(picked), applied.done
    stopped = result.stopped or applied.stopped
    if stopped:  # the first copy not done with is handed first next time
        r = advance(r, picked[done - 1].source_uri if done else r.after, ended=False, now=now)
    else:
        r = advance(r, scan.scanned_to, ended=scan.ended, now=now)
    if picked:  # a pass that handed nothing says nothing of how many copies fit
        r = replace(r, take=next_take(take, limit, stopped=stopped, reached=reached, done=done))
    partial = bool(stopped) or scan.cut
    outcome = "partial" if partial else "complete"
    counts = _counts(result, applied)
    _record(turn, stored, r, outcome, counts)
    record_revalidation(src.kind, {**counts, "partial": int(partial)})
    log.info(
        "knowledge_revalidation: %s: checked=%d changed=%d gone=%d moved=%d skipped=%d"
        " retired=%d relocated=%d held=%d pass=%s",
        src.source_id,
        result.checked,
        result.changed,
        len(result.gone),
        len(result.moved),
        result.skipped,
        applied.retired,
        applied.relocated,
        applied.held,
        outcome,
    )


def _ends_ok(turn: TurnResult) -> bool:
    """Whether the turn ends ok: its status says so, and its draw scope met no budget
    store outage, which ends it `upstream_budget_unavailable` (`source_sync._budget_ending`)."""
    draws = upstream_draw.current()
    return turn.status == "ok" and not (draws is not None and draws.unavailable)


class _Scan(NamedTuple):
    """What `_pick` read: the due copies it picked, in address order; the last address
    the read is done with; whether it reached the source's last address; and whether the
    turn's bounds stopped it before a page read."""

    picked: list[RevalidationCopy]
    scanned_to: str
    ended: bool = False
    cut: bool = False


async def _pick(
    src: KnowledgeSource,
    rv: Revalidator,
    r: Rotation,
    run: Pass,
    *,
    now: datetime,
    age: timedelta,
    limit: int,
) -> _Scan:
    """The due copies `rv` selects past the rotation's cursor, in address order, at most
    `limit` from at most `SCAN_PAGES` pages, each read while the turn's bounds are not
    reached."""
    namespace, tag = home(src)
    slack_s = settings.knowledge_source_sync_max_pass_seconds
    picked: list[RevalidationCopy] = []
    scanned_to = r.after
    for _ in range(SCAN_PAGES):
        if run.cut_by():
            return _Scan(picked, scanned_to, cut=True)  # the copies picked are still handed
        rows, last = await store.revalidation_page(src.org, namespace, tag, scanned_to, PAGE)
        if not last:
            return _Scan(picked, scanned_to, ended=True)
        for row in rows:
            uri, written_at = row["source_uri"], as_aware_utc(row["ingested_at"])
            verdict = due(r, uri, written_at, now=now, age=age, slack_s=slack_s)
            if verdict == "young_check":
                return _Scan(picked, scanned_to)  # every later copy was checked later still
            # Metadata is parsed for a due copy alone: a long scan reads mostly young ones.
            if verdict == "due" and rv.selects(copy := _copy(row, written_at)):
                picked.append(copy)
            scanned_to = uri
            if len(picked) == limit:
                return _Scan(picked, scanned_to)
        scanned_to = last  # past the page's retired addresses too
    return _Scan(picked, scanned_to)


def _processed(picked: Sequence[RevalidationCopy], result: RevalidateResult) -> int:
    """How many of `picked`, from the first, the revalidator got through."""
    got = result.checked + result.skipped + len(result.gone) + len(result.moved)
    return max(0, min(len(picked), got))


def _reports(picked: Sequence[RevalidationCopy], result: RevalidateResult) -> dict[int, str | None]:
    """The copies of `picked` the revalidator reported, by their place in it, in order:
    None for one it reported gone, the new address of one it reported moved. A move to the
    copy's own address leaves no address behind and is no report. An empty item id names
    no copy, since every copy without an item id carries it."""
    gone = set(result.gone) - {""}
    moved = {m.file_id: m.new_uri for m in result.moved if m.file_id}
    reports: dict[int, str | None] = {}
    for i, copy in enumerate(picked):
        if copy.file_id in gone:
            reports[i] = None
        elif (new_uri := moved.get(copy.file_id, copy.source_uri)) != copy.source_uri:
            reports[i] = new_uri
    return reports


def _checked_prefix(picked: Sequence[RevalidationCopy], result: RevalidateResult) -> int:
    """How many of `picked`, from the first, a stopped revalidator got through before the
    first copy it reported (`_reports`), which a stopped pass does not apply."""
    n = _processed(picked, result)
    return min(next(iter(_reports(picked, result)), n), n)


@dataclass(slots=True)
class _Applied:
    """What `_apply` did: how many of the picked copies, from the first, it is done with,
    and what stopped it before the last (`cut`, `aliasing`); the gone copies it retired;
    the moved ones whose old address it retired; and the copies of either kind whose
    retirement it deferred until the legal holds allow it, a hold covering each or the
    holds unread, not one whose retirement already waits on a hold. None counts a copy no
    longer the source's. The counts are filled when a retirement fails too, from what the
    pages before it did."""

    done: int = 0
    stopped: Stop = ""
    retired: int = 0
    relocated: int = 0
    held: int = 0


async def _apply(
    src: KnowledgeSource,
    picked: Sequence[RevalidationCopy],
    result: RevalidateResult,
    run: Pass,
    turn: TurnResult,
    into: _Applied,
) -> None:
    """Apply what a revalidator that went through every copy of `picked` reported, in
    their order, filling `into`: retire each copy it named gone, and the address each copy
    it named moved left, the copy already written at its new address
    (`source_sync.retire_confirmed`, which a legal hold, or holds it cannot read, defers),
    once that address holds its `moved` aliases (`_record_moves`). The source is read
    again before the first write, as before any write, so one removed during the re-reads
    retires nothing (SourceGone). Stops before a copy once the turn's bounds are reached,
    and before a move whose alias write fails; a copy with neither report needs nothing."""
    reports = _reports(picked, result)
    if not reports:
        into.done = len(picked)
        return
    await source_sync.require_current(src)
    into.done, into.stopped = await _record_moves(src, picked, reports, run)
    places = [i for i in reports if i < into.done]
    if not places:
        return
    got = source_sync.Retired()
    try:
        await source_sync.retire_confirmed(
            src,
            [picked[i].source_uri for i in places],
            run,
            turn,
            into=got,
            out_of_time=lambda: bool(run.cut_by()),
        )
    finally:
        retired = [i for i in places if picked[i].source_uri in got.retired]
        into.relocated = sum(reports[i] is not None for i in retired)
        into.retired = len(retired) - into.relocated
        into.held = len(got.deferred)
    if got.done < len(places):
        into.done, into.stopped = places[got.done], "cut"


async def _record_moves(
    src: KnowledgeSource,
    picked: Sequence[RevalidationCopy],
    reports: Mapping[int, str | None],
    run: Pass,
) -> tuple[int, Stop]:
    """Give the new address of each copy `reports` names moved, in order, `moved` aliases
    from the address the copy left and from every address that one had moved from
    (`item_links_write.record_move`), as the sync's own move check does: retiring the old
    address retracts every alias its copy owns, so a link naming an earlier address reaches
    the copy only through these. Answers the place of the first move the turn's bounds
    (`cut`) or a failed alias write (`aliasing`) stop at, before which alone `_apply`
    retires; else the count of `picked`, and ''."""
    for i, new_uri in reports.items():
        if new_uri is None:
            continue
        if run.cut_by():
            return i, "cut"
        try:
            await item_links_write.record_move(src, picked[i].source_uri, new_uri)
        except Exception as e:  # noqa: BLE001 — the copies before the move still apply
            log.warning("knowledge_revalidation: %s: aliases: %s", src.source_id, type(e).__name__)
            return i, "aliasing"
    return len(picked), ""


def _counts(result: RevalidateResult, applied: _Applied) -> dict[str, int]:
    """The pass's counts by outcome, as its `last` entry and the counter keep them."""
    return {
        "checked": result.checked,
        "changed": result.changed,
        "skipped": result.skipped,
        "gone": len(result.gone),
        "moved": len(result.moved),
        "retired": applied.retired,
        "relocated": applied.relocated,
        "held": applied.held,
    }


def _copy(row: Mapping[str, Any], written_at: datetime) -> RevalidationCopy:
    """The copy a page row holds, its item id, revision and link read from its metadata."""
    metadata = {k: v for k, v in json_object(row["metadata"]).items() if isinstance(v, str)}
    return RevalidationCopy(
        source_uri=row["source_uri"],
        file_id=metadata.get("ingested_from", ""),
        revision=metadata.get("source_revision", ""),
        link=metadata.get("source_link", ""),
        written_at=written_at,
        metadata=metadata,
    )


def _record(
    turn: TurnResult, stored: Any, r: Rotation | None, outcome: str, counts: Mapping[str, int]
) -> None:
    """The rotation `r` (None: as stored) and the pass's outcome and `counts`, over the
    stored entry."""
    entry = dict(stored) if isinstance(stored, Mapping) else {}
    if r is not None:
        entry.update(asdict(r))
    entry["last"] = {"pass": outcome, **counts}
    turn.kind_state[STATE_KEY] = entry

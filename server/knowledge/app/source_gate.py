"""The sync gate: what a served source's turn may fetch.

Every served turn (Slack included) opens one `Gate` at turn start from the source's
controls, its exclusion rules and the namespace's held set, bound for the turn.
`sync_item` asks it before any fetch: an item past the source's retention, or one an
exclusion rule matches, is never fetched or written, and only its id, item time and
reason (`retention` or the rule id) are recorded in the sync state's `kept_out`. A rule
saved during the turn is seen at the next fetch or write (`recheck`, one point read of
the rules version). Any read failing stops the turn (`Blocked`) and the sync state reads
`blocked`; no other code writes a blocked status (docs/architecture/source-governance.md).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.knowledge.app import legal_holds, source_controls, source_rules, suppression
from server.knowledge.domain import sources as domain
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import (
    BLOCK_REASONS,
    HOLDS_UNREADABLE,
    RETENTION_UNREADABLE,
    RULES_UNREADABLE,
    SUPPRESSION_UNREADABLE,
    Controls,
    ControlsUnreadable,
    utc_instant,
)
from server.knowledge.domain.source_fields import DATE_KEY
from server.knowledge.domain.source_rules import RuleSet, RulesUnreadable
from server.knowledge.domain.sources import GDRIVE_MIME_TYPES, KnowledgeSource
from server.knowledge.store import source_controls as store
from server.memory.domain.lineage import item_time_of

log = logging.getLogger(__name__)

PER_REASON = 500  # not a setting: bounds one source's stored sync state
TOTAL = 2000  # not a setting: bounds one source's stored sync state (~120 KB)
STALE_MAX = 200  # not a setting: stored copies a rule kept out at another revision, per source
RETENTION = "retention"
# Item metadata completed after the listing: Zoom's describe (topic, attendees), a Drive
# export's parse (attendees).
DESCRIBED_LATER = frozenset({"recording", "gdrive"})
_CURRENT: ContextVar[Gate | None] = ContextVar("source_gate", default=None)


class Blocked(Exception):
    """`reason`: the first unreadable state in BLOCK_REASONS order; `found`: every
    unreadable state; `checked`: every state open_gate tried (merge_blocked clears the
    readable ones)."""

    def __init__(self, found: tuple[str, ...], checked: tuple[str, ...]) -> None:
        self.found = tuple(r for r in BLOCK_REASONS if r in found)
        self.reason, self.checked = self.found[0], checked
        super().__init__(self.reason)


@dataclass(slots=True)
class Gate:
    src: KnowledgeSource
    controls: Controls
    held: HeldSet  # the namespace's held set, read at turn start
    now: datetime
    kept_before: dict[str, dict[str, str]]  # stored kept_out: reason -> {item id: item time}
    known: dict[str, tuple[datetime, str]]  # kept items: item id -> (item time, reason)
    cut_before: tuple[str, ...] = ()  # the stored kept_cut
    kept_now: dict[str, dict[str, str]] = field(default_factory=dict)
    cut_now: set[str] = field(default_factory=set)
    known_new: list[dict[str, Any]] = field(default_factory=list)  # inserted at turn end
    checked: tuple[str, ...] = (RETENTION_UNREADABLE, HOLDS_UNREADABLE, RULES_UNREADABLE)
    rules: RuleSet | None = None  # None: no rule read (a gate built without them)
    rules_version: int = 0
    # The namespace's speaker suppression, read at turn start; None for a gate built
    # without it.
    suppressor: suppression.Suppressor | None = None
    unchecked_now: dict[str, int] = field(default_factory=dict)  # rule id -> items written
    counted: set[str] = field(default_factory=set)  # item ids counted unchecked this turn
    stale_before: dict[str, str] = field(default_factory=dict)  # the stored rule_stale
    rule_stale: dict[str, str] = field(default_factory=dict)  # address -> rule id

    def check(self, meta: ItemMeta, *, final: bool = True) -> str:
        """'' to fetch, else the reason it is kept out (`retention` or a rule id).
        `final` False: metadata completed later in the turn, so rules it cannot judge yet
        are not counted unchecked."""
        cutoff = self.controls.cutoff(self.now)
        if cutoff is not None and meta.item_time is not None and meta.item_time < cutoff:
            # An empty type (a Google Doc not fetched yet) is in scope only under `all`.
            if self.controls.in_scope(self.src.kind, meta.item_type):
                return RETENTION
            # A Drive file this source found to be a Meet export at this item time.
            if self._known(meta) == RETENTION:
                return RETENTION
        if self.rules is None:
            return ""
        if rule_id := self.rules.excludes(meta):
            return rule_id
        # Matched after describe or an export's parse, at this item time.
        if (known := self._known(meta)) and known != RETENTION and self.rules.active(known):
            return known
        if final and meta.item_id not in self.counted:
            self.counted.add(meta.item_id)  # once per item, however often it is checked
            for rule_id in self.rules.unchecked(meta):
                self.unchecked_now[rule_id] = self.unchecked_now.get(rule_id, 0) + 1
        return ""

    async def recheck(self, meta: ItemMeta) -> str:
        """'' to go on, else the rule that now keeps `meta` out: a rule saved during the
        turn is in force from its save. One point read; the rules again only when their
        version moved. RulesUnreadable propagates."""
        version = await source_rules.rules_version(self.src)
        if version == self.rules_version:
            return ""
        self.rules, self.rules_version = await source_rules.rules_of(self.src), version
        reason = self.check(meta, final=False)
        return reason if reason != RETENTION else ""

    def _known(self, meta: ItemMeta) -> str:
        # Both sides through utc_instant: the stored time came back from a DateTime64(3)
        # column, possibly naive; the listing's is aware and may carry microseconds.
        hit = self.known.get(meta.item_id)
        if hit is None or meta.item_time is None:
            return ""
        return hit[1] if hit[0] == utc_instant(meta.item_time) else ""

    def kept(self, reason: str, meta: ItemMeta, *, prior: Mapping[str, str] | None = None) -> None:
        """Record the item's id and item time in kept_out, within PER_REASON. A rule that
        keeps out an item whose stored copy (`prior`) is at another revision records the
        copy's address for governance to delete (`rule_stale`, within STALE_MAX)."""
        address = (prior or {}).get("source_uri", "")
        if address and reason != RETENTION and len(self.rule_stale) < STALE_MAX:
            self.rule_stale.setdefault(address, reason)
        ids = self.kept_now.setdefault(reason, {})
        if meta.item_id in ids:
            return
        if len(ids) >= PER_REASON:
            self.cut_now.add(reason)
            return
        ids[meta.item_id] = _iso(meta.item_time)

    def remember(self, reason: str, meta: ItemMeta) -> None:
        """An item read to recognize and kept out: a kept-items row, so the next listing
        skips it with no fetch while its item time is unchanged, and kept(reason, meta)."""
        if meta.item_time is not None:
            at = utc_instant(meta.item_time)
            self.known_new.append(store.kept_item_row(self.src, meta.item_id, at, reason))
            self.known[meta.item_id] = (at, reason)
        self.kept(reason, meta)

    def kind_state(self, *, whole: bool) -> dict[str, Any]:
        """{"kept_out": …, "kept_cut": […], "rule_stale": …, "kept_unchecked": …}: after a
        full, complete listing only this turn's, else merged with what is stored; reasons
        no longer in force dropped; PER_REASON and TOTAL bounds. `kept_cut` names the
        reasons whose ids a bound left out, so a count read from `kept_out` knows it is a
        lower bound. `rule_stale` keeps the stored entries of active rules beside this
        turn's (absent when neither holds one); `kept_unchecked` is this turn's count per
        rule (absent on a source with no rule)."""
        live = self._in_force()
        cut = set(self.cut_now) if whole else {*self.cut_before, *self.cut_now}
        merged: dict[str, dict[str, str]] = {}
        for reason in sorted({*self.kept_before, *self.kept_now}):
            if reason not in live:
                continue
            ids = dict(self.kept_now.get(reason, {}))
            if not whole:
                ids = {**self.kept_before.get(reason, {}), **ids}
            if len(ids) > PER_REASON:
                ids = dict(sorted(ids.items(), key=lambda kv: kv[1], reverse=True)[:PER_REASON])
                cut.add(reason)
            merged[reason] = ids
        total = 0
        for reason, ids in merged.items():
            room = max(0, TOTAL - total)
            if len(ids) > room:
                merged[reason] = dict(list(ids.items())[:room])
                cut.add(reason)
            total += len(merged[reason])
        out: dict[str, Any] = {
            "kept_out": {r: ids for r, ids in merged.items() if ids},
            "kept_cut": sorted(r for r in cut if r in live),
        }
        stale = {a: r for a, r in {**self.stale_before, **self.rule_stale}.items() if r in live}
        if stale or self.stale_before:  # written when there is something to keep or clear
            out["rule_stale"] = dict(list(sorted(stale.items()))[:STALE_MAX])
        if self.rules is not None and self.rules.rules:
            unchecked = sorted(self.unchecked_now.items())
            out["kept_unchecked"] = {r: n for r, n in unchecked if r in live}
        return out

    def _in_force(self) -> set[str]:
        """The reasons that can still keep an item out."""
        live = {RETENTION} if self.controls.retention_days > 0 else set()
        return live | {r.rule_id for r in self.rules.rules} if self.rules is not None else live


def _iso(at: datetime | None) -> str:
    return utc_instant(at).isoformat().replace("+00:00", "Z") if at is not None else ""


def _kept(raw: object) -> dict[str, dict[str, str]]:
    """The stored kept_out; anything else is dropped (it serves counts only)."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(reason): {str(k): str(v) for k, v in ids.items()}
        for reason, ids in raw.items()
        if isinstance(ids, dict)
    }


def _cut(raw: object) -> tuple[str, ...]:
    return tuple(str(r) for r in raw) if isinstance(raw, list) else ()


def _stale(raw: object) -> dict[str, str]:
    """The stored rule_stale; anything else is dropped (governance rereads the head)."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


async def open_gate(src: KnowledgeSource, state: Mapping[str, str]) -> Gate:
    """The turn's gate. Every read is attempted, so one turn reports every unreadable
    state; any → Blocked. The rules version is read before the rules: a rule saved
    between the two makes the first recheck read them again, harmlessly. The holds are
    those of where the documents live: a mirrored source's mirror reads only its
    namespace's source targets, never one naming an address of the namespace."""
    found: list[str] = []
    controls: Controls | None = None
    held: HeldSet | None = None
    rules: RuleSet | None = None
    version = 0
    try:
        controls = await source_controls.controls_for_turn(src)  # controls + acting changes
    except ControlsUnreadable as e:
        log.warning("source %s: retention unread: %s", src.source_id, e)
        found.append(RETENTION_UNREADABLE)
    try:
        held = await legal_holds.held_set(src.org, domain.home(src)[0])
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread: %s", src.source_id, e)
        found.append(HOLDS_UNREADABLE)
    try:
        version = await source_rules.rules_version(src)
        rules = await source_rules.rules_of(src)
    except RulesUnreadable as e:
        log.warning("source %s: exclusion rules unread: %s", src.source_id, e)
        found.append(RULES_UNREADABLE)
    suppressor: suppression.Suppressor | None = None
    try:
        suppressor = await suppression.suppressor(src.org, src.namespace)
    except suppression.SuppressionUnreadable as e:
        log.warning("source %s: speaker suppression unread: %s", src.source_id, e)
        found.append(SUPPRESSION_UNREADABLE)
    checked = (RETENTION_UNREADABLE, HOLDS_UNREADABLE, RULES_UNREADABLE, SUPPRESSION_UNREADABLE)
    if found:
        raise Blocked(tuple(found), checked)
    assert controls is not None and held is not None and rules is not None  # else found
    assert suppressor is not None  # else found
    detail = domain.json_object(state.get("detail", ""))
    known = await _known_items(src, controls, rules, state)
    return Gate(
        src,
        controls,
        held,
        utc_now(),
        _kept(detail.get("kept_out")),
        known,
        _cut(detail.get("kept_cut")),
        checked=checked,
        rules=rules,
        rules_version=version,
        suppressor=suppressor,
        stale_before=_stale(detail.get("rule_stale")),
    )


def _known_since(
    src: KnowledgeSource, controls: Controls, rules: RuleSet, state: Mapping[str, str]
) -> tuple[bool, datetime | None]:
    """Whether the turn reads kept items, and from which item time. gdrive: with
    retention under `discussions` or a participant rule, and a full listing coming (an
    incremental Drive listing names only files modified since the stamp, which no kept
    row recorded). recording: with a title or participant rule, every turn, the last
    ZOOM_LISTING_DAYS: those rules decide on `describe`'s answer, and an incremental
    listing re-lists its last day."""
    # they import this module
    from server.knowledge.app import source_sync
    from server.knowledge.app.source_sync_recording import ZOOM_LISTING_DAYS

    kinds = {r.kind for r in rules.rules}
    if src.kind == "gdrive":
        wanted = (
            controls.retention_days > 0 and controls.retention_scope == "discussions"
        ) or "participant" in kinds
        return wanted and source_sync.full_listing_due(state), None
    if src.kind == "recording" and kinds & {"title_contains", "participant"}:
        return True, utc_now() - timedelta(days=ZOOM_LISTING_DAYS)
    return False, None


async def _known_items(
    src: KnowledgeSource, controls: Controls, rules: RuleSet, state: Mapping[str, str]
) -> dict[str, tuple[datetime, str]]:
    """Kept items of the live source id, only when the turn can need them
    (`_known_since`). A failed read answers {} with one warning (the item is read again,
    never written)."""
    wanted, since = _known_since(src, controls, rules, state)
    if not wanted:
        return {}
    try:
        with sequential_reads():
            return await store.read_kept_items(
                src.org, src.namespace, src.name, src.source_id, since=since
            )
    except Exception as e:  # noqa: BLE001 — an unread list costs a fetch, never a write
        log.warning("source %s: kept items unread: %s", src.source_id, type(e).__name__)
        return {}


async def flush(gate: Gate) -> None:
    """Insert the turn's new kept items (one statement); not for a blocked turn. A failure
    is a warning: the items are read once more."""
    try:
        await store.insert_kept_items(gate.known_new)
    except Exception as e:  # noqa: BLE001 — a lost record costs a fetch, never a write
        log.warning("source %s: kept items not written: %s", gate.src.source_id, type(e).__name__)
    gate.known_new = []


@contextlib.contextmanager
def bound(gate: Gate | None) -> Iterator[None]:
    token = _CURRENT.set(gate)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current() -> Gate | None:
    return _CURRENT.get()


async def recheck(
    src: KnowledgeSource, f: Mapping[str, Any], uri: str, meta: ItemMeta | None = None
) -> str:
    """The sync's entry to `Gate.recheck`: '' outside a gate."""
    gate = current()
    return await gate.recheck(meta or meta_of(src, f, uri)) if gate is not None else ""


def meta_of(src: KnowledgeSource, f: Mapping[str, Any], uri: str) -> ItemMeta:
    """Listing meta when the turn gave none: id, address, item time (`modifiedTime`), title
    (`name`, '' when absent) and item type (`meeting_transcript` for a recording,
    `other_document` for notion, linear and a Drive file that is no Google Doc, '' for a
    Google Doc, whose type is known after its export is read)."""
    if src.kind == "recording":
        item_type = "meeting_transcript"
    elif src.kind == "gdrive" and f.get("mimeType") == GDRIVE_MIME_TYPES["docs"]:
        item_type = ""
    else:
        item_type = "other_document"
    return ItemMeta(
        item_id=str(f.get("id") or ""),
        address=uri,
        item_type=item_type,
        item_time=item_time_of({DATE_KEY: f.get("modifiedTime")}),
        title=str(f.get("name") or ""),
    )

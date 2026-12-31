"""What the conflict verdicts of a memory.bulk_set do to the rows about to be
inserted: merged, rejected, duplicate, conflicted and refining rows, and the
first stated event date a merged row keeps. No I/O."""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Collection, Mapping
from typing import Any

from server.core.datetimes import parse_iso_dt
from server.memory.api.models_common import set_next_hint
from server.memory.app.conflicts import resolver_mark
from server.memory.app.set_commit import pinned_blocker, set_peers
from server.memory.domain import memory_stage
from server.memory.domain.conflicts import kept_versions

# ---------------------------------------------------------------------------
# Bulk conflict surfacing
# ---------------------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class AuditedVerdicts:
    """The plan's `merged`, `rejected_pinned`, `duplicates` and `conflicted` as the
    batch's audit row names them: without the entries whose verdict a row carrying a label
    decided (`BulkVerdictPlan.file`), which not every reader of the namespace reads, while
    the row is listed to them all."""

    merged: list[str] = dataclasses.field(default_factory=list)
    rejected_pinned: list[str] = dataclasses.field(default_factory=list)
    duplicates: list[str] = dataclasses.field(default_factory=list)
    conflicted: list[str] = dataclasses.field(default_factory=list)


class BulkVerdictPlan:
    """What the verdicts did to the rows about to be inserted."""

    def __init__(self) -> None:
        self.memory_rows: list[dict[str, Any]] = []
        self.embedding_rows: list[dict[str, Any]] = []
        self.merged: list[str] = []
        self.rejected_pinned: list[str] = []
        self.duplicates: list[str] = []
        self.conflicted: list[str] = []
        self.conflict_marks: list[tuple[str, list[str]]] = []
        # (new memory_id, new key, replaced peers) per templated substitution.
        self.refines: list[tuple[str, str, list[Any]]] = []
        self.refined: list[str] = []
        # The rows merges reinforce, each (the name it is stored in, its memory id): a
        # labelled entry can merge into a row of the derived shadow, and a kept version
        # there keeps the id of the shared row beside it.
        self.reinforced: list[tuple[str, str]] = []
        # id() of a merged row -> the stored row it merged into, as `reinforced` names it.
        # By row, not key: a key written twice can merge twice.
        self.merged_into: dict[int, tuple[str, str]] = {}
        # The rows whose verdict a row carrying a label decided (`_decided_apart`). By
        # `id()`, and by memory id the substitutions among them, which a proposal or a
        # refused retirement files under `conflicted` later.
        self.decided_apart: set[int] = set()
        self.refines_apart: set[str] = set()
        self.audited = AuditedVerdicts()
        self.unchecked: int = 0

    def add_refine(self, row: dict[str, Any], key: str, refined: list[Any]) -> None:
        self.refines.append((str(row["memory_id"]), key, refined))

    @staticmethod
    def file(into: list[str], named: list[str], key: str, *, apart: bool) -> None:
        """An entry of `key` into one of the plan's lists (`into`), and into the same
        list as the audit row names it (`named`, of `audited`) unless a labelled row
        decided its verdict (`apart`)."""
        into.append(key)
        if not apart:
            named.append(key)


# The verdicts that keep an entry's row out of the insert.
NOT_LANDING = ("merge", "rejected")

# A restatement dated within this many days of its peer's first date keeps its own date.
_FIRST_DATE_MAX_GAP_DAYS = 2


def _keep_first_event_date(
    row: dict[str, Any],
    embedding_rows: list[dict[str, Any]],
    emb_idx_of: list[int],
    idx: int,
    refined: list[Any],
) -> bool:
    """A restatement keeps the event's first date.

    "I recently attended a music festival in Brooklyn", said again six weeks after the
    session that first reported it, arrives anchored to its own session day at low
    confidence and refines the earlier row; without this the store would end with the event
    dated six weeks late, and an ordering question that read both dates would call it
    "recorded inconsistently". When the new row's anchor is not pinned
    (temporal_confidence < 1) and a refined peer holds an earlier `valid_at`, the new row
    takes the earliest peer date for `valid_at` and `temporal_anchor`, mirrored on its
    embedding row. Returns whether it did."""
    if float(row.get("temporal_confidence") or 0.0) >= 1.0:
        return False
    dates = [p.valid_at for p in refined if getattr(p, "valid_at", None) is not None]
    if not dates:
        return False
    earliest = min(dates)
    current = parse_iso_dt(str(row.get("valid_at") or "")) if row.get("valid_at") else None
    if current is not None and (current - earliest).days <= _FIRST_DATE_MAX_GAP_DAYS:
        return False
    # The insert writes these columns as DateTime: keep the value's type (a datetime stays a
    # datetime; only a row that already carried an ISO string gets a string). A string here
    # would fail every ingest whose new row refines an earlier-dated peer.
    when = earliest.replace(tzinfo=None)

    def _like(existing: Any) -> Any:
        return when.isoformat(timespec="seconds") if isinstance(existing, str) else when

    row["valid_at"] = _like(row.get("valid_at"))
    if "temporal_anchor" in row:
        row["temporal_anchor"] = _like(row.get("temporal_anchor"))
    if idx in emb_idx_of:
        erow = embedding_rows[emb_idx_of.index(idx)]
        if "valid_at" in erow:
            erow["valid_at"] = _like(erow.get("valid_at"))
    return True


def _fold_verdict(
    plan: BulkVerdictPlan,
    row: dict[str, Any],
    v: Any,
    *,
    apart: bool,
    idx: int,
    drop: set[int],
    dup_idx: set[int],
    embedding_rows: list[dict[str, Any]],
    emb_idx_of: list[int],
) -> None:
    """One row's verdict into the plan: a drop, a duplicate stamp, a refine
    or a conflict to cross-link. `apart`: a labelled row decided it (`decided_apart`)."""
    key = str(row["memory_key"])
    verdict = getattr(v, "verdict", "clear")
    if apart:
        plan.decided_apart.add(id(row))
    if verdict == "merge":
        drop.add(idx)
        plan.file(plan.merged, plan.audited.merged, key, apart=apart)
        if getattr(v, "existing_memory_id", ""):
            into = (str(v.existing_namespace), str(v.existing_memory_id))
            plan.reinforced.append(into)
            plan.merged_into[id(row)] = into
    elif verdict == "rejected":
        drop.add(idx)
        plan.file(plan.rejected_pinned, plan.audited.rejected_pinned, key, apart=apart)
    elif verdict == "duplicate":
        row["status"] = "duplicate"
        row["duplicate_of"] = str(getattr(v, "duplicate_of_id", "") or "")
        dup_idx.add(idx)
        plan.file(plan.duplicates, plan.audited.duplicates, key, apart=apart)
    elif verdict == "refines":
        refined = list(getattr(v, "refined_peers", None) or [])
        if refined:
            _keep_first_event_date(row, embedding_rows, emb_idx_of, idx, refined)
            plan.add_refine(row, key, refined)
            plan.refined.append(key)
            if apart:
                plan.refines_apart.add(str(row["memory_id"]))
    elif verdict == "conflict":
        peers = [str(p.memory_id) for p in (getattr(v, "peers", None) or [])]
        if peers:
            plan.conflict_marks.append((str(row["memory_id"]), peers))
            plan.file(plan.conflicted, plan.audited.conflicted, key, apart=apart)
    mark = resolver_mark(v)
    if mark is not None and verdict not in NOT_LANDING and idx in emb_idx_of:
        embedding_rows[emb_idx_of.index(idx)]["conflict_checked_at"] = mark


def _kept_embeddings(
    embedding_rows: list[dict[str, Any]], emb_idx_of: list[int], drop: set[int], dup_idx: set[int]
) -> list[dict[str, Any]]:
    """The embedding rows of the rows that stay, a duplicate's stamped."""
    kept: list[dict[str, Any]] = []
    for pos, row in enumerate(embedding_rows):
        idx = emb_idx_of[pos] if pos < len(emb_idx_of) else -1
        if idx in drop:
            continue
        if idx in dup_idx:
            row["status"] = "duplicate"
        kept.append(row)
    return kept


def stamp_proposals(plan: BulkVerdictPlan) -> dict[str, list[Any]]:
    """The rows of a batch the namespace's review rule decides land as proposals, on the
    memory row and on its embedding row, as memory.set stamps a proposed write: a
    duplicate verdict (the canonical already holds the fact) wins. A proposal retires
    no row, so each substitution becomes a conflict mark, which records the peers on
    the proposal alone: acceptance runs no check again. Its key is listed in
    `conflicted` as a conflict verdict's is, and leaves it when the mark does not land.
    Returns key -> those peers, left live, for the entry's answer."""
    for row in plan.memory_rows:
        if row.get("status") != "duplicate":
            row["status"] = "proposed"
            row["requires_review"] = 1
    for row in plan.embedding_rows:
        if row.get("status") != "duplicate":
            row["status"] = "proposed"
    held = {key: refined for _new_id, key, refined in plan.refines}
    plan.conflict_marks += [
        (new_id, [str(p.memory_id) for p in refined]) for new_id, _key, refined in plan.refines
    ]
    plan.conflicted += list(held)
    apart = {key for new_id, key, _r in plan.refines if new_id in plan.refines_apart}
    plan.audited.conflicted += [key for key in held if key not in apart]
    plan.refines = []
    return held


def verdict_target(v: Any) -> str:
    """The stored row a merge or duplicate verdict matched, else ''."""
    return str(getattr(v, "existing_memory_id", "") or getattr(v, "duplicate_of_id", "") or "")


def _without_rewritten_peers(v: Any, landing_ids: set[str]) -> Any:
    """A refines or conflict verdict without the peers a landing row of the batch
    rewrites. An earlier row replaced the bytes judged; a later one would have its new
    value retired or flagged, since the marks run after the insert. The resolver is owed
    nothing for a disputed peer that is gone. A peer is never the row's own id: the
    conflict check skips the writer's key. Returns `v` itself when no peer was dropped."""
    if getattr(v, "verdict", "") not in ("refines", "conflict"):
        return v
    old_peers = list(getattr(v, "peers", None) or [])
    old_refined = list(getattr(v, "refined_peers", None) or [])
    peers = [p for p in old_peers if str(p.memory_id) not in landing_ids]
    refined = [p for p in old_refined if str(p.memory_id) not in landing_ids]
    if len(peers) == len(old_peers) and len(refined) == len(old_refined):
        return v
    disputed = [p for p in v.disputed if str(p.memory_id) not in landing_ids]
    review = bool(disputed) if v.disputed else v.review
    return dataclasses.replace(
        v, peers=peers, refined_peers=refined, disputed=disputed, review=review
    )


def _settling_rows(memory_rows: list[dict[str, Any]], landed: Collection[int]) -> set[int]:
    """The `id()` of each row FINAL keeps. A key written twice in one bulk is two
    versions of one row, so only the kept version's verdict may mark or retire
    peers. Only the `landed` rows are written."""
    written = [r for r in memory_rows if id(r) in landed]
    return {id(r) for r in kept_versions(written).values()}


def _stamp_result(result: Any, v: Any, verdict: str) -> None:
    """The per-row verdict memory.set returns, on the bulk result too. No query: the peers
    are the ones the check already read. A bulk merge cannot tell a first merge from a
    repeated one without the reinforced row, so its `next` is empty, and so is that of a
    `refines` until its peers retired (`bulk_set._answer_refines`). A rejection names its
    pinned blocker, as memory.set's 409 does."""
    peers = set_peers(v)
    blocker_key = ""
    if verdict == "rejected":
        result.pinned_blocker_id, blocker_key = pinned_blocker(v)
    result.conflict_verdict = verdict
    result.peers = peers
    result.next = set_next_hint(verdict, peers, blocker_key=blocker_key)


def _undisputed(v: Any, row: Mapping[str, Any]) -> Any:
    """`v` for the row it judged, with what an undecided row or a distilled event would
    dispute taken back (`memory_stage.undisputed`). A revision carries the live row's
    attestation."""
    return memory_stage.undisputed(
        v,
        str(row.get("memory_type") or ""),
        row.get("tags") or (),
        pinned=bool(row.get("pinned")),
        person_attested=memory_stage.person_attested(
            row.get("verified_by"), row.get("verified_sha256"), row.get("content_sha256")
        ),
        source_trace=str(row.get("source_trace") or ""),
    )


def _settled(
    v: Any,
    row: dict[str, Any],
    *,
    landing_ids: set[str],
    settling: set[int],
    stale: bool,
) -> tuple[Any, str, bool]:
    """`v` as the batch settles it for `row`, the verdict the row takes and whether it was
    demoted to `clear`: what an undecided row or a distilled event would dispute taken back
    (`_undisputed`) and the peers a landing row rewrites left out (`_without_rewritten_peers`).
    A verdict that is `stale`, has no peer left to mark or retire, or whose row a later entry
    of its key replaced is demoted."""
    v = _undisputed(v, row)
    trimmed = _without_rewritten_peers(v, landing_ids)
    if trimmed is not v:
        left = trimmed.refined_peers if trimmed.verdict == "refines" else trimmed.peers
        if not left and trimmed.disputed and id(row) in settling:
            # A peer it did not replace stays live, unflagged: the row keeps its mark.
            trimmed = dataclasses.replace(trimmed, verdict="clear", peers=[], refined_peers=[])
        elif not left:  # nothing left to mark or retire, or a later entry replaced the row
            stale = True
    verdict = getattr(trimmed, "verdict", "clear")
    # A later entry of this key replaced the value judged: nothing to mark or retire.
    replaced = stale or (verdict in ("refines", "conflict") and id(row) not in settling)
    return trimmed, "clear" if replaced else verdict, replaced


def _acted_on(v: Any, verdict: str) -> set[str]:
    """The ids of the peers a later step of the batch acts on for `v` settled as
    `verdict`: those a substitution retires and those a conflict marks."""
    if verdict == "refines":
        return {str(p.memory_id) for p in getattr(v, "refined_peers", None) or ()}
    if verdict == "conflict":
        return {str(p.memory_id) for p in getattr(v, "peers", None) or ()}
    return set()


def _decided_apart(v: Any, verdict: str, alone: Any, shown: str) -> bool:
    """Whether a row carrying a label decided `v`, settled as `verdict`, where the rows
    that carry none reach `alone`, settled as `shown`: the two differ, or `v` retires or
    marks a peer `alone` does not. Whether that peer's retirement is refused, or a mark
    lands on it alone once another peer retired, turns on it."""
    return shown != verdict or bool(_acted_on(v, verdict) - _acted_on(alone, shown))


def apply_bulk_verdicts(
    memory_rows: list[dict[str, Any]],
    embedding_rows: list[dict[str, Any]],
    emb_idx_of: list[int],
    results: list[Any],
    verdicts: dict[int, Any],
    *,
    stale_rows: Collection[int],
    landed_rows: Collection[int],
) -> BulkVerdictPlan:
    """Pure: fold ConflictResults into the rows. `merge` and `rejected` drop
    the row (its result reports version 0); `duplicate` stamps status and
    duplicate_of on both rows; `conflict` keeps the row and records the peers
    to cross-link after the insert. Rows without a verdict pass through.
    `stale_rows` are the `id()` of the rows whose verdict is stale
    (`settle_steps`): they land as clear. `landed_rows` are the `id()` of the rows
    that land (`settle_steps`); a peer one of them rewrites is not marked or retired.
    An undecided row or a distilled event disputes nothing: its `conflict` or `refines`
    lands clear and owes no resolver judgement.
    A verdict a labelled row decided (`_decided_apart`, on `ConflictResult.unlabelled`) is
    folded as any other and left out of the batch's audit row (`BulkVerdictPlan.audited`)."""
    plan = BulkVerdictPlan()
    drop: set[int] = set()
    dup_idx: set[int] = set()
    landing_ids = {str(r.get("memory_id") or "") for r in memory_rows if id(r) in landed_rows}
    settling = _settling_rows(memory_rows, landed_rows)
    for idx, checked in verdicts.items():
        row = memory_rows[idx]
        settle = functools.partial(
            _settled,
            row=row,
            landing_ids=landing_ids,
            settling=settling,
            stale=id(row) in stale_rows,
        )
        v, verdict, replaced = settle(checked)
        if idx < len(results):
            # A verdict demoted to clear names no peers, as memory.set's demotion does.
            _stamp_result(results[idx], None if replaced else v, str(verdict or ""))
        if replaced:
            continue
        unlabelled = getattr(checked, "unlabelled", None)
        _fold_verdict(
            plan,
            row,
            v,
            apart=unlabelled is not None and _decided_apart(v, verdict, *settle(unlabelled)[:2]),
            idx=idx,
            drop=drop,
            dup_idx=dup_idx,
            embedding_rows=embedding_rows,
            emb_idx_of=emb_idx_of,
        )
    for idx in drop:
        if idx < len(results):
            results[idx].version = 0
            results[idx].memory_id = ""
    # ch.insert derives the column list from rows[0]: a `duplicate` verdict stamping
    # status/duplicate_of on SOME rows would make the key sets uneven and fail the whole batch
    # with KeyError('status'). Every row carries both keys; the defaults are the columns' own
    # ('active', '').
    for row in memory_rows:
        row.setdefault("status", "active")
        row.setdefault("duplicate_of", "")
    plan.memory_rows = [r for i, r in enumerate(memory_rows) if i not in drop]
    plan.embedding_rows = _kept_embeddings(embedding_rows, emb_idx_of, drop, dup_idx)
    plan.unchecked = max(len(emb_idx_of) - len(verdicts), 0) if verdicts else 0
    return plan

"""decision.record `supersedes`: the decisions a caller names leave `superseded`, the new
decision their successor. Same-key supersession's steps
(`key_supersession.supersede_same_key_rows`) over other keys, with the caller's authority:
team rows and the caller's own rows retire; another person's row, a pinned or locked one,
or one that outranks the new row is reported and stays live."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import server.memory.store as memory_repo
from server.core.ch import get_client
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.naming import named
from server.identity.app.request_scope import request_scope
from server.memory.api.models_decision import DecisionRecordInput, SupersedeSkipped
from server.memory.app import key_supersession
from server.memory.app import standing as row_standing
from server.memory.app.auto_resolution import (
    DECISION_SUPERSEDES,
    Follow,
    RetirementTracker,
    kept_entries,
    owe_retirements,
    refuse_outranked,
    settle_retirements,
)
from server.memory.domain import lock
from server.memory.domain.decision_schema import SCHEMA_NAME, is_decision_key
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store import MemoryRow, next_version, tombstone_kind_records

_PINNED_OR_LOCKED = "pinned or locked; an admin unpins it with memory.unpin"
_OUTRANKED = (
    "it stands above this decision (attested, or from a more trusted source); both are "
    "flagged for review"
)
_OTHERS = "a decision of another person or session; its writer or an admin supersedes it"
_UNKNOWN = "no live decision you can read at this key in {namespace}"
_SAME = "this is the key this call records"


@dataclass(frozen=True)
class SupersedeResult:
    superseded_keys: list[str]
    skipped: list[SupersedeSkipped]


class _Tracker(RetirementTracker):
    """A retirement tracker that also keeps the rows it refused while they were live
    (pinned or locked; `outranked` keeps those of higher standing)."""

    def __init__(self, behind: Mapping[str, float]) -> None:
        super().__init__(lock.refuses_retirement, behind=behind)
        self.held: set[str] = set()

    def skip(self, row: MemoryRow) -> bool:
        outranked = len(self.outranked)
        refused = super().skip(row)
        if refused and row.status in LIVE_STATUSES and len(self.outranked) == outranked:
            self.held.add(str(row.memory_id))
        return refused


def _may_retire(row: Mapping[str, Any], user_id: str, session_id: str) -> bool:
    """A team row, or one of the caller's own: its user, in no session or the caller's."""
    user, session = named(str(row["user_id"])), named(str(row["session_id"]))
    team = user is None and session is None
    return team or (user == named(user_id) and session in (None, named(session_id)))


async def supersede_keys(
    input: DecisionRecordInput, *, new_key: str, new_memory_id: str, follows: list[Follow]
) -> SupersedeResult:
    """Retire the live decision rows of `input.supersedes` the caller may retire behind
    `new_memory_id`, the row of the decision `new_key` this call wrote, and close the
    records of the keys left with no live row; each key not superseded is answered with
    why. The retired pairs go to `follows`. A key outside the caller's read scope answers
    as one that holds no live decision."""
    keys = list(dict.fromkeys(k.strip() for k in input.supersedes))
    unknown = _UNKNOWN.format(namespace=input.namespace)
    wanted = [k for k in keys if k != new_key and is_decision_key(k)]
    rows = await _live_decisions(input, wanted)
    planned = [
        {**key_supersession.victim(r, new_memory_id), "superseded_by_key": new_key}
        for r in rows
        if _may_retire(r, input.user_id, input.session_id) and not r.get("pinned")
    ]
    retired, held, outranked = await _retire(input, planned, follows)
    superseded: list[str] = []
    skipped: list[SupersedeSkipped] = []
    for key in keys:
        at = [r for r in rows if r["memory_key"] == key]
        mine = [r for r in at if _may_retire(r, input.user_id, input.session_id)]
        ids = {str(r["memory_id"]) for r in mine}
        if key == new_key:
            skipped.append(SupersedeSkipped(key=key, reason="same_key", message=_SAME))
        elif any(r.get("pinned") for r in mine) or ids & held:
            skipped.append(_not_permitted(key, _PINNED_OR_LOCKED))
        elif ids & outranked:
            skipped.append(_not_permitted(key, _OUTRANKED))
        elif len(mine) < len(at):
            skipped.append(_not_permitted(key, _OTHERS))
        elif not ids & retired:  # nothing live, or every row retired since the read
            skipped.append(SupersedeSkipped(key=key, reason="unknown", message=unknown))
        else:
            superseded.append(key)
    if superseded:
        await tombstone_kind_records(
            input.org,
            input.namespace,
            superseded,
            schema=SCHEMA_NAME,
            version=next_version(),
            status="superseded",
        )
    return SupersedeResult(superseded, skipped)


def _not_permitted(key: str, message: str) -> SupersedeSkipped:
    return SupersedeSkipped(key=key, reason="not_permitted", message=message)


async def _live_decisions(input: DecisionRecordInput, keys: list[str]) -> list[dict[str, Any]]:
    """The live decision rows of `keys` inside the caller's read scope; none when that
    scope does not resolve."""
    if not keys:
        return []
    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return []
    rows = await key_supersession.live_rows(
        input.org, input.namespace, keys, ch=get_client(), scope=scope
    )
    return [r for r in rows if r["memory_type"] == "decision"]


async def _retire(
    input: DecisionRecordInput, planned: list[dict[str, Any]], follows: list[Follow]
) -> tuple[set[str], set[str], set[str]]:
    """Retire `planned` as same-key supersession does: the ids retired, those left live
    as pinned or locked, and those left live as outranking their successor (both rows
    flagged for review)."""
    if not planned:
        return set(), set(), set()
    org, ns, ch = input.org, input.namespace, get_client()
    tracker = _Tracker(await row_standing.behind(org, ns, planned, ch=ch))
    intent = await owe_retirements(
        org=org, namespace=ns, victims=planned, reason=DECISION_SUPERSEDES, agent=input.agent
    )
    try:
        # Read-your-writes: a lagging replica's row would be rebuilt over a revision.
        await memory_repo.supersede_duplicates(
            org,
            planned,
            namespace=ns,
            ch=ch,
            skip=tracker.skip,
            strong=True,
            on_written=tracker.written,
            on_unconfirmed=tracker.unconfirmed,
        )
    finally:
        # What reached loom.memory is recorded even when the embeddings mirror failed.
        await settle_retirements(
            org=org,
            namespace=ns,
            retired=tracker.retired(planned),
            reason=DECISION_SUPERSEDES,
            follows=follows,
            agent=input.agent,
            intent=intent,
        )
        await refuse_outranked(
            org=org,
            namespace=ns,
            kept=kept_entries(tracker.outranked, planned),
            path=DECISION_SUPERSEDES,
        )
    retired = {str(v["memory_id"]) for v in tracker.retired(planned)}
    return retired, tracker.held, {str(r.memory_id) for r in tracker.outranked}

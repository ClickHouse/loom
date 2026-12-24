"""`knowledge.source.worker.put_identities`: one page of a claimed identity turn, which
sends a source's users and groups. The turn is proved as a document turn's put is
(`source_worker_turns.current`), only by an identity claim. The page's users and groups
are written before the namespace's sources lease is taken; a mirrored source's first
page with groups makes its namespace's mirror if it has none, as a document turn's
first upload with a list does. The last page counts the readers past the per-reader cap
into the source's over-cap row, after a whole turn retired the groups it did not send,
while the turn still holds the source's turn lease; the state write alone runs under the
sources lease, with the turn proved again."""

from __future__ import annotations

import dataclasses
import logging
import math
from datetime import datetime
from typing import Any

from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.core.shielded import shielded
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerPutIdentitiesInput,
    KnowledgeSourceWorkerPutIdentitiesOutput,
)
from server.knowledge.app import identity_stream, mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_worker_turns import IDENTITIES, Turn, current
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_bound_s
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store import sources as store
from server.observability import metrics
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

_ERRORS = frozenset({*schedule.ERROR_CODES, schedule.NO_IDENTITY_READER})


def _check(input: KnowledgeSourceWorkerPutIdentitiesInput) -> None:
    if input.error and input.error not in _ERRORS:
        raise ValidationError(f"error: empty or one of {', '.join(sorted(_ERRORS))}")
    if (input.error or input.complete) and not input.done:
        raise ValidationError("error and complete are sent with done")
    if input.error and input.complete:
        raise ValidationError("a turn that ended on an error is not complete")


def _millis(at: datetime) -> datetime:
    """`at` as the membership rows store it, so a later comparison sees the same time."""
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def _next_due(turn: Turn, detail: dict[str, Any], now: datetime) -> int:
    """Seconds until the source's next turn of either kind may start."""
    at = schedule.identities_due_at(
        schedule.identity_state(detail), bound_s=assigned_bound_s(turn.config), now=now
    )
    identities = max(0, math.ceil((at - now).total_seconds()))
    return min(turn.documents_due_s(detail, now), identities)


async def _with_mirror(turn: Turn) -> Turn:
    """`turn` with its source's mirror, made now under the turn proved again when its
    namespace has none: a mirrored source's groups are stored there."""
    src = turn.src
    if src.access != MIRRORED_ACCESS or turn.home:
        return turn
    mirror = await mirrors.ensure_mirror(src.org, src.namespace, still_current=turn.still_current)
    return turn._replace(src=dataclasses.replace(src, mirror=mirror), home=mirror)


async def handle_knowledge_source_worker_put_identities(
    input: KnowledgeSourceWorkerPutIdentitiesInput,
) -> KnowledgeSourceWorkerPutIdentitiesOutput:
    _check(input)
    name = domain.normalize_name(input.name)
    turn = await current(
        input.org, input.namespace, name, input.claim, kind=IDENTITIES, ended_ok=True
    )
    if turn.claimed_at is None:
        # The turn's last page landed: this is its retry.
        return KnowledgeSourceWorkerPutIdentitiesOutput(
            next_due_s=_next_due(turn, turn.detail, utc_now())
        )
    budget = turn.budget()
    await budget.observe(input.rate_limit_answers)
    share = None if input.budget_want_rps is None else await budget.lease(input.budget_want_rps)
    turn_id = turn.state_id
    state = schedule.identity_state(turn.detail)
    same = state.turn == turn_id
    if same and input.seq <= state.seq:
        # A page that landed writes nothing again.
        return KnowledgeSourceWorkerPutIdentitiesOutput(budget=share)
    claimed_at = _millis(turn.claimed_at)
    written = identity_stream.Written()
    set_query_tag("knowledge.identity.users")
    await identity_stream.write_users(turn.src, input.users, written)
    set_query_tag("knowledge.identity.groups")
    if input.groups:
        turn = await _with_mirror(turn)
    fit = await identity_stream.write_groups(
        turn.src,
        input.groups,
        claimed_at,
        written,
        room=identity_stream.IDENTITY_GROUPS_PER_SOURCE - (state.groups if same else 0),
    )
    # `_check` admits `complete` only with `done` and without an `error`.
    whole = input.complete and fit and not (same and state.overflow)
    if input.done and identity_stream.mirrored(turn.src):
        note_budget_shape("last")
        await turn.still_current()
        if whole:
            written.groups_retired = await identity_stream.retire_groups(
                turn.src, before=claimed_at
            )
        counted = await identity_stream.write_cap(
            turn.src,
            read_at=claimed_at,
            cap=int(settings.knowledge_identity_max_groups_per_reader),
        )
        whole = whole and counted
    async with source_ops.sources_lease(input.org, input.namespace):
        turn = await current(input.org, input.namespace, name, input.claim, kind=IDENTITIES)
        now = utc_now()
        after = schedule.identities_put(
            turn.detail,
            turn=turn_id,
            seq=input.seq,
            done=input.done,
            users=len(input.users),
            groups=len(input.groups),
            users_status=written.users_status,
            overflow=not fit,
        )
        if input.done:
            after = schedule.identities_ended(
                after,
                claimed_at=claimed_at,
                complete=whole,
                error=input.error,
                interval=turn.interval,
                bound_s=assigned_bound_s(turn.config),
                now=now,
            )
        await store.write_state(
            turn.src.org,
            turn.src.namespace,
            turn.src.name,
            source_id=turn.src.source_id,
            state_value=turn.stored.get("state_value", ""),
            detail=after,
        )
    out = KnowledgeSourceWorkerPutIdentitiesOutput(**dataclasses.asdict(written), budget=share)
    if input.done:
        await _ended(turn, after)
        out.next_due_s = _next_due(turn, after, now)
    return out


async def _ended(turn: Turn, after: dict[str, Any]) -> None:
    """Give the turn's lease and budget share back, and count how it ended."""
    src = turn.src
    await shielded(turn.release(), name="knowledge.source.worker.put_identities.release")
    await shielded(turn.budget().end(), name="knowledge.source.worker.put_identities.budget")
    ended = schedule.identity_state(after)
    metrics.record_identity_turn(ended.status)
    log.info(
        "knowledge.identity: turn ended org=%s namespace=%s source=%s status=%s users=%d groups=%d",
        src.org,
        src.namespace,
        src.source_id,
        ended.status,
        ended.users,
        ended.groups,
    )


__all__ = ["handle_knowledge_source_worker_put_identities"]

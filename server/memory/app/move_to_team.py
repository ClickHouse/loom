"""memory.move_to_team: a person's private note becomes a memory of the team it is about.

The team's row and the note's tombstone go in one insert over the heads they were built from,
so a refusal at any step leaves both namespaces as they were, and of two moves one lands. The
call's own rows are filed in the person's namespace (`request_work.file_in`): the team learns
of a note once it has it."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid5

import server.memory.store as memory_repo
from server.auth.authz import Role, check_authorized
from server.auth.context import current_auth
from server.auth.single_user import acting_subject
from server.core import governance_journal, pg, request_work
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.core.errors import KeyTakenError, NotFoundError
from server.core.naming import SENTINEL
from server.memory.api.models_private import MemoryMoveToTeamInput, MemoryMoveToTeamOutput
from server.memory.app import after_write, private_notes, webhooks
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.conflicts import same_key_mark, start_write_config
from server.memory.app.copy_ops import copied_memory_row, search_document
from server.memory.app.embed_queue import queue_written
from server.memory.app.handlers import _retire_derived, note_webhook_shape
from server.memory.app.private_notes import MOVE_TO_TEAM as OP
from server.memory.app.private_notes import PrivateReach
from server.memory.app.update import land_verdict, refuse_blacklisted, row_verdict, status_columns
from server.memory.domain import fact_scope, lock, memory_stage
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.domain.webhook_events import EventType, memory_change
from server.memory.store.conflict_candidates import pinned_key_holders
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import (
    ATTESTATION_RESETS,
    Identity,
    MemoryRow,
    identity_key,
    next_version,
    version_over,
    written_now,
)
from server.observability import audit

log = logging.getLogger(__name__)

# The `expire_reason` of a note retired behind the team's memory, its `duplicate_of`.
MOVED: Final = "moved_to_team"
# The note's author and dates, which a copy into another namespace does not carry.
_KEPT: Final = (
    "actor",
    "source_class",
    "created_at",
    "updated_at",
    "last_reinforced_at",
    "expires_at",
    "valid_to",
)


async def handle_move_to_team(input: MemoryMoveToTeamInput) -> MemoryMoveToTeamOutput:
    to = await private_notes.reach(input.org, input.namespace)
    request_work.file_in(input.org, to.home if to else SENTINEL)
    if to is None:
        raise _missing(input.memory_key)
    await check_authorized(current_auth(), Role.WRITER, to.org, to.home)
    note = await _note(to, input.memory_key)
    if note is None:
        return await _moved_before(to, input.memory_key)
    lock.assert_unlocked(note, "delete", op=OP)
    row = _team_row(note, to, input.new_key or note.memory_key)
    if held := await _team_holds(row, note):
        return await _retire(note, held)
    return await _move(note, row)


def _missing(memory_key: str) -> NotFoundError:
    return NotFoundError(f"No private note under {memory_key!r}.")


async def _note(to: PrivateReach, memory_key: str) -> MemoryRow | None:
    """The live note under the key: one rejected, superseded or waiting for a review is
    served nowhere, so it is no text to give the team."""
    found = await private_notes.heads(to.org, to.home, [memory_key], team=to.team)
    ids = [str(r["memory_id"]) for r in found[:1]]
    rows = await memory_repo.heads_by_ids_for_write(to.org, to.home, ids, strong=True)
    return next((r for r in rows.values() if r.status in LIVE_STATUSES), None)


async def _moved_before(to: PrivateReach, memory_key: str) -> MemoryMoveToTeamOutput:
    """The answer of a move sent again: the team's live memory a retired note names."""
    dead = await private_notes.heads(to.org, to.home, [memory_key], team=to.team, dead=True)
    ids = [str(r["duplicate_of"]) for r in dead if r["expire_reason"] == MOVED]
    rows = await memory_repo.heads_by_ids_for_write(to.org, to.team, ids, strong=True)
    held = next((rows[i] for i in ids if i in rows), None)
    if held is None:
        raise _missing(memory_key)
    return _already_there(held)


def _already_there(held: MemoryRow) -> MemoryMoveToTeamOutput:
    return MemoryMoveToTeamOutput(
        moved=True, already_there=True, version=held.version, memory_key=held.memory_key
    )


def _team_row(note: MemoryRow, to: PrivateReach, memory_key: str) -> dict[str, Any]:
    """The team's memory: a copy with the note's author and dates, without its pin and
    attestation, which were given in private. Its id follows from the note's, so a move sent
    twice writes one memory."""
    copy = copied_memory_row(
        note,
        org=to.org,
        namespace=to.team,
        agent=note.agent,
        memory_key=memory_key,
        memory_id=str(uuid5(UUID(str(note.memory_id)), to.team)),
        version=next_version(),
        value=json.dumps(note.value),
        from_memory_id=None,
        from_namespace="",
        actor=note.actor,
    )
    return copy | {c: getattr(note, c) for c in _KEPT} | ATTESTATION_RESETS


async def _team_holds(row: dict[str, Any], note: MemoryRow) -> MemoryRow | None:
    """The team's memory that holds the note's text under the key of `row`, or a pinned one
    of any session that holds the key, and is served in every repository the note is for
    (`fact_scope.covers_repositories`). Any other memory there refuses the move with both."""
    org, team, key = row["org"], row["namespace"], row["memory_key"]
    scope_id = fact_scope.scope_id(row["tags"], row["session_id"])
    writer = Identity(**{field: row[field] for field in Identity.model_fields})
    pinned = await pinned_key_holders(get_client(), writer, [key], [scope_id])
    ids = [str(r["memory_id"]) for r in await private_notes.heads(org, team, [key])]
    ids += [h.memory_id for h in pinned.values()]
    if not ids:
        return None
    # As the caller reads them: a memory their reads leave out is named by nothing.
    shown = await memory_repo.heads_by_ids(org, team, ids, strong=True)
    rows = [shown[i] for i in ids if i in shown]
    for held in rows:
        if held.content_sha256 == note.content_sha256 and fact_scope.covers_repositories(
            held.tags, row["tags"]
        ):
            return held
    taken = rows[0] if rows else None
    raise KeyTakenError(
        f"{team} already holds {key!r} with another text or for another repository, so nothing "
        "moved. Send `new_key` to move the note under another key, or change the team's memory.",
        private={"key": note.memory_key, "value": note.value},
        team={
            "key": key,
            "value": taken.value if taken and taken.sensitivity != "high" else None,
            "memory_id": str(taken.memory_id) if taken else "",
        },
    )


async def _retire(note: MemoryRow, held: MemoryRow) -> MemoryMoveToTeamOutput:
    """The note retired behind `held`, the team's memory that says the same."""
    tombstone = _tombstone(note, str(held.memory_id))
    with governance_journal.not_journalled(OP):
        await memory_repo.insert_versions_over_heads(
            [tombstone], [note], ch=get_client(), exact=True
        )
        await _announce(note, tombstone)
        await _retire_derived(note, version=tombstone["version"], op=OP)
    return _already_there(held)


def _tombstone(note: MemoryRow, team_id: str) -> dict[str, Any]:
    return memory_repo.build_memory_version_row(
        note,
        version=version_over(note),
        updated_at=written_now(),
        tombstoned_at=datetime.now(UTC),
        source_trace="",
        expires_at=None,
        expire_reason=MOVED,
        duplicate_of=team_id,
    )


async def _move(note: MemoryRow, row: dict[str, Any]) -> MemoryMoveToTeamOutput:
    """Write the team's `row` and retire the note. The row is judged as a memory.set of its
    text would be: the team's blacklist, its conflict check, and its review rule at the
    commit."""
    ch = get_client()
    org, team = row["org"], row["namespace"]
    policy = await refuse_blacklisted(org, team, row["value"])
    verdict, document = await _judged(row, note)
    if verdict is not None and verdict.verdict == "merge":
        peer = str(verdict.existing_memory_id)
        rows = await memory_repo.heads_by_ids_for_write(org, team, [peer], strong=True)
        if peer not in rows:
            raise AdmissionContendedError("the team's memory of this text just changed")
        return await _retire(note, rows[peer])
    key = identity_key(row)
    heads = await memory_repo.memory_rows_by_identity_keys(
        [key], ch=ch, sequential=True, include_tombstoned=True
    )
    if head := heads.get(key):  # a deleted or expired memory of that key
        row["version"] = version_over(head, row["version"])
    documents = [document | {"version": row["version"]}] if document else []
    tombstone = _tombstone(note, row["memory_id"])
    with governance_journal.not_journalled(OP):
        await memory_repo.insert_versions_over_heads(
            [row, tombstone],
            [head, note],
            ch=ch,
            exact=True,
            policy=policy,
            documented=[bool(documents), False],
            documents=documents,
        )
        await _announce(note, tombstone, row)
        await _index(row, documents, ch=ch)
        follows: list[Follow] = []
        await land_verdict(row, verdict, ch, follows)
        follow_beside_response(org=org, namespace=team, pairs=follows, op=OP, agent=row["agent"])
        await _retire_derived(note, version=tombstone["version"], op=OP)
    await audit.emit(
        event_type=OP,
        org=org,
        namespace=team,
        actor=acting_subject(),
        subject={"memory_key": row["memory_key"], "memory_type": row["memory_type"]},
        request_id=row["memory_id"],
    )
    return MemoryMoveToTeamOutput(moved=True, version=row["version"], memory_key=row["memory_key"])


async def _judged(row: dict[str, Any], note: MemoryRow) -> tuple[Any, dict[str, Any] | None]:
    """The conflict check's verdict on `row`, whose status columns it sets, and the row's
    search document with what the check leaves to the conflict resolver. None and None for a
    row no search serves, which no check judges."""
    document = await search_document(row, note.value)
    if document is None:
        return None, None
    org, team, memory_type = row["org"], row["namespace"], row["memory_type"]
    config = start_write_config(org, team, memory_type, row["memory_key"])
    verdict = await row_verdict(
        row,
        serialized_value=row["value"],
        tags=row["tags"],
        embedding=document["embedding"],
        cfg_task=config,
        op=OP,
        undecided=memory_stage.row_stage(row) == "undecided",
    )
    verdict = memory_stage.undisputed(
        verdict, memory_type, row["tags"], source_trace=row["source_trace"]
    )
    mark = await same_key_mark(
        verdict, org=org, namespace=team, memory_row=row, policy=(await config).policy
    )
    row |= status_columns(verdict)[1]
    return verdict, document | {"status": row["status"], "conflict_checked_at": mark}


async def _announce(note: MemoryRow, tombstone: dict[str, Any], *written: dict[str, Any]) -> None:
    """Tell each namespace's webhooks what it holds now, once the rows are in."""
    retired = memory_change(note, tombstone["version"])
    changes: list[tuple[EventType, Mapping[str, Any]]] = [("memory.written", r) for r in written]
    changes.append(("memory.tombstoned", retired))
    if await webhooks.announce(changes):
        note_webhook_shape()


async def _index(row: dict[str, Any], documents: list[dict[str, Any]], *, ch: Any) -> None:
    """The search document of the team's memory, which under the Postgres authority its
    commit holds. A failed write leaves it to the embedding worker."""
    if pg.enabled() or not documents:
        return
    try:
        await memory_repo.insert_embedding_rows(documents, ch=ch)
        after_write.index_late_rows(documents, ch=ch)
    except Exception as e:  # noqa: BLE001 — the note has moved; the worker embeds the row
        log.warning("search document of a moved note not written: %s", error_summary(e))
        await queue_written([row], ch=ch)

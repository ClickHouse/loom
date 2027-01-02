"""memory.move_to_team: a person's private note becomes a memory of the team it is about.

The team's row and the note's tombstone go in one insert over the heads they were built from,
so a refusal at any step leaves both namespaces as they were, and of two moves one lands. The
call's own rows are filed in the person's namespace (`request_work.file_in`): the team learns
of a note once it has it."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Final
from uuid import UUID, uuid5

import server.memory.store as memory_repo
from server.auth.authz import Role, check_authorized
from server.auth.context import current_auth
from server.auth.single_user import acting_subject
from server.core import governance_journal, label_scope, naming, pg, request_work
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.core.errors import KeyTakenError, NotFoundError
from server.core.naming import SENTINEL
from server.memory.api.models_private import MemoryMoveToTeamInput, MemoryMoveToTeamOutput
from server.memory.app import after_write, pin_guard, private_notes, set_chunks, webhooks
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.conflicts import resolver_mark, start_write_config
from server.memory.app.copy_ops import copied_memory_row, search_document
from server.memory.app.embed_queue import queue_written
from server.memory.app.handlers import _retire_derived, note_webhook_shape
from server.memory.app.key_supersession import supersede_same_key_rows
from server.memory.app.private_notes import MOVE_TO_TEAM as OP
from server.memory.app.private_notes import PrivateReach
from server.memory.app.update import land_verdict, refuse_blacklisted, row_verdict, status_columns
from server.memory.domain import fact_scope, lock, memory_stage
from server.memory.domain.conflicts import ConflictResult, WriteConfig, canonical, conflict_date
from server.memory.domain.expire_reasons import MOVED_TO_TEAM
from server.memory.domain.labels import refuse_labelled_copy
from server.memory.domain.temporal_sql import LIVE_STATUSES, SERVED_STATUSES, VALUE_STATUSES
from server.memory.domain.webhook_events import EventType, memory_change
from server.memory.store.conflict_candidates import pinned_key_holders
from server.memory.store.lifecycle import finish_followups
from server.memory.store.rows import (
    ATTESTATION_RESETS,
    Identity,
    MemoryRow,
    identity_key,
    next_version,
    served_now,
    version_over,
    written_now,
)
from server.observability import audit

log = logging.getLogger(__name__)

# The note's author and dates, which a copy into another namespace does not carry, and its
# own expiry, whatever its action: a copy carries only an expiry that anonymizes its source.
_KEPT: Final = (
    "actor",
    "source_class",
    "created_at",
    "updated_at",
    "last_reinforced_at",
    "expires_at",
    "on_expire",
    "expire_reason",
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
        await _refuse_labelled_note(to, input.memory_key)
        return await _moved_before(to, input.memory_key)
    # The team's row would keep the note's label columns: the team's reads check no label
    # set, and test a removal only against the team's summary, which lists none of the
    # note's; a removal of the team itself would stop the team's snapshot and export.
    refuse_labelled_copy(note, OP, into=to.team)
    lock.assert_unlocked(note, "delete", op=OP)
    row = _team_row(note, to, input.new_key or note.memory_key)
    # Read before the team's memories of the key, so one written since refuses the insert.
    key = identity_key(row)
    heads = await memory_repo.memory_rows_by_identity_keys(
        [key], ch=get_client(), sequential=True, include_tombstoned=True
    )
    if held := await _team_holds(row, note):
        return await _retire(note, held)
    return await _move(note, row, heads.get(key))


def _missing(memory_key: str) -> NotFoundError:
    return NotFoundError(f"No private note under {memory_key!r}.")


async def _note(to: PrivateReach, memory_key: str) -> MemoryRow | None:
    """The newest note served under the key. One rejected, superseded, ended or waiting for a
    review is no text to give the team, nor is the redirect a rename leaves, which holds the
    text the note had then."""
    found = await private_notes.heads(to.org, to.home, [memory_key], team=to.team)
    return await _first_served(to.org, to.home, [str(r["memory_id"]) for r in found])


async def _refuse_labelled_note(to: PrivateReach, memory_key: str) -> None:
    """Refuse the move of a note stored in the home's derived shadow that the caller is
    served: a labelled note of the caller's own, which would otherwise answer as missing.
    One the caller is not served answers as missing, as its read does."""
    shadow = naming.shadow_of(to.home)
    found = await private_notes.heads(to.org, shadow, [memory_key], team=to.team)
    note = await _first_served(to.org, shadow, [str(r["memory_id"]) for r in found])
    if note is not None and label_scope.admits(note, await label_scope.scope(to.org, [to.home])):
        refuse_labelled_copy(note, OP, into=to.team)


async def _first_served(
    org: str, namespace: str, ids: list[str], statuses: Collection[str] = SERVED_STATUSES
) -> MemoryRow | None:
    rows = await memory_repo.heads_by_ids_for_write(org, namespace, ids, strong=True)
    return next((rows[i] for i in ids if i in rows and served_now(rows[i], statuses)), None)


async def _moved_before(to: PrivateReach, memory_key: str) -> MemoryMoveToTeamOutput:
    """The answer of a move sent again: the memory a retired note names, while the team is
    served it or it is live as a duplicate of another."""
    dead = await private_notes.heads(to.org, to.home, [memory_key], team=to.team, dead=True)
    ids = [str(r["duplicate_of"]) for r in dead if r["expire_reason"] == MOVED_TO_TEAM]
    held = await _first_served(to.org, to.team, ids, LIVE_STATUSES)
    if held is None:
        raise _missing(memory_key)
    return _already_there(held)


def _already_there(held: MemoryRow) -> MemoryMoveToTeamOutput:
    return MemoryMoveToTeamOutput(
        moved=True, already_there=True, version=held.version, memory_key=held.memory_key
    )


def _team_row(note: MemoryRow, to: PrivateReach, memory_key: str) -> dict[str, Any]:
    """The team's memory: a copy with the note's author, dates and expiry, without its pin and
    attestation, which were given in private. It applies everywhere, since a session, branch
    or person of the author's would hide it from the team. Its id follows from the note's and
    the key, so a move sent twice writes one memory, and a note moved again under another key
    is another."""
    copy = copied_memory_row(
        note,
        org=to.org,
        namespace=to.team,
        agent=note.agent,
        memory_key=memory_key,
        memory_id=str(uuid5(UUID(str(note.memory_id)), f"{to.team}:{memory_key}")),
        version=next_version(),
        value=json.dumps(note.value),
        from_memory_id=None,
        from_namespace="",
        actor=note.actor,
    )
    kept = {c: getattr(note, c) for c in _KEPT}
    # Without its lineage too: it names a session the author kept private.
    kept["tags"] = [
        t for t in fact_scope.kept_tags(copy["tags"]) if not t.startswith(fact_scope.LINEAGE_PREFIX)
    ]
    if note.expire_reason == MOVED_TO_TEAM:  # what an earlier move left on a note restored since
        kept["expire_reason"] = ""
    return copy | kept | ATTESTATION_RESETS


async def _team_holds(row: dict[str, Any], note: MemoryRow) -> MemoryRow | None:
    """The team's memory that holds the note's text under the key of `row`, or a pinned one
    of any session that holds the key, and is served now wherever `row` would be: in its
    scope (`fact_scope.scope_key`) and in every repository it is for
    (`fact_scope.covers_repositories`). Any other memory there refuses the move with both; one
    superseded or rejected holds the key no more."""
    org, team, key = row["org"], row["namespace"], row["memory_key"]
    scope_id = fact_scope.scope_id(row["tags"], row["session_id"])
    writer = Identity(**{field: row[field] for field in Identity.model_fields})
    pinned = await pinned_key_holders(
        get_client(), writer, [key], [scope_id], held_now=pin_guard.entries_held
    )
    ids = [
        str(r["memory_id"])
        for r in await private_notes.heads(org, team, [key])
        if r["status"] in VALUE_STATUSES
    ]
    ids += [h.memory_id for h in pinned.values()]
    if not ids:
        return None
    # The team's own rows as the caller reads them: a memory their reads leave out is named
    # by nothing, and neither a person's kept version nor a labelled row of the team's
    # derived shadow is the team's memory the note would be retired behind.
    shown = await memory_repo.own_heads_by_ids(org, team, ids, strong=True)
    rows = [shown[i] for i in ids if i in shown]
    for held in rows:
        if (
            served_now(held)
            and held.content_sha256 == note.content_sha256
            and held.redacted_at is None  # a redaction keeps the hash
            and fact_scope.scope_id(held.tags, held.session_id) == scope_id
            and fact_scope.covers_repositories(held.tags, row["tags"])
        ):
            return held
    taken = rows[0] if rows else None
    raise KeyTakenError(
        f"{team} already holds {key!r} with another text, for another repository, in another "
        "scope (a session, a branch, a person) or in a row no read serves (a proposal, a "
        "redirect, an ended memory), so nothing moved. Send `new_key` to move the note under "
        "another key, or change the team's memory.",
        private={"key": note.memory_key, "value": note.value},
        team={
            "key": key,
            "value": taken.value if taken and taken.sensitivity != "high" else None,
            "memory_id": str(taken.memory_id) if taken else "",
        },
    )


async def _retire(note: MemoryRow, held: MemoryRow) -> MemoryMoveToTeamOutput:
    """The note retired behind `held`, the team's memory that says the same, and only while
    that memory is as it was read."""
    tombstone = _tombstone(note, str(held.memory_id))
    await _write(
        [tombstone],
        [note],
        lambda: _clear_note(note, tombstone),
        guard_heads={identity_key(held): held},
    )
    return _already_there(held)


async def _write(
    rows: list[dict[str, Any]],
    read: list[MemoryRow | None],
    then: Callable[[], Coroutine[Any, Any, None]],
    **insert: Any,
) -> None:
    """Insert `rows` over `read`, the heads they were built from. Once they are in, `then`
    runs to its end whatever fails or is cancelled around it: a move sent again finds the
    note retired, so nothing else finishes it."""
    landed = False

    def on_commit() -> None:
        nonlocal landed
        landed = True

    with governance_journal.not_journalled("memory.move_to_team"):
        try:
            await memory_repo.insert_versions_over_heads(
                rows, read, ch=get_client(), exact=True, on_commit=on_commit, **insert
            )
        finally:
            if landed:
                await finish_followups(then(), name=f"{OP}.followups")


async def _clear_note(note: MemoryRow, tombstone: dict[str, Any], *written: dict[str, Any]) -> None:
    """What follows a retired note: the webhooks' news, and the end of its vectors and
    chunks, which a search of the home would go on finding."""
    await _announce(note, tombstone, *written)
    await _retire_derived(note, version=tombstone["version"], op=OP)


def _tombstone(note: MemoryRow, team_id: str) -> dict[str, Any]:
    return memory_repo.build_memory_version_row(
        note,
        version=version_over(note),
        updated_at=written_now(),
        tombstoned_at=datetime.now(UTC),
        source_trace="",
        expires_at=None,
        expire_reason=MOVED_TO_TEAM,
        duplicate_of=team_id,
    )


async def _move(
    note: MemoryRow, row: dict[str, Any], head: MemoryRow | None
) -> MemoryMoveToTeamOutput:
    """Write the team's `row` over `head`, a memory of its key that is served no more, and
    retire the note. The row is judged as a memory.set of its text would be: the team's
    blacklist, its conflict check, and its review rule at the commit."""
    org, team = row["org"], row["namespace"]
    if head is not None:
        row["version"] = version_over(head, row["version"])
        if head.tombstoned_at is None:  # another memory takes its place, without its lock
            hidden = await label_scope.hides(org, team, head)
            lock.assert_unlocked(head, "delete", op=OP, hidden=hidden)
    policy = await refuse_blacklisted(org, team, row["value"])
    config = start_write_config(org, team, row["memory_type"], row["memory_key"])
    verdict, document, held = await _judged(row, note, config)
    if held is not None:
        return await _retire(note, held)
    tombstone = _tombstone(note, row["memory_id"])

    async def then() -> None:
        steps: list[Awaitable[Any]] = [_clear_note(note, tombstone, row)]
        if document:  # no search returns a row without one, so it retires no other of its key
            steps.append(_publish_row(row, verdict, document, (await config).policy))
            if row["status"] != "duplicate":  # its canonical answers for it
                value = SimpleNamespace(**{**row, "value": note.value})
                steps.append(set_chunks.write_set_chunks_fail_open(value, head=row))
        try:
            await after_write.await_followups(steps)
        finally:
            await audit.emit(
                event_type=OP,
                org=org,
                namespace=team,
                actor=acting_subject(org),
                subject={"memory_key": row["memory_key"], "memory_type": row["memory_type"]},
                request_id=row["memory_id"],
            )

    await _write(
        [row, tombstone],
        [head, note],
        then,
        policy=policy,
        documented=[bool(document), False],
        documents=[document] if document else [],
    )
    return MemoryMoveToTeamOutput(moved=True, version=row["version"], memory_key=row["memory_key"])


async def _publish_row(
    row: dict[str, Any], verdict: Any, document: dict[str, Any], policy: str | None
) -> None:
    """The team's memory made findable, the peers its verdict names marked, and under
    `newest_wins` the team's older rows of its key retired, as after a memory.set."""
    ch = get_client()
    org, team, agent = row["org"], row["namespace"], row["agent"]
    await _index(row, document, ch=ch)
    follows: list[Follow] = []
    try:
        await land_verdict(row, verdict, ch, follows)
    finally:
        await supersede_same_key_rows(
            org=org,
            namespace=team,
            new_rows=[row],
            ch=ch,
            follows=follows,
            policy=policy,
            agent=agent,
        )
        follow_beside_response(org=org, namespace=team, pairs=follows, op=OP, agent=agent)


async def _judged(
    row: dict[str, Any], note: MemoryRow, config: Awaitable[WriteConfig]
) -> tuple[Any, dict[str, Any] | None, MemoryRow | None]:
    """The conflict check's verdict on `row`, whose status columns it sets, the row's search
    document with what the check leaves to the conflict resolver, and the team's memory that
    already says the same under another key. None for each of a row no search serves, which
    no check judges."""
    document = await search_document(row, note.value)
    if document is None:
        return None, None, None
    verdict = await row_verdict(
        row,
        serialized_value=row["value"],
        tags=row["tags"],
        embedding=document["embedding"],
        cfg_task=config,
        op=OP,
        undecided=memory_stage.row_stage(row) == "undecided",
        ended=False,  # `_note` finds no note past its end
        new_valid_at=conflict_date(row["valid_at"], row["valid_to"]),
    )
    if verdict.verdict == "merge":
        held = await _first_served(row["org"], row["namespace"], [str(verdict.existing_memory_id)])
        if held is not None and canonical(json.dumps(held.value)) == canonical(row["value"]):
            return verdict, None, held
        # It ended or changed since the check read it: the team is not served the text, so the
        # note's becomes its memory.
        verdict = ConflictResult(verdict="clear", peers=[])
    verdict = memory_stage.undisputed(
        verdict, row["memory_type"], row["tags"], source_trace=row["source_trace"]
    )
    row |= status_columns(verdict)[1]
    marks = {"status": row["status"], "conflict_checked_at": resolver_mark(verdict)}
    return verdict, document | marks, None


async def _announce(note: MemoryRow, tombstone: dict[str, Any], *written: dict[str, Any]) -> None:
    """Tell each namespace's webhooks what it holds now, once the rows are in."""
    retired = memory_change(note, tombstone["version"])
    changes: list[tuple[EventType, Mapping[str, Any]]] = [("memory.written", r) for r in written]
    changes.append(("memory.tombstoned", retired))
    if await webhooks.announce(changes):
        note_webhook_shape()


async def _index(row: dict[str, Any], document: dict[str, Any], *, ch: Any) -> None:
    """The search document of the team's memory, which under the Postgres authority its
    commit holds. A failed write leaves it to the embedding worker."""
    if pg.enabled():
        return
    try:
        await memory_repo.insert_embedding_rows([document], ch=ch)
        after_write.index_late_rows([document], ch=ch)
    except Exception as e:  # noqa: BLE001 — the note has moved; the worker embeds the row
        log.warning("search document of a moved note not written: %s", error_summary(e))
        await queue_written([row], ch=ch)

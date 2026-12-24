"""Holding a write instead of refusing it, under the Postgres authority.

The `memory.set` and `memory.update_by_id` ops (never an in-process caller of the write
path, which needs its commit) hold a write that failed in one of two ways: its embedder did
not answer (ProviderUnavailableError, after its retries or with this server's retries past
their share: a write calls no other model), or its admission check reached
`pg_admission_deadline_ms` (memory.set's only), its verdict still moving
(AdmissionDeadlineError) or the commits it must measure not yet in ClickHouse
(AdmissionBehindError). The write is stored in `loom.memory_held_writes` (`pg_held.hold`)
and answers `admission: "held"` with its `held_id`; reads serve what the key held before,
and `memory.held_status` answers what became of it. A write that is not held answers the
error it failed with; which writes are never held:
docs/architecture/storage-authority.md#held-writes.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import reach
from server.auth.authz import row_in_scope
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core import instances, naming, pg
from server.core.errors import PreconditionFailedError, ProviderUnavailableError
from server.core.hashing import sha256_value
from server.core.principals import USER, principal_id
from server.identity.app.namespace_autoregister import ownerless_advisory
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_crud import (
    MemoryHeldStatusInput,
    MemoryHeldStatusOutput,
    MemorySetInput,
    MemorySetOutput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
)
from server.memory.app import labels
from server.memory.app import provenance as app_provenance
from server.memory.app.pg_admission import AdmissionBehindError
from server.memory.domain.labels import LabelSet, label_json
from server.memory.store import MemoryRow, pg_held, pg_held_admission, pg_publish
from server.memory.store.pg_memory import AdmissionDeadlineError
from server.memory.store.rows import identity_key, row_field
from server.observability import invocation
from server.observability.run_context import current_ledger_run, ledger_run_for
from server.operations.base import Role
from server.settings import settings

# What a write may be held on; any other failure, another contention included, answers its
# own error. memory.update_by_id reaches no deadline: it is held on its embedder only.
HOLDABLE: tuple[type[Exception], ...] = (
    AdmissionDeadlineError,
    AdmissionBehindError,
    ProviderUnavailableError,
)


class FailedPass(NamedTuple):
    advisories: list[str]
    label: LabelSet | None
    as_of: datetime


# The failed passes of the memory.set call running (`noting`), for its hold. Not kept on the
# error: the embedder's cache raises one error to every write waiting on the same text.
_PASSES: ContextVar[list[FailedPass] | None] = ContextVar("held_passes", default=None)


@contextlib.contextmanager
def noting() -> Iterator[list[FailedPass]]:
    """The passes `note_pass` keeps for one memory.set call."""
    passes: list[FailedPass] = []
    token = _PASSES.set(passes)
    try:
        yield passes
    finally:
        _PASSES.reset(token)


def note_pass(advisories: list[str], label: LabelSet | None, as_of: datetime) -> None:
    """Keep, for the hold, what a memory.set pass that failed with an error a hold takes
    knew: the advisories its answer would have carried, the label its row would store
    (`labels.stored_label`) and `as_of`, when it judged its head's expiry live."""
    passes = _PASSES.get()
    if passes is not None:
        passes.append(FailedPass(advisories, label, as_of))


def _reaches_fewer(namespace: str, label: LabelSet | None) -> bool:
    """Whether a row of `label` reaches fewer readers than the key: it goes to the target's
    derived shadow, or it carries removals. `held_version` and `memory.held_status` would
    tell every reader of the key of it."""
    if label is None:
        return False
    return labels.store_namespace(namespace, label) != namespace or bool(label.reach_removed)


class HeldExpiry(NamedTuple):
    """What the replay of a held memory.set takes for its expiry: when it was held, which
    its TTL runs from, and the expiry it keeps of its head (`pg_held_admission`), none when
    it sends an expiry of its own."""

    held_at: datetime
    kept: Mapping[str, str] | None


def replayed_ticket(input: MemorySetInput) -> pg_held_admission.Ticket | None:
    """The held write being admitted, when `input` is the memory.set that replays it."""
    ticket = pg_held_admission.unrecorded_ticket()
    if ticket is None or ticket.operation != "memory.set" or ticket.key != identity_key(input):
        return None
    return ticket


def replays_update_of(row: MemoryRow) -> bool:
    """Whether the held write being admitted is a memory.update_by_id of `row`'s memory, so
    that the update now running is its replay."""
    ticket = pg_held_admission.unrecorded_ticket()
    return (
        ticket is not None
        and ticket.operation == "memory.update_by_id"
        and ticket.memory_id == str(row.memory_id)
    )


async def replayed_expiry(input: MemorySetInput) -> HeldExpiry | None:
    """For a memory.set that replays the held write being admitted, its `HeldExpiry`, read
    on each pass after its head: a commit that moves it since moves the head too, and the
    replay's commit, held to the head it read (`set_commit.commit_set_rows`), sends the pass
    back to read both again. None for any other write."""
    ticket = replayed_ticket(input)
    if ticket is None:
        return None
    if input.ttl_seconds is not None or input.clear_expiry:
        return HeldExpiry(ticket.held_at, None)
    return HeldExpiry(ticket.held_at, await pg_held_admission.kept_expiry_of(ticket))


def _hold_reason(error: Exception) -> str:
    return "embedder_unreachable" if isinstance(error, ProviderUnavailableError) else "deadline"


# The number of the ClickHouse migration at which a build admits the held writes and its
# commits supersede or carry them (`<number>_memory_held_admission.sql`, which has no
# statement); tests/unit/test_held_admission.py ties it to the file.
ADMISSION_MIGRATION = 457


def holding() -> bool:
    """Whether this deployment holds new writes: the Postgres authority, with both bounds
    above 0, once every live replica runs `ADMISSION_MIGRATION` (an older one's commits
    neither supersede nor carry held writes as this build's do, its memory.clear for one; an
    unread fleet holds nothing). The admission runs either way, so bounds at 0 drain the
    table."""
    return (
        pg.enabled()
        and settings.pg_held_writes_per_namespace > 0
        and settings.pg_held_writes_per_org > 0
        and instances.every_live_replica_at(ADMISSION_MIGRATION)
    )


def claims_of(auth: AuthInfo | None) -> dict[str, Any]:
    """`auth`'s claims as a hold stores them, as the token carried them: what the admission
    checks again (its grants, its revocation by token, session, subject or parent, and the
    signing key it was verified with); none with auth off. The key's identity is sealed
    under the sealing root: an HMAC key's fingerprint is a hash of the key."""
    if auth is None:
        return {}
    claims = dataclasses.asdict(auth)
    signing = claims["signing_authority"]
    claims["signing_authority"] = pg_held.sealed_signing(signing) if signing else None
    return claims


def _checkable(auth: AuthInfo | None) -> bool:
    """Whether the admission can check `auth` again as the verifier checked its token: not
    for an on-behalf call whose trusted caller is an end user, since the call keeps no
    record of the issuer that signed that token (`gateway.effective_auth` moves the caller
    to `impersonated_by`, where an end user's own token names its issuer)."""
    return auth is None or not principal_id(auth.impersonated_by, USER)


def _round_trips(input: MemorySetInput | MemoryUpdateByIdInput) -> bool:
    """False when a field holds NaN or infinity, which JSON cannot keep: the stored
    request would not be the write its hash names."""
    try:
        json.dumps(input.model_dump(), default=str, allow_nan=False)
    except ValueError:
        return False
    return True


async def has_held_write(row: Any) -> bool:
    """Under the Postgres authority, whether a write is held to the key of `row`, a memory
    row or a write's input, under its identity, named under its target: no write is held to
    a derived shadow (`hold_set`, `hold_update_by_id`)."""
    if not pg.enabled():
        return False
    org, namespace, agent, user_id, session_id, key = identity_key(row)
    scope = (org, naming.target_of(namespace), agent, user_id, session_id)
    return bool(await pg_held.held_keys(scope, [key]))


async def refuse_condition_over_held(row: Any) -> None:
    """A write conditioned on the hash of the head at `row`'s key (that head, or a
    memory.set's input) answers 409 while a write is held to that key under `row`'s
    identity (`has_held_write`): committed first, the held write could fail the condition,
    which cannot be judged before its verdict. So does a caller's write that sends a value
    to the derived shadow, `row` being the row it stores there, the shadow head it revises
    or a memory.set's input: in the target its commit would supersede the writes held to the
    key, but in the shadow it supersedes none, and the held write, sent before it, would
    commit over it once admitted."""
    if await has_held_write(row):
        raise held_write_refusal(row)


def held_write_refusal(row: Any) -> PreconditionFailedError:
    """The 409 `held_write` of a write to `row`'s key while a write is held to it."""
    return PreconditionFailedError(
        f"a write held to key {row_field(row, 'memory_key')!r} for user_id "
        f"{row_field(row, 'user_id')!r} waits for its admission: send this write again "
        "once memory.get of that key as that user answers no held_version",
        reason="held_write",
    )


async def hold_set(
    input: MemorySetInput, error: Exception, passes: list[FailedPass]
) -> MemorySetOutput:
    """Hold `input`, a memory.set that failed with `error` after `passes` (`noting`), or
    raise `error` when it cannot be held
    (docs/architecture/storage-authority.md#held-writes). Text an erasure refused raises
    that refusal instead (`pg_held.hold`)."""
    passed = passes[-1] if passes else None  # None: it failed before it read its key
    if (
        not holding()
        or passed is None
        or reach.narrowed()
        or input.private
        or _reaches_fewer(input.namespace, passed.label)
        or input.dry_run
        or input.if_match_sha256
        or input.pinned
        or pg_publish.committed_in_watch()
        or not _round_trips(input)
        or not _checkable(current_auth())
    ):
        raise error
    sha = sha256_value(input.value)
    # As a committed answer carries them (`note_pass`); stored with the answer, so a retry
    # replays them.
    advisories = passed.advisories
    if ownerless := ownerless_advisory(input.org, input.namespace):
        advisories = [*advisories, ownerless]
    answer = MemorySetOutput(
        version=0,
        namespace=input.namespace,
        memory_key=input.memory_key,
        content_sha256=sha,
        admission="held",
        advisories=advisories,
    )
    if input._label is not None:  # the label the op computed before the write failed
        # A held write stores no row, so it names no namespace of a row's label.
        answer = answer.model_copy(update=labels.reply_fields(input._label, stored=False))
    write = pg_held.HeldWrite(
        key=identity_key(input),
        operation="memory.set",
        request=input.model_dump(mode="json"),
        principal=claims_of(current_auth()),
        actor=app_provenance.writer_actor(),
        source_class=app_provenance.set_source_class(input),
        content_sha256=sha,
        reason=_hold_reason(error),
        as_of=passed.as_of,
        run_id=ledger_run_for(input.run_id),
        transport=invocation.call_transport(),
        label=None if input._label is None else label_json(input._label),
    )
    held = await pg_held.hold(write, answer.model_dump(mode="json"))
    if held is None:
        raise error
    answer.held_id = held
    return answer


async def hold_update_by_id(
    input: MemoryUpdateByIdInput, head: MemoryRow, error: Exception, as_of: datetime
) -> MemoryUpdateByIdOutput:
    """Hold `input`, a memory.update_by_id of `head`, judged live at `as_of`, that failed
    with `error`, under `head`'s key, or raise `error` when it cannot be held
    (docs/architecture/storage-authority.md#held-writes). Text an erasure refused raises
    that refusal instead (`pg_held.hold`)."""
    if (
        not holding()
        or input.if_match_sha256
        or input.value is None
        or head.reach_removed  # its revision keeps them (`label_scope.carried`)
        or naming.is_shadow(head.namespace)  # its revision stays the shadow's
        or pg_publish.committed_in_watch()
        or not _round_trips(input)
        or not _checkable(current_auth())
    ):
        raise error
    sha = sha256_value(input.value)
    answer = MemoryUpdateByIdOutput(updated=False, content_sha256=sha, admission="held")
    # The reviser's actor, as a committed revision stamps it; a caller's revision keeps the
    # row's class.
    actor = app_provenance.writer_actor(fallback=head.actor)
    source_class = str(head.source_class or "")
    write = pg_held.HeldWrite(
        key=identity_key(head),
        operation="memory.update_by_id",
        request=input.model_dump(mode="json"),
        principal=claims_of(current_auth()),
        actor=actor,
        source_class=source_class,
        content_sha256=sha,
        reason=_hold_reason(error),
        over_head=(str(head.memory_id), int(head.version)),
        as_of=as_of,
        run_id=current_ledger_run(),  # the op has no `run_id` field
        transport=invocation.call_transport(),
    )
    held = await pg_held.hold(write, answer.model_dump(mode="json"))
    if held is None:
        raise error
    answer.held_id = held
    return answer


async def handle_memory_held_status(input: MemoryHeldStatusInput) -> MemoryHeldStatusOutput:
    """What became of a held write. Addressed by an org-wide id: a write outside the
    caller's namespaces or its read scope answers as one that does not exist, and the
    rules of the write's namespace judge the call, whose ledger row is filed there."""
    row = await pg_held.status(input.org, input.held_id) if pg.enabled() else None
    if row is None or not row_in_read_scope(request_scope(), row["user_id"], row["session_id"]):
        return MemoryHeldStatusOutput(found=False)
    if not await row_in_scope(input.org, row["namespace"], Role.VIEWER, files_row=True):
        return MemoryHeldStatusOutput(found=False)
    await gate_row("memory.held_status")
    revision = row["revision"] or {}
    return MemoryHeldStatusOutput(
        found=True,
        held_id=row["held_id"],
        status=row["verdict"],
        namespace=row["namespace"],
        memory_key=row["memory_key"],
        operation=row["operation"],
        content_sha256=row["content_sha256"],
        reason=row["reason"],
        held_at=row["held_at"],
        decided_at=row["verdict_at"],
        memory_id=str(revision.get("memory_id") or ""),
        version=int(revision.get("version") or 0),
        detail=row["detail"],
    )

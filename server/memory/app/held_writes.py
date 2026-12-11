"""Holding a write instead of refusing it, under the Postgres authority.

The `memory.set` and `memory.update_by_id` ops (never an in-process caller of the write
path, which needs its commit) hold a write that failed in one of two ways: its embedder
was unreachable (EmbedderUnreachableError), or its admission check kept moving past
`pg_admission_deadline_ms` (AdmissionDeadlineError, memory.set's only). The write is
stored in `loom.memory_held_writes` (`pg_held.hold`) and answers `admission: "held"`
with its `held_id`; reads serve what the key held before, and `memory.held_status`
answers what became of it. A write that is not held answers the error it failed with;
which writes are never held: docs/architecture/storage-authority.md#held-writes.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from server.auth.authz import row_in_scope
from server.auth.context import current_auth
from server.core import instances, pg
from server.core.errors import EmbedderUnreachableError
from server.core.hashing import sha256_value
from server.core.secrets_at_rest import seal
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
from server.memory.app import provenance as app_provenance
from server.memory.domain.value_shape import value_shape_advisories
from server.memory.store import MemoryRow, pg_held, pg_publish
from server.memory.store.pg_memory import AdmissionDeadlineError
from server.operations.base import Role
from server.settings import settings

# What a write may be held on; any other failure, another contention included, answers as it
# did. memory.update_by_id reaches no deadline: it is held on its embedder only.
HOLDABLE: tuple[type[Exception], ...] = (AdmissionDeadlineError, EmbedderUnreachableError)


def hold_reason(error: Exception) -> str:
    return "embedder_unreachable" if isinstance(error, EmbedderUnreachableError) else "deadline"


# The ClickHouse migration at which a build admits the held writes and its commits supersede
# or carry them (`185_memory_held_admission.sql`, which has no statement);
# tests/unit/test_held_admission.py ties it to the file.
ADMISSION_MIGRATION = 185


def holding() -> bool:
    """Whether this deployment holds new writes: the Postgres authority, with both bounds
    above 0, once every live replica runs `ADMISSION_MIGRATION` (an older one's
    memory.clear would not supersede a write held to a key with no head; an unread fleet
    holds nothing). The admission runs either way, so bounds at 0 drain the table."""
    return (
        pg.enabled()
        and settings.pg_held_writes_per_namespace > 0
        and settings.pg_held_writes_per_org > 0
        and instances.every_live_replica_at(ADMISSION_MIGRATION)
    )


def _token_id() -> str:
    """The id of the caller's token, '' for none."""

    auth = current_auth()
    return auth.token_id if auth is not None else ""


def _principal() -> dict[str, Any]:
    """The writer's claims, as the token carried them: what the admission checks again
    (its grants, its revocation by token, session, subject or parent, and the signing key
    it was verified with). The key's identity is sealed under the root secret: an HMAC
    key's fingerprint is a hash of the key."""
    return claims_of(current_auth())


def claims_of(auth: Any) -> dict[str, Any]:
    """`auth`'s claims as a hold stores them, the signing key's identity sealed; none
    with auth off."""
    if auth is None:
        return {}
    claims = dataclasses.asdict(auth)
    signing = claims["signing_authority"]
    claims["signing_authority"] = (
        seal(pg_held.SIGNING_PURPOSE, json.dumps(signing)) if signing else None
    )
    return claims


def _round_trips(input: MemorySetInput | MemoryUpdateByIdInput) -> bool:
    """Whether the held request keeps `input` as sent: JSON has no NaN or infinity, in the
    value or any other field, so the held request would not be the write its hash names
    (and Postgres refuses it)."""
    try:
        json.dumps(input.model_dump(), default=str, allow_nan=False)
    except ValueError:
        return False
    return True


async def hold_set(input: MemorySetInput, error: Exception) -> MemorySetOutput:
    """Hold `input`, a memory.set that failed with `error`, or raise `error` when it
    cannot be held: one whose op committed a revision before the failure is not. Text an
    erasure refused raises that refusal instead (`pg_held.hold`)."""
    if (
        not holding()
        or input.dry_run
        or input.if_match_sha256
        or pg_publish.committed()
        or not _round_trips(input)
    ):
        raise error
    sha = sha256_value(input.value)
    answer = MemorySetOutput(
        version=0,
        namespace=input.namespace,
        memory_key=input.memory_key,
        content_sha256=sha,
        admission="held",
        # In the answer the hold stores, so a retry replays them.
        advisories=value_shape_advisories(input.value, input.memory_type),
    )
    write = pg_held.HeldWrite(
        key=(
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
        ),
        operation="memory.set",
        request=input.model_dump(mode="json"),
        principal=_principal(),
        token_id=_token_id(),
        actor=app_provenance.writer_actor(),
        source_class=app_provenance.set_source_class(input),
        content_sha256=sha,
        reason=hold_reason(error),
    )
    held = await pg_held.hold(write, answer.model_dump(mode="json"))
    if held is None:
        raise error
    answer.held_id = held
    return answer


async def hold_update_by_id(
    input: MemoryUpdateByIdInput, head: MemoryRow, error: Exception
) -> MemoryUpdateByIdOutput:
    """Hold `input`, a memory.update_by_id of `head` that failed with `error`, under
    `head`'s key, or raise `error` when it cannot be held. A conditional update is not
    held, as a conditional memory.set is not: its condition is about the head now; nor is
    one that sends no value, whose text the hold's refusal check would not see. Text an
    erasure refused raises that refusal instead (`pg_held.hold`)."""
    if (
        not holding()
        or input.if_match_sha256
        or input.value is None
        or pg_publish.committed()
        or not _round_trips(input)
    ):
        raise error
    sha = sha256_value(input.value)
    answer = MemoryUpdateByIdOutput(updated=False, content_sha256=sha, admission="held")
    # The reviser's actor, as a committed revision stamps it; a caller's revision keeps the
    # row's class.
    actor = app_provenance.revision_authorship(head, pipeline=False)["actor"]
    source_class = str(head.source_class or "")
    write = pg_held.HeldWrite(
        key=(
            input.org,
            head.namespace,
            head.agent,
            head.user_id,
            head.session_id,
            head.memory_key,
        ),
        operation="memory.update_by_id",
        request=input.model_dump(mode="json"),
        principal=_principal(),
        token_id=_token_id(),
        actor=actor,
        source_class=source_class,
        content_sha256=sha,
        reason=hold_reason(error),
        over_version=int(head.version),
    )
    held = await pg_held.hold(write, answer.model_dump(mode="json"))
    if held is None:
        raise error
    answer.held_id = held
    return answer


async def handle_memory_held_status(input: MemoryHeldStatusInput) -> MemoryHeldStatusOutput:
    """What became of a held write. Addressed by an org-wide id: a write outside the
    caller's namespaces, or outside its read scope unless the caller's token wrote it,
    answers as one that does not exist."""

    row = await pg_held.status(input.org, input.held_id) if pg.enabled() else None
    if row is None:
        return MemoryHeldStatusOutput(found=False)
    if not await row_in_scope(input.org, row["namespace"], Role.VIEWER):
        return MemoryHeldStatusOutput(found=False)
    # Outside the caller's read scope only the token's own write answers (a revision of
    # another user's row it may write by id), not one of another token of its subject.
    mine = _token_id()
    in_read_scope = row_in_read_scope(request_scope(), row["user_id"], row["session_id"])
    if not in_read_scope and not (mine and row["token_id"] == mine):
        return MemoryHeldStatusOutput(found=False)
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

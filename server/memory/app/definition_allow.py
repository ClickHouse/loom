"""conflicts.resolve's decision that two definitions of one name both apply.

The decision is one row of loom.conflict_allowlist that holds the content hash each
definition served when it was made, recorded under the token's actor. No memory changes:
`memory.definitions.disputes` reads the pair as allowed while both definitions still
serve those hashes, so an edit to either reopens the dispute.
"""

from __future__ import annotations

from datetime import datetime

import server.memory.store as memory_repo
from server.auth.authz import row_in_scope
from server.core.ch import get_client
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_conflicts import ConflictsResolveInput, ConflictsResolveOutput
from server.memory.app.definition_disputes import head_claim
from server.memory.app.provenance import writer_actor
from server.memory.domain.definition_disputes import Claim, pair_of
from server.operations.base import Role

# The first build whose dispute read knows an allowed pair's hashes: the number of the
# migration that adds them (tests/unit/test_conflicts_resolve_scope.py ties it to the file).
ALLOW_MIGRATION = 140

_HASHES = ("approved_sha256", "peer_approved_sha256")


def allowed_by() -> str:
    """Who an allow is recorded under: the token's actor, never a name from the body."""
    return writer_actor()[:128]


def unused_args(input: ConflictsResolveInput, *, definitions: bool = False) -> list[str]:
    """The request fields a resolve does not use: `resolved_by` on an allow, and the two
    approved hashes unless it is an allow of two `definitions`."""
    unused = ["resolved_by"] if input.decision == "allow" and input.resolved_by else []
    return unused if definitions else unused + [f for f in _HASHES if getattr(input, f)]


async def allow_definitions(
    input: ConflictsResolveInput, peer_id: str, *, now: datetime
) -> ConflictsResolveOutput | None:
    """Record that the two rows `input.memory_id` and `peer_id` name, which no conflict
    marks, are definitions that both apply. None when the caller is no admin of the
    namespace or either row is not live in it: the caller answers as for an unknown
    memory. Any other cause refuses by name, and nothing is written."""
    # The token's own role, not the transports' admission: they also pass the agent that
    # owns the namespace (`agents.owns`), which settles conflicts and decides no dispute.
    if not await row_in_scope(input.org, input.namespace, Role.ADMIN):
        return None
    found, first = await _claim(input, input.memory_id, now)
    peer_found, second = await _claim(input, peer_id, now)
    if not (found and peer_found):
        return None
    if first is None or second is None:
        raise ValidationError(
            f"{'memory_id' if first is None else 'peer_id'} names no live namespace-wide "
            "definition: a row of type definition under a definition/ key, saved with "
            "agent, user and session '-', active, with a term and not labelled high"
        )
    if not first.names & second.names:
        raise ValidationError("the two definitions share no name: there is no dispute to allow")
    if first.text == second.text:
        raise ValidationError("the two definitions say the same: there is no dispute to allow")
    reason = input.reason.strip()[:512]
    if not reason:
        raise ValidationError("an allow of two definitions states its reason")
    if (input.approved_sha256, input.peer_approved_sha256) != (
        first.content_sha256,
        second.content_sha256,
    ):
        raise PreconditionFailedError(
            "approved_sha256 and peer_approved_sha256 are not the hashes of the two "
            "definitions as they read now; read the dispute again and decide on that text",
            current_sha256=first.content_sha256,
            peer_current_sha256=second.content_sha256,
        )
    await _require_fleet()
    by_key = {first.memory_key: first, second.memory_key: second}
    key_a, key_b = pair_of(first.memory_key, second.memory_key)
    from server.memory.store import conflicts as conflicts_repo

    await conflicts_repo.allowlist_insert(
        [
            {
                "org": input.org,
                "namespace": input.namespace,
                "memory_key_a": key_a,
                "memory_key_b": key_b,
                "allowed_at": now,
                "allowed_by": allowed_by(),
                "reason": reason,
                "tombstoned_at": None,
                "content_sha256_a": by_key[key_a].content_sha256,
                "content_sha256_b": by_key[key_b].content_sha256,
            }
        ]
    )
    return ConflictsResolveOutput(
        resolved=True,
        decision="allow",
        affected_memory_ids=[],
        resolved_at=now,
        ignored_args=unused_args(input, definitions=True),
    )


async def _claim(
    input: ConflictsResolveInput, memory_id: str, now: datetime
) -> tuple[bool, Claim | None]:
    """Whether a live row has `memory_id` in the body's namespace, and the claim it
    makes (None when it makes none). Read from the memory authority with sequential
    consistency: the hash check must not pass on a version an edit already replaced."""
    row = await memory_repo.get_by_id(
        memory_id,
        org=input.org,
        namespace=input.namespace,
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
    )
    if row is None:
        return False, None
    if (row.agent, row.user_id, row.session_id) != ("-", "-", "-"):
        return True, None
    return True, head_claim(row, now)


async def _require_fleet() -> None:
    """Refuse the record while a live replica predates the hashes: its dispute read would
    serve the pair as open, and an unread fleet refuses."""
    from server.auth.machines import fleet_at

    if not await fleet_at(get_client(), ALLOW_MIGRATION):
        raise OverloadedError(
            "not every replica reads an allowed pair of definitions; retry after the rollout",
            retry_after_s=30,
        )

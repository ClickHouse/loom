"""An administrator's review of a curator's draft: who may accept it, the hash that names
the text accepted, and the fact the acceptance writes."""

from __future__ import annotations

import json
import uuid
from typing import Any

import server.memory.store as memory_repo
from server.core.errors import (
    AuthInsufficientError,
    ChecksRequiredError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.identity.app.reviewers import NotAReviewer, reviewer_subjects
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.domain import citation_pointer
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.api.models_learnings import LearningsReviewInput
from server.memory.app.provenance import deciding_actor
from server.memory.domain import curator
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, CURATOR_DRAFT_MIGRATION
from server.memory.domain.grounding import CITED
from server.tasks.domain.session_runs import PASS_AGENT

# The `source_trace` of the fact an accepted draft becomes, before its candidate id.
TRACE = "curator:"
# The refusal codes a draft's write can meet, each raised before `memory.set` inserts a row.
_REFUSED_BEFORE_INSERT = frozenset(
    {"PRECONDITION_FAILED", "PINNED_CONFLICT", "BLACKLISTED", "LOCKED"}
)


async def fleet_ready() -> bool:
    """Whether every live replica keeps a draft from everyone but the namespace's
    administrators: it has the migration that adds the draft's evidence. A fleet that
    cannot be read is not ready (`fleet_at`)."""
    from server.auth.machines import fleet_at
    from server.core.ch import get_client

    return await fleet_at(get_client(), CURATOR_DRAFT_MIGRATION)


async def require_fleet() -> None:
    """An older build lists a draft to every reader of the namespace, so no draft is
    reviewed while one may serve."""
    if not await fleet_ready():
        raise OverloadedError(
            "not every replica keeps a curator's draft private; retry after the rollout",
            retry_after_s=30,
        )


def value(row: dict[str, Any]) -> Any:
    """The draft's text, decoded; None for a blanked draft."""
    raw = row.get("proposed_value")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def content_sha256(row: dict[str, Any]) -> str:
    """The hash `learnings.list` serves for a draft and `approved_sha256` echoes."""
    return served_content_sha256(value(row))


def pointer(row: dict[str, Any]) -> dict[str, Any] | None:
    """The draft's stored evidence pointer; None when the row holds no JSON object."""
    try:
        parsed = json.loads(row.get("evidence") or "")
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def report_of(row: dict[str, Any]) -> str:
    """The id of the problem report a curator's draft answers, as its candidate stores
    it; '' for a draft that answers a repeated question and for any other candidate. No
    report is read: the id stands when the report is closed or gone."""
    if row.get("source_kind") != CURATOR_DRAFT_KIND:
        return ""
    return curator.report_of(str(row.get("source_resource_id") or ""))


def refuse_other_decision(input: LearningsReviewInput, row: dict[str, Any]) -> None:
    """A draft is decided once: its `rejected` or `promoted` row is what keeps the
    question from being drafted again, and a promotion's fact is already served."""
    target = "promoted" if input.decision == "promote" else "rejected"
    if row["status"] not in ("pending", target):
        raise PreconditionFailedError(f"this draft is already {row['status']}")


async def require_acceptance(input: LearningsReviewInput, row: dict[str, Any]) -> None:
    """Refuse a promotion unless a person who administers the namespace accepts, under
    their own name, the text `learnings.list` served them (on a single-user server only
    this machine reaches, the one user, `reviewers.reviewer_subjects`). Writes nothing."""
    if (input.destination or "memory") != "memory":
        raise ValidationError("a curator draft is promoted only to memory")
    try:
        await reviewer_subjects(input.org, input.namespace, deciding_actor())
    except NotAReviewer as e:
        raise AuthInsufficientError("A human administrator must review the draft.") from e
    if not input.approved_sha256 or input.approved_sha256 != content_sha256(row):
        # Without the stored hash: the reviewer reads the draft again and approves the
        # text it holds, never a hash whose text they have not seen.
        raise PreconditionFailedError(
            "`approved_sha256` is not the hash of this draft; list it again and approve "
            "what it holds"
        )
    if not str((pointer(row) or {}).get("key") or ""):
        raise ValidationError("this draft cites no document, so there is nothing to accept")


def reference(namespace: str, cited: dict[str, Any]) -> dict[str, Any]:
    """The reference a fact keeps of the document its draft's pointer `cited` names: the
    pointer's fields of a reference, with the candidate's `namespace` and nothing
    missed where the pointer says neither. The pointer's `run_id` stays on the
    candidate."""
    kept = {field: cited.get(field) for field in ("kind", "key", "version", "sha256", "recheck")}
    kept["namespace"] = cited.get("namespace") or namespace
    kept["missed"] = cited.get("missed") or 0
    if cited.get("doc_sha256"):
        kept["doc_sha256"] = cited["doc_sha256"]
    return kept


def fact(org: str, namespace: str, row: dict[str, Any]) -> MemorySetInput:
    """The write that makes an accepted draft a fact: the curator's namespace-wide row
    under the draft's key, written only where no row is, graded `cited` with the
    reference to the document the draft cites. The row's `actor` is the reviewer: the
    review's token, else the single user deciding from the HTTP op transport
    (`provenance.deciding_actor`)."""
    cited = pointer(row) or {}
    write = MemorySetInput(
        org=org,
        namespace=namespace,
        agent=PASS_AGENT,
        memory_key=row["memory_key"],
        memory_type="semantic",
        value=value(row),
        source_class="derived",
        source_trace=f"{TRACE}{row['candidate_id']}",
        source_resource_id=str(cited.get("key") or ""),
        if_match_sha256="absent",
    )
    write._grounding = CITED
    write._evidence = citation_pointer.wrap([reference(namespace, cited)])
    return write


async def written(write: MemorySetInput) -> bool:
    """Whether a promotion of this draft already wrote its fact: a review that stopped
    between the write and its decision row completes on a repeat without a second
    write, which the `absent` precondition would refuse."""
    head = await memory_repo.get_by_key(
        memory_repo.Identity(org=write.org, namespace=write.namespace, agent=write.agent),
        write.memory_key,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
        include_expired=False,
    )
    return (
        head is not None
        and head.source_trace == write.source_trace
        and served_content_sha256(head.value) == served_content_sha256(write.value)
    )


def require_stored(answer: MemorySetOutput) -> None:
    """Refuse a promotion whose write stored no row under the draft's key: `memory.set`
    merges a text a row of the namespace already states and inserts nothing, so no row
    would carry the reviewer, the draft's trace or its pointer."""
    if not answer.noop:
        return
    held = f" ({answer.merged_into_key!r})" if answer.merged_into_key else ""
    raise PreconditionFailedError(
        f"a row of this namespace{held} already states this draft's text, so no fact "
        "was written; reject the draft"
    )


def outcome_known(refusal: Exception) -> bool:
    """Whether a refused promotion left no insert on its way. `memory.set` raises its
    refusal codes before its insert and checks a text against the namespace's deletions
    before each insert it sends, a required regression suite refuses at the commit
    before any insert, and `require_stored` raises after the write's answer.
    Any other failure leaves the write's outcome unknown."""
    if isinstance(refusal, PreconditionFailedError | ChecksRequiredError):
        return True
    if isinstance(refusal, ValidationError):
        return refusal.extra.get("reason") == "forgotten"
    detail = getattr(refusal, "detail", None)
    return isinstance(detail, dict) and detail.get("code") in _REFUSED_BEFORE_INSERT


def candidate_of(agent: str, source_trace: str) -> str:
    """The candidate id the row of an accepted draft names; '' for any other row, one
    whose trace a caller wrote with no id in it included."""
    if agent != PASS_AGENT or not source_trace.startswith(TRACE):
        return ""
    try:
        return str(uuid.UUID(source_trace.removeprefix(TRACE)))
    except ValueError:
        return ""

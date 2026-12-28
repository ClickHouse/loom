"""Reviews belong to a revision. The server checks the same rules for a read and a write."""

from __future__ import annotations

from dataclasses import dataclass

from server.auth.authz import CachedGate
from server.core.ch import sequential_reads
from server.identity.api.models_skills import SkillApproval
from server.identity.app import reviewers
from server.identity.domain.skill_state import Revision
from server.identity.store import skills as repo
from server.memory.domain.trust import subject_of
from server.operations.base import Role


@dataclass(frozen=True)
class Reviews:
    approvals: list[SkillApproval]
    admin: bool = False
    can_approve: bool = False
    already_approved: bool = False
    approved_by: str = ""


async def reviews_for(
    org: str, namespace: str, name: str, target: Revision, *, hides_answer: bool = True
) -> Reviews:
    """Read a writer's choices after checking the skill's reach. An administrator signs
    for the exact files at review time. Each author may then publish that draft. A role
    check that could not be verified answers no and marks the request the server's, unless
    `hides_answer` is False (`authz.CachedGate`).
    """
    with sequential_reads():
        rows = await repo.approvals(org, namespace, name, target.revision, target.content_sha256)
    approvals = [SkillApproval.model_validate(row) for row in rows]
    auth = reviewers.person()
    if not auth or not reviewers.own_call():
        return Reviews(approvals)
    gate = CachedGate(auth, org, hides_answer=hides_answer)
    if not await gate.admits(namespace, Role.WRITER):
        return Reviews(approvals)
    reviewer = await reviewers.personal_subjects(org, auth)
    contributors = target.row["contributors"]
    if not contributors:
        return Reviews(approvals)
    prior = [r for r in approvals if subject_of(r.actor).casefold() in reviewer.subjects]
    if not reviewer.independent_of(contributors):
        # Even if two aliases were joined after the review, a person cannot use
        # their own approval to publish as a writer.
        approved_by = next(
            (
                r.actor
                for r in approvals
                if r.admin and subject_of(r.actor).casefold() not in reviewer.subjects
            ),
            "",
        )
        return Reviews(approvals, approved_by=approved_by, already_approved=bool(prior))
    admin = await gate.admits(namespace, Role.ADMIN)
    already = any(r.admin or not admin for r in prior)
    # A full page of peer reviews must still allow the approval that enables
    # publication. The reader puts administrators first.
    room = len(approvals) < 100 or (admin and not any(r.admin for r in approvals))
    return Reviews(
        approvals, admin=admin, can_approve=not already and room, already_approved=already
    )

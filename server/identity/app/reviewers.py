"""Who may accept proposed content: a person who administers the namespace, acts under
their own name and wrote none of what they review.

`reviewer_subjects` refuses with a typed reason and the calling op words its own
answer, so the rule names no kind of content."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

from server.auth import aliases, context
from server.auth.authz import CachedGate
from server.core.ch import sequential_reads
from server.memory.app.provenance import writer_actor
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

# Why a caller may not review, in the order the rule tests: no principal or subject, a
# service account, an actor that is not the token's own, no admin role on the namespace.
Reason = Literal["signed_out", "service_account", "actor", "role"]


class NotAReviewer(Exception):
    """The caller may not review: `reason` is the first test of the rule it fails."""

    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason = reason


def person() -> AuthInfo | None:
    """The request's principal when it is signed in under a subject and is not a
    service account."""
    auth = context.current_auth()
    if auth is None or not auth.subject or auth.is_service_account:
        return None
    return auth


def independent(reviewers: set[str], authors: Iterable[str]) -> bool:
    """Whether the reviewer whose subjects are `reviewers` (`reviewer_subjects`) is none
    of `authors`, compared case-folded. Never for an empty `authors`: a caller that
    cannot say who wrote the content cannot show its reviewer is someone else.

    A blank author names no principal (`trust.subject_of` gives `''` for a pipeline's
    actor) and is never the reviewer, so a caller for which blank means an unknown
    author drops it or refuses first, as `memory.proposal_decide` does with
    `trust.is_valid_actor`."""
    folded = {author.casefold() for author in authors}
    return bool(folded) and folded.isdisjoint(reviewers)


async def reviewer_subjects(org: str, namespace: str, actor: str) -> set[str]:
    """The case-folded subject and aliases of the caller, who must be a person
    administering `namespace`. `actor`, the name the decision is recorded under, must be
    the token's own (`writer_actor`). Raises `NotAReviewer` with the first test failed,
    in the order of `Reason`.

    The aliases are read with sequential consistency and a failed read raises: an alias
    missing from the set would make its author look independent."""
    auth = person()
    if auth is None:
        # A principal with a subject that is no person is a service account.
        principal = context.current_auth()
        signed_in = principal is not None and bool(principal.subject)
        raise NotAReviewer("service_account" if signed_in else "signed_out")
    if actor != writer_actor():
        raise NotAReviewer("actor")
    if not await CachedGate(auth, org).admits(namespace, Role.ADMIN):
        raise NotAReviewer("role")
    with sequential_reads():
        tied = await aliases.read_aliases(org, auth.subject, None)
    return {subject.casefold() for subject in [auth.subject, *tied]}

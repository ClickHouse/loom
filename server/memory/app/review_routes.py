"""The review rule on an op the commit check does not hold: a row of the shared tier
and a guide revision are not memory rows, the settlement of a conflict keeps the text
its rows serve, and a whole-namespace restore or merge would be refused after part of
it landed or after a model call. Such an op checks the requesting writer before its
first write (`review_policy.ROUTES`, outcome `op_refusal`).

`rule_on` is the same read for a decision on content: whether a person may decide what
they wrote themselves (`server.identity.app.reviewers.reviews_own`)."""

from __future__ import annotations

from server.core.ch import get_client
from server.core.errors import AuthInsufficientError
from server.memory.app.provenance import writer_actor
from server.memory.domain import review_policy
from server.memory.store import review_gate


async def rule_on(org: str, namespace: str) -> bool:
    """Whether the namespace's review rule is on. The rule is read from a replica that
    has every change of it, never from a cache, and a namespace with no row has none; a
    read that fails refuses with 503."""
    rules = await review_gate.rule_of(get_client(), org, namespace)
    return review_policy.rule_on(rules[(org, namespace)].review)


async def refuse_non_person(
    org: str,
    namespace: str,
    *,
    text: str = review_policy.REVIEW_REQUIRED,
    writer_text: str = review_policy.MEMBER_REQUIRED,
) -> None:
    """Check operations that can serve shared content outside a memory commit."""
    actor = writer_actor()
    rules = await review_gate.rule_of(get_client(), org, namespace)
    rule = await review_gate.rule_for(org, namespace, actor, rules[(org, namespace)])
    if rule:
        message = writer_text if rule == review_policy.WRITER_PROPOSALS else text
        raise AuthInsufficientError(message, reason="review_required")

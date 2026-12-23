"""Whether the namespace's memory protection judges a write, and the read of the rule a
handler makes before its first write. The composition root supplies whether the request is
a person's own call: the store cannot read the request's token."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain import protection
from server.memory.domain.proposal_review import row_field
from server.memory.domain.protection import Action, Protection
from server.settings import settings

_own_call: Callable[[], bool] | None = None


def use_own_call(own_call: Callable[[], bool] | None) -> None:
    """Hand in the test of a person's own call (`server.wiring.wire`)."""
    global _own_call
    _own_call = own_call


def own_call() -> bool:
    """Whether the request is a person's own call (`reviewers.own_call`); False where
    nothing is wired."""
    return _own_call is not None and _own_call()


def judges() -> bool:
    """Whether the rule of a namespace judges this request's writes: not a person's own
    call, not one inside `protection.exempt`, and none on a server without sign-in, where
    no call can be told from a person's."""
    return settings.auth_actually_required() and not protection.exempt_now() and not own_call()


def holds(head: Any) -> bool:
    """Whether a write that keeps the text of `head` keeps what a person gave it too, with the
    rule on or off: a person stands behind it, and the call is not their own."""
    return judges() and protection.is_protected(head)


def asked(rows: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """The (org, namespace) pairs whose rule a commit of `rows` is judged by. Which of the
    heads are protected is known only inside the commit section, so every pair is asked."""
    if not judges():
        return set()
    return {(str(row_field(r, "org")), str(row_field(r, "namespace"))) for r in rows}


async def of(org: str, namespace: str, *, ch: _CHClient | None = None) -> Protection:
    """The protection a handler's write into the namespace is judged by, which the commit of
    the same pass takes from it (`review_gate.rule_of`). Never cached: a rule turned on holds
    for the next write. A failed read refuses with 503."""
    from server.memory.store import review_gate  # it imports this module for `asked`

    if not judges():
        return protection.NONE
    scope = (org, namespace)
    rules = await review_gate.rule_of(ch or _default_client(), org, namespace)
    return frozenset({scope}) if protection.rule_on(rules[scope].protection) else protection.NONE


async def refuse_early(heads: Iterable[Any], action: Action) -> None:
    """Refuse `action` on a protected head before the first of an operation's writes, where
    a refusal at a later one would leave the first standing. Reads no rule when nobody
    stands behind a head."""
    for head in heads:
        if (held := protection.held_by(head)) and await of(
            str(row_field(head, "org")), str(row_field(head, "namespace"))
        ):
            raise protection.refusal(head, held, action)

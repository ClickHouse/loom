"""Whether the namespace's memory protection judges a write, and the read of the rule a
handler makes before its first write. The composition root supplies whether the request is
a person's own call: the store cannot read the request's token."""

from __future__ import annotations

from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from typing import Any

from server.core.ch import current_query_tag
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain import protection
from server.memory.domain.proposal_review import row_field
from server.memory.domain.protection import Action, MemoryProtectedError, Protection
from server.memory.store import pg_memory
from server.observability import metrics
from server.settings import settings

_own_call: Callable[[], bool] | None = None
_explain: Callable[[MemoryProtectedError], Awaitable[None]] | None = None
_as_agent: ContextVar[bool] = ContextVar("memory_protection_as_agent", default=False)


def use_own_call(own_call: Callable[[], bool] | None) -> None:
    """Hand in the test of a person's own call (`server.wiring.wire`)."""
    global _own_call
    _own_call = own_call


def use_next(explain: Callable[[MemoryProtectedError], Awaitable[None]] | None) -> None:
    """Hand in what adds to a refusal the call that asks a person for the change
    (`change_requests.explain`, by `server.wiring.wire`). It never raises."""
    global _explain
    _explain = explain


def own_call() -> bool:
    """Whether the request is a person's own call (`reviewers.own_call`); False where
    nothing is wired and inside `judged_as_agent`."""
    return not _as_agent.get() and _own_call is not None and _own_call()


@contextmanager
def judged_as_agent() -> Iterator[None]:
    """The writes inside are judged as an agent's, in a person's own call too: a capture
    lands as the call that accepted it was judged (`capture_landing`)."""
    token = _as_agent.set(True)
    try:
        yield
    finally:
        _as_agent.reset(token)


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
            async with refusals():
                raise protection.refusal(head, held, action)


async def skipper(
    org: str, namespace: str, action: Action, *, ch: _CHClient | None = None
) -> Callable[[Any], bool]:
    """The test a bulk operation or a worker asks of each head before it does `action`:
    whether it leaves the row as it is, for the namespace's rule protects it. One read of
    the rule a call: a row that turns protected later is refused at its commit."""
    if not await of(org, namespace, ch=ch):
        return lambda _head: False

    def leaves(head: Any) -> bool:
        if not protection.is_protected(head):
            return False
        count_skipped(action)
        return True

    return leaves


async def rejudged[T](write: Callable[[], Awaitable[T]]) -> T:
    """`write`, one batch of an operation over many memories: it reads its heads and the rule,
    leaves the rows the rule protects and commits the rest whole. A commit refused for a row
    protected since runs it again, which leaves that row too, at most
    LOOM_PG_ADMISSION_ROUNDS times in all; past them, 503 ADMISSION_CONTENDED."""
    for _ in range(settings.pg_admission_rounds):
        with suppress(MemoryProtectedError), protection.unanswered():
            return await write()
    raise pg_memory.AdmissionContendedError("memories of the batch kept turning protected")


def count_skipped(action: Action, n: int = 1) -> None:
    """Count `n` protected rows a bulk operation or a worker left."""
    metrics.record_memory_protected(op=_op(), action=action, outcome="skipped", n=n)


@asynccontextmanager
async def refusals() -> AsyncIterator[None]:
    """Count a refusal of the protection that leaves the block, and add to it what its
    caller may send instead. It goes around the fences and the transaction: that addition
    reads the store."""
    try:
        yield
    except MemoryProtectedError as e:
        metrics.record_memory_protected(
            op=_op(), action=str(e.extra["refused_action"]), outcome="refused"
        )
        if _explain is not None:
            await _explain(e)
        raise


def _op() -> str:
    """The op or the worker that writes, as the query log names it."""
    return current_query_tag().split(" ", 1)[0]

"""The one admission of a memory write, called by the commit function of each storage
authority, so both run the same checks in the same order."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.core.hashing import sha256_value
from server.memory.domain import protection as memory_protection
from server.memory.domain import review_policy, suite_gate
from server.memory.domain.proposal_review import (
    enforce_review,
    other_name,
    row_field,
    row_identity,
    served_sha256,
)
from server.memory.domain.protection import Protection, enforce_protection, person_verified
from server.memory.domain.review_policy import Rules, enforce_policy
from server.memory.domain.suite_gate import SuiteAnswer


def other_names(
    rows: Sequence[Mapping[str, Any]], rules: Rules, protection: Protection, suite: SuiteAnswer
) -> list[tuple[str, str, str, str, str, str]]:
    """The identity keys whose heads `admit` compares `rows` with beside their own: the same
    keys under their other name, a target's or its derived shadow's. A commit function reads
    them in the statement that reads the rows' own; none where no rule is on and no required
    suite holds a row of a shadow."""
    return [
        other_name(row_identity(r))
        for r in rows
        if memory_protection.compared(r, protection)
        or review_policy.compared(r, rules)
        or suite_gate.compared(r, suite)
    ]


# A version of a key: its identity key, its memory id and its version.
_Version = tuple[tuple[str, ...], str, int]

_unserved: ContextVar[frozenset[_Version]] = ContextVar("admission_unserved", default=frozenset())


def _version_of(row: Any) -> _Version:
    return row_identity(row), str(row_field(row, "memory_id")), int(row_field(row, "version") or 0)


@contextmanager
def unserved(versions: Iterable[Any]) -> Iterator[None]:
    """Inside, `admit` judges each of `versions`, versions of a key the request is not
    served, as a head of another text than a row that repeats its text (`judged_heads`).
    The admission lets a row through that keeps the text of the head it lands over,
    whoever may read that head, so its answer would tell the writer that the text is that
    version's. Judged in the commit, with the heads the commit reads anyway, the write sends
    the same statements whether or not such a version holds its text."""
    token = _unserved.set(_unserved.get() | {_version_of(v) for v in versions})
    try:
        yield
    finally:
        _unserved.reset(token)


def _of_another_text(head: Any, row: Mapping[str, Any]) -> Any:
    """`head` with a text `row` does not have (one that holds the hash of its own), which a
    person who verified the head's text stands behind as well: a `MemoryRow` or a row dict
    as a commit function reads it."""
    text = [served_sha256(row)]
    sha = sha256_value(text)
    columns: dict[str, Any] = {"value": text, "content_sha256": sha}
    if person_verified(head):
        columns["verified_sha256"] = sha
    if isinstance(head, Mapping):
        return {**head, **columns, "value": json.dumps(text), "value_json": "{}"}
    return head.model_copy(update=columns)


def judged_heads(rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any]) -> dict[Any, Any]:
    """`current` as `admit` judges it: a head `unserved` names that a row of `rows` at its
    key, under either name, repeats counts as one of another text than that row's
    (`_of_another_text`). A head no row repeats is of another text already, and any other
    head (the request's own row written since among them) is judged as it is."""
    hidden = _unserved.get()
    if not hidden:
        return dict(current)
    judged: dict[Any, Any] = {}
    for key, head in current.items():
        if head is not None and _version_of(head) in hidden:
            names = {row_identity(head), other_name(row_identity(head))}
            sha = served_sha256(head)
            repeats = (r for r in rows if row_identity(r) in names and served_sha256(r) == sha)
            if (row := next(repeats, None)) is not None:
                head = _of_another_text(head, row)
        judged[key] = head
    return judged


def admit(
    rows: Sequence[Mapping[str, Any]],
    current: Mapping[Any, Any],
    *,
    writer: str,
    rules: Rules,
    protection: Protection,
    suite: SuiteAnswer,
) -> None:
    """Admit `rows` over `current`, the heads read for their identity keys and for their
    `other_names`, or raise the first refusal. The order is fixed:

    1. the pending-content permit: pending content is activated, or its review state
       dropped, only under a reviewer's exact permit (`enforce_review`);
    2. the namespace's memory protection: where it is on, a write that is not a person's
       own call changes no memory a person pinned or verified (`enforce_protection` over
       `protection`, read with the review rule);
    3. the namespace's review rule: new shared content is refused from a `writer` who
       is not a person while a rule is on, and from any writer `rules` names `required`
       for, a person who is not the namespace's admin included (`enforce_policy` over
       `rules`, the answer of the read the commit function made before its commit
       section);
    4. the required regression suite: new served content under a key a required suite
       covers needs satisfied checks for that content (`suite`, the answer of the read
       the commit function made before its commit section).

    A check is a keyword-only argument its commit functions must pass, never an optional
    one: a commit function that leaves it out fails when it is called in a unit test,
    not on a write in production.

    A candidate the suite answer does not name refuses with 503: a read that failed, and
    a commit path that made none, write a pin and refuse new content. A candidate of the
    review rule whose namespace `rules` does not name refuses with 503 too, a pin
    included. A version the request is not served counts as one of another text
    (`unserved`)."""
    current = judged_heads(rows, current)
    enforce_review(rows, current)
    enforce_protection(rows, current, protection=protection)
    enforce_policy(rows, current, writer=writer, rules=rules)
    held, unanswered = suite_gate.held(suite_gate.newest(rows), current, suite)
    if held:
        raise ChecksRequiredError(held, narrowed=suite.narrowed)
    if unanswered:
        raise BackendUnavailableError(suite_gate.SUITES_UNREAD)

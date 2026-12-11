"""A namespace's review rule and which writes it covers.

With the rule on, new shared content from a writer who is not a person is refused at
the commit boundary of each storage authority. Nothing here reads a store: the commit
function reads the rule before its commit section and hands it in
(`server/memory/store/review_gate.py`)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.core.errors import AuthInsufficientError, OverloadedError
from server.memory.domain import trust
from server.memory.domain.proposal_review import (
    permitted,
    row_field,
    row_identity,
    served_sha256,
)
from server.memory.domain.temporal_sql import SERVED_STATUSES

OFF = "off"
INDEPENDENT = "independent"
# The migration that adds `loom.namespaces.review_policy`: the rule is turned on only
# once every live replica runs it, since an older build stores what the rule refuses.
REVIEW_POLICY_MIGRATION = 188

# (org, namespace) -> the stored rule of the namespace, '' for a namespace with no row.
Rules = Mapping[tuple[str, str], str]

RULE_UNREAD = "the namespace's review rule could not be read; nothing was written"
REVIEW_REQUIRED = (
    "This namespace requires independent review: a service account or a pipeline cannot "
    "change shared memory here. Prepare a correction for an admin to accept, or have a "
    "person make the change."
)

# What `memory.set` answers a covered write it stores as a proposal: a line of
# `advisories` that begins with its code and a colon, so a client can match it.
SET_ADVISORY = (
    "review_required: This namespace requires independent review: the write is stored as a "
    "proposal and is served after an admin accepts it."
)
# The 409 `KEY_HOLDS_FACT` of a covered `memory.set` over a key that holds a fact.
SET_OVER_FACT = (
    "The key holds an accepted fact and this namespace requires independent review. "
    "Prepare a correction (`knowledge.corrections.open`) for an admin to accept."
)

_known: ContextVar[Rules | None] = ContextVar("review_policy_known", default=None)
_restoring: ContextVar[bool] = ContextVar("review_policy_restoring", default=False)
_judging: ContextVar[bool] = ContextVar("review_policy_judging", default=False)
_replacing: ContextVar[bool] = ContextVar("review_policy_replacing", default=False)


def stored(word: str) -> str:
    """The column value of a wire word: `off` is stored as ''."""
    return "" if word == OFF else word


def served(raw: Any) -> str:
    """The wire word of a stored value: `off` for '', else the stored word."""
    return str(raw or "") or OFF


def rule_on(raw: Any) -> bool:
    """Whether a stored value turns the rule on: every value but ''."""
    return str(raw or "") != ""


def is_person(actor: str) -> bool:
    """Whether a writer (`server.memory.app.provenance.writer_actor`) is a person. A
    service account, a pipeline, a command and a write with no identity are not."""
    return actor.startswith(trust.HUMAN_PREFIX)


def _served(row: Any) -> bool:
    return (
        row is not None
        and row_field(row, "status") in SERVED_STATUSES
        and row_field(row, "tombstoned_at") is None
    )


def candidate(row: Any) -> bool:
    """Whether the rule judges the row: one the whole namespace is served."""
    return (
        str(row_field(row, "user_id") or "-") == "-"
        and str(row_field(row, "session_id") or "-") == "-"
        and _served(row)
    )


def applies(writer: str, user_id: str, session_id: str) -> bool:
    """Whether a write by `writer` into the scope is one the rule covers."""
    return not is_person(writer) and user_id == "-" and session_id == "-" and not restoring_now()


@contextmanager
def known(rules: Rules) -> Iterator[None]:
    """Hand the rules an operation already read to the commit check of its writes."""
    token = _known.set({**known_rules(), **rules})
    try:
        yield
    finally:
        _known.reset(token)


def known_rules() -> Rules:
    return _known.get() or {}


@contextmanager
def restoring() -> Iterator[None]:
    """The restore permit: the rows written inside were served where they came from."""
    token = _restoring.set(True)
    try:
        yield
    finally:
        _restoring.reset(token)


def restoring_now() -> bool:
    return _restoring.get()


@contextmanager
def judging() -> Iterator[None]:
    """The judging permit: a dry run inside is judged as the write of the person who
    will accept it. A correction plan's dry run enters it; a write that stores a row
    ignores it."""
    token = _judging.set(True)
    try:
        yield
    finally:
        _judging.reset(token)


def judging_now() -> bool:
    return _judging.get()


@contextmanager
def replacing() -> Iterator[None]:
    """A write inside takes the place of a served row its caller retires next
    (`memory.move`). It is served or refused, never stored as a proposal, which would
    serve nothing in the retired row's place: the commit check judges it."""
    token = _replacing.set(True)
    try:
        yield
    finally:
        _replacing.reset(token)


def replacing_now() -> bool:
    return _replacing.get()


def decides(writer: str, user_id: str, session_id: str, *, dry_run: bool) -> bool:
    """Whether the rule decides what a `memory.set` stores: a covered write
    (`applies`), but for a dry run inside the judging permit and a write that
    replaces a row (`replacing`)."""
    if replacing_now() or (dry_run and judging_now()):
        return False
    return applies(writer, user_id, session_id)


def _held(row: Any) -> bool:
    """A live row its key holds as an accepted fact (`reads.keys_holding_facts`): one it
    serves, or one marked a duplicate of another row, which serves nothing."""
    return _served(row) or (
        row is not None
        and row_field(row, "status") == "duplicate"
        and row_field(row, "tombstoned_at") is None
    )


def proposes(rule: Any, existing: Any, restated: bool) -> bool:
    """Whether a covered `memory.set` is stored as a proposal under the stored `rule`:
    every write but a restatement of the fact its key holds under this identity, which
    adds no content and which a proposal could not land on. A restatement of a pending
    proposal stays a proposal."""
    return rule_on(rule) and not (restated and _held(existing))


def enforce_policy(
    rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any], *, writer: str, rules: Rules
) -> None:
    """Refuse the batch when a writer who is not a person brings new served content into
    the shared scope of a namespace whose rule is on. `current` holds the heads read for
    the rows' identity keys. A rewrite that keeps what its key serves passes (a pin, a
    usage counter, an expiry, a lock, a `conflicted` mark), as does a row that serves
    nothing (a supersession, a deletion, a proposal) and a write the review handler
    granted its exact permit. A candidate whose namespace `rules` does not name
    refuses with 503: an unread rule stores nothing."""
    if is_person(writer) or restoring_now():
        return
    heads = {row_identity(head): head for head in current.values() if head is not None}
    for row in rows:
        if not candidate(row):
            continue
        scope = (str(row_field(row, "org")), str(row_field(row, "namespace")))
        if scope not in rules:
            raise OverloadedError(RULE_UNREAD, retry_after_s=1)
        if not rule_on(rules[scope]):
            continue
        head = heads.get(row_identity(row))
        if _served(head) and served_sha256(head) == served_sha256(row):
            continue
        if permitted(head, row):
            continue
        raise AuthInsufficientError(REVIEW_REQUIRED, reason="review_required")

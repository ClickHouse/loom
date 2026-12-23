"""Which memories are protected, and which change of one an agent may not make.

A memory is protected while a person stands behind it: they pinned it, or their
attestation binds its current text. In a namespace whose `memory_protection` is on
(`rule_on`), a write that is not a person's own call may not delete, reword, retire, unpin
or weaken one. Nothing here reads a store: the commit function of each storage authority
reads the rule before its commit section and hands it in
(`server/memory/store/protection_gate.py`), and `admission.admit` judges the batch over the
heads it locked."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Final, Literal

from server.core.datetimes import naive_utc_now, to_naive_utc, to_naive_utc_second
from server.core.errors import LoomServerError
from server.memory.domain import fact_scope, trust
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.memory_stage import row_stage
from server.memory.domain.proposal_review import row_field, row_identity
from server.memory.domain.record_kinds import SET_ASIDE
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.temporal_sql import SERVED_STATUSES

# The stored values of `loom.namespaces.memory_protection`.
OFF: Final = ""
PEOPLE: Final = "people"
# The stored value of `pinned_by` and `verified_via` for a pin or an attestation made by any
# call but a person's own (`provenance.hold_mark`). '' is a person's: a row older than the
# columns errs to protected.
AGENT: Final = "agent"

Action = Literal[
    "text", "delete", "retire", "move", "unpin", "unverify", "lower", "reject", "expire"
]
HeldBy = Literal["pin", "verification", ""]
# What a write inside `exempt` does that no agent asked for: `review_record` replays a
# decision's review records, which were judged when they were stored, and `sensitivity`
# labels a text by what the detector reads in it.
Cause = Literal["review_record", "sensitivity"]

# The (org, namespace) pairs of a batch whose rule is on and judges it: none for a
# person's own call.
Protection = frozenset[tuple[str, str]]
NONE: Final[Protection] = frozenset()

_WHY: Final[Mapping[str, str]] = {
    "pin": "it is pinned, and in this namespace only a person can change it",
    "verification": "a person verified it, and only a person can change it",
}
# not a setting: Float32 rounding, below which a confidence is the same one
_CONFIDENCE_EPSILON: Final = 1e-6

_exempt: ContextVar[Cause | None] = ContextVar("memory_protection_exempt", default=None)


class MemoryProtectedError(LoomServerError):
    """423 — a protected memory was not changed: `held_by` says whether a pin or a person's
    verification holds it, and `refused_action` what was refused."""

    code = "LOCKED"
    status_code = 423

    def __init__(
        self, memory_key: str, held: HeldBy, action: Action, *, memory_id: str, version: int
    ) -> None:
        super().__init__(
            refusal_text(memory_key, held, action),
            reason="memory_protected",
            memory_key=memory_key,
            memory_id=memory_id,
            version=version,
            refused_action=action,
            held_by=held,
        )


def refusal_text(memory_key: str, held: HeldBy, action: Action) -> str:
    """What the refused agent reads: why, and what to do instead."""
    text = (
        f"`{memory_key}` is protected and was not changed: {_WHY[held]}. Keep following it. "
        "If it is wrong or out of date, tell the user what you would change."
    )
    if action in ("text", "move"):
        text += " Do not save your version under another key."
    return text


def rule_on(raw: Any) -> bool:
    """Whether a stored `memory_protection` turns the rule on: every value but ''."""
    return str(raw or "") != OFF


def _text_sha256(row: Any) -> str:
    """The live hash of a row's text, for a `MemoryRow` and a row dict."""
    if isinstance(row, Mapping):
        return trust.selected_row_sha256(row)
    return trust.row_content_sha256(row)


def pin_held(row: Any) -> bool:
    """Whether a person pinned the row."""
    return bool(row_field(row, "pinned")) and row_field(row, "pinned_by") != AGENT


def person_verified(row: Any) -> bool:
    """Whether a person's own attestation binds the row's current text."""
    return row_field(row, "verified_via") != AGENT and (
        trust.verification_state(
            row_field(row, "verified_by"), row_field(row, "verified_sha256"), _text_sha256(row)
        )
        == "human"
    )


def held_by(head: Any, *, now: datetime | None = None) -> HeldBy:
    """What protects `head`: a person's pin, else their verification; '' for no head, a
    tombstoned or expired one, and one nobody stands behind."""
    if head is None or row_field(head, "tombstoned_at") is not None or _expired(head, now):
        return ""
    if pin_held(head):
        return "pin"
    return "verification" if person_verified(head) else ""


def is_protected(head: Any, *, now: datetime | None = None) -> bool:
    return held_by(head, now=now) != ""


def refused_change(row: Any, head: Any) -> Action | Literal[""]:
    """The first change `row` makes to the protected `head` that only a person may make;
    '' for one an agent may make: a use, a conflict mark, a lock, a file, any other tag, a
    higher confidence, a later expiry, `confirmed_at`, a sensitivity other than `high`."""
    if row_field(row, "tombstoned_at") is not None:
        return "delete"
    status = str(row_field(row, "status") or "active")
    if row_field(head, "status") in SERVED_STATUSES and status not in SERVED_STATUSES:
        return "reject" if status == "rejected" else "retire"
    if _text_sha256(row) != _text_sha256(head):
        return "text"
    if pin_held(head) and not pin_held(row):
        return "unpin"
    if person_verified(head) and not person_verified(row):
        return "unverify"
    if _confidence(row) < _confidence(head) - _CONFIDENCE_EPSILON:
        return "lower"
    if _ends_sooner(row, head, "expires_at") or _ends_sooner(row, head, "valid_to"):
        return "expire"
    return "retire" if _applies_elsewhere(row, head) else ""


def _applies_elsewhere(row: Any, head: Any) -> bool:
    """Whether `row` is no longer the rule `head` is where `head` is one: of another type,
    scope or repository, no longer decided, set aside, or `high`, which no search serves."""
    tags, head_tags = _tags(row), _tags(head)
    return (
        row_field(row, "memory_type") != row_field(head, "memory_type")
        or _scope(row, tags) != _scope(head, head_tags)
        or _repos(tags) != _repos(head_tags)
        or (row_stage(head) == "decided" and row_stage(row) == "undecided")
        or (_set_aside(tags) and not _set_aside(head_tags))
        or (row_field(row, "sensitivity") == HIGH and row_field(head, "sensitivity") != HIGH)
    )


def undemoted(result: ConflictResult, head: Any) -> ConflictResult:
    """The conflict check's `result` for an agent's write that keeps the text of the protected
    `head`: a row reads serve is no duplicate of its peer, since only a person retires it."""
    if result.verdict not in ("duplicate", "merge") or (
        row_field(head, "status") not in SERVED_STATUSES
    ):
        return result
    return ConflictResult("clear", [], read_ids=result.read_ids)


def _tags(row: Any) -> list[str]:
    return [str(t) for t in row_field(row, "tags") or ()]


def _scope(row: Any, tags: list[str]) -> tuple[str, ...]:
    return fact_scope.scope_key(tags, str(row_field(row, "session_id") or ""))


def _repos(tags: list[str]) -> set[str]:
    return {t for t in tags if t.startswith(fact_scope.REPO_PREFIX)}


def _set_aside(tags: list[str]) -> bool:
    return any(t.startswith(SET_ASIDE) for t in tags)


def _confidence(row: Any) -> float:
    return float(row_field(row, "confidence") or 0.0)


def _time(value: Any) -> datetime | None:
    """A stored time as naive UTC. An encoded Postgres row holds it as ISO text."""
    if value is None:
        return None
    return to_naive_utc(datetime.fromisoformat(value) if isinstance(value, str) else value)


def _expired(head: Any, now: datetime | None = None) -> bool:
    """Whether reads hide `head` as expired, until the sweep removes it."""
    expires_at = _time(row_field(head, "expires_at"))
    return expires_at is not None and expires_at <= (now or naive_utc_now())


def _ends_sooner(row: Any, head: Any, column: str) -> bool:
    """Whether `row` ends before `head` does, to the second a DateTime column keeps."""
    end, head_end = _time(row_field(row, column)), _time(row_field(head, column))
    return end is not None and (
        head_end is None or to_naive_utc_second(end) < to_naive_utc_second(head_end)
    )


def enforce_protection(
    rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any], *, protection: Protection
) -> None:
    """Refuse the batch when a row in one of the namespaces of `protection` changes a
    protected head in a way only a person may (`refused_change`). `current` holds the heads
    read for the rows' identity keys."""
    if not protection:
        return
    heads = {row_identity(head): head for head in current.values() if head is not None}
    now = naive_utc_now()
    for row in rows:
        if (str(row_field(row, "org")), str(row_field(row, "namespace"))) not in protection:
            continue
        head = heads.get(row_identity(row))
        if (held := held_by(head, now=now)) and (action := refused_change(row, head)):
            raise refusal(head, held, action)


def refusal(head: Any, held: HeldBy, action: Action) -> MemoryProtectedError:
    """The refusal of `action` on the protected `head`."""
    return MemoryProtectedError(
        str(row_field(head, "memory_key")),
        held,
        action,
        memory_id=str(row_field(head, "memory_id")),
        version=int(row_field(head, "version") or 0),
    )


@contextmanager
def exempt(cause: Cause) -> Iterator[None]:
    """The writes inside are judged by no protection rule, for `cause`."""
    token = _exempt.set(cause)
    try:
        yield
    finally:
        _exempt.reset(token)


def exempt_now() -> bool:
    return _exempt.get() is not None


def vouched(head: Any, sha: str, *, actor: str, at: datetime) -> dict[str, Any]:
    """The attestation of a person's own edit: over a text a person verified, the text of
    the hash `sha` is verified by its writer. {} for a head nobody verified and for an
    edit that keeps the text."""
    if not person_verified(head) or sha == _text_sha256(head):
        return {}
    return {"verified_by": actor, "verified_at": at, "verified_sha256": sha, "verified_via": ""}


def pin_mark(head: Any, *, persons: bool, mark: str) -> str:
    """The `pinned_by` of a pinned row written over `head`: `mark` for a new pin, else what
    the head's pin says. Only a pin that is a person's (`persons`: their own call asks for
    it, or their pinned memory moves here) makes an agent's pin theirs; a call that resends
    the text leaves it. A person's pin ends when the row expires: a write over it is a new
    row, which they never saw."""
    if persons:
        return ""
    if head is None or not row_field(head, "pinned"):
        return mark
    return str(row_field(head, "pinned_by") or "") or (mark if _expired(head) else "")


def protected_sql(alias: str = "") -> str:
    """The ClickHouse twin of `is_protected` over `loom.memory`'s columns, prefixed with
    `alias` when given (`"m."`)."""
    a = alias
    return (
        f"({a}tombstoned_at IS NULL AND ({a}expires_at IS NULL OR {a}expires_at > now())"
        f" AND (({a}pinned = 1 AND {a}pinned_by != '{AGENT}')"
        f" OR ({a}verified_via != '{AGENT}'"
        f" AND startsWith({a}verified_by, '{trust.HUMAN_PREFIX}')"
        f" AND {a}verified_sha256 NOT IN ('', '0')"
        f" AND {a}verified_sha256 = {a}content_sha256)))"
    )

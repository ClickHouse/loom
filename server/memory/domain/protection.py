"""Which memories are protected, and which change of one an agent may not make.

A memory is protected while a person stands behind it: they pinned it, or their
attestation binds its current text. In a namespace whose `memory_protection` is on
(`rule_on`), a write that is not a person's own call may not delete, reword, retire, unpin
or weaken one. Nothing here reads a store: the commit function of each storage authority
reads the rule before its commit section and hands it in
(`server/memory/store/protection_gate.py`), and `admission.admit` judges the batch over the
heads it locked.

A key has one current version across a namespace and its derived shadow
(docs/architecture/labels.md). The rule of a row stored in a shadow is its target's, and a
row is judged against the memory it takes the place of under either name
(`enforce_protection`), so a write that carries a label is judged as any other is."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from server.core.datetimes import naive_utc_now, to_naive_utc, to_naive_utc_second
from server.core.errors import LoomServerError
from server.core.hashing import served_row_value
from server.core.principals import HUMAN_PREFIX
from server.memory.domain import fact_scope, trust
from server.memory.domain.conflicts import ConflictResult, refused_advice
from server.memory.domain.labels import row_label
from server.memory.domain.memory_stage import row_stage
from server.memory.domain.proposal_review import other_name, row_field, row_identity, rule_scope
from server.memory.domain.record_kinds import SET_ASIDE
from server.memory.domain.review_policy import holds_fact, is_served
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.temporal_sql import SERVED_STATUSES

# The stored values of `loom.namespaces.memory_protection`.
OFF: Final = ""
PEOPLE: Final = "people"
# The migration of the first build whose bulk operations and workers skip a protected
# memory: the rule is turned on only once every live replica runs it, since an older build
# changes one, or fails a whole call because of one.
MEMORY_PROTECTION_MIGRATION: Final = 372
# The stored value of `pinned_by` and `verified_via` for a pin or an attestation made by any
# call but a person's own (`provenance.hold_mark`). '' is a person's: a row older than the
# columns errs to protected.
AGENT: Final = "agent"

# The `reason` of the refusal, and what a call that skips such a row says of it.
REASON: Final = "memory_protected"

# The `next` of an agent's pin where the rule is on.
AGENTS_PIN: Final = (
    "Pinned. An agent set this pin, so other agents can still change it. To protect it, a "
    "person opens it in the dashboard and presses Verify."
)

Action = Literal[
    "text", "delete", "retire", "move", "unpin", "unverify", "lower", "reject", "expire"
]
HeldBy = Literal["pin", "verification", ""]
# Why the writes inside `exempt` are judged by no rule: each is one route of `ROUTES`.
Cause = Literal[
    "review_record",
    "sensitivity",
    "erasure",
    "redaction",
    "retention",
    "restore",
    "source_purge",
    "capture",
]

# The (org, namespace) pairs of a batch whose rule is on and judges it, each a target and
# never a derived shadow: none for a person's own call.
Protection = frozenset[tuple[str, str]]
NONE: Final[Protection] = frozenset()

_WHY: Final[Mapping[str, str]] = {
    "pin": "it is pinned, and in this namespace only a person can change it",
    "verification": "a person verified it, and only a person can change it",
}
# not a setting: Float32 rounding, below which a confidence is the same one
_CONFIDENCE_EPSILON: Final = 1e-6

_exempt: ContextVar[Cause | None] = ContextVar("memory_protection_exempt", default=None)
_unanswered: ContextVar[bool] = ContextVar("memory_protection_unanswered", default=False)


@dataclass(frozen=True)
class RefusedChange:
    """What a refused call would have done to a pinned or protected memory: what a request
    to a person asks for. The text is in no log line and in no field of the refusal but
    its `next`."""

    org: str
    namespace: str  # the memory is stored under: a target or its derived shadow
    memory_id: str
    memory_key: str
    version: int
    action: Action
    # The new value, decoded, of a `text` change; None for any other.
    value: Any = field(default=None, repr=False)
    # The row the change was refused on, for whether its writer may read it; None when
    # that was checked.
    head: Any = field(default=None, repr=False)
    # The users of the memory and of the write that held the new text: what either deleted
    # is not repeated.
    users: frozenset[str] = frozenset()
    # Whether the memory, or the write that held the new text, is labelled `high`.
    high: bool = False
    # Whether the write's label names a namespace the memory's does not: a request, which
    # the memory's readers read, would show them what was written from one they may not.
    apart: bool = False


class MemoryProtectedError(LoomServerError):
    """423 — a protected memory was not changed: `held_by` says whether a pin or a person's
    verification holds it, and `refused_action` what was refused. `next` is the call that
    asks a person for the change; without it, `rejected_on` is the day a person rejected
    the same change."""

    code = "LOCKED"
    status_code = 423

    def __init__(
        self,
        memory_key: str,
        held: HeldBy,
        action: Action,
        *,
        memory_id: str,
        version: int,
        change: RefusedChange | None = None,
    ) -> None:
        super().__init__(
            refusal_text(memory_key, held, action),
            reason=REASON,
            memory_key=memory_key,
            memory_id=memory_id,
            version=version,
            refused_action=action,
            held_by=held,
        )
        # None where the caller may not be told of the memory: no request can name it.
        self.change = change

    def advise(self, advice: str, fields: Mapping[str, Any]) -> None:
        """Say `advice` in the message, and answer `fields` beside it."""
        extra = self.extra
        self.message = refusal_text(
            extra["memory_key"], extra["held_by"], extra["refused_action"], advice
        )
        self.args = (self.message,)
        extra.update(fields)

    def withhold(self) -> None:
        """Name nothing of a memory the caller may not read but what holds its key: a write
        of the caller's own text would otherwise tell them whether it is the memory's."""
        self.change = None
        self.extra.update(memory_id="", version=0, refused_action="text")
        self.advise("", {})


def refusal_text(memory_key: str, held: HeldBy, action: Action, advice: str = "") -> str:
    """What the refused agent reads: why, and what to do instead."""
    why = f"`{memory_key}` is protected and was not changed: {_WHY[held]}."
    return f"{why} {advice or refused_advice(action)}"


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
    if head is None or row_field(head, "tombstoned_at") is not None or expired(head, now):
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
    if confidence_lowered(row, head):
        return "lower"
    if ends_sooner(row, head):
        return "expire"
    return "retire" if _applies_elsewhere(row, head) else ""


def _applies_elsewhere(row: Any, head: Any) -> bool:
    """Whether `row` is no longer the rule `head` is where `head` is one: of another type,
    scope or repository, no longer decided, set aside, `high`, which no search serves, or
    labelled with a namespace `head` is not (`_reads_apart`)."""
    tags, head_tags = _tags(row), _tags(head)
    return (
        row_field(row, "memory_type") != row_field(head, "memory_type")
        or _scope(row, tags) != _scope(head, head_tags)
        or _repos(tags) != _repos(head_tags)
        or (row_stage(head) == "decided" and row_stage(row) == "undecided")
        or (set_aside(row) and not set_aside(head))
        or (row_field(row, "sensitivity") == HIGH and row_field(head, "sensitivity") != HIGH)
        or _reads_apart(row, head)
    )


def _reads_apart(row: Any, head: Any) -> bool:
    """Whether the label of `row` names a namespace that of `head` does not, so that some of
    the readers of `head` may not read `row`."""
    return not set(row_label(row)[0]) <= set(row_label(head)[0])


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


def set_aside(row: Any) -> bool:
    """Whether the row is set aside, whatever for."""
    return any(t.startswith(SET_ASIDE) for t in _tags(row))


def confidence_lowered(row: Any, head: Any) -> bool:
    """Whether `row` holds a lower confidence than `head`."""
    return _confidence(row) < _confidence(head) - _CONFIDENCE_EPSILON


def _confidence(row: Any) -> float:
    return float(row_field(row, "confidence") or 0.0)


def _time(value: Any) -> datetime | None:
    """A stored time as naive UTC. An encoded Postgres row holds it as ISO text."""
    if value is None:
        return None
    return to_naive_utc(datetime.fromisoformat(value) if isinstance(value, str) else value)


def expired(head: Any, now: datetime | None = None) -> bool:
    """Whether reads hide `head` as expired, until the sweep removes it."""
    expires_at = _time(row_field(head, "expires_at"))
    return expires_at is not None and expires_at <= (now or naive_utc_now())


def ends_sooner(row: Any, head: Any) -> bool:
    """Whether `row` ends before `head` does, to the second a DateTime column keeps."""
    return _sooner(row, head, "expires_at") or _sooner(row, head, "valid_to")


def _sooner(row: Any, head: Any, column: str) -> bool:
    end, head_end = _time(row_field(row, column)), _time(row_field(head, column))
    return end is not None and (
        head_end is None or to_naive_utc_second(end) < to_naive_utc_second(head_end)
    )


def compared(row: Any, protection: Protection) -> bool:
    """Whether `enforce_protection` compares `row` with the head of its key's other name too:
    a row that may take the place of the memory held there."""
    return rule_scope(row) in protection and holds_fact(row)


def enforce_protection(
    rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any], *, protection: Protection
) -> None:
    """Refuse the batch when a row under one of the rules of `protection` changes a
    protected head in a way only a person may (`refused_change`). `current` holds the heads
    read for the rows' identity keys and for the other names of `compared` ones: a row that
    would be its key's current version in place of a protected one under the other name is
    refused whatever it changes, since that one would no longer be what the key serves."""
    if not protection:
        return
    heads = {row_identity(head): head for head in current.values() if head is not None}
    now = naive_utc_now()
    for row in rows:
        if rule_scope(row) not in protection:
            continue
        key = row_identity(row)
        head = heads.get(key)
        if (held := held_by(head, now=now)) and (action := refused_change(row, head)):
            raise refusal(head, held, action, row=row)
        other = heads.get(other_name(key)) if compared(row, protection) else None
        if held := held_apart(head, other, now=now):
            raise refusal(other, held, refused_change(row, other) or "text", row=row)


def held_apart(head: Any, other: Any, *, now: datetime | None = None) -> HeldBy:
    """What protects `other`, the head a key has under its other name than that of `head`,
    from a row that would be served in place of `head` (None for none): '' where reads serve
    `head`, the newer of the two, already."""
    if (
        other is not None
        and is_served(head)
        and not expired(head, now)
        and int(row_field(head, "version") or 0) > int(row_field(other, "version") or 0)
    ):
        return ""
    return held_by(other, now=now)


def refusal(
    head: Any, held: HeldBy, action: Action, *, row: Mapping[str, Any] | None = None
) -> MemoryProtectedError:
    """The refusal of `action` on the protected `head`; `row` is the version refused, whose
    text a `text` change asks for."""
    text = served_row_value(row) if action == "text" and row is not None else None
    change = change_of(head, action, text, written=row)
    return MemoryProtectedError(
        change.memory_key,
        held,
        action,
        memory_id=change.memory_id,
        version=change.version,
        change=change,
    )


def change_of(
    head: Any, action: Action, value: Any = None, *, written: Any = None
) -> RefusedChange:
    """The change `action`, to `value` for a new text, refused on `head`. `written` is the
    write that held the text: a version row or a call's input."""
    held = [head] if written is None else [head, written]
    return RefusedChange(
        org=str(row_field(head, "org")),
        namespace=str(row_field(head, "namespace")),
        memory_id=str(row_field(head, "memory_id")),
        memory_key=str(row_field(head, "memory_key")),
        version=int(row_field(head, "version") or 0),
        action=action,
        value=value,
        head=head,
        users=frozenset(str(row_field(row, "user_id") or "-") for row in held),
        high=any(row_field(row, "sensitivity") == HIGH for row in held),
        apart=written is not None and _reads_apart(written, head),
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


@contextmanager
def unanswered() -> Iterator[None]:
    """A refusal inside is not the call's answer: the write is judged again, or reported as
    one row of many, so it offers no request to a person."""
    token = _unanswered.set(True)
    try:
        yield
    finally:
        _unanswered.reset(token)


def unanswered_now() -> bool:
    return _unanswered.get()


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
    return str(row_field(head, "pinned_by") or "") or (mark if expired(head) else "")


def pin_held_sql(alias: str = "") -> str:
    """The ClickHouse twin of `pin_held`, as `protected_sql`."""
    return f"({alias}pinned = 1 AND {alias}pinned_by != '{AGENT}')"


def protected_sql(alias: str = "") -> str:
    """The ClickHouse twin of `is_protected` over `loom.memory`'s columns, prefixed with
    `alias` when given (`"m."`)."""
    a = alias
    return (
        f"({a}tombstoned_at IS NULL AND ({a}expires_at IS NULL OR {a}expires_at > now())"
        f" AND ({pin_held_sql(a)}"
        f" OR ({a}verified_via != '{AGENT}'"
        f" AND startsWith({a}verified_by, '{HUMAN_PREFIX}')"
        f" AND {a}verified_sha256 NOT IN ('', '0')"
        f" AND {a}verified_sha256 = {a}content_sha256)))"
    )


# ---------------------------------------------------------------- every writing op
#
# What the rule answers an agent on each op that can change a memory, and what it does in
# each worker and handler that writes one for another reason.
# `tests/unit/test_memory_protection_routes.py` fails for an op that is not read-only and
# is neither here nor in `review_policy.NO_SHARED_CONTENT`, and for a module that skips or
# is exempt and is not here.

CHECKED = "checked"
SKIPS_AND_COUNTS = "skips_and_counts"
EXEMPT = "exempt"


@dataclass(frozen=True)
class Route:
    """What the rule does with a protected memory in `ops` and in `modules`."""

    outcome: str
    says: str
    ops: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    cause: Cause | None = None  # of an exempt route


ROUTES: tuple[Route, ...] = (
    Route(
        CHECKED,
        "refused with 423 memory_protected before the first of its writes, or at its commit, "
        "when the write changes a protected memory in a way only a person may",
        ops=(
            "conflicts.resolve",
            "decision.outcome",
            "decision.record",
            "decision.review",
            "experiment.record",
            "facts.expire_by_adapter",
            "hypothesis.record",
            "knowledge.corrections.apply",
            "learnings.review",
            "memory.amend",
            "memory.append_batch",
            "memory.apply_everywhere",
            "memory.change_request_decide",
            "memory.copy_to",
            "memory.cross_promote",
            "memory.dedup_collapse",
            "memory.dedup_resolve",
            "memory.delete",
            "memory.delete_unreadable",
            "memory.delete_version",
            "memory.demote",
            "memory.instructions_sync",
            "memory.link",
            "memory.lock",
            "memory.move",
            "memory.move_to_team",
            "memory.outcome",
            "memory.outcome_run",
            "memory.pin",
            "memory.promote",
            "memory.proposal_decide",
            "memory.reindex",
            "memory.reject",
            "memory.resolve_orphan_duplicates",
            "memory.restore",
            "memory.set",
            "memory.set_aside",
            "memory.suggestion_decide",
            "memory.unlock",
            "memory.unpin",
            "memory.update",
            "memory.update_by_id",
            "memory.user_corrections.accept",
            "memory.verify",
            "namespace.guide_set",
            "namespace.tune_apply",
            "observe.crystallize",
            "observe.record",
            "procedure.add",
            "procedure.evolve",
            "procedure.fork",
            "procedure.revise",
            "profile.append",
            "profile.replace",
            "profile.set",
            "question.answer",
            "requirement.record",
            "run.complete",
            "run.grade",
            "run.retract_credit",
            "stewardship.review",
        ),
    ),
    Route(
        SKIPS_AND_COUNTS,
        "leaves the protected memory as it is, says so (`skipped_protected`) and goes on with "
        "the rest",
        ops=(
            "blacklist.add",
            "blacklist.sweep",
            "conflicts.bulk_accept",
            "memory.apply",
            "memory.bulk_set",
            "memory.clear",
            "memory.consolidate",
            "memory.consolidate_apply",
            "memory.import",
            "memory.import_curated",
            "memory.set_from_messages",
            "memory.touch",  # of many keys; for one it is refused
            "namespace.restore",
            "namespace.rollback",
        ),
    ),
    Route(
        SKIPS_AND_COUNTS,
        "queues the batch again and answers before it is extracted: the worker leaves the "
        "protected memory and counts it in `loom.memory.protected`",
        ops=("memory.extraction_retry_mine",),
    ),
    Route(
        SKIPS_AND_COUNTS,
        "retires, merges or deletes memories as it goes: a protected one is left, and counted "
        "in `loom.memory.protected`",
        modules=(
            "server.memory.app.apply_ops",
            "server.memory.app.auto_resolution",  # each path that supersedes rows
            "server.memory.app.blacklist_sweep",
            "server.memory.app.conflict_resolver",
            "server.memory.app.conflicts",
            "server.memory.app.conflicts_ops",
            "server.memory.app.consolidate",
            "server.memory.app.handlers",
            "server.memory.app.namespace_rollback",
            "server.memory.app.ops",
            "server.memory.store.lifecycle",
        ),
    ),
    Route(
        EXEMPT,
        "stores on the memory what the review record of its decision says, which was judged "
        "when it was stored",
        modules=("server.memory.app.decision_review",),
        cause="review_record",
    ),
    Route(
        EXEMPT,
        "labels a memory `high`, which takes it out of search, when the detector reads a "
        "secret in it",
        modules=("server.memory.app.sensitivity_sweep",),
        cause="sensitivity",
    ),
    Route(
        EXEMPT,
        "erases what a request to erase covers",
        modules=("server.erasure.app.replay", "server.erasure.app.saga"),
        cause="erasure",
    ),
    Route(
        EXEMPT,
        "removes a secret or personal data from the memory and from what was derived from it",
        ops=("memory.redact",),
        modules=("server.memory.app.curation",),
        cause="redaction",
    ),
    Route(
        EXEMPT,
        "ends a memory at the date it was given",
        ops=("memory.sweep_expired",),
        modules=("server.memory.app.expiry",),
        cause="retention",
    ),
    Route(
        EXEMPT,
        "writes the memories of an exported instance as they were, and the tombstone of each "
        "delete `loom restore-carry` makes again in a restored copy, which the rule judged "
        "when the store made it",
        modules=("server.cli.instance_import", "server.memory.app.handlers"),
        cause="restore",
    ),
    Route(
        EXEMPT,
        "deletes what was read from a source whose terms or whose owner removed it, and a "
        "per-item decision no one can read, once a collection's admin purges it",
        ops=("decision.purge_orphaned",),
        modules=("server.memory.app.decision_cascade",),
        cause="source_purge",
    ),
    Route(
        EXEMPT,
        "lands, after its answer, a capture that a call the rule did not judge accepted",
        modules=("server.memory.app.capture_landing",),
        cause="capture",
    ),
)

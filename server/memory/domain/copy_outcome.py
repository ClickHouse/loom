"""What a copy rule does with one source memory it selected. Pure.

A selected memory is first checked against the rows a rule never copies
(`source_exclusion`). One that passes is judged against the destination's rows at its
key (`outcome_with`), beside the copy that answers for it (`deciding_copy`); a caller's
call judges them less the rows it is not served (`without_hidden_rows`). The copy of a
source memory is the destination's namespace-wide row under the source's key whose lineage
names that memory, whoever made it (`is_copy_of`): a rule's run and a copy made by hand are
told apart nowhere.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.memory.domain import team_contribution
from server.memory.domain.copy_rules import UNCOPIED_TYPES
from server.memory.domain.definition_check import liveness_lapse
from server.memory.domain.proposal_review import pending_review
from server.memory.domain.review_policy import holds_fact
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.trust import hash_is_set

Exclusion = Literal[
    "pending_review",
    "not_served",
    "sensitive",
    "redacted",
    "type_not_copied",
    "private_lesson",
    "is_a_copy",
]
# `applied` and `failed` are a real run's: the proposal it wrote, and a write that
# failed and the next run tries again.
Status = Literal["would_apply", "noop", "refused", "already_copied", "applied", "failed"]

# The identity a copy is written under: the namespace's own row, of no agent, user or
# session.
_COPY_IDENTITY = ("-", "-", "-")


class Outcome(NamedTuple):
    status: Status
    # Why a `noop`, `refused` or `failed` memory is not written; blank otherwise.
    reason: str
    # The id of this source's copy in the destination, a deleted one included; blank
    # when the destination holds none.
    target_memory_id: str


def source_exclusion(row: Any, *, now: datetime) -> Exclusion | None:
    """Why a rule never copies `row`, the first reason that applies, or None. `now` is
    naive UTC."""
    if pending_review(row):
        return "pending_review"
    lapse = liveness_lapse(
        status=row.status,
        invalid_at=row.invalid_at,
        expires_at=row.expires_at,
        valid_to=row.valid_to,
        now=now,
    )
    if lapse is not None:
        return "not_served"
    if row.sensitivity == HIGH:
        return "sensitive"
    if row.redacted_at is not None:
        return "redacted"
    if row.memory_type in UNCOPIED_TYPES:
        return "type_not_copied"
    # A copy of a copy would name the copy as its source, and the first source's
    # edits, deletion and erasure would no longer reach it.
    if row.cross_promoted_from_namespace:
        return "is_a_copy"
    if team_contribution.SHARE in (
        getattr(row, "tags", None) or []
    ) and not team_contribution.safe_lesson(row):
        return "private_lesson"
    return None


def is_copy_of(source: Any, held: Mapping[str, Any]) -> bool:
    """Whether `held`, a row of the destination, is `source`'s copy: at the copy's identity,
    with lineage that names `source`."""
    return (
        (held["agent"], held["user_id"], held["session_id"]) == _COPY_IDENTITY
        and str(held.get("cross_promoted_from_memory_id") or "") == str(source.memory_id)
        and held.get("cross_promoted_from_namespace") == source.namespace
    )


def without_hidden_rows[R: Mapping[str, Any]](
    source: Any,
    rows_at_key: Sequence[R],
    served: Callable[[R], bool],
    *,
    lands: R | None = None,
) -> list[R]:
    """`rows_at_key` as a caller judges them: the rows it is served (`served`). A row it is
    not served is no row for its call: a copy of `source`, a redacted one too, decides no
    outcome, and no row holds the key against the source. `lands` is the row a write would land on, at the
    copy's identity under the name the copy is stored in. It stays when it is not
    `source`'s copy, served or not: a write replaces only the source's copy, so such a row
    holds the key as a served one would."""
    return [r for r in rows_at_key if served(r) or (r is lands and not is_copy_of(source, r))]


def deciding_copy(
    source: Any, rows_at_key: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The row of `rows_at_key` that is `source`'s copy and answers for it, or None,
    whatever order the rows come in: a live one before a tombstone, such as the one a label
    change left under the other name, which carries the same id, and of two tombstones the
    later. Both names can hold a live copy: the owner's run proposes the source beside an
    accepted copy under the other name that its caller is not served, since a proposal
    retires no fact. Of two live copies the one that holds a fact answers, then the one
    under the name that sorts first."""
    copies = [r for r in rows_at_key if is_copy_of(source, r)]
    live = [r for r in copies if r["tombstoned_at"] is None]
    if live:
        return min(live, key=lambda r: (not holds_fact(r), str(r["namespace"])))
    return max(copies, key=lambda r: r["tombstoned_at"], default=None)


def outcome_with(
    source: Any, rows_at_key: Sequence[Mapping[str, Any]], copy: Mapping[str, Any] | None
) -> Outcome:
    """What a run does with `source` given the destination's rows at its key, tombstones
    included: the namespace's own row under each name it stores a copy in (the namespace's
    and its derived shadow's) and, of the rows other identities hold, at least a live one
    when any exists, and `copy`, the one of them `deciding_copy` picks. It reads no other
    row. A copy a run leaves as it is answers for itself; a run that would write is refused
    while another live row holds the key. Each row says whether it is redacted
    (`redacted_at`)."""
    target = str(copy["memory_id"]) if copy is not None else ""
    if copy is not None:
        hashed = hash_is_set(source.content_sha256)
        # An unset hash on either side is not known to be the same text.
        same = hashed and str(copy["content_sha256"]) == source.content_sha256
        # A source with no hash is not known to hold another text either: its removed,
        # rejected or undecided copy is not written again on every run. Nor is a redacted
        # copy, whose text was removed from the destination. An `anonymize` expiry leaves
        # it the hash of its marker, which says nothing of the source's text; memory.redact
        # keeps its hash, and a source edited since can still hold the text it removed.
        unedited = same or not hashed or copy["redacted_at"] is not None
        if copy["tombstoned_at"] is not None:
            held: tuple[Status, str] | None = ("refused", "removed") if unedited else None
        elif copy["status"] == "rejected":
            held = ("refused", "rejected") if unedited else None
        elif copy["status"] == "proposed":
            held = ("noop", "pending") if unedited else None
        else:
            held = ("already_copied", "") if same else ("noop", "diverged")
        if held is not None:
            return Outcome(*held, target)
    if any(r is not copy and r["tombstoned_at"] is None for r in rows_at_key):
        return Outcome("refused", "collision", target)
    return Outcome("would_apply", "", target)

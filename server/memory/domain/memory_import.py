"""What `memory.import` decides with no I/O: what the stored versions of a key say
before the write, when an entry was said for the batch order (`said_at`), how an entry
repeating an earlier one of the request answers, and why an entry's category is not
linked (`category_note`).
The key itself is `import_keys.import_key`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final, Literal, get_args

from server.core.datetimes import to_naive_utc_second
from server.core.hashing import hash_text
from server.memory.domain.conflicts import conflict_date
from server.memory.domain.temporal_sql import LIVE_STATUSES, PROPOSED_STATUS, SUPERSEDED_STATUS

Outcome = Literal["written", "held", "skipped", "refused"]
# The reasons of an entry refused for its label, as a write of the entry alone would be:
# its bulk result's verdict. An import takes no more entries than a bulk call writes alone
# (`labels.ALONE_MAX`), so none is refused for that bound.
LabelRefusal = Literal[
    "derivation_required",
    "derivation_unknown",
    "derived_from_mirror",
    "label_too_wide",
    "label_shadow",
    "label_person",
    "label_alias",
    "declares_derivation_required",
    "person_entry_user",
]
LABEL_REFUSALS: Final[frozenset[str]] = frozenset(get_args(LabelRefusal))
# Why an entry was not plainly written; the values are listed in
# docs/features/memory/writing.md#importing-from-another-memory-system.
Reason = Literal[
    "",
    "blacklist",
    "blacklist_unchecked",
    "memory_protected",
    "pinned",
    "locked",
    "pinned_peer",
    "checks_required",
    "review_required",
    "merge",
    "identity_duplicate",
    "unchanged",
    "deleted",
    "superseded",
    "rejected",
    "proposed",
    "revised",
    "sensitivity_kept",
    "valid_to_kept",
    "repeated",
    "unknown",
    "duplicate",
    "conflicted",
    "refines",
    LabelRefusal,
    # An entry written alone for its label whose write refused it with another code.
    "write_refused",
]

# Why an entry's category is not linked to its key ('' when it is): the same docs section.
Note = Literal[
    "", "category_unregistered", "category_refused", "category_not_linked", "category_rescinded"
]

# A head status that leaves the key as it is, skipped under the status's own name.
_LEFT_AS_IS: Final[dict[str, Reason]] = {
    "tombstoned": "deleted",
    SUPERSEDED_STATUS: "superseded",
    "rejected": "rejected",
    PROPOSED_STATUS: "proposed",
}


# The reasons of a skipped entry whose key holds its item.
_HOLDS_ITEM: Final[frozenset[Reason]] = frozenset(
    {"unchanged", "sensitivity_kept", "valid_to_kept", "repeated"}
)


def skip_reasons(
    heads: Iterable[Mapping[str, Any]],
    content_shas: Mapping[str, str],
    sensitivities: Mapping[str, str],
    valid_tos: Mapping[str, datetime | None],
) -> dict[str, Reason]:
    """Key → why the import leaves it as it is, from its newest version across sessions
    (rows with `memory_key`, `deleted`, `head_status`, `head_sha256`, `head_sensitivity`
    and `head_valid_to`), the `content_sha256` the bulk write would store for its item
    (`content_shas`, not the key's digest), and the sensitivity ('' none) and `valid_to`
    (None none) the item names. A key with no stored version is absent and is written."""
    out: dict[str, Reason] = {}
    for row in heads:
        key = str(row["memory_key"])
        status = str(row["head_status"] or "")
        reason: Reason
        if row["deleted"]:
            reason = "deleted"
        elif status in LIVE_STATUSES:  # holds its fact: the item's text, or other text
            if hash_text(row["head_sha256"]) != content_shas[key]:
                reason = "revised"
            elif sensitivities[key] and sensitivities[key] != row["head_sensitivity"]:
                reason = "sensitivity_kept"  # the stored level stands; memory.set changes it
            elif _other_end(valid_tos[key], row["head_valid_to"]):
                reason = "valid_to_kept"  # the stored end stands; memory.set changes it
            else:
                reason = "unchanged"
        else:
            reason = _LEFT_AS_IS.get(status, "unknown")
        out[key] = reason
    return out


def _other_end(named: datetime | None, stored: datetime | None) -> bool:
    """Whether the item names a `valid_to` (naive UTC, to the second, as the entry holds
    it) the stored row does not hold."""
    if named is None:
        return False
    return stored is None or named != to_naive_utc_second(stored)


def said_at(valid_at: datetime | None, valid_to: datetime | None, now: datetime) -> datetime:
    """When an entry was said, for the order of the batch, in which under `newest_wins` the
    later of two statements of one attribute retires the earlier: its `valid_at`; for an
    item that names no start and has ended, the date the conflict check gives it, a
    second before its end (`conflict_date`), so the fact that replaced it is later; any
    other item as said `now`. All naive UTC."""
    ended = valid_to is not None and valid_to <= now
    return conflict_date(valid_at, valid_to if ended else None) or now


def repeat_outcome(outcome: Outcome, reason: Reason) -> tuple[Outcome, Reason]:
    """How an entry repeating an earlier entry's text answers: skipped as `repeated`
    when the earlier one was written, else as the earlier one did (a refusal, another
    key holding it, a key left as it is)."""
    return ("skipped", "repeated") if outcome == "written" else (outcome, reason)


def holds_item(outcome: Outcome, reason: Reason) -> bool:
    """Whether an entry's key holds its item once the write is done: written now, there
    already, or written by an earlier entry of the request."""
    return outcome == "written" or (outcome == "skipped" and reason in _HOLDS_ITEM)


def category_note(
    outcome: Outcome,
    reason: Reason,
    *,
    linkable: bool,
    registered: bool,
    stored_live: bool | None,
) -> Note:
    """The note on an entry that names a category; '' when its key is linked or is about
    to be. `stored_live` is the stored link of the key to the category: True live, False
    rescinded, None never linked. A stored link is left as it is, so a re-run never brings
    back a rescinded one."""
    if not linkable:
        return "category_refused"
    if not registered:
        return "category_unregistered"
    if stored_live is False:
        return "category_rescinded"
    if stored_live is None and not holds_item(outcome, reason):
        return "category_not_linked"
    return ""

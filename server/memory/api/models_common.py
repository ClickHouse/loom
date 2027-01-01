"""Shared memory-plane primitives used across the split memory.* op modules.

The identity tuple base model + the two module-level constants, in one place
so the per-group modules (memory_crud, memory_search, ...) import them rather
than duplicating.
"""

from __future__ import annotations

import operator
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, PrivateAttr

from server.core.content_tag import CONTENT
from server.core.datetimes import fits_datetime_column
from server.core.naming import SENTINEL, named
from server.memory.domain.conflicts import pinned_peer_text
from server.memory.domain.excerpt import readable_json
from server.memory.domain.fact_scope import private_to
from server.memory.domain.files import MAX_FILE_CHARS, MAX_FILES
from server.memory.domain.memory_readers import normalize_readers
from server.memory.domain.past_time import StartBasis, Verdict
from server.memory.domain.sensitivity import holds_high_text
from server.operations.base import LedgerWithheld

# Open string at the wire so operators can register custom taxonomies via
# tag_registry. Core four (semantic/procedural/preference = searchable+embedded,
# episodic = session-scoped) remain a runtime convention the handlers key off.
MemoryType = str


# Text a write keeps out of its listings or refuses when it reads as high (`reads_high`):
# a conversation turn, a transcript, a correction's reason. A text written into a memory
# value is `LEDGER_WITHHELD` instead: a held row's tier carries over to a write that
# restates it, and a refused write restates it too.
HIGH_TEXT = LedgerWithheld(holds_high_text)


def version_number(v: int | str) -> int:
    """A row version sent as an integer or its decimal text: a nanosecond version is
    above 2^53, which a JavaScript number rounds."""
    if isinstance(v, str):
        if not (v.isascii() and v.isdigit()):
            raise ValueError("`version` is a version number")
        v = int(v)
    if not 0 <= v < 2**64:
        raise ValueError("`version` is a version number")
    return v


# A decision on a precise revision must not round a JSON number or coerce a boolean.
ReviewedVersion = Annotated[
    Annotated[int, Field(strict=True)] | str, AfterValidator(version_number)
]


def _check_cues(cues: list[str]) -> list[str]:
    # A cue gets embedded again even when a later write replaces the answer.
    if holds_high_text(cues):
        raise ValueError("applies_when cannot include sensitive credentials")
    return cues


APPLIES_WHEN_HELP = "Omit to keep the current recall phrases or pass [] to clear them."
AppliesWhen = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]],
    Field(max_length=8, fail_fast=True, description="Short trigger phrases for recall."),
    AfterValidator(_check_cues),
]


# The repo files a row is about, as memory.set and decision.record take them.
FileRefs = Annotated[
    list[Annotated[str, Field(max_length=MAX_FILE_CHARS)]], Field(max_length=MAX_FILES)
]


def _absent_when_empty(value: Any) -> Any:
    return SENTINEL if value == "" else value


# The user or the session of an op that addresses a row by its identity. An empty one is
# the absent one: a write stores `-` and a read asks for `-`, so every such op addresses
# the row a write with no user made. A model that declares the field again uses the type.
IdentityName = Annotated[str, BeforeValidator(_absent_when_empty)]


def _fits_the_record_columns(value: datetime) -> datetime:
    if not fits_datetime_column(value):
        raise ValueError("must fall between 1970 and 2106")
    return value


def _stored_readers(value: Any) -> list[str] | None:
    """None leaves the stored list as it is. A list replaces it."""
    if value is None:
        return None
    return normalize_readers(value)


# Principal ids who may read the memory. None on a write keeps the stored list.
ReadersField = Annotated[list[str] | None, BeforeValidator(_stored_readers)]


# A time a record stores. Its DateTime columns hold 1970 to 2106 in both modes, so a time
# outside them is refused at the wire, before any write of the op.
RecordTime = Annotated[datetime, AfterValidator(_fits_the_record_columns)]


class _Identity(BaseModel):
    """The identity tuple every memory op carries.

    `run_id` is the task-scope axis (one agent execution). Defaults to
    `'-'` so single-shot write paths don't need to set it.
    """

    org: str
    namespace: str
    agent: str
    user_id: IdentityName = Field(default=SENTINEL)
    session_id: IdentityName = Field(default=SENTINEL)
    run_id: str = Field(default=SENTINEL)


class ChecksHeld(BaseModel):
    """An entry a batch write left out because a required regression suite holds its
    text: what the 409 `CHECKS_REQUIRED` of a point write lists for the key."""

    memory_key: str
    # The required suite that covers the key, and its current revision.
    suite: str
    revision: int
    # The state of the entry's text under that revision; '' for a token narrowed below
    # the namespace, which also reads no counts (null).
    state: str = ""
    # The deciding result set's cases by outcome, and the revision's cases whose pinned
    # evidence changed or is gone, left out of those counts: only a publish that pins
    # the current evidence clears them.
    passed: int | None = None
    failed: int | None = None
    unavailable: int | None = None
    drifted: int | None = None
    # The hash to record results under with knowledge.suites.submit_results; the same
    # entry is then written.
    content_sha256: str = ""


def run_next_hint(run_id: str | None) -> str:
    """The `next` nudge attached to recall responses made under a run_id.

    Empty when there is no run (the common, un-instrumented call pays no
    tokens). Names the exact op and field so the agent can act without
    reading a description: the `used` signal only exists if it is reported.
    """
    rid = named((run_id or "").strip())
    if rid is None:
        return ""
    return (
        f"run_id={rid}: when you rely on a result, keep its memory_key and pass "
        "it in run.complete(memories_used=[...]) so loom learns which memories "
        "were used, not only returned."
    )


class MemorySetPeer(BaseModel):
    """A row the conflict check compared the write against.

    Enough to act on without a second read: the key is the handle for
    `memory.update`, the excerpt says what the store holds, `valid_at` says
    when it held, `similarity` is the cosine the verdict was reached on.
    """

    memory_id: str = ""
    memory_key: str = ""
    excerpt: str = ""
    valid_at: datetime | None = None
    similarity: float = 0.0
    # The row's class when it was copied from outside Loom (`imported` or `external`), so
    # over MCP its excerpt is fenced as data; '' otherwise.
    source_class: str = ""


class OlderNote(BaseModel):
    """An earlier note near a new one, which the new one may have made untrue."""

    # The handle for memory.get and memory.update.
    memory_key: str
    # The start of its text on one line, at most 160 characters.
    excerpt: str
    # The day it is dated (YYYY-MM-DD): its `valid_at`, else its last write.
    stated: str
    # Who wrote it, when that is not the caller; left out otherwise.
    by: str = Field(default="", exclude_if=operator.not_)
    # As `MemorySetPeer.source_class`; left out when empty.
    source_class: str = Field(default="", exclude_if=operator.not_)


# Chars of a peer's value that ride the write response. Long enough to tell
# "Tuesday" from "Thursday", short enough that five peers stay under a
# kilobyte.
SET_PEER_EXCERPT_CHARS = 200
SET_PEERS_MAX = 5


def set_peer_excerpt(value: str, limit: int = SET_PEER_EXCERPT_CHARS) -> str:
    """The stored value as one line, clipped, its non-ASCII characters as themselves
    (`readable_json`). A JSON string loses its quotes so the agent reads the fact, not its
    encoding."""
    text = readable_json((value or "").strip())
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    text = " ".join(text.split())
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


# Why a merge linked none of the write's `relations` (`set_next_hint`).
UNLINKED_NOT_YOURS = "this merged into a row that is not yours"
UNLINKED_APART = (
    "this write is derived from namespaces the readers of the row it merged into may not read"
)


def set_next_hint(
    verdict: str,
    peers: list[MemorySetPeer],
    *,
    blocker_key: str = "",
    repeated_merge: bool = False,
    relations_unlinked: str = "",
    merged_into_key: str = "",
    merged_into_user: str = "",
    restore: Sequence[str] = (),
) -> str:
    """The `next` nudge on a write response: the same shape as
    `run_next_hint` — the exact op and field the agent should reach for, or
    nothing. Empty on the common clear write so it costs no tokens.

    `conflict` names the peer the store now disagrees with and the update verb
    keyed by that peer's key; a third copy of the fact would not settle it.
    `rejected` names the pinned memory that refused the write (`blocker_key`), "" for one
    the answer leaves unnamed.
    A `merge` the store has seen before (the row was already reinforced) names
    `memory.set` with `pinned=true`: the fact keeps arriving, so the agent may want
    later writes not to replace it. A merge whose write's `relations` were not linked says
    why (`relations_unlinked`: `UNLINKED_NOT_YOURS`, `UNLINKED_APART`). A merge into
    another key names that key (`merged_into_key`), with the user that holds it when that
    is another than the caller's (`merged_into_user`): the key the call named holds no
    row, so a read of it misses. A write that replaced memories of other keys names the call
    that brings each back (`restore`): the writer may have meant both. That is a `refines`,
    or a `conflict` with the peers of higher standing it left live, named or outside the
    caller's read scope. A first merge into a row the caller may not read, a duplicate, a
    clear write: empty.
    """
    undo = (
        "this write replaces what another key held. If both are true, bring it back: "
        f"{'; '.join(restore)}."
        if restore
        else ""
    )
    if verdict == "conflict" and peers:
        p = peers[0]
        return (
            f"verdict=conflict: this write disagrees with {p.memory_key!r} "
            f"(similarity {p.similarity:.2f}). If the fact changed, revise that row: "
            f"memory.update(memory_key={p.memory_key!r}, value=...). "
            "Writing a third copy will not settle it." + (f" Also, {undo}" if undo else "")
        )
    if verdict == "rejected":
        return f"verdict=rejected: {pinned_peer_text(blocker_key)}"
    if verdict == "reverts":
        return (
            "verdict=reverts: the previous value of this subject is active again. "
            "Nothing was stored for this write."
        )
    if verdict in ("refines", "conflict") and undo:
        return f"verdict={verdict}: {undo}"
    if verdict != "merge":
        return ""
    hints = []
    if relations_unlinked:
        hints.append(f"relations not linked: {relations_unlinked}.")
    if merged_into_key:
        user = f", user_id={merged_into_user!r}" if merged_into_user else ""
        hints.append(
            f"nothing was stored under this key. Loom already holds this fact as "
            f"{merged_into_key!r}, so read or revise it there "
            f"(memory.get(memory_key={merged_into_key!r}{user}))."
        )
        if repeated_merge:
            hints.append(
                "Loom has heard it more than once. If later writes should not replace it, "
                f"memory.set(memory_key={merged_into_key!r}{user}, value=..., pinned=true) "
                "keeps it."
            )
    elif repeated_merge and peers:
        p = peers[0]
        hints.append(
            f"Loom already holds this fact as {p.memory_key!r} and has now "
            "heard it more than once; nothing was written. If later writes should not "
            f"replace it, memory.set(memory_key={p.memory_key!r}, value=..., pinned=true) "
            "keeps it."
        )
    return "verdict=merge: " + " ".join(hints) if hints else ""


def retired_next_hint(successor_key: str, restore: str) -> str:
    """The `next` of a batch entry that a later entry of the same call retired. `restore`:
    the memory.restore call that brings it back."""
    return (
        f"status=superseded: {successor_key!r}, later in this call, replaces this entry. If "
        f"both are true, bring it back: {restore}."
    )


def proposal_next_hint(namespace: str) -> str:
    """The `next` of a write stored as a proposal: who decides the row, and which reads
    return it until then."""
    return (
        f"status=proposed: an admin of namespace {namespace!r} accepts or rejects this row "
        "(memory.proposal_decide); until then memory.search returns it only with "
        "include_proposed, and memory.get by key returns it."
    )


# What a time field on a point read means, as the tool listing shows it.
KNOWN_AS_OF_HELP = "Record time: answer as a read at that instant would have."
AS_OF_HELP = "World time: answer what held on that date."


class PastTimeItem(BaseModel):
    """What an answer for a past record time or a world time says about the version it
    serves. Every field is absent from an answer to a request with no time field."""

    # What the key answers at the instants asked: `value` (the version's fields are
    # served), `redacted` (a version was held and its content has been removed),
    # `no_recorded_assertion` (nothing was held), `not_retained` (history of that time
    # is no longer kept), `withdrawn` (the version held was not in force; `status` says
    # why), `ended` (the content had ended by then) or `pending` (writes at that time may
    # still arrive).
    verdict: Verdict | None = None
    # When the version served was committed.
    recorded_at: datetime | None = None
    # When the version's content starts to hold; null when it held from an unknown time
    # until its `valid_to` (no stated start, and its anchor and first write not before
    # that end).
    valid_from: datetime | None = None
    # Where `valid_from` came from: `stated` by the writer, the time the text is
    # `anchor`ed to, or the key's `first_write`; with a null `valid_from`, where it would
    # have come from.
    valid_basis: StartBasis | None = None
    # What happened to the key after the version served: `current` (its content and
    # status are still the key's), `changed`, or `deleted`.
    since: Literal["current", "changed", "deleted"] | None = None
    # When the next version of the key was committed; None when there is none.
    superseded_at: datetime | None = None
    # False when the time the version's status took effect is not recorded.
    status_dated: bool | None = None
    # When the version's content was removed; set with `verdict: "redacted"`.
    redacted_at: datetime | None = None
    # Why the version's content was removed; set with `verdict: "redacted"`.
    redaction_reason: Annotated[str | None, CONTENT] = None
    # `refused` when the version's text matches a deletion and is not served.
    withheld: Literal["refused"] | None = None


PAST_TIME_ITEM_FIELDS: tuple[str, ...] = tuple(PastTimeItem.model_fields)


# A memory's scope fields (`fact_scope`) and the value each is left off the wire at: an
# unscoped row's payload is unchanged.
_SCOPE_WIRE_DEFAULTS: dict[str, object] = {
    "fact_scope": "everywhere",
    "fact_branch": "",
    "fact_scope_label": "",
    "fact_scope_ended": False,
}


def without_unscoped_fields(data: dict[str, Any]) -> dict[str, Any]:
    """`data` without the scope fields that hold their defaults."""
    for name, default in _SCOPE_WIRE_DEFAULTS.items():
        if data.get(name, default) == default:
            data.pop(name, None)
    return data


class PrivateNoteOptional(BaseModel):
    """What a served row says of itself when it is a person's private note; both fields are
    left out of the answer for any other row."""

    # True on a person's private note: that person, the agents that use their token and
    # their organisation's admins can read it, and the team it is about cannot.
    private: bool = Field(default=False, exclude_if=operator.not_)
    # The team's namespace the private note is about.
    private_to: str = Field(default="", exclude_if=operator.not_)

    def mark_private(self, tags: Iterable[str]) -> None:
        """Set both from the row's stored `tags`."""
        self.private_to = private_to(tags)
        self.private = bool(self.private_to)


class HoldsPrivateNotes(BaseModel):
    """An answer that can carry the caller's private notes beside the team's rows."""

    # The answer as the team's rows alone make it, set when it carries more: what a ledger
    # row filed in the team counts (`private_notes.team_part`). Never on the wire.
    _team_part: Any = PrivateAttr(default=None)


def without_past_time_fields(data: dict[str, Any], *extra: str) -> dict[str, Any]:
    """`data` without the fields only an answer for another time carries (and `extra`):
    the wire shape of a read with no time field is the one it had before them."""
    for name in (*PAST_TIME_ITEM_FIELDS, *extra):
        data.pop(name, None)
    return data

"""The built-in record schema a decision is written under: its name and its fields, and
whose decisions a new decision's writer may retire."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from datetime import datetime
from typing import Any, Final, Literal

from server.core.datetimes import as_aware_utc
from server.core.naming import named
from server.memory.domain.record_identity import KEY_HEX
from server.memory.domain.temporal_sql import past_end

SCHEMA_NAME = "decision"

# The tags a decision's memory row carries: its marker, and after decision.outcome the
# outcome-known mark and its success or failure.
DECISION_TAG = "decision"
# A rule a reader must see in full: a ban, an invariant, a stated limit (a diet, an
# allergy).
CONSTRAINT_TAG = "constraint"
OUTCOME_KNOWN_TAG = "decision:outcome-known"
SUCCESS_TAG = "decision:success"
FAILURE_TAG = "decision:failure"
# The tag on a decision row whose source document no longer says what it says;
# memory.for_file prints it beside the row's pin marker.
SOURCE_CHANGED_TAG = "source-changed"
# The tag on a decision recorded as proposed (put forward, not yet chosen or built); its
# statement reads "Proposed ..." instead of "Decided ...".
PROPOSED_TAG = "decision:proposed"
# The prefix of the tag on a decision mined from a copy of a rolling source: the earliest
# end of the windows of the copies it rests on (`window_tag`), which it is purged before.
# Reserved (record_kinds.RESERVED): only the decision extractor writes it, and a caller's is
# dropped and the stored row's kept.
WINDOW_TAG: Final = "window-expires:"
# The people tags: a decision row carries `decision:owner:<key>` and `decision:maker:<key>`
# for each person key of its current record's owner and decision maker. Reserved tags
# (record_kinds.RESERVED): a caller's are dropped in any case and the stored row's kept.
OWNER_TAG: Final = "decision:owner:"
MAKER_TAG: Final = "decision:maker:"
PEOPLE_FAMILY: Final = (OWNER_TAG, MAKER_TAG)
# The tags of a memory row as a read that serves no value serves them, over the bare
# columns of `loom.memory`: `without_people_tags` of a `high` row's tags, and any other
# row's whole. For a statement that counts or groups rows by tag.
TAGS_WITHOUT_VALUE_SQL: Final = (
    "if(sensitivity = 'high', arrayFilter(t -> NOT ("
    + " OR ".join(f"startsWith(lowerUTF8(t), '{prefix}')" for prefix in PEOPLE_FAMILY)
    + "), tags), tags)"
)
# The record keys of the owner and decision maker refs: compact JSON strings whose `keys`
# are the person keys (`decision_people.to_record`).
REF_FIELDS: Final = ("owner_ref", "decision_maker_ref")
# The texts a person erasure empties in a scrubbed version's record and its field rows.
SCRUBBED_FIELDS: Final = ("scenario", "reasoning", "outcome", "alternatives", "due_text")
# How a people field is known: quoted from a source (stated), read from a source's own
# field (field), sent with no support (asserted), sent by a person signed in (reviewed), or
# the writing agent itself (self, the decision maker only).
Basis = Literal["stated", "field", "asserted", "reviewed", "self"]
BASES: Final[tuple[Basis, ...]] = ("stated", "field", "asserted", "reviewed", "self")
# The migration that adds the lineage edge columns, loom.decision_proposals and, with this
# build, the record keys and the people tags above. A writer of any of them waits for
# every live replica to run it (tests/unit/test_decision_lineage_migration_constant.py).
DECISION_LINEAGE_MIGRATION: Final = 298
# The migration after which every live replica stamps each decision record it writes with
# the key's revision; a record carries one only once every live replica runs it
# (tests/unit/test_decision_gates.py).
DECISION_REVISION_MIGRATION: Final = 449
# The migration after which every live replica writes a decision's record and field rows
# with the removals its row carries: a decision is mined with the removals its document
# passes on only once every live replica runs it, since an older build's rewrite of the
# decision keeps them on the row and writes its record without them
# (tests/unit/test_decision_gates.py).
DECISION_REMOVALS_MIGRATION: Final = 464
# The tag on a decision read back from a merged pull request's description.
PR_SOURCE_TAG: Final = "source-kind:pr_description"
# A decision's stage: chosen, or put forward and not yet chosen or built.
Stage = Literal["decided", "proposed"]
# The hex digits of a list origin's digest a per-item decision's key adds, and of a
# scope's digest a disambiguated key adds (`decision_scope.item_key`, `disambiguated`).
ITEM_KEY_HEX: Final = 16
SCOPE_KEY_HEX: Final = 8
# A decision's memory key: `record_identity.canonical_record_key` over category and scenario,
# with a per-item decision's list origin digest and a disambiguated key's scope digest.
DECISION_KEY: Final = re.compile(
    rf"{SCHEMA_NAME}:[0-9a-f]{{{KEY_HEX}}}(?:~[0-9a-f]{{{ITEM_KEY_HEX}}})?"
    rf"(?:~s[0-9a-f]{{{SCOPE_KEY_HEX}}})?"
)


def is_decision_key(text: str) -> bool:
    """Whether `text` is a decision key exactly, lower-case hex."""
    return DECISION_KEY.fullmatch(text) is not None


# A per-item decision's key carries its list origin's digest after the namespace key.
_ITEM_KEY: Final = re.compile(rf"~[0-9a-f]{{{ITEM_KEY_HEX}}}(?:~|$)")


def is_item_key(text: str) -> bool:
    """Whether `text` is a per-item decision's key: a decision key with a list origin's
    digest (`decision_scope.item_key`)."""
    return is_decision_key(text) and _ITEM_KEY.search(text) is not None


# A per-item decision's key where a text holds it, its `:` and `~` as written or
# percent-encoded: `addresses.decision_address` writes the key's `:` as `%3A`.
_ITEM_KEY_WITHIN: Final = re.compile(
    rf"{SCHEMA_NAME}(?::|%3[Aa])[0-9a-f]{{{KEY_HEX}}}(?:~|%7[Ee])[0-9a-f]{{{ITEM_KEY_HEX}}}"
)


def names_item_key(text: str) -> bool:
    """Whether `text` holds a per-item decision's key (`is_item_key`), whole or within it:
    the key, a decision's address (`decision:<collection>/decision%3A<hex>~<hex>`), a
    citation (`memory:<collection>/<key>`) or a text that quotes one. Each carries the
    digest of the key's list origin. A key spelled in upper case is no key the server
    writes or reads."""
    return _ITEM_KEY_WITHIN.search(text) is not None


def is_people_tag(tag: str) -> bool:
    """Whether `tag` is a people tag: under a prefix of `PEOPLE_FAMILY`, in any case, as a
    write drops a caller's."""
    return tag.lower().startswith(PEOPLE_FAMILY)


def without_people_tags(tags: Iterable[str] | None) -> list[str]:
    """`tags` less the people tags, in their order: what a read serves of a `high`
    decision's tags when it serves the row without its value. A people tag names the
    decision's owner or decision maker; the read by key that serves the value, an audited
    read, serves the tags whole."""
    return [t for t in tags or () if not is_people_tag(t)]


def may_retire(user_id: str, session_id: str, writer_user_id: str, writer_session_id: str) -> bool:
    """Whether a new decision's writer may retire a decision row of (`user_id`,
    `session_id`) at another key: a team row, or the writer's own, of its user in no
    session or the writer's."""
    user, session = named(user_id), named(session_id)
    team = user is None and session is None
    return team or (user == named(writer_user_id) and session in (None, named(writer_session_id)))


def window_tag(ends: datetime) -> str:
    """The `WINDOW_TAG` of a copy whose window ends at `ends`, in UTC to the second, so two
    of them compare as their times do."""
    return f"{WINDOW_TAG}{as_aware_utc(ends):%Y-%m-%dT%H:%M:%SZ}"


def windowed(tags: Collection[str]) -> bool:
    """Whether a row's `tags` hold a `WINDOW_TAG`: its text rests on a rolling copy."""
    return any(t.startswith(WINDOW_TAG) for t in tags)


def is_decision(memory_type: str, tags: Collection[str]) -> bool:
    """A row typed `decision`, or tagged so."""
    return memory_type == SCHEMA_NAME or DECISION_TAG in tags


def outcome_open(
    tags: Collection[str], expires_at: datetime | None, valid_to: datetime | None
) -> bool:
    """Whether an active decision row is still open: no outcome is known (no
    OUTCOME_KNOWN_TAG) and it is inside its time now, neither expired nor past its stated
    validity (`temporal_sql.past_end`). `store.decision_owners.open_owned_sql` states the
    same of a stored row."""
    return OUTCOME_KNOWN_TAG not in tags and not past_end(expires_at, valid_to)


def is_whole_row(memory_type: str, tags: Collection[str]) -> bool:
    """A decision or a constraint: read in full, never by its first sentence, so the
    pre-edit block prints it whole and a search excerpt serves it as stored."""
    return is_decision(memory_type, tags) or CONSTRAINT_TAG in tags


# category + scenario identify a decision: re-deciding the same scenario supersedes the
# earlier record (history keeps it), which is what "what is our current decision on X"
# needs; precedent search still sees every decision row because memory.search reads the
# memory plane, not the record.
SCHEMA_FIELDS: list[dict[str, Any]] = [
    {
        "name": "category",
        "type": "string",
        "required": True,
        "identity": True,
        "description": "Decision class, e.g. vendor_selection, deploy, triage.",
    },
    {
        "name": "scenario",
        "type": "string",
        "required": True,
        "identity": True,
        "description": "What was being decided, as the deciding agent framed it.",
    },
    {
        "name": "reasoning",
        "type": "string",
        "required": True,
        "description": "Why this outcome — the rationale as stated at decision time.",
    },
    {
        "name": "outcome",
        "type": "string",
        "required": True,
        "description": "The verdict: what was chosen or done.",
    },
    {
        "name": "alternatives",
        "type": "string",
        "description": "Options considered and not chosen, newline-separated.",
    },
    {
        "name": "confidence",
        "type": "number",
        "description": "Decider's confidence in the outcome, 0..1.",
    },
    {"name": "decision_maker", "type": "string", "description": "Agent or person who decided."},
    {
        "name": "run_id",
        "type": "string",
        "description": "The run (run.begin) in which the decision was made.",
    },
    {
        "name": "realized_outcome",
        "type": "string",
        "description": "What actually happened, written later by decision.outcome.",
    },
    {
        "name": "success",
        "type": "boolean",
        "description": "Whether the realized outcome matched the intent.",
    },
    # Optional only from here on: `kind_records.ensure_kind_schema` adds these to a
    # namespace's active schema, and a build that predates them writes records without them.
    {
        "name": "answered_via",
        "type": "string",
        "description": "How the answer came: dashboard, cli, in_session, mcp, agent_http or http.",
    },
    {
        "name": "addressed_to",
        "type": "string",
        "description": "The person the question was for, human:…; empty when for anyone.",
    },
    {
        "name": "question_id",
        "type": "string",
        "description": "The question task this decision answers.",
    },
    # The people fields: who decided and how that is known, who carries it out, and when it
    # is due. A `*_ref` is a compact JSON string {name, keys, group}: the person keys (keyed
    # hashes, never an address) and a group's entity address (decision_people.to_record).
    # Only the server sets a basis.
    {
        "name": "decision_maker_basis",
        "type": "string",
        "enum_values": list(BASES),
        "description": "How the decision maker is known: stated, field, asserted, reviewed, self.",
    },
    {
        "name": "decision_maker_ref",
        "type": "string",
        "description": "The decision maker as JSON {name, keys, group}.",
    },
    {"name": "owner", "type": "string", "description": "Who carries the decision out."},
    {
        "name": "owner_basis",
        "type": "string",
        "enum_values": [b for b in BASES if b != "self"],
        "description": "How the owner is known: stated, field, asserted or reviewed.",
    },
    {
        "name": "owner_ref",
        "type": "string",
        "description": "The owner as JSON {name, keys, group}.",
    },
    {"name": "due", "type": "string", "description": "When it is due, an ISO date, as quoted."},
    {
        "name": "due_basis",
        "type": "string",
        "enum_values": [b for b in BASES if b != "self"],
        "description": "How the due date is known: stated, field, asserted or reviewed.",
    },
    {"name": "due_text", "type": "string", "description": "The due date as its source words it."},
    # Where the version comes from and what happened to it since.
    {
        "name": "scope",
        "type": "string",
        "description": "Empty for a decision of the whole namespace; else the narrower scope's id.",
    },
    {
        "name": "origin_item",
        "type": "string",
        "description": "The address of the item a decision of a narrower scope came from.",
    },
    {
        "name": "source_gone",
        "type": "boolean",
        "description": "A version a person stood behind whose only source was removed for privacy.",
    },
    {
        "name": "rederived_from",
        "type": "string",
        "description": "The lineage addresses a re-derived version was restated from.",
    },
    {
        "name": "scrubbed",
        "type": "boolean",
        "description": "An earlier version whose people fields an erasure emptied.",
    },
    {
        "name": "revision",
        "type": "integer",
        "description": "The key's revision when this record became current.",
    },
]

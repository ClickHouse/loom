"""What a copy rule selects, and how a stored rule's conditions are read.

A copy rule belongs to the namespace it writes into and names a source namespace of
the same org. Its conditions are typed and all of them must hold. A condition this
build does not know makes the rule unreadable, never wider: reading it as the
conditions that remain would select more than its owner saved.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError, model_validator

from server.core.datetimes import to_naive_utc_second
from server.core.input_bounds import ClosedModel
from server.core.principals import HUMAN_PREFIX
from server.memory.domain import trust
from server.memory.domain.decision_filters import names_people
from server.memory.domain.labels import LabelSet, RowLabel, row_label
from server.memory.domain.temporal_sql import SERVED_STATUSES

# A rule's id names it in the audit subject and on a command line.
# not a setting: an id stored under one pattern must stay addressable under the next
RULE_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
# Live rules a namespace holds, at most: one list answer reads them all.
# not a setting: a namespace is fed by a handful of rules; a higher ceiling tunes nothing
MAX_RULES = 100
# Source memories one evaluation judges, at most; the answer says when more matched.
# An evaluation is one bounded read of the source, and a higher bound makes every call
# read more.
# not a setting: a rule that selects more is narrowed by its owner
MAX_CANDIDATES = 1000
# Undecided proposals one rule holds in its destination under one label, at most: those
# every reader of the destination reads, and those of each other label apart, beside
# those that replace a proposal every reader reads (`LabelBound`). A run writes up to the
# room the first leave and defers the rest, so a run stays inside its latency budget, and
# a reviewer faces at most this many of the rule's proposals for each label they read:
# one who reads every label faces this many times one more than the labels the rule's
# copies carry.
# not a setting: the owner narrows a rule that proposes more than its reviewers decide
MAX_PENDING = 25
# Copies whose source stopped matching that one answer lists; all of them are counted.
# not a setting: the list is a sample for the reader, the count is exact
STOPPED_LISTED = 100
# The most readers a `served_to` condition asks for: the count of a memory's readers is
# kept to this many names.
# not a setting: a team namespace's readers are counted in tens; the bound caps the count's state
MAX_SERVED_READERS = 20
# The longest window a `served_to` condition looks back over, in days.
# `retention_read_receipts_days` accepts no fewer days, so a window never outlives the
# receipts it counts.
# not a setting: the setting's floor follows it (tests/unit/test_retention_overrides.py)
MAX_SERVED_DAYS = 90
# Types whose rows are not copied one by one: a profile is one person's, and a
# definition is published through its own review.
UNCOPIED_TYPES = frozenset({"profile", "definition"})

# The event type of the audit row a preview or a run of a rule leaves in the
# destination namespace.
RUN_EVENT = "memory.copy_rule.run"
# The audit and ledger rows that name a copy's source namespace in `from_namespace`: a
# rule's runs, its saves, and a copy made by `memory.copy_to` or `memory.cross_promote`.
# A reader of either is told the source only when it reads it (`caller_audit_subject`).
SOURCE_NAMING_EVENTS = frozenset(
    {RUN_EVENT, "memory.copy_rule.set", "memory.copy_to", "memory.cross_promote"}
)
# The fields of such a row that name the source: its namespace, and the id of the source
# row a cross-namespace promotion copied.
SOURCE_FIELDS = ("from_namespace", "from_memory_id")
# The arguments of such a call's ledger row that name the source: the request's
# `from_namespace`, and a run answer's, which the ledger keeps as `out_from_namespace`.
LEDGER_SOURCE_FIELDS = ("from_namespace", "out_from_namespace")
# The ledger rows that name a source in those arguments: a copy's, and a skill fork's
# and a procedure fork's, filed under the fork's namespace with the original's in
# `from_namespace`.
LEDGER_SOURCE_EVENTS = SOURCE_NAMING_EVENTS | {"skill.fork", "procedure.fork"}
# The argument that names the org of the source: a copy's call sends its own org there,
# and a `procedure.fork` can name a namespace of another org; blank or absent there is the
# row's own org.
LEDGER_SOURCE_ORG = "from_org"
# The fields of a run's subject that record a write into the destination, and who and
# what made the run: every reader of the destination reads them, but the source's name,
# which `unnamed_source` blanks for a caller who does not read the source and, in a
# run's subject, for one it does not serve the counts.
RUN_SUBJECT_KEPT = (
    "rule_id",
    "revision",
    "conditions_sha256",
    "from_namespace",
    "dry_run",
    "applied",
    "pending",
    "applied_rows",
    "trigger",
    "executed_as",
    "authorized_by",
)
# The fields that count the source namespace's memories, `failed` among them, a write
# that left no row in the destination. A run's answer to a requester who does not read
# the source nulls them, `failed` aside, which it answers 0 (`copy_rules._withheld`),
# and its audit subject drops them (`scoped_run_subject`) for a caller who does not read
# the source or does not hold every removal entry of it
# (`failure_reason.caller_audit_subject`).
RUN_SUBJECT_WITHHELD = (
    "matched",
    "would_apply",
    "failed",
    "noop",
    "refused",
    "already_copied",
    "truncated",
    "reasons",
)


def scoped_run_subject(subject: Mapping[str, Any]) -> dict[str, Any]:
    """A run's audit subject for a caller who does not read the rule's source, or does
    not hold every removal entry of it: the kept fields it holds, as stored, and the
    mark that the source counts are withheld. A field in neither tuple is dropped, so
    one a later change adds is withheld until it is classed."""
    kept = {name: subject[name] for name in RUN_SUBJECT_KEPT if name in subject}
    return {**kept, "source_counts": "withheld"}


def unnamed_source(
    fields: Mapping[str, Any], names: tuple[str, ...] = SOURCE_FIELDS
) -> dict[str, Any]:
    """`fields` with each of `names` it holds blanked."""
    return {**fields, **{name: "" for name in names if name in fields}}


_Text = Annotated[str, Field(min_length=1, max_length=256)]


class ServedTo(ClosedModel):
    """Memories whose current content was served to at least `readers` readers other
    than the memory's writer within the last `within_days` days."""

    # Distinct readers other than the writer, 1 to 20.
    readers: int = Field(ge=1, le=MAX_SERVED_READERS)
    # The window the reads fall in, in days before the evaluation, 1 to 90.
    within_days: int = Field(ge=1, le=MAX_SERVED_DAYS)


class CopyRuleConditions(ClosedModel):
    """Predicates over the source namespace's live memories; every one given must hold.

    `memory_type`, `key_prefix`, `tags_all` and `tags_any` select as the same fields of
    a `memory.apply` filter do. `pinned` and `verified` select rows that are pinned or
    verified. `updated_within_days`, `agent` and `served_to` only narrow: a rule needs
    one of the other six, so it never selects a whole namespace, everything one agent
    wrote or everything that was read.
    """

    # Memories of this type; `profile` and `definition` are refused.
    memory_type: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    # Memories whose key starts with this prefix, at most 256 characters.
    key_prefix: _Text | None = None
    # Memories carrying every tag listed, at most 50 tags.
    tags_all: list[_Text] = Field(default_factory=list, max_length=50)
    # Memories carrying at least one tag listed, at most 50 tags.
    tags_any: list[_Text] = Field(default_factory=list, max_length=50)
    # Pinned memories; true is the only value.
    pinned: Literal[True] | None = None
    # Verified memories; true is the only value.
    verified: Literal[True] | None = None
    # Memories updated within this many days, 1 to 3650; it only narrows a rule.
    updated_within_days: int | None = Field(default=None, ge=1, le=3650)
    # Memories one agent label of the source namespace wrote; it only narrows a rule.
    agent: _Text | None = None
    # Memories whose current content read receipts show was served to this many readers
    # other than the writer within this many days; it only narrows a rule, and needs
    # read receipts on.
    served_to: ServedTo | None = None

    @model_validator(mode="after")
    def _selects(self) -> CopyRuleConditions:
        if self.memory_type in UNCOPIED_TYPES:
            raise ValueError(f"a copy rule does not select memory_type {self.memory_type!r}")
        if not (
            self.memory_type
            or self.key_prefix
            or self.tags_all
            or self.tags_any
            or self.pinned
            or self.verified
        ):
            raise ValueError(
                "conditions need one of memory_type, key_prefix, tags_all, tags_any, "
                "pinned or verified"
            )
        return self


def canonical(conditions: CopyRuleConditions) -> str:
    """The conditions as stored: set fields only, tags sorted without repeats, keys in
    order. Two bodies that select the same rows store the same text, so a revision
    number names one selection."""
    body = conditions.model_dump(exclude_none=True)
    for field in ("tags_all", "tags_any"):
        tags = sorted(set(body.pop(field)))
        if tags:
            body[field] = tags
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def stored_conditions(text: str) -> tuple[dict[str, Any], bool]:
    """A stored rule's conditions and whether this build can evaluate them. Text that
    is not a JSON object reads as no conditions, unreadable."""
    try:
        body = json.loads(text)
    except ValueError:
        return {}, False
    if not isinstance(body, dict):
        return {}, False
    try:
        CopyRuleConditions.model_validate(body)
    except ValidationError:
        return body, False
    return body, True


def schedule_live(row: Mapping[str, Any]) -> bool:
    """Whether the stored rule `row` may run unattended: it holds a schedule its owner
    consented to at the revision the rule is at, and the rule is enabled and not
    deleted. A row with hours and no consent time holds no schedule."""
    return (
        int(row["schedule_hours"]) > 0
        and int(row["schedule_revision"]) == int(row["revision"])
        and row["schedule_consented_at"] is not None
        and bool(row["enabled"])
        and row["tombstoned_at"] is None
    )


# What starts a run nobody is present for: the rule's schedule, or a request for one run.
UNATTENDED_TRIGGERS = ("schedule", "request")
# What starts any run: those, or the owner, who runs the rule themselves (`manual`).
RUN_TRIGGERS = (*UNATTENDED_TRIGGERS, "manual")
# The outcomes of a run and the reason codes each one takes: the closed set
# `loom.memory_copy_rule_runs` stores. `ran` evaluated the rule and proposed what its
# bound allowed; `waiting` proposed nothing, the rule holding its bound of undecided
# proposals when the run started; `refused` is a state the owner or an administrator
# changes; `failed` is the server's, and is tried again.
RUN_REASONS: dict[str, tuple[str, ...]] = {
    "ran": ("",),
    "waiting": ("deferred",),
    "refused": (
        # The owner no longer reads the source or writes the destination by a grant, or
        # no longer reads a namespace the default label of either names.
        "owner_lost_access",
        # The owner was revoked or deactivated after the consent.
        "owner_revoked",
        # The source or the destination, or a namespace the default label of either names,
        # is restricted.
        "restricted",
        # The rule selects more than `MAX_CANDIDATES` memories.
        "rule_too_wide",
        # A condition on recorded reads cannot be checked: read receipts are off.
        "usage_unavailable",
        # The stored conditions hold one this build does not know.
        "conditions_unreadable",
    ),
    "failed": (
        # The owner's access could not be read, or a label scope or label state the run
        # reads is unverified.
        "standing_unverified",
        # The read of recorded reads failed.
        "usage_unavailable",
        # Any other failure; the server log holds it.
        "error",
    ),
}
# A rule whose last run failed is due again this long after that run's
# start, whatever its interval.
# not a setting: one retry an hour is the pace of the shortest interval a rule takes
RETRY_AFTER_FAILED = timedelta(hours=1)


def counted_run(
    run: Mapping[str, Any] | None, rule_created_at: datetime
) -> Mapping[str, Any] | None:
    """`run`, a rule id's stored run row, when it is a run of the rule now stored under
    that id. A rule saved again after a delete gets a new `created_at`, and a run that
    started before it belongs to the deleted rule: None, as for an id that never ran."""
    if run is None or run["started_at"] < rule_created_at:
        return None
    return run


def next_due(
    *,
    live: bool,
    every_hours: int,
    consented_at: datetime | None,
    last_started_at: datetime | None,
    last_outcome: str,
) -> datetime | None:
    """When a rule is next due to run unattended; a time in the past means it is due.
    None unless its schedule is live (`schedule_live`). A rule that never ran is due at
    its owner's consent. After a run it is due one interval after that run's start, or
    `RETRY_AFTER_FAILED` after it when the run failed."""
    if not live or consented_at is None:
        return None
    if last_started_at is None:
        return consented_at
    if last_outcome == "failed":
        return last_started_at + RETRY_AFTER_FAILED
    return last_started_at + timedelta(hours=every_hours)


def updated_since(conditions: CopyRuleConditions, now: datetime) -> datetime | None:
    """The oldest `updated_at` that `updated_within_days` selects, to the second as the
    column holds it; None when the rule does not state the condition. `now` is naive
    UTC."""
    if conditions.updated_within_days is None:
        return None
    return to_naive_utc_second(now) - timedelta(days=conditions.updated_within_days)


def served_since(conditions: CopyRuleConditions, now: datetime) -> datetime | None:
    """The oldest receipt time that `served_to` counts, to the second as the column
    holds it; None when the rule does not state the condition. `now` is naive UTC."""
    if conditions.served_to is None:
        return None
    return to_naive_utc_second(now) - timedelta(days=conditions.served_to.within_days)


def served_to_enough(conditions: CopyRuleConditions, row: Any, readers: frozenset[str]) -> bool:
    """Whether `readers`, the readers the receipts name for the current content of
    `row` in lower case, meet the rule's `served_to`: enough of them besides the row's
    writer. A row's actor carries a kind and a receipt's reader does not, so the writer
    is compared by subject, an operator's by its actor whole (`trust.author_of`); a
    pipeline's row has no writer to leave out. True for a rule without the condition."""
    if conditions.served_to is None:
        return True
    writer = trust.author_of(row.actor or "").lower()
    others = readers - {writer} if writer else readers
    return len(others) >= conditions.served_to.readers


def verified_by_another(row: Any) -> bool:
    """Whether a person other than the row's writer attested the row's current content:
    the one signal a writer cannot produce alone. A service account's attestation, the
    writer's own (in any case: a decision's attestation is stored case-folded) and one
    bound to an earlier hash do not count."""
    by = row.verified_by or ""
    return (
        trust.attests(by, row.verified_sha256, row.content_sha256)
        and by.startswith(HUMAN_PREFIX)
        and trust.fold_principal(by) != trust.fold_principal(row.actor or "")
    )


def served_reviewed(row: Any) -> bool:
    """Whether a search that keeps reviewed rows only serves `row`, a memory row's current
    head: it is live, of a status a default search serves, and `verified_by_another`
    (which a head with no stored content hash never is)."""
    return row.tombstoned_at is None and row.status in SERVED_STATUSES and verified_by_another(row)


def holds_people_tag(conditions: CopyRuleConditions) -> bool:
    """Whether the conditions' tags hold a people tag (`decision_filters.names_people`).
    Such conditions select no `high` memory: a people tag names a decision's owner or
    decision maker, and a rule copies no `high` value, so it selects none by its people."""
    return names_people((*conditions.tags_all, *conditions.tags_any))


def matches(conditions: CopyRuleConditions, row: Any, now: datetime) -> bool:
    """Whether `row` meets every condition stated on the row itself, as
    `server.memory.store.copy_rules.conditions_where` selects it in ClickHouse. `now`
    is naive UTC. `served_to` is judged from read receipts (`served_to_enough`), never
    here."""
    c = conditions
    tags = set(row.tags or [])
    since = updated_since(c, now)
    return (
        (c.memory_type is None or row.memory_type == c.memory_type)
        and (c.key_prefix is None or row.memory_key.startswith(c.key_prefix))
        and set(c.tags_all) <= tags
        and (not c.tags_any or bool(tags & set(c.tags_any)))
        and not (row.sensitivity == "high" and holds_people_tag(c))
        and (not c.pinned or bool(row.pinned))
        and (not c.verified or verified_by_another(row))
        and (since is None or to_naive_utc_second(row.updated_at) >= since)
        and (c.agent is None or row.agent == c.agent)
    )


def rules_claim(org: str, namespace: str) -> str:
    """Serialize publication consent checks with changes to the team's rules."""
    return "copy-rules:" + json.dumps([org, namespace])


# The label a proposal is stored under, which decides who reads it: the name it is stored
# in (the destination or its derived shadow), its label set, its entries and its removals.
LabelKey = tuple[str, int, tuple[str, ...], tuple[str, ...]]
# The name a source memory is stored under and the label columns it carries
# (`labels.row_label`). Within one run they decide its copy's label, with the rule's
# destination and its owner, which the run holds.
SourceKey = tuple[str, RowLabel]


def label_key(
    namespace: str, label_set_id: int, entries: Iterable[str], removed: Iterable[str]
) -> LabelKey:
    """The label of a row stored under `namespace` with those label columns."""
    return (str(namespace), int(label_set_id), tuple(map(str, entries)), tuple(map(str, removed)))


def source_key(row: Any) -> SourceKey:
    """The name the source memory `row` is stored under and its label columns."""
    return (str(row.namespace), row_label(row))


class LabelBound:
    """A rule's undecided proposals under each label some reader of the destination does
    not read, as one run writes them: at most `MAX_PENDING` a label, beside those that
    replace an undecided proposal every reader reads (`shared`). Whether a proposal of one
    label is written turns on the proposals of that label alone, which every reader of the
    proposal reads too, and on the proposals every reader reads. A run holds the rule's
    claim, so no other run writes while it does, and the counts its evaluation read, with
    the proposals it writes, bound the rule's undecided proposals from above: a reviewer
    who decides one meanwhile lowers the real count, never raises it.

    The run's writes keep the label each copy they labelled carries (`keep_label`), by its
    source's name and label columns (`source_key`), so the run knows the label of a later
    candidate's copy before it writes (`copy_of`): one whose label holds its bound waits
    with no write, and a failed write is known to be of a copy some reader does not read.
    The run's audit row carries every such label (`entries`). A write computes a copy's
    label before it first judges that label's bound, so whatever the bound decides, the
    row carries the label, and only a reader of the label, who can count its proposals, is
    served the row."""

    def __init__(self, held: Mapping[LabelKey, int], shared: Iterable[str]) -> None:
        self._held = Counter(held)
        self._shared = frozenset(shared)
        self._copies: dict[SourceKey, tuple[LabelKey | None, LabelSet]] = {}
        # Every label kept but the one every reader reads, in the order first kept, still
        # listed where a later write of the same source key kept another in its place.
        self._computed: dict[LabelKey, None] = {}

    def keep_label(self, source: Any, key: LabelKey | None, label: LabelSet) -> None:
        """Keep `label`, the label a write computed for the copy of the source memory
        `source`, and `key`, the label's bound, None for a copy every reader of the
        destination reads."""
        self._copies[source_key(source)] = (key, label)
        if key is not None:
            self._computed[key] = None

    def copy_of(self, source: Any) -> tuple[LabelKey | None, LabelSet] | None:
        """The bound and the label a write of this run computed for the copy of a source
        memory of `source`'s name and label columns, or None when no write computed one."""
        return self._copies.get(source_key(source))

    def replaces_shared(self, replaces: str) -> bool:
        """Whether `replaces`, the copy the evaluation judged a write beside, is an
        undecided proposal every reader of the destination reads, which the write would
        replace or supersede."""
        return replaces in self._shared

    def waits(self, key: LabelKey, replaces: str) -> bool:
        """Whether a proposal of the label `key`, judged beside the copy `replaces`, waits:
        the rule holds `MAX_PENDING` undecided proposals of the label, and the proposal
        replaces no undecided proposal every reader reads (`replaces_shared`). Such a
        replacement is written whatever the label holds, so whether the run record counts
        a proposal as replaced turns on no label's bound."""
        return self._held[key] >= MAX_PENDING and not self.replaces_shared(replaces)

    def took(self, key: LabelKey) -> None:
        """Count a proposal written under the label `key`."""
        self._held[key] += 1

    def entries(self) -> list[dict[str, Any]]:
        """The label entry of each label a write of the run computed for a copy some reader
        of the destination does not read (`keep_label`), once each."""
        return [
            {
                "namespace": name,
                "label_set_id": label_set_id,
                "input_namespaces": list(entries),
                "reach_removed": list(removed),
            }
            for name, label_set_id, entries, removed in self._computed
        ]

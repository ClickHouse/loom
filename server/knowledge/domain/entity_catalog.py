"""Entity catalogues (docs/features/knowledge.md#entity-catalogues): a named operation of
an approved live source, declared in the source's spec to refresh the records of one
entity kind on a schedule.

A declaration names the operation, the kind and which of the operation's columns hold
the record key, names, aliases, match keys and identity attributes. A run keeps only
those columns of its live call's rows (`declared_columns`), and `project_rows` builds each
record from them with the kind's one record builder (`entity_kinds.record_input`), so
nothing else an operation answers is ever copied. A catalogue's state lives in one
`loom.code_index_state` row (`CatalogState`): its last accepted counts per partition, its
failures and the time of its last attempt, which `is_due` reads so a failing catalogue
waits for its next refresh. Two failed runs in a row make it `stale` and change no count.

Each run passes a removal guard per partition (`guard`): a partition seen for the first
time, or whose count is at least the keep ratio of its last accepted count, is accepted
and applied in full; any other, a vanished one included, is held, and its previous records
stay current until a namespace admin confirms the new count (`confirmed`) or enough later
runs agree with it.

Pure: no I/O. `project_rows` hashes match keys, so its caller loads the entity hash key
first, as `put_records` does.
"""

from __future__ import annotations

import math
import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.core import hashing
from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.core.keyed_hash import contains_contact
from server.core.listed_names import quoted_name
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import LegResult, Operation
from server.memory.domain.entity_kinds import (
    PUT_ROWS_MAX,
    EntitySpec,
    RecordInput,
    RecordRefused,
    address_of,
    record_input,
)

# schemas/migrations/428_entity_catalog_gate.sql: a spec with catalogues and an entity
# kind with a live binding are stored, and catalogues run, only once every live replica
# runs it.
ENTITY_CATALOG_MIGRATION: Final = 428
# not a setting: the partitions a catalogue's state row holds, a run's own with those
# earlier runs left; a run past it fails as too_many_partitions
PARTITIONS_MAX: Final = 1_000
# The state row's key: `entity_catalog:<source_name>:<operation>`.
STATE_PREFIX: Final = "entity_catalog:"
# The origin a catalogue's records are owned by: `catalog:<source_name>/<operation>`.
ORIGIN_PREFIX: Final = "catalog:"
# A run's outcome the next refresh retries; a second one in a row makes the catalogue stale.
STALE_AFTER: Final = 2
# not a setting: later runs agree with a held partition's proposal within 1% of it, or
# within one row
AGREE_TOLERANCE: Final = 0.01
# not a setting: the confirmations a state row keeps, the latest last
CONFIRMATIONS_KEPT: Final = 50


@dataclass(frozen=True, slots=True)
class CatalogueRef:
    """A declaration of an approved spec, with the registration it belongs to."""

    org: str
    namespace: str
    source_name: str
    spec_digest: str
    decl: CatalogueDeclaration

    @property
    def key(self) -> str:
        return catalogue_key(self.source_name, self.decl.operation)

    @property
    def origin(self) -> str:
        return origin_of(self.key)


def catalogue_of(origin: str) -> tuple[str, str] | None:
    """The live source and operation of the catalogue that owns records as `origin`; None
    for another writer's origin, an identity stream's."""
    if not origin.startswith(ORIGIN_PREFIX):
        return None
    source, slash, operation = origin.removeprefix(ORIGIN_PREFIX).partition("/")
    return (source, operation) if slash else None


@dataclass(frozen=True, slots=True)
class Declarations:
    refs: list[CatalogueRef]
    # False when the read hit its cap or held a declaration this build cannot read:
    # absence then proves nothing, so no catalogue is marked removed.
    complete: bool


# ---- validation of a declaration


@dataclass(frozen=True, slots=True)
class Problem:
    code: str
    operation: str
    text: str


def validate_declaration(
    decl: CatalogueDeclaration,
    kind: EntitySpec | None,
    op: Operation | None,
    credential_mode: str,
    namespace: str,
    state: CatalogState | None = None,
) -> list[Problem]:
    """Every problem of `decl` in a spec whose operation of that name is `op`, which runs
    under `credential_mode` (its own, else its registration's), in `namespace` whose kind
    of that name is `kind`, the catalogue's stored state being `state`; [] for a
    declaration a catalogue can run."""
    name = decl.operation
    found: list[Problem] = []

    def problem(code: str, text: str) -> None:
        found.append(Problem(code, name, f"catalogue {name}: {text}"))

    if op is None:
        problem("catalogue_operation_unknown", f"the spec declares no operation {name}")
    else:
        if any(p.required for p in op.params):
            problem(
                "catalogue_operation_parameters",
                "the operation has parameters with no default; a catalogue runs it with none",
            )
        if op.audience:
            problem(
                "catalogue_operation_audience",
                "the operation has an audience; a catalogue's records are read by every "
                "reader of the namespace",
            )
    if credential_mode in PERSON_MODES:
        problem(
            "catalogue_needs_service_identity",
            "the operation reads with each caller's credential; a catalogue refreshes "
            "under the registration's service identity",
        )
    if kind_changed(state, decl.entity_kind):
        problem(
            "catalogue_kind_changed",
            f"its records are of entity kind {records_kind(state)}, which a catalogue keeps; "
            f"declare {decl.entity_kind} on another operation, and drop this catalogue so its "
            "records retire",
        )
    if kind is None:
        problem(
            "catalogue_kind_unknown",
            f"entity kind {decl.entity_kind} is not registered in namespace "
            f"{quoted_name(namespace)}",
        )
    else:
        stored = set(kind.identity_attributes) | set(kind.context)
        named = set(decl.identity_attributes) | set(decl.columns.attributes)
        for attr in sorted(named - stored):
            problem(
                "catalogue_attribute_not_identity",
                f"{attr} is not an identity attribute of entity kind {decl.entity_kind}; a "
                "catalogue stores only the kind's identity_attributes and context",
            )
        if diff := set(decl.identity_attributes) ^ set(decl.columns.attributes):
            problem(
                "catalogue_attribute_unmapped",
                "identity attributes and columns.attributes must name the same attributes "
                f"({', '.join(sorted(diff))})",
            )
        keys = {m.name for m in kind.match_keys}
        for match in sorted(set(decl.columns.match_keys) - keys):
            problem(
                "catalogue_match_key_unknown",
                f"entity kind {decl.entity_kind} declares no match key {match}",
            )
    if op is not None:
        answered = {column for column, _ in op.columns}
        for column in sorted(declared_columns(decl) - answered):
            problem("catalogue_column_unknown", f"the operation returns no column {column}")
    return found


def declared_columns(decl: CatalogueDeclaration) -> set[str]:
    """Every column a run reads of each row: the only ones it ever copies."""
    c = decl.columns
    out = {c.key, *c.names, *c.aliases, *c.match_keys.values(), *c.attributes.values()}
    if decl.partition_column:
        out.add(decl.partition_column)
    return out


# ---- a run's rows as records


@dataclass(frozen=True, slots=True)
class Projected:
    records: list[RecordInput]
    # Rows kept per partition.
    partitions: dict[str, int]
    # duplicate_key, each RecordRefused reason, contact and address_invalid: counts only,
    # never a value.
    counts: Counter[str] = field(default_factory=Counter)


def _text(value: Any) -> str:
    """A cell as a record value: a string as it is, a number or a boolean in its JSON
    form, anything else ''."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    return ""


def _alias_addresses(kind: str, values: Sequence[str]) -> tuple[list[str], int]:
    """The addresses of alias values, each another key of `kind`, and how many held a
    contact, which no address holds and is dropped. RecordRefused (`alias_invalid`) for a
    value no address of the kind can hold."""
    out: list[str] = []
    contacts = 0
    for v in values:
        if contains_contact(v):
            contacts += 1
            continue
        try:
            out.append(address_of(kind, v))
        except ValueError:
            raise RecordRefused("alias_invalid", "aliases") from None
    return out, contacts


def project_rows(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    decl: CatalogueDeclaration,
    kind: EntitySpec,
    org: str,
) -> Projected:
    """The records of `rows`, whose cells are in the order of `columns`, each built from
    the declared columns alone by `entity_kinds.record_input`: the first row of a key, in
    the form its address holds, wins, and a row the builder refuses is counted under its
    reason and kept out."""
    c = decl.columns
    declared = declared_columns(decl)
    # The position of each declared column: no other cell of a row is read.
    at = {name: i for i, name in enumerate(columns) if name in declared}
    counts: Counter[str] = Counter()
    records: list[RecordInput] = []
    partitions: Counter[str] = Counter()
    seen: set[str] = set()
    for row in rows:
        cells = {col: v for col, i in at.items() if (v := _text(row[i]))}
        try:
            aliases, contacts = _alias_addresses(
                decl.entity_kind, [cells[col] for col in c.aliases if col in cells]
            )
            rec = record_input(
                org,
                decl.entity_kind,
                kind,
                key=cells.get(c.key, ""),
                names=[cells[col] for col in c.names if col in cells],
                aliases=aliases,
                match_values={n: [cells[col]] for n, col in c.match_keys.items() if col in cells},
                attributes={a: cells[col] for a, col in c.attributes.items() if col in cells},
                partition=cells.get(decl.partition_column or "", ""),
            )
        except RecordRefused as r:
            counts[r.reason] += 1
            continue
        if rec.key in seen:
            counts["duplicate_key"] += 1
            continue
        seen.add(rec.key)
        counts.update(rec.dropped)
        counts["contact"] += contacts
        records.append(rec)
        partitions[rec.partition] += 1
    return Projected(records, dict(partitions), +counts)


def accepted(projected: Projected, refused_rows: Collection[int]) -> Projected:
    """`projected` with each partition counting only the records the write took, given
    the positions of those it refused; a partition whose every record was refused counts
    0."""
    partitions = dict.fromkeys(projected.partitions, 0)
    for i, rec in enumerate(projected.records):
        if i not in refused_rows:
            partitions[rec.partition] += 1
    return Projected(projected.records, partitions, projected.counts)


def classify(result: LegResult) -> str:
    """'' for a run that read the whole catalogue, else the failure code stored as
    `last_error`. A truncated run is a failure: one cut at the run's row bound of
    `PUT_ROWS_MAX` rows, or past it, is `row_cap`; one cut short of it at a bound of the
    operation or its source (a mapped operation's `max_rows` or the rows its source worker
    trims to `max_result_bytes`, each applied before Loom reads a row, a cell past its
    size, a series bound, the engine's own bound) is `operation_cap`; one whose answer was
    past a byte bound as it was read, `too_large`; one cut at its deadline `timeout`."""
    match result.state:
        case "searched":
            table = result.table
            if table is None:
                return "failed"
            if table.total_exact and len(table.rows) <= PUT_ROWS_MAX:
                return ""
            # Cut at the run's own row bound, else short of it at the operation's.
            return "row_cap" if len(table.rows) >= PUT_ROWS_MAX else "operation_cap"
        case "cut_off" if result.reason == "bytes":
            return "too_large"
        case "cut_off" if result.reason == "deadline":
            return "timeout"
        case "partial" | "cut_off":  # the engine's or the source's own bound, such as its series
            return "operation_cap"
        case "rate_limited" | "unavailable" | "refused" | "not_found":
            return result.state
        case "skipped":  # the process had no room for the answer, or the run's budget ran out
            return "unavailable"
        case _:
            return "failed"


# ---- the state row

# A sentence per failure code, saying what failed and what to change, for the card and
# the CLI, which never show a bare code. The bounds it names are constants.
ERROR_TEXT: Final[Mapping[str, str]] = {
    "row_cap": (
        f"The operation returned more than {PUT_ROWS_MAX:,} rows; narrow it, or split it into "
        "operations that each return a disjoint part of the rows, each declared as its own "
        "catalogue."
    ),
    "operation_cap": (
        "The operation stopped at a bound of its own before the catalogue's end: a mapped "
        "operation's max_rows or max_result_bytes, or its source's max_series, each of which "
        "bounds a catalogue's run too. Raise that bound, or split the operation into "
        "operations that each return a disjoint part of the rows, each declared as its own "
        "catalogue."
    ),
    "too_large": (
        "The operation's answer passed a size bound, the live answer's or a mapped "
        "operation's max_result_bytes; narrow it, or split it into operations that each "
        "return a disjoint part of the rows, each declared as its own catalogue."
    ),
    "too_many_partitions": (
        f"The catalogue has more than {PARTITIONS_MAX:,} partitions, counting those the "
        "removal guard holds, every partition of an earlier partition column included. "
        "Restore the earlier partition column, or remove the catalogue from the spec and "
        "declare it again once it is removed, with a partition column whose values stay the "
        "same from run to run."
    ),
    "timeout": "The run did not finish in time; make the operation faster or smaller.",
    "rate_limited": (
        "The registration's live budget refused the run; it runs again at the next refresh, "
        "or raise the registration's budget."
    ),
    "unavailable": (
        "The upstream system or Loom's store did not answer; the catalogue runs again at the "
        "next refresh."
    ),
    "refused": (
        "The upstream system refused the operation, or its row estimate passed the "
        "operation's estimate_max_rows; check the registration's service identity and the "
        "operation in the spec."
    ),
    "not_found": (
        "The upstream system refused the operation or does not have it; check the "
        "registration's service identity and the operation in the spec."
    ),
    "busy": (
        "Loom held the run back: another write held the catalogue or its kind's records, a "
        "person erasure in the namespace began or its keep-out list could not be read, or not "
        "every replica runs this version yet; it runs again at the next refresh."
    ),
    "limit": (
        "A row passed a record bound (key, value or alias count); fix the operation's columns."
    ),
    "kind_changed": (
        "The spec declares another entity kind than the one the catalogue's records are of; "
        "declare the new kind on another operation, and remove this catalogue from the spec so "
        "its records retire."
    ),
    "kind_removed": (
        "The entity kind this catalogue writes is no longer registered; register it again, "
        "or remove the catalogue from the spec."
    ),
    "failed": "The run failed; the server log names the error type.",
}


class PartitionState(BaseModel):
    model_config = ConfigDict(extra="allow")

    # The records the last accepted run stored, shown on the card.
    rows: int = 0
    # The count the removal guard judges the next run against: the last accepted run's,
    # or a held proposal a namespace admin confirmed.
    baseline: int = 0
    accepted_at: str = ""


class HeldPartition(BaseModel):
    """A partition the removal guard holds: its previous records stay current."""

    model_config = ConfigDict(extra="allow")

    # The count the run that held it returned, which a confirmation accepts.
    proposed: int
    first_held_at: str
    # Later runs whose count agreed with `proposed`.
    agreeing_runs: int = 0


class Confirmation(BaseModel):
    """A held partition's count accepted by a namespace admin or by agreeing runs. The
    admin is named only in the audit row, so the state row holds no person."""

    model_config = ConfigDict(extra="allow")

    partition: str
    at: str
    proposed: int
    by: Literal["admin", "auto"]
    request_id: str = ""


class CatalogState(BaseModel):
    """One catalogue's state row. Keys a later build writes survive this build's rewrite."""

    model_config = ConfigDict(extra="allow")

    spec_digest: str = ""
    # The kind and the partition column ('' : one partition) of the declaration the
    # partitions were counted under.
    entity_kind: str = ""
    partition_column: str = ""
    # first_run | fresh | stale | held | removed
    state: str = "first_run"
    failures: int = 0
    last_error: str = ""
    last_attempt_at: str = ""
    last_run_at: str = ""
    last_accepted_at: str = ""
    # A refresh asked for before the catalogue is due.
    requested: bool = False
    # Set on the first pass that finds the catalogue declared by no approved spec.
    missing_since: str = ""
    # Live records the last accepted run left.
    rows: int = 0
    partitions: dict[str, PartitionState] = Field(default_factory=dict)
    dropped: dict[str, int] = Field(default_factory=dict)
    # Partitions the removal guard holds, by name.
    held: dict[str, HeldPartition] = Field(default_factory=dict)
    # The last CONFIRMATIONS_KEPT confirmations of held partitions.
    confirmations: list[Confirmation] = Field(default_factory=list)
    # When the catalogue was marked removed and its records retired; '' while declared.
    removed_at: str = ""
    # A removed catalogue whose records past the history window are all gone.
    purged: bool = False


def is_due(state: CatalogState | None, spec_digest: str, now: datetime, refresh_s: int) -> bool:
    """Whether a catalogue runs now: never run, asked for, declared by another approved
    spec than the one it was last attempted under, or last attempted `refresh_s` or more
    ago, a failed attempt included."""
    if state is None or state.requested or state.spec_digest != spec_digest:
        return True
    last = parse_iso_aware(state.last_attempt_at)
    return last is None or last + timedelta(seconds=refresh_s) <= now


def records_kind(state: CatalogState | None) -> str:
    """The entity kind the catalogue's records are of; '' when it may hold none: no state,
    or a removed catalogue whose records are all gone."""
    if state is None or (state.state == "removed" and state.purged):
        return ""
    return state.entity_kind


def kind_changed(state: CatalogState | None, entity_kind: str) -> bool:
    """Whether a catalogue declared with `entity_kind` holds records of another kind. A
    record's kind is part of its key, and a run, a retirement and a removal each read one
    kind: a run of the new kind would leave the old records live with nothing to retire
    them, so it does not run."""
    return records_kind(state) not in ("", entity_kind)


def after_failure(
    state: CatalogState, code: str, now: datetime, spec_digest: str, entity_kind: str
) -> CatalogState:
    """`state` after a failed run under the spec `spec_digest` that declares the catalogue
    with `entity_kind`: the failure counted, its time and the spec kept, so the catalogue
    waits for its next refresh; stale from the second failure in a row. No count or
    partition changes. A write that failed part way may have left records live, so a
    removed catalogue, declared again since, is a first run that a later removal retires
    again, and a catalogue without records takes the kind the run wrote."""
    failures = state.failures + 1
    shown = "first_run" if state.state == "removed" else state.state
    return state.model_copy(
        update={
            "spec_digest": spec_digest,
            "entity_kind": records_kind(state) or entity_kind,
            "failures": failures,
            "last_error": code,
            "last_attempt_at": iso_utc_ms(now),
            "requested": False,
            "missing_since": "",
            "state": "stale" if failures >= STALE_AFTER else shown,
            "removed_at": "",
            "purged": False,
        }
    )


@dataclass(frozen=True, slots=True)
class GuardOutcome:
    """What the removal guard made of a run's counts per partition."""

    # Partitions the run applies in full: first seen, within the keep ratio, or confirmed
    # by agreeing runs.
    accepted: frozenset[str]
    # Partitions whose previous records stay current, by name.
    held: dict[str, HeldPartition]
    # The accepted partitions agreeing runs confirmed in this run.
    auto: frozenset[str]
    # The run's rows of each partition the guard judged, 0 for a vanished one.
    counts: Mapping[str, int]


def agrees(n: int, proposed: int) -> bool:
    """Whether a run's count `n` agrees with a held partition's proposed count."""
    return abs(n - proposed) <= max(1, math.floor(AGREE_TOLERANCE * proposed))


def guard(
    counts: Mapping[str, int],
    state: CatalogState,
    keep_ratio: float,
    auto_confirm_runs: int,
    now: datetime,
) -> GuardOutcome:
    """The removal guard over a run's rows per partition, `counts`, against the last
    accepted baselines of `state`. A partition the state does not hold is first seen and
    accepted; one the run did not return counts 0. A count of at least `keep_ratio` of
    the baseline is accepted, a 0 baseline always. Any other partition is held: a count
    that agrees with its held proposal counts one more agreeing run, and with
    `auto_confirm_runs` above 0 that many confirm it; another count restarts the
    proposal."""
    accepted: set[str] = set()
    held: dict[str, HeldPartition] = {}
    auto: set[str] = set()
    judged = {p: counts.get(p, 0) for p in sorted(set(counts) | set(state.partitions))}
    for p, n in judged.items():
        base = state.partitions.get(p)
        # The ratio itself: a product such as 0.07 * 100 rounds above 7, so a count of
        # exactly the share would read short of it.
        if base is None or not base.baseline or n / base.baseline >= keep_ratio:
            accepted.add(p)
            continue
        prev = state.held.get(p)
        if prev is not None and agrees(n, prev.proposed):
            runs = prev.agreeing_runs + 1
            if 0 < auto_confirm_runs <= runs:
                accepted.add(p)
                auto.add(p)
                continue
            held[p] = prev.model_copy(update={"agreeing_runs": runs})
        else:
            held[p] = HeldPartition(proposed=n, first_held_at=iso_utc_ms(now))
    return GuardOutcome(frozenset(accepted), held, frozenset(auto), judged)


def partitions_after(outcome: GuardOutcome) -> int:
    """How many partitions the state row holds after a run the guard judged (`outcome`):
    the accepted ones the run returned rows of and the held ones, which keep their entries
    while later runs miss them."""
    return len(outcome.held) + sum(1 for p in outcome.accepted if outcome.counts.get(p))


def _confirmations(state: CatalogState, more: Sequence[Confirmation]) -> list[Confirmation]:
    return [*state.confirmations, *more][-CONFIRMATIONS_KEPT:]


def after_success(
    state: CatalogState,
    kept: Projected,
    refused: Mapping[str, int],
    outcome: GuardOutcome,
    now: datetime,
    spec_digest: str,
    decl: CatalogueDeclaration,
) -> CatalogState:
    """`state` after a run the guard judged (`outcome`) and whose write refused `refused`
    records by reason, `kept` counting the records the write took. Each accepted partition
    takes the run's count as its baseline and the records stored as its rows, and one the
    run returned no row of leaves the state; a held partition keeps its entry. The run
    applied, so it is the last accepted one even when a partition is held."""
    at = iso_utc_ms(now)
    partitions = dict(state.partitions)
    for name in outcome.accepted:
        if n := outcome.counts.get(name, 0):
            rows = kept.partitions.get(name, 0)
            partitions[name] = PartitionState(rows=rows, baseline=n, accepted_at=at)
        else:
            partitions.pop(name, None)
    auto = [
        Confirmation(partition=p, at=at, proposed=outcome.counts.get(p, 0), by="auto")
        for p in sorted(outcome.auto)
    ]
    dropped = Counter(kept.counts)
    dropped.update(refused)
    return state.model_copy(
        update={
            "spec_digest": spec_digest,
            "entity_kind": decl.entity_kind,
            "partition_column": decl.partition_column or "",
            "state": "held" if outcome.held else "fresh",
            "failures": 0,
            "last_error": "",
            "last_attempt_at": at,
            "last_run_at": at,
            "last_accepted_at": at,
            "requested": False,
            "missing_since": "",
            "rows": sum(p.rows for p in partitions.values()),
            "partitions": partitions,
            "dropped": dict(+dropped),
            "held": dict(outcome.held),
            "confirmations": _confirmations(state, auto),
            "removed_at": "",
            "purged": False,
        }
    )


def after_found(state: CatalogState) -> CatalogState | None:
    """`state` of a catalogue an approved spec declares, after a pass that found it: a
    miss cleared, so two misses must be consecutive, and one marked removed waits for its
    first run again, its removal cleared and of no kind once its records are all gone
    (`records_kind`). None when nothing changes."""
    if state.state != "removed":
        return state.model_copy(update={"missing_since": ""}) if state.missing_since else None
    return state.model_copy(
        update={
            "missing_since": "",
            "state": "first_run",
            "entity_kind": records_kind(state),
            "removed_at": "",
            "purged": False,
        }
    )


def confirmed(state: CatalogState, partition: str, now: datetime, request_id: str) -> CatalogState:
    """`state` once a namespace admin confirmed the held `partition`: its baseline is the
    held proposal, so the next run whose count agrees with it is accepted, and a refresh
    is asked for. Its rows change when that run applies."""
    h = state.held[partition]
    partitions = dict(state.partitions)
    base = partitions.get(partition, PartitionState())
    partitions[partition] = base.model_copy(update={"baseline": h.proposed})
    held = {p: v for p, v in state.held.items() if p != partition}
    by_admin = Confirmation(
        partition=partition,
        at=iso_utc_ms(now),
        proposed=h.proposed,
        by="admin",
        request_id=request_id,
    )
    shown = state.state
    if shown in ("held", "fresh"):
        shown = "held" if held else "fresh"
    return state.model_copy(
        update={
            "partitions": partitions,
            "held": held,
            "confirmations": _confirmations(state, [by_admin]),
            "requested": True,
            "state": shown,
        }
    )


@dataclass(frozen=True, slots=True)
class ConfirmPlan:
    """What confirming a held partition accepts."""

    # The partition's baseline before the confirmation.
    accepted_rows: int
    # The held count the confirmation accepts.
    proposed_rows: int
    # An estimate of the partition's records the next run retires, other partitions' not
    # counted; that run decides.
    would_retire: int
    # What the confirming call sends.
    preview_sha256: str


def confirm_preview_sha256(
    source_name: str, operation: str, partition: str, accepted_rows: int, proposed_rows: int
) -> str:
    """The hash of the decision an admin reviewed: a changed proposal or baseline changes
    it."""
    return hashing.sha256_value(
        {
            "source_name": source_name,
            "operation": operation,
            "partition": partition,
            "accepted_rows": accepted_rows,
            "proposed_rows": proposed_rows,
        }
    )


def confirm_plan(
    state: CatalogState, source_name: str, operation: str, partition: str
) -> ConfirmPlan:
    """What confirming the held `partition` of `state` accepts; KeyError for one that is
    not held."""
    proposed = state.held[partition].proposed
    base = state.partitions.get(partition)
    accepted_rows = base.baseline if base is not None else 0
    return ConfirmPlan(
        accepted_rows=accepted_rows,
        proposed_rows=proposed,
        would_retire=max(0, accepted_rows - proposed),
        preview_sha256=confirm_preview_sha256(
            source_name, operation, partition, accepted_rows, proposed
        ),
    )


def after_miss(state: CatalogState, now: datetime, refresh_s: int) -> CatalogState | None:
    """`state` of a catalogue no approved spec declares, after one more pass that found
    it missing: the first miss is noted, and a miss `refresh_s` or more after it marks it
    removed, its records retired: no partition, count or hold is left, so a catalogue
    declared again starts as a first run. A catalogue stays removed while its state is
    `removed` with `removed_at` set and no run was attempted since. One removed without
    it retired nothing, and a run since, even one that failed part way, may have written
    records: each is removed again. None when nothing changes."""
    # Both times are iso_utc_ms text, which sorts as the times do.
    if state.state == "removed" and state.removed_at and state.last_attempt_at <= state.removed_at:
        return None
    since = parse_iso_aware(state.missing_since)
    if since is None:
        return state.model_copy(update={"missing_since": iso_utc_ms(now)})
    if since + timedelta(seconds=refresh_s) <= now:
        return state.model_copy(
            update={
                "state": "removed",
                "removed_at": iso_utc_ms(now),
                "rows": 0,
                "partitions": {},
                "held": {},
                "purged": False,
            }
        )
    return None


def purge_due(state: CatalogState, now: datetime, history_days: int) -> bool:
    """Whether a removed catalogue's records are past the history window and not all gone
    yet."""
    removed = parse_iso_aware(state.removed_at) if state.state == "removed" else None
    return (
        removed is not None and not state.purged and removed + timedelta(days=history_days) <= now
    )


def catalogue_key(source_name: str, operation: str) -> str:
    """The key of the catalogue of `operation` a live source declares, which names its
    state row and its leases."""
    return f"{source_name}:{operation}"


def split_key(key: str) -> tuple[str, str]:
    """The live source and the operation of the catalogue `key`: neither name holds `:`."""
    source_name, _, operation = key.partition(":")
    return source_name, operation


def origin_of(key: str) -> str:
    """The origin the records of the catalogue `key` are owned by
    (`entity_kinds.ORIGIN_RE`)."""
    source_name, operation = split_key(key)
    return f"{ORIGIN_PREFIX}{source_name}/{operation}"


# Lease names are hashed, so no tenant value appears in a lease row or its logs.
_LEASE_NS: Final = uuid.UUID("6b0f4f1e-4a8e-5a2c-9d3b-2f7c1e0a9b44")


def _lease_id(org: str, namespace: str, key: str) -> uuid.UUID:
    return uuid.uuid5(_LEASE_NS, "\x1f".join((org, namespace, key)))


def run_lease(ref: CatalogueRef) -> str:
    """The lease one run holds across its live call and its commit."""
    return f"entity-catalog-run:{_lease_id(ref.org, ref.namespace, ref.key)}"


def state_lease(org: str, namespace: str, key: str) -> str:
    """The lease every write of the state row of catalogue `key`
    (`<source_name>:<operation>`) holds."""
    return f"entity-catalog-state:{_lease_id(org, namespace, key)}"

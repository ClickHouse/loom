"""The restore report `loom reconcile --report <file>` writes: the points and replay starts
it ran from, the governance journal's verification, the outbox records it found the journal
lacking and whether it appended them, the evidence records it read, every restrictive record
it selected with what became of it, every widening change the restored store lacks with the
audit event that lists it or as made again by the deployment's configuration, the windows no
record covers, the erasure residue census, the document vector indexes it reset, and what the
operator does before serving when the recovery target is not met.

It names ids, kinds, scopes' orgs and namespaces and counts, never a value: a record's
fields, a scope value or a pattern stay in the journal. The JSON and its text rendering are
written owner-only, each to a new file (`create_private`)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.cli._paths import create_private
from server.core.backup_groups import Group
from server.core.governance_fields import NO_CONTROL

Status = Literal["would apply", "applied", "held", "skipped", "re-issue", "failed"]
# Where a record was read: the journal's store, the store it followed before a change of
# store, or an outbox row the journal lacked.
Source = Literal["journal", "previous journal", "outbox"]
# What became of the outbox records the journal lacked: appended to it; append interrupted,
# the journal store failing during the append, which may have left some of them in it; to
# append, in a dry run; or not appended (`--journal-read-only`, or a journal with no
# genesis yet), and made again from the outbox alone.
Drain = Literal["appended", "append interrupted", "to append", "not appended"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GroupPointOut(_Out):
    group: Group
    point: datetime
    replay_from: datetime  # the point less the reconcile's margin
    assumed: bool  # not named: the earliest named point stands in


class ChainOut(_Out):
    store: str
    verified_from: int
    verified_to: int
    ok: bool
    broken_seq: int | None = None
    broken_record: str = ""
    reason: str = ""
    shown_by: str = ""  # for a fault the store shows, the object or row that shows it


class JournalOut(_Out):
    kind: Literal["bucket", "postgres", ""]
    # The journal's genesis's, or that of the store it followed when the run read it.
    coverage_start: str = ""
    # The store the journal followed before a change of store, when the run read it.
    previous_store: Literal["bucket", "postgres", ""] = ""
    last_record_seq: int = 0
    last_record_committed_at: datetime | None = None


class RecordOut(_Out):
    seq: int  # in the store `source` names; 0 for an outbox row the journal lacks
    record_id: str
    kind: str
    org: str
    namespace: str
    groups: list[Group]  # the table groups it changes; empty for every group
    committed_at: datetime
    source: Source = "journal"
    status: Status
    detail: str = Field("", max_length=500)  # the step's line: ids and reasons, never a value


# The most ids one widening change's line and event name.
IDS_KEPT: Final = 20
# What became of a widening change's audit event: written by this run, written by an earlier
# run of the same restore, to write (a dry run), or failed.
EventStatus = Literal["would write", "written", "already written", "failed"]


class NotReapplied(_Out):
    """A widening change the restored store lacks, one row of its record: the report's line
    and its audit event's subject (`subject`). Ids only: the key's columns and the members
    whose change widened a set, named where the event's readers see them and counted
    otherwise, with the counted ones named in the report alone (`members`); never a value,
    a label's text or a hash."""

    restore_id: str
    record_id: str
    entry: int  # the row's place in its record
    seq: int  # in the store that holds the record; 0 for an outbox row the journal lacked
    kind: str
    # The request id the change was made under, as its record's column names it: a caller
    # may send one on every call, so it names no one change (that is the body's write id).
    change_id: str
    committed_at: datetime
    fields: list[str]  # the fields the change widened
    ids: dict[str, str] = Field(max_length=IDS_KEPT)
    # The members `ids` counts, by set, which the event's readers may not see or a long
    # list leaves out: the operator's to put back.
    members: dict[str, list[str]] = {}
    label: str = Field(max_length=120)
    control: str = Field(max_length=120)
    redo: str = Field(max_length=300)
    self_service: bool = False
    part: Literal["whole", "widening part"]  # the widening part of a change that also restricts
    # False where the restored row cannot be read by its key (a Postgres head keyed apart
    # from its record): the change may be held, and an admin confirms before redoing it.
    checked: bool = True
    reverses: str = ""  # an earlier restrictive record of the same row and field
    superseded_by: str = ""  # a later restrictive record of the same row and field
    namespace_missing: str = ""  # the namespace it was filed on, which the restore lacks
    filed: tuple[str, str]  # the (org, namespace) its audit event is filed on
    event: EventStatus

    def subject(self) -> dict[str, Any]:
        """Its audit event's subject: the row but where the event is filed, what became of
        it and the members it counts. One filed on its org because the restore lacks its
        namespace says so and names neither that namespace nor the row's key, which the
        org's admins may not read, nor its change id: a request id may name the namespace
        (the configuration's own writes name their entry's)."""
        out = self.model_dump(
            mode="json", exclude={"filed", "event", "members", "namespace_missing"}
        )
        out["namespace_missing"] = bool(self.namespace_missing)
        if self.namespace_missing:
            out["ids"], out["change_id"] = {}, ""
        return out


class ConfigurationHeld(_Out):
    """A widening change the deployment's configuration made that the restored store lacks,
    one row of its record: the configuration writes it again at the next start, so it has
    no audit event and nothing to redo."""

    record_id: str
    entry: int  # the row's place in its record
    kind: str
    committed_at: datetime
    org: str
    namespace: str
    fields: list[str]
    ids: dict[str, str] = Field(max_length=IDS_KEPT)  # the row's key but its org and namespace
    generation: str  # the configuration generation that made the change


class ScimSummary(_Out):
    """The directory changes of one org the restore lacks, which a full re-provisioning
    from the identity provider makes again."""

    org: str
    groups: dict[str, int]  # group id -> member additions
    users: int  # users added or reactivated
    instruction: str = (
        "run a full re-provisioning from the identity provider: restart provisioning, or "
        "push the groups and users now"
    )


class Uncovered(_Out):
    """A window in which a change may be in no record."""

    start: datetime
    end: datetime
    what: str
    checklist: list[str]


class CensusOut(_Out):
    erasure_id: str
    rows: int


class StepOut(_Out):
    step: str
    started: str
    ended: str
    seconds: float
    rows: int | None = None


class RestoreReport(_Out):
    format: Literal["loom-restore-report"] = "loom-restore-report"
    version: Literal[1] = 1
    restored: Literal["clickhouse", "postgres", "both"]
    apply: bool
    started_at: datetime
    points: list[GroupPointOut]
    margin_s: float
    journal: JournalOut
    chain: ChainOut | None = None
    previous_chain: ChainOut | None = None  # of the store the journal followed, when read
    recovery_target_met: bool = True
    recovery_target_reasons: list[str] = []
    drained: dict[str, int] = {}  # kind -> outbox records the journal lacked, one per id
    drain: Drain = "not appended"
    # kind -> the evidence records read after the anchor, from the journal and those
    # rows; they change nothing
    evidence: dict[str, int] = {}
    restrictive: list[RecordOut] = []
    widening: list[NotReapplied] = []
    widening_by_kind: dict[str, int] = {}
    superseded: list[str] = []  # widening record ids a later restriction overrides
    reversals: list[tuple[str, str]] = []  # (widening record id, the restrictive one it reverses)
    configuration: list[ConfigurationHeld] = []  # re-applied from configuration, no event
    scim: list[ScimSummary] = []
    uncovered: list[Uncovered] = []
    census: list[CensusOut] = []
    # vector index table -> the scopes whose index was asked to be built again (an apply
    # under the Postgres authority)
    index_resets: dict[str, int] = {}
    checklist: list[str] = []
    steps: list[StepOut] = []

    def not_met(self, reason: str) -> None:
        self.recovery_target_met = False
        if reason not in self.recovery_target_reasons:
            self.recovery_target_reasons.append(reason)


def render_text(report: RestoreReport) -> str:
    """The report as an operator reads it."""
    mode = "applied" if report.apply else "dry run"
    lines = [
        f"loom reconcile report ({mode}): restored {report.restored}, "
        f"started {report.started_at.isoformat()}",
        f"margin: {report.margin_s:g} s",
    ]
    for p in report.points:
        assumed = " (assumed: the earliest named point)" if p.assumed else ""
        lines.append(
            f"  {p.group}: point {p.point.isoformat()}, replay from "
            f"{p.replay_from.isoformat()}{assumed}"
        )
    journal = report.journal
    lines.append(f"governance journal: {journal.kind or 'none'}")
    if journal.coverage_start:
        lines.append(f"  coverage start: {journal.coverage_start}")
    at = journal.last_record_committed_at
    if journal.last_record_seq:
        lines.append(
            f"  last record: seq {journal.last_record_seq}"
            + (f", committed {at.isoformat()}" if at else "")
        )
    if at:
        lines.append(
            f"  changes committed after {at.isoformat()} are not in the journal: if the "
            "journal store was unreachable before the failure, re-issue them from the checklist"
        )
    if journal.previous_store:
        lines.append(f"  previous store: {journal.previous_store}")
    for name, chain in (("previous chain", report.previous_chain), ("chain", report.chain)):
        if chain is None:
            continue
        shown = f" ({chain.shown_by})" if chain.shown_by else ""
        verdict = (
            "verified" if chain.ok else f"fails at seq {chain.broken_seq}{shown}: {chain.reason}"
        )
        lines.append(
            f"  {name} ({chain.store}): records {chain.verified_from} to {chain.verified_to}, "
            f"{verdict}"
        )
    for kind, n in sorted(report.drained.items()):
        lines.append(f"  outbox records the journal lacked, {report.drain}: {kind} {n}")
    for kind, n in sorted(report.evidence.items()):
        lines.append(f"  evidence records read: {kind} {n}")
    if report.restrictive:
        lines.append("restrictive records:")
        for r in report.restrictive:
            detail = f" ({r.detail})" if r.detail else ""
            lines.append(
                f"  {r.kind} {r.record_id} seq {r.seq} [{r.source}, "
                f"{'+'.join(r.groups) or 'every group'}]: {r.status}{detail}"
            )
    lines += _widening_lines(report)
    for u in report.uncovered:
        lines.append(f"not covered from {u.start.isoformat()} to {u.end.isoformat()}: {u.what}")
        lines += [f"  {step}" for step in u.checklist]
    for c in report.census:
        lines.append(f"census: erasure {c.erasure_id}: {c.rows} rows in scope")
    for table, n in sorted(report.index_resets.items()):
        lines.append(f"vector indexes to build again: {table} {n}")
    met = "met" if report.recovery_target_met else "not met"
    lines.append(f"recovery target: {met}")
    lines += [f"  {reason}" for reason in report.recovery_target_reasons]
    lines += report.checklist
    return "\n".join(lines) + "\n"


def _widening_lines(report: RestoreReport) -> list[str]:
    """The widening changes the configuration makes again, then those the restore did not
    re-apply: their counts by kind, then each with the address of its audit event."""
    lines = [
        f"  {c.kind} {c.record_id}#{c.entry} on {c.org or '-'}/{c.namespace or '-'} "
        f"({_ids(c.ids)}): re-applied from configuration at generation {c.generation}"
        for c in report.configuration
    ]
    if lines:
        lines.insert(0, "widening changes the configuration makes again:")
    if not report.widening:
        return lines
    lines.append("widening changes not re-applied:")
    lines += [f"  {kind}: {n}" for kind, n in sorted(report.widening_by_kind.items())]
    for w in report.widening:
        org, namespace = w.filed
        notes: list[str] = [w.part] if w.part != "whole" else []
        if not w.checked:
            notes.append("not checked: confirm before redoing")
        if w.reverses:
            notes.append(f"reverses {w.reverses}")
        if w.superseded_by:
            notes.append(f"superseded by {w.superseded_by}, do not redo")
        if w.namespace_missing:
            notes.append(f"namespace {w.namespace_missing} not restored")
        lines.append(
            f"  {w.kind} {w.record_id}#{w.entry} ({_ids(w.ids)}): {w.label}; event {w.event} on "
            f"{org}/{namespace}" + (f" [{'; '.join(notes)}]" if notes else "")
        )
        lines.append(f"    redo: {w.redo}" + ("" if w.control == NO_CONTROL else f" ({w.control})"))
        if w.members:
            sets = "; ".join(f"{name} {', '.join(listed)}" for name, listed in w.members.items())
            lines.append(f"    members: {sets}")
    for s in report.scim:
        groups = ", ".join(f"{g} +{n}" for g, n in sorted(s.groups.items()))
        lines.append(
            f"  directory of {s.org}: groups {groups or 'none'}, users {s.users}: {s.instruction}"
        )
    return lines


def _ids(ids: dict[str, str]) -> str:
    return ", ".join(f"{k} {v}" for k, v in ids.items())


def refusal(path: Path) -> str:
    """Why `write` cannot create its pair at `path`, or '': a file of the pair exists, or
    the directory is missing or not writable. Checked before the run, which writes the
    report however it ends."""
    if taken := next((p for p in (path, text_path(path)) if p.exists() or p.is_symlink()), None):
        return f"{taken} exists"
    if not path.parent.is_dir() or not os.access(path.parent, os.W_OK | os.X_OK):
        return f"{path.parent} is not a writable directory"
    return ""


def text_path(path: Path) -> Path:
    return path.with_name(path.name + ".txt")


def write(report: RestoreReport, path: Path) -> None:
    """The report as JSON at `path` and as text beside it (`<path>.txt`), each owner-only
    and created new."""
    create_private(path, report.model_dump_json(indent=2) + "\n")
    create_private(text_path(path), render_text(report))

"""The restore report `loom reconcile --report <file>` writes: the points and replay starts
it ran from, the governance journal's verification, the outbox rows it found the journal
lacking and whether it appended them, the evidence records it read, every restrictive record
it selected with what became of it, the erasure residue census, the document vector indexes
it reset, and what the operator does before serving when the recovery target is not met.

It names ids, kinds, scopes' orgs and namespaces and counts, never a value: a record's
fields, a scope value or a pattern stay in the journal. The JSON and its text rendering are
written owner-only, each to a new file (`create_private`)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from server.cli._paths import create_private
from server.core.backup_groups import Group

Status = Literal["would apply", "applied", "held", "skipped", "re-issue", "failed"]
Source = Literal["journal", "outbox"]
# What became of the outbox rows the journal lacked: appended to it; append interrupted, the
# journal store failing during the append, which may have left some of them in it; to
# append, in a dry run; or not appended (`--journal-read-only`, or a journal with no
# genesis yet), and made again from the rows alone.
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
    coverage_start: str = ""
    last_record_seq: int = 0
    last_record_committed_at: datetime | None = None


class RecordOut(_Out):
    seq: int  # 0 for an outbox row the journal lacks
    record_id: str
    kind: str
    org: str
    namespace: str
    groups: list[Group]  # the table groups it changes; empty for every group
    committed_at: datetime
    source: Source = "journal"
    status: Status
    detail: str = Field("", max_length=500)  # the step's line: ids and reasons, never a value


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
    recovery_target_met: bool = True
    recovery_target_reasons: list[str] = []
    drained: dict[str, int] = {}  # kind -> outbox rows the journal lacked
    drain: Drain = "not appended"
    # kind -> the evidence records read after the anchor, from the journal and those
    # rows; they change nothing
    evidence: dict[str, int] = {}
    restrictive: list[RecordOut] = []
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
    if journal.last_record_seq:
        at = journal.last_record_committed_at
        lines.append(
            f"  last record: seq {journal.last_record_seq}"
            + (f", committed {at.isoformat()}" if at else "")
        )
    if (chain := report.chain) is not None:
        shown = f" ({chain.shown_by})" if chain.shown_by else ""
        verdict = (
            "verified" if chain.ok else f"fails at seq {chain.broken_seq}{shown}: {chain.reason}"
        )
        lines.append(
            f"  chain ({chain.store}): records {chain.verified_from} to {chain.verified_to}, "
            f"{verdict}"
        )
    for kind, n in sorted(report.drained.items()):
        lines.append(f"  outbox rows the journal lacked, {report.drain}: {kind} {n}")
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
    for c in report.census:
        lines.append(f"census: erasure {c.erasure_id}: {c.rows} rows in scope")
    for table, n in sorted(report.index_resets.items()):
        lines.append(f"vector indexes to build again: {table} {n}")
    met = "met" if report.recovery_target_met else "not met"
    lines.append(f"recovery target: {met}")
    lines += [f"  {reason}" for reason in report.recovery_target_reasons]
    lines += report.checklist
    return "\n".join(lines) + "\n"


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

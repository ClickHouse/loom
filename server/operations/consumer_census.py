"""A deployment's consumer census: each bot principal it migrates, and for each op the bot
calls, when it calls it (at run time, or once from its migration) and why the call keeps
working (its disposition). The file is the deployment's own, kept beside its CI.

`check` compares a census with this build's ops: a run-time call of an experimental op
needs a disposition, a `stable` one needs an op with a pinned contract, and a remap needs
a stable target. `judge_calls` compares a principal's calls in the ledger with its census.
`loom contracts check` and `loom contracts report` run them (`server.cli.contracts`); the
format is in docs/reference/operations.md, "Consumer census".

Pure: nothing here reads or writes but `load`, which reads the census file.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, Self, get_args

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from server.core.datetimes import iso_seconds
from server.operations.base import Maturity

if TYPE_CHECKING:
    from server.operations.base import Operation

Disposition = Literal["stable", "remapped", "migration_time", "optional_until_adopted"]
Use = Literal["run_time", "migration_time"]
FindingCode = Literal[
    "unknown_op",
    "maturity_stale",
    "no_disposition",
    "not_stable",
    "remap_not_stable",
    "not_in_census",
    "window_passed",
    "optional_adopted",
    "remap_pending",
]
# A report row's: `ok`, the code of its first finding, or None for a name not judged.
Verdict = Literal["ok"] | FindingCode | None
# An op's name: two to four dotted words.
_OP: Final = r"^[a-z_]+(?:\.[a-z_]+){1,3}$"
# not a setting: a census is a reviewed file, and this bounds what one load reads
MAX_FILE_BYTES: Final = 1 << 20
# The fields that only one disposition takes, and that it needs.
_GROUND_FIELDS: Final[Mapping[str, Disposition]] = {
    "remapped_to": "remapped",
    "parity_check": "remapped",
    "reason": "migration_time",
    "window_end": "migration_time",
}
# Every disposition, as the no_disposition finding lists them: "a, b or c".
_DISPOSITIONS: Final = " or ".join(", ".join(get_args(Disposition)).rsplit(", ", 1))


class CensusOp(BaseModel):
    """One op a principal calls."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: str = Field(pattern=_OP)
    use: Use = "run_time"
    # None: the op is stable, or the principal's run-time call of it is a finding.
    disposition: Disposition | None = None
    # The maturity the census was written against; a finding when this build differs.
    maturity: Maturity | None = None
    # remapped: the op the principal calls instead, and the test that shows it answers the
    # same question.
    remapped_to: str | None = Field(None, pattern=_OP)
    parity_check: str = Field("", max_length=300)
    # migration_time: what the migration calls the op for, and the last day (UTC) it may.
    reason: str = Field("", max_length=300)
    window_end: date | None = None

    @model_validator(mode="after")
    def _grounds(self) -> Self:
        for name, disposition in _GROUND_FIELDS.items():
            given = bool(getattr(self, name))
            if self.disposition == disposition and not given:
                raise ValueError(f"disposition {disposition} needs {name}")
            if self.disposition != disposition and given:
                raise ValueError(f"{name} goes only with disposition {disposition}")
        if (self.use == "migration_time") != (self.disposition == "migration_time"):
            raise ValueError("use migration_time and disposition migration_time go together")
        return self


class CensusPrincipal(BaseModel):
    """A bot principal and the ops it calls."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # The bot's registered name: its subject is `sa:<principal>`.
    principal: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    org: str = Field(min_length=1, max_length=128)
    # True from the bot's cutover: a finding of its report fails the command.
    migrated: bool = False
    ops: list[CensusOp] = Field(max_length=500)

    @field_validator("ops")
    @classmethod
    def _each_op_once(cls, ops: list[CensusOp]) -> list[CensusOp]:
        _once(entry.op for entry in ops)
        return ops


class ConsumerCensus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    principals: list[CensusPrincipal] = Field(min_length=1, max_length=200)

    @field_validator("principals")
    @classmethod
    def _each_principal_once(cls, principals: list[CensusPrincipal]) -> list[CensusPrincipal]:
        # A bot's name is unique in a deployment, and the bot acts in one org.
        _once(p.principal for p in principals)
        return principals


def _once(names: Iterable[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"{name} is listed twice")
        seen.add(name)


@dataclass(frozen=True)
class Finding:
    principal: str
    op: str
    code: FindingCode
    message: str

    def line(self) -> str:
        return f"{self.principal}\t{self.op}\t{self.code}\t{self.message}"


class OpCalls(Protocol):
    """A principal's calls of one op in the ledger, with the first and last (aware UTC):
    a row of `server.insights.store.principal_calls`."""

    @property
    def op(self) -> str: ...
    @property
    def calls(self) -> int: ...
    @property
    def first_ts(self) -> datetime: ...
    @property
    def last_ts(self) -> datetime: ...


@dataclass(frozen=True)
class ReportRow:
    principal: str
    op: str
    # None for a name this build has no op of.
    maturity: Maturity | None
    disposition: Disposition | None
    calls: int
    # None: not called.
    last_ts: datetime | None
    verdict: Verdict

    def as_dict(self) -> dict[str, Any]:
        """The row for `--json`, an absent value as None."""
        return {
            "principal": self.principal,
            "op": self.op,
            "maturity": self.maturity,
            "disposition": self.disposition,
            "calls": self.calls,
            "last_ts": None if self.last_ts is None else iso_seconds(self.last_ts),
            "verdict": self.verdict,
        }

    def line(self) -> str:
        """The row's fields separated by tabs, an absent value as '-'."""
        return "\t".join("-" if v is None else str(v) for v in self.as_dict().values())


def load(path: Path) -> ConsumerCensus:
    """The census in the YAML file `path`. Raises OSError when the file cannot be read, and
    ValueError, naming the file and each refused field, when it holds no valid census or
    more than MAX_FILE_BYTES."""
    with path.open("rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(f"{path}: larger than {MAX_FILE_BYTES} bytes")
    try:
        return ConsumerCensus.model_validate(yaml.safe_load(raw))
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: not YAML: {e}") from None
    except ValidationError as e:
        refused = (
            f"{path}: {'.'.join(map(str, err['loc'])) or 'the file'}: "
            f"{err['msg'].removeprefix('Value error, ')}"
            for err in e.errors(include_url=False)
        )
        raise ValueError("\n".join(refused)) from None


def check(census: ConsumerCensus, *, ops: Mapping[str, Operation]) -> list[Finding]:
    """The findings of the census entries this build's `ops` (by name) do not bear out: at
    most one per entry, in the census's order."""
    findings: list[Finding] = []
    for p in census.principals:
        for entry in p.ops:
            if (finding := _entry_finding(p.principal, entry, ops)) is not None:
                findings.append(finding)
    return findings


def judge_calls(
    p: CensusPrincipal, calls: Sequence[OpCalls], *, ops: Mapping[str, Operation]
) -> tuple[list[ReportRow], list[Finding]]:
    """A row for each op `p` called or its census names, by name, and the findings of its
    calls. A name this build has no op of is listed with no maturity and no verdict, not
    judged."""
    entries = {entry.op: entry for entry in p.ops}
    called = {c.op: c for c in calls}
    rows: list[ReportRow] = []
    findings: list[Finding] = []
    for name in sorted(entries.keys() | called.keys()):
        op, entry, c = ops.get(name), entries.get(name), called.get(name)
        found = [] if c is None or op is None else _call_findings(p.principal, c, entry, op, ops)
        findings += found
        verdict: Verdict = None if op is None else (found[0].code if found else "ok")
        rows.append(
            ReportRow(
                principal=p.principal,
                op=name,
                maturity=None if op is None else op.maturity,
                disposition=None if entry is None else entry.disposition,
                calls=0 if c is None else c.calls,
                last_ts=None if c is None else c.last_ts,
                verdict=verdict,
            )
        )
    return rows, findings


def _entry_finding(principal: str, entry: CensusOp, ops: Mapping[str, Operation]) -> Finding | None:
    op = ops.get(entry.op)
    if op is None:
        message = f"{entry.op} is not an operation of this build"
        return Finding(principal, entry.op, "unknown_op", message)
    if entry.maturity is not None and entry.maturity != op.maturity:
        message = f"the census says {entry.maturity}; this build has {entry.op} {op.maturity}"
        return Finding(principal, entry.op, "maturity_stale", message)
    return _run_time_finding(principal, entry, op, ops, disposition=entry.disposition)


def _run_time_finding(
    principal: str,
    entry: CensusOp,
    op: Operation,
    ops: Mapping[str, Operation],
    *,
    disposition: Disposition | None,
) -> Finding | None:
    """What a run-time call of `op` breaks under `disposition`; a migration's call and an
    op not yet adopted break nothing until they are called."""
    name = entry.op
    if disposition is None and op.maturity == "experimental":
        message = (
            f"{principal} calls {name} at run time; {name} is experimental and has no "
            f"disposition ({_DISPOSITIONS})"
        )
        return Finding(principal, name, "no_disposition", message)
    if disposition == "stable" and not (op.maturity == "stable" and op.contract >= 1):
        held = "experimental" if op.maturity == "experimental" else "stable with no contract"
        message = f"{name} is marked stable in the census but is {held} in this build"
        return Finding(principal, name, "not_stable", message)
    if disposition == "remapped":
        target = ops.get(entry.remapped_to or "")
        if target is None or target.maturity != "stable":
            held = "not an operation of this build" if target is None else "not stable"
            message = f"{name} is remapped to {entry.remapped_to}, which is {held}"
            return Finding(principal, name, "remap_not_stable", message)
    return None


def _call_findings(
    principal: str,
    c: OpCalls,
    entry: CensusOp | None,
    op: Operation,
    ops: Mapping[str, Operation],
) -> list[Finding]:
    """What `principal`'s calls `c` of `op` break, its census `entry` given."""
    name, experimental = c.op, op.maturity == "experimental"
    since = f"{c.calls} times since {iso_seconds(c.first_ts)}"
    if entry is None:
        if not experimental:
            return []
        message = f"{principal} called {name} {since}; it is not in the census"
        return [Finding(principal, name, "not_in_census", message)]
    if entry.disposition == "migration_time":
        assert entry.window_end is not None  # the model needs it
        closed = datetime.combine(entry.window_end + timedelta(days=1), time(), tzinfo=UTC)
        if c.last_ts < closed:
            return []
        message = (
            f"{name} was called after its migration window ({entry.window_end}): "
            "counted as run-time"
        )
        passed = Finding(principal, name, "window_passed", message)
        run_time = _run_time_finding(principal, entry, op, ops, disposition=None)
        return [passed] if run_time is None else [passed, run_time]
    if entry.disposition == "optional_until_adopted":
        message = f"{principal} adopted {name}; it must be stable first"
        return [Finding(principal, name, "optional_adopted", message)] if experimental else []
    if found := _run_time_finding(principal, entry, op, ops, disposition=entry.disposition):
        return [found]
    if entry.disposition == "remapped" and experimental:
        message = f"{principal} called {name} {since}; it is remapped to {entry.remapped_to}"
        return [Finding(principal, name, "remap_pending", message)]
    return []

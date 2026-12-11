"""`run.compare_revisions`: two revisions of one item compared by the runs each was
served, from the read record and the run rows of the namespaces the call may read."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import ValidationError
from server.knowledge.app.readable import readable_namespaces
from server.memory.app import receipt_reads
from server.memory.domain.read_receipts import ComparedRuns
from server.tasks.api.models_revision import (
    RunCompareRevisionsInput,
    RunCompareRevisionsInterval,
    RunCompareRevisionsOutput,
    RunCompareRevisionsSide,
    RunCompareRevisionsSideValues,
    RunCompareRevisionsValue,
    RunCompareRevisionsValues,
)
from server.tasks.domain.revision_comparison import (
    BASELINE,
    COMPARED,
    TASK_SET_FIELDS,
    VALUES_LISTED,
    Side,
    comparison,
    missing_statement,
    named_revisions,
)
from server.tasks.domain.revision_outcomes import PAIR_CAP, entries_of, window_of


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"


def _side(side: Side) -> RunCompareRevisionsSide:
    interval = side.pass_share_interval
    return RunCompareRevisionsSide(
        versions=[str(v) for v in side.versions],
        runs=side.runs,
        grades=side.grades,
        pass_share=side.pass_share,
        pass_share_interval=RunCompareRevisionsInterval(low=interval[0], high=interval[1])
        if interval
        else None,
        reported=side.reported,
        retrieved_only=side.retrieved_only,
        reliance_unknown=side.reliance_unknown,
        duration_ms_p50=side.duration_ms_p50,
        duration_ms_p90=side.duration_ms_p90,
        runs_without_duration=side.runs_without_duration,
        values=RunCompareRevisionsSideValues(
            **{
                field: RunCompareRevisionsValues(
                    top=[
                        RunCompareRevisionsValue(value=value, runs=runs)
                        for value, runs in side.top[field]
                    ],
                    other=side.other[field],
                )
                for field in TASK_SET_FIELDS
            }
        ),
        runs_examined=side.runs_examined,
        runs_elsewhere=side.runs_elsewhere,
        runs_ambiguous=side.runs_ambiguous,
        session_runs=side.session_runs,
    )


def _not_found(
    input: RunCompareRevisionsInput,
    window: tuple[datetime, datetime],
    held: Sequence[bool],
    cut: bool,
) -> RunCompareRevisionsOutput:
    """The answer when the record holds no read of a named version: `held` says, for
    the baseline and the compared version, whether it holds one."""
    named = ((BASELINE, input.baseline), (COMPARED, input.compared))
    missing = [side for side, has in zip(named, held, strict=True) if not has]
    return RunCompareRevisionsOutput(
        found=False,
        kind=input.kind,
        key=input.key,
        since=_iso(window[0]),
        until=_iso(window[1]),
        missing=[name for name, _ in missing],
        truncated=cut,
        statement=missing_statement([int(version) for _, version in missing], cut),
    )


async def handle_run_compare_revisions(
    input: RunCompareRevisionsInput,
) -> RunCompareRevisionsOutput:
    """The runs served the baseline revision alone and the compared revision alone,
    counted. Two reads of the item's range of the record (its pairs, then the exact
    counts of the two revisions), then, when either was read under a run, one read that
    joins their run labels to the run rows of the namespaces read. A failed read fails
    the op: no answer carries zeros for a read that failed."""
    # Each named run namespace is checked as a read of its own before any read, so a
    # refusal does not depend on what the record holds.
    run_namespaces = await readable_namespaces(input.org, input.namespace, input.run_namespaces)
    window = window_of(input.since, input.until, _now())
    if isinstance(window, str):
        raise ValidationError(window)
    since, until = window
    ch = get_client()
    item = (input.org, input.namespace, input.kind, input.key)
    # Refused to narrowed tokens (in neither SCOPED_OPS nor NARROW_SAFE_OPS): an item's
    # receipts count reads other users made.
    pairs = await receipt_reads.revision_pairs(
        ch, *item, since=since, until=until, limit=PAIR_CAP + 1
    )
    # Past the cap the oldest served pairs are left out.
    cut = len(pairs) > PAIR_CAP
    named = named_revisions(entries_of(pairs[:PAIR_CAP]), int(input.baseline), int(input.compared))
    if named.refusal:
        raise ValidationError(named.refusal)
    baseline, compared = named.baseline, named.compared
    if baseline is None or compared is None:
        return _not_found(input, window, (baseline is not None, compared is not None), cut)
    groups = [baseline.pairs, compared.pairs]
    counts = {
        row.rev: row
        for row in await receipt_reads.revision_counts(
            ch, *item, since=since, until=until, groups=groups
        )
    }
    # A revision whose receipts expired or were erased between the two reads has no row:
    # the record no longer holds it.
    if len(counts) < len(groups):
        return _not_found(input, window, (1 in counts, 2 in counts), cut)
    rows: list[ComparedRuns] = []
    if any(row.runs for row in counts.values()):
        rows = await receipt_reads.run_comparison(
            ch,
            *item,
            since=since,
            until=until,
            groups=groups,
            run_namespaces=run_namespaces,
            task_set=input.task_set.model_dump(),
            listed=VALUES_LISTED,
        )
    answer = comparison(
        input.kind,
        (baseline.versions, compared.versions),
        rows,
        (counts[1].session_runs, counts[2].session_runs),
        cut,
    )
    return RunCompareRevisionsOutput(
        found=True,
        kind=input.kind,
        key=input.key,
        since=_iso(since),
        until=_iso(until),
        baseline=_side(answer.baseline),
        compared=_side(answer.compared),
        truncated=cut,
        served_both=answer.served_both,
        outside_task_set=answer.outside_task_set,
        differs=list(answer.differs),
        statement=answer.statement,
    )

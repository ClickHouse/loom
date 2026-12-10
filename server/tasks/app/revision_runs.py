"""`run.revision_runs`: the revisions of one item that reads were served, from the read
record, each with the runs that read it, from the run rows of the namespaces the call
may read."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import ValidationError
from server.knowledge.app.readable import readable_namespaces
from server.memory.app import receipt_reads
from server.memory.domain.read_receipts import RevisionCounts, RunTally
from server.tasks.api.models_revision import (
    RunRevisionRunsFlag,
    RunRevisionRunsInput,
    RunRevisionRunsListedRun,
    RunRevisionRunsOutput,
    RunRevisionRunsRevision,
)
from server.tasks.domain.revision_outcomes import (
    FLAG_TITLES,
    PAIR_CAP,
    RUNS_LISTED,
    Entry,
    ListedRun,
    answer_statement,
    entries_of,
    listed_runs,
    revision_name,
    revision_statement,
    rows_by_label,
    run_outcomes,
    window_of,
    written_at,
)
from server.tasks.store import runs as runs_store


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"


def _listed(run: ListedRun) -> RunRevisionRunsListedRun:
    return RunRevisionRunsListedRun(
        namespace=run.namespace,
        run_id=run.run_id,
        status=run.status,
        grade=run.grade,
        grade_source=run.grade_source,
        graded_at=_iso(run.graded_at) if run.graded_at else "",
        duration_ms=run.duration_ms,
        reported=run.reported,
    )


def _revision(
    input: RunRevisionRunsInput,
    entry: Entry,
    counts: RevisionCounts,
    tally: RunTally | None,
    by_label: Mapping[str, Mapping[str, Any]],
) -> RunRevisionRunsRevision:
    """One entry of the answer: its reads from `counts`, its runs from `tally` (None
    when no run read it) and its listed runs from `by_label`, the run rows read by id."""
    kind, revision = input.kind, entry.revision
    listed = listed_runs(kind, input.namespace, tally.listed if tally else (), by_label)
    written = written_at(kind, revision)
    written_text = _iso(written) if written else None
    first, last = _iso(counts.first_served), _iso(counts.last_served)
    runs = run_outcomes(kind, tally)
    return RunRevisionRunsRevision(
        versions=[str(v) for v in revision.versions] if revision else [],
        written_at=written_text,
        comparable=bool(revision and revision.versions),
        revision_recorded=revision is not None,
        first_served_at=first,
        last_served_at=last,
        receipts=counts.receipts,
        unlabelled_receipts=counts.unlabelled,
        runs=runs.runs,
        runs_readable=runs.readable,
        grades=runs.grades,
        reported=runs.reported,
        retrieved_only=runs.retrieved_only,
        reliance_unknown=runs.reliance_unknown,
        runs_elsewhere=runs.elsewhere,
        runs_ambiguous=runs.ambiguous,
        flags=[RunRevisionRunsFlag(code=code, title=FLAG_TITLES[code]) for code in runs.flags],
        runs_listed=[_listed(run) for run in listed],
        session_runs=counts.session_runs,
        readers=counts.readers,
        statement=revision_statement(
            revision_name(kind, revision, written_text),
            receipts=counts.receipts,
            readers=counts.readers,
            first_served_at=first,
            last_served_at=last,
            runs=runs,
            session_runs=counts.session_runs,
            unlabelled_receipts=counts.unlabelled,
        ),
    )


async def _runs_of(
    ch: Any,
    input: RunRevisionRunsInput,
    window: tuple[datetime, datetime],
    listed: Sequence[Entry],
    run_namespaces: Sequence[str],
) -> tuple[dict[int, RunTally], dict[str, Mapping[str, Any]]]:
    """The run tally of each listed entry by its number, and the run rows of the labels
    the tallies list, by label. The tally counts every label in one statement, so `runs`
    and the counts that sum to it are of one moment; the rows are read by id for the
    listed labels alone."""
    since, until = window
    tallies = {
        row.rev: row
        for row in await receipt_reads.run_tally(
            ch,
            input.org,
            input.namespace,
            input.kind,
            input.key,
            since=since,
            until=until,
            groups=[entry.pairs for entry in listed],
            run_namespaces=run_namespaces,
            listed=RUNS_LISTED,
        )
    }
    labels = sorted({label for row in tallies.values() for label in row.listed})
    rows = await runs_store.runs_by_id(ch, input.org, run_namespaces, labels, key=input.key)
    return tallies, rows_by_label(rows)


async def handle_run_revision_runs(input: RunRevisionRunsInput) -> RunRevisionRunsOutput:
    """The revisions of the item that served reads held in the window, each with its
    reads, readers and runs. Two reads of the item's range of the record (its pairs,
    then the exact counts of the listed entries), then, when a listed entry was read
    under a run, the run tally and the rows of the runs it lists. A failed read fails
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
    # Past the cap the oldest served pairs are left out and the total is not known.
    cut = len(pairs) > PAIR_CAP
    entries = entries_of(pairs[:PAIR_CAP])
    listed = entries[: input.limit]
    counts: dict[int, RevisionCounts] = {}
    if listed:
        counts = {
            row.rev: row
            for row in await receipt_reads.revision_counts(
                ch, *item, since=since, until=until, groups=[entry.pairs for entry in listed]
            )
        }
    # An entry whose receipts expired or were erased between the two reads has no row:
    # it is left out, and with none left nothing is found.
    kept = [(n, entry) for n, entry in enumerate(listed, start=1) if n in counts]
    since_text, until_text = _iso(since), _iso(until)
    if not kept:
        return RunRevisionRunsOutput(
            found=False,
            kind=input.kind,
            key=input.key,
            since=since_text,
            until=until_text,
            statement=answer_statement(
                input.kind,
                since_text,
                until_text,
                recorded=0,
                unrecorded=False,
                cut=False,
                more_than=None,
            ),
        )
    tallies: dict[int, RunTally] = {}
    by_label: dict[str, Mapping[str, Any]] = {}
    if any(counts[n].runs for n, _ in kept):
        tallies, by_label = await _runs_of(ch, input, window, listed, run_namespaces)
    present = [entry for _, entry in kept] + entries[len(listed) :]
    more = len(entries) > input.limit
    return RunRevisionRunsOutput(
        found=True,
        kind=input.kind,
        key=input.key,
        since=since_text,
        until=until_text,
        revisions=[
            _revision(input, entry, counts[n], tallies.get(n), by_label) for n, entry in kept
        ],
        revisions_total=None if cut else len(present),
        truncated=cut or more,
        statement=answer_statement(
            input.kind,
            since_text,
            until_text,
            recorded=sum(1 for entry in present if entry.revision is not None),
            unrecorded=any(entry.revision is None for entry in present),
            cut=cut,
            more_than=input.limit if more else None,
        ),
    )

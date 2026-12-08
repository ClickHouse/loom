"""`run.revision_runs`: the revisions of one item that reads were served, from the read
record alone."""

from __future__ import annotations

from datetime import datetime

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import ValidationError
from server.memory.app import receipt_reads
from server.memory.domain.read_receipts import RevisionCounts
from server.tasks.api.models_revision import (
    RunRevisionRunsInput,
    RunRevisionRunsOutput,
    RunRevisionRunsRevision,
)
from server.tasks.domain.revision_outcomes import (
    PAIR_CAP,
    Entry,
    answer_statement,
    entries_of,
    revision_name,
    revision_statement,
    window_of,
    written_at,
)


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"


def _revision(kind: str, entry: Entry, counts: RevisionCounts) -> RunRevisionRunsRevision:
    revision = entry.revision
    written = written_at(kind, revision)
    written_text = _iso(written) if written else None
    first, last = _iso(counts.first_served), _iso(counts.last_served)
    return RunRevisionRunsRevision(
        versions=[str(v) for v in revision.versions] if revision else [],
        written_at=written_text,
        comparable=bool(revision and revision.versions),
        revision_recorded=revision is not None,
        first_served_at=first,
        last_served_at=last,
        receipts=counts.receipts,
        unlabelled_receipts=counts.unlabelled,
        runs=counts.runs,
        session_runs=counts.session_runs,
        readers=counts.readers,
        statement=revision_statement(
            revision_name(kind, revision, written_text),
            receipts=counts.receipts,
            readers=counts.readers,
            first_served_at=first,
            last_served_at=last,
            runs=counts.runs,
            session_runs=counts.session_runs,
            unlabelled_receipts=counts.unlabelled,
        ),
    )


async def handle_run_revision_runs(input: RunRevisionRunsInput) -> RunRevisionRunsOutput:
    """The revisions of the item that served reads held in the window, each with its
    reads, runs and readers. Two reads of the item's range of the record: its pairs,
    then the exact counts of the listed entries. A failed read fails the op: no answer
    carries zeros for a read that failed."""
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
    kept = [(entry, counts[n]) for n, entry in enumerate(listed, start=1) if n in counts]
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
    present = [entry for entry, _ in kept] + entries[len(listed) :]
    more = len(entries) > input.limit
    return RunRevisionRunsOutput(
        found=True,
        kind=input.kind,
        key=input.key,
        since=since_text,
        until=until_text,
        revisions=[_revision(input.kind, entry, row) for entry, row in kept],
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

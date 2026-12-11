"""Two revisions of one item compared by the runs each was served: which entry of the
read record each named version belongs to, and the whole answer from the rows read.

A side holds the runs that were served its revision and not the other, have exactly one
row in the namespaces read and are inside the task set. The statement that reads the run
rows counts them; `comparison` adds what a count needs to be read (the pass share with
its Wilson interval, a null where nothing was graded or timed) and says every count in
sentences. It states an association and names no better side.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import NamedTuple

from server.memory.domain.read_receipts import MEMORY, ComparedRuns
from server.tasks.domain.revision_outcomes import (
    Entry,
    ambiguous_sentence,
    counted,
    elsewhere_sentence,
    session_runs_sentence,
)
from server.tracker.domain.test_signal import wilson_interval

# The run-row fields a task set filters on and a side lists the values of, in the order
# an answer names them.
TASK_SET_FIELDS = ("agent", "environment", "model", "consumer")
# The values one task-set field takes.
# not a setting: the shape of one request
TASK_SET_VALUES = 20
# The values of one run field a side lists.
# not a setting: the shape of one answer
VALUES_LISTED = 10
BASELINE = "baseline"
COMPARED = "compared"
NOTE = (
    "The counts describe the runs listed. A difference between the two sides is an"
    " association, not a cause: the runs differ in more than the revision they were"
    " served."
)
ONE_REVISION = (
    "baseline and compared name two versions of one content; a comparison needs two revisions"
)


class NamedRevision(NamedTuple):
    """A revision a version names: its versions, ascending, and the (version, content
    hash) pairs of the record that belong to it."""

    versions: tuple[int, ...]
    pairs: tuple[tuple[int, str], ...]


class Named(NamedTuple):
    """The revisions two versions name. A side is None when no revision of the record
    holds its version; `refusal` says why the two cannot be compared at all."""

    baseline: NamedRevision | None = None
    compared: NamedRevision | None = None
    refusal: str = ""


def named_revisions(entries: Sequence[Entry], baseline: int, compared: int) -> Named:
    """The revision that holds each version among its `versions`, from the entries of
    the record (`entries_of`). A version two revisions hold names neither, and two
    versions of one revision are one side: both are refused. The unrecorded entry and a
    revision held by its hash alone hold no version, so no version names them."""
    found: list[Entry | None] = []
    for version in (baseline, compared):
        holders = [e for e in entries if e.revision and version in e.revision.versions]
        if len(holders) > 1:
            return Named(
                refusal=f"version {version} is held by more than one revision in this"
                " window; name another version of the revision"
            )
        found.append(holders[0] if holders else None)
    if found[0] is not None and found[0] is found[1]:
        return Named(refusal=ONE_REVISION)
    sides = [
        NamedRevision(entry.revision.versions, entry.pairs)
        if entry is not None and entry.revision is not None
        else None
        for entry in found
    ]
    return Named(sides[0], sides[1])


class Side(NamedTuple):
    """One side of a comparison, as the answer prints it. The grades sum to `runs`, and
    for a memory so do the three reliance counts, which are None for a document and a
    skill. `pass_share` and its interval are None when no run is graded, and the two
    durations when no run holds one. `runs_examined` is the labels served this revision
    and not the other: `runs`, the side's part of the runs the task set left out,
    `runs_elsewhere` and `runs_ambiguous` sum to it."""

    versions: tuple[int, ...]
    runs: int
    grades: dict[str, int]
    pass_share: float | None
    pass_share_interval: tuple[float, float] | None
    reported: int | None
    retrieved_only: int | None
    reliance_unknown: int | None
    duration_ms_p50: int | None
    duration_ms_p90: int | None
    runs_without_duration: int
    top: dict[str, tuple[tuple[str, int], ...]]
    other: dict[str, int]
    runs_examined: int
    runs_elsewhere: int
    runs_ambiguous: int
    session_runs: int


class Comparison(NamedTuple):
    """The answer for two revisions the record holds."""

    baseline: Side
    compared: Side
    served_both: int
    outside_task_set: int
    differs: tuple[str, ...]
    statement: str


# A set no label was served: the read returns no row for it.
_NO_RUNS = ComparedRuns(
    *(0,) * 15,
    top={field: () for field in TASK_SET_FIELDS},
    other=dict.fromkeys(TASK_SET_FIELDS, 0),
    differing=(),
)


def _side(kind: str, versions: tuple[int, ...], row: ComparedRuns, session_runs: int) -> Side:
    graded = row.passed + row.failed
    timed = row.runs > row.untimed
    memory = kind == MEMORY
    return Side(
        versions=versions,
        runs=row.runs,
        grades={"pass": row.passed, "fail": row.failed, "ungraded": row.ungraded},
        # Ungraded runs take no share: the denominator is the graded runs alone.
        pass_share=round(row.passed / graded, 4) if graded else None,
        pass_share_interval=wilson_interval(row.passed, graded),
        reported=row.reported if memory else None,
        retrieved_only=row.retrieved_only if memory else None,
        reliance_unknown=row.reliance_unknown if memory else None,
        duration_ms_p50=row.duration_p50 if timed else None,
        duration_ms_p90=row.duration_p90 if timed else None,
        runs_without_duration=row.untimed,
        top=row.top,
        other=row.other,
        runs_examined=row.labels,
        runs_elsewhere=row.elsewhere,
        runs_ambiguous=row.ambiguous,
        session_runs=session_runs,
    )


def _side_sentence(name: str, side: Side) -> str:
    """A side's runs, grades and pass share, after its name and its versions."""
    label = "version" if len(side.versions) == 1 else "versions"
    head = f"{name}, {label} {', '.join(str(v) for v in side.versions)}:"
    if not side.runs:
        return f"{head} no readable run in the task set."
    graded = side.grades["pass"] + side.grades["fail"]
    if side.pass_share_interval is None:
        return f"{head} {counted(side.runs, 'run')}, none graded, so no pass share."
    low, high = side.pass_share_interval
    return (
        f"{head} {counted(side.runs, 'run')}; {side.grades['pass']} passed,"
        f" {side.grades['fail']} failed, {side.grades['ungraded']} ungraded; pass share"
        f" {side.pass_share} of {counted(graded, 'graded run')}, 95% interval {low} to"
        f" {high}."
    )


def _unknown_sentences(name: str, side: Side) -> list[str]:
    """What the side could not count toward a grade, in the sentences `run.revision_runs`
    says of a revision, each after the side's name."""
    parts = []
    if side.runs_elsewhere:
        parts.append(elsewhere_sentence(side.runs_elsewhere))
    if side.runs_ambiguous:
        parts.append(ambiguous_sentence(side.runs_ambiguous))
    if side.session_runs:
        parts.append(session_runs_sentence(side.session_runs))
    return [f"{name}: {part}" for part in parts]


def _listed(names: Sequence[str]) -> str:
    """The names as a phrase: one alone, two joined by "and", more with commas before it."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def comparison(
    kind: str,
    versions: tuple[tuple[int, ...], tuple[int, ...]],
    rows: Iterable[ComparedRuns],
    session_runs: tuple[int, int],
    cut: bool = False,
) -> Comparison:
    """The whole answer for the baseline and the compared revision, whose `versions`
    and `session_runs` are given in that order, from `rows`, the read's counts of the
    labels served the baseline alone (set 1), the compared revision alone (set 2) and
    both (set 3). A set with no label has no row. `cut` says the item's oldest served
    pairs were left out of the read."""
    by_set = {row.served: row for row in rows}
    alone = [by_set.get(1, _NO_RUNS), by_set.get(2, _NO_RUNS)]
    baseline, compared = (_side(kind, versions[n], alone[n], session_runs[n]) for n in range(2))
    # A run served both revisions is evidence for neither, whatever its row says.
    served_both = by_set[3].labels if 3 in by_set else 0
    outside = alone[0].outside + alone[1].outside
    # With an empty side every field would differ, and nothing is compared.
    differs = alone[0].differing if baseline.runs and compared.runs else ()
    parts = [_side_sentence("Baseline", baseline), _side_sentence("Compared", compared)]
    if served_both == 1:
        parts.append("1 run was served both revisions and is in neither side.")
    elif served_both:
        parts.append(f"{served_both} runs were served both revisions and are in neither side.")
    if outside == 1:
        parts.append("1 readable run is outside the task set.")
    elif outside:
        parts.append(f"{outside} readable runs are outside the task set.")
    parts += _unknown_sentences("Baseline", baseline) + _unknown_sentences("Compared", compared)
    if differs:
        parts.append(f"The two sides differ in {_listed(differs)}.")
    if cut:
        parts.append(
            "The oldest served versions in this window were cut from the read; a run"
            " served only those is in no side."
        )
    return Comparison(baseline, compared, served_both, outside, differs, " ".join(parts))


def missing_statement(versions: Sequence[int], cut: bool) -> str:
    """The sentences of an answer that found no revision for `versions`, the versions
    named that the record does not hold; `cut` says the item's oldest served pairs were
    left out of the read. An item that was never served and one that does not exist
    read alike."""
    parts = [
        f"The read record holds no read of version {version} of this item in this window."
        for version in versions
    ]
    if cut:
        parts.append(
            "The oldest served versions in this window were cut from the read; a shorter"
            " window may hold the version."
        )
    return " ".join(parts)

"""Replace a repeated step block with a short marker.

A run of agent steps stores the same long block on every row (the actions
still available, a page header, a tool banner). When the rows are already in
step order, or in the reverse of that order, a run of whole lines of 200
characters or more that is identical to one in the previous row of the same
run is written as ``[same as step N]``. ``N`` is the step whose text still
shows the block. The match is exact. A row with no step is left as stored.
"""

from __future__ import annotations

from typing import NamedTuple

_BLOCK_CHARS = 200
# Past this, the line index is more work than a prefix, a suffix and paragraphs.
_MAX_LINES = 120


class StepRow(NamedTuple):
    """One rendered row: its step, the run it belongs to, and its original text."""

    seq: int | None
    run: str
    text: str


def compact_repeated_blocks(rows: list[StepRow]) -> list[str]:
    """The texts in this order. A run is shortened only when its steps rise or
    fall the whole way through the order, so a rank list that jumps around is
    left whole."""
    texts = [row.text for row in rows]
    ordered = _ordered_runs(rows)
    if not ordered:
        return texts
    owners: dict[str, dict[str, int]] = {}
    shown: dict[str, str] = {}
    seq_of: dict[str, int] = {}
    original: dict[str, str] = {}
    for index, row in enumerate(rows):
        if row.seq is None or row.run not in ordered:
            continue
        earlier = original.get(row.run)
        if earlier is None:
            original[row.run] = row.text
            shown[row.run] = row.text
            seq_of[row.run] = row.seq
            continue
        rendered = _replace(
            earlier,
            row.text,
            owners.setdefault(row.run, {}),
            shown[row.run],
            seq_of[row.run],
        )
        texts[index] = rendered
        original[row.run] = row.text
        shown[row.run] = rendered
        seq_of[row.run] = row.seq
    return texts


def compact_repeated_blocks_by_step(rows: list[StepRow]) -> list[str]:
    """The same shortening, compared in ascending step order within each run.
    The returned texts stay in the input order, which is the order a search
    ranked them."""
    texts = [row.text for row in rows]
    groups: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if row.seq is None:
            continue
        groups.setdefault(row.run, []).append(index)
    for indexes in groups.values():
        indexes.sort(key=lambda index: rows[index].seq or 0)
        compacted = compact_repeated_blocks([rows[index] for index in indexes])
        for index, text in zip(indexes, compacted, strict=True):
            texts[index] = text
    return texts


def _ordered_runs(rows: list[StepRow]) -> set[str]:
    """Runs whose steps strictly rise, or strictly fall, in this order."""
    seqs: dict[str, list[int]] = {}
    for row in rows:
        if row.seq is None:
            continue
        seqs.setdefault(row.run, []).append(row.seq)
    return {run for run, steps in seqs.items() if _strictly_monotonic(steps)}


def _strictly_monotonic(steps: list[int]) -> bool:
    if len(steps) < 2:
        return False
    rising = all(later > earlier for earlier, later in zip(steps, steps[1:], strict=False))
    falling = all(later < earlier for earlier, later in zip(steps, steps[1:], strict=False))
    return rising or falling


def _marker(step: int) -> str:
    return f"[same as step {step}]"


def _cite(block: str, owners: dict[str, int], shown: str, step: int) -> int:
    """The step whose rendered text still contains ``block``. The previous row
    is that step when it still shows the block, and an earlier one when it
    has already been replaced."""
    if block in shown:
        owners[block] = step
        return step
    return owners.get(block, step)


def _replace(previous: str, current: str, owners: dict[str, int], shown: str, step: int) -> str:
    prev = previous.split("\n")
    cur = current.split("\n")
    if len(prev) > _MAX_LINES or len(cur) > _MAX_LINES:
        return _replace_coarse(previous, current, owners, shown, step)
    starts: dict[str, list[int]] = {}
    for index, line in enumerate(prev):
        starts.setdefault(line, []).append(index)
    out: list[str] = []
    cursor = 0
    while cursor < len(cur):
        best_end: int | None = None
        best_block = ""
        for origin in starts.get(cur[cursor], ()):
            span = 0
            while (
                cursor + span < len(cur)
                and origin + span < len(prev)
                and cur[cursor + span] == prev[origin + span]
            ):
                span += 1
            if span == 0:
                continue
            block = "\n".join(cur[cursor : cursor + span])
            if len(block) >= _BLOCK_CHARS and (best_end is None or cursor + span > best_end):
                best_end = cursor + span
                best_block = block
        if best_end is None:
            out.append(cur[cursor])
            cursor += 1
            continue
        out.append(_marker(_cite(best_block, owners, shown, step)))
        cursor = best_end
    return "\n".join(out)


def _replace_coarse(
    previous: str, current: str, owners: dict[str, int], shown: str, step: int
) -> str:
    """A long body: the shared line prefix, the shared line suffix, and any
    paragraph in the middle that is the same paragraph of the previous row."""
    prev = previous.split("\n")
    cur = current.split("\n")
    head = _line_run(prev, cur, suffix=False, skip=0)
    tail = _line_run(prev, cur, suffix=True, skip=head)
    middle_lines = cur[head : len(cur) - tail if tail else len(cur)]
    middle = _replace_paragraphs("\n".join(middle_lines), previous, owners, shown, step)
    parts: list[str] = []
    if head:
        parts.append(_marker(_cite("\n".join(cur[:head]), owners, shown, step)))
    if middle:
        parts.append(middle)
    if tail:
        parts.append(_marker(_cite("\n".join(cur[-tail:]), owners, shown, step)))
    if not parts:
        return current
    return "\n".join(parts)


def _line_run(prev: list[str], cur: list[str], *, suffix: bool, skip: int) -> int:
    """How many leading or trailing lines match and add up to the block size."""
    limit = min(len(prev), len(cur)) - skip
    count = 0
    while count < limit:
        left = prev[-1 - count] if suffix else prev[count]
        right = cur[-1 - count] if suffix else cur[count]
        if left != right:
            break
        count += 1
    while count > 0:
        block = cur[-count:] if suffix else cur[:count]
        if len("\n".join(block)) >= _BLOCK_CHARS:
            return count
        count -= 1
    return 0


def _replace_paragraphs(
    current: str, previous: str, owners: dict[str, int], shown: str, step: int
) -> str:
    shared = {para for para in previous.split("\n\n") if len(para) >= _BLOCK_CHARS}
    if not shared or not current:
        return current
    parts = [
        _marker(_cite(para, owners, shown, step)) if para in shared else para
        for para in current.split("\n\n")
    ]
    return "\n\n".join(parts)

"""Transcript scoring against a reference: the word error rate and the words the two
share in order, which the startup check reads. Pure."""

from __future__ import annotations

from collections.abc import Sequence

from loom_extractor.stt.transcript import normalize


def words(text: str) -> list[str]:
    """`text`'s words as compared: normalized, empty ones (punctuation) left out."""
    return [w for w in (normalize(t) for t in text.split()) if w]


def _table(ref: Sequence[str], hyp: Sequence[str]) -> list[list[int]]:
    """The edit-distance table: cell [i][j] costs ref[:i] into hyp[:j]."""
    table = [list(range(len(hyp) + 1))]
    for i, r in enumerate(ref, 1):
        row = [i]
        for j, h in enumerate(hyp, 1):
            row.append(min(table[i - 1][j] + 1, row[j - 1] + 1, table[i - 1][j - 1] + (r != h)))
        table.append(row)
    return table


def word_errors(ref: Sequence[str], hyp: Sequence[str]) -> float:
    """Substitutions, deletions and insertions over the reference's words."""
    if not ref:
        return float(bool(hyp))
    return _table(ref, hyp)[-1][-1] / len(ref)


def matched(ref: Sequence[str], hyp: Sequence[str]) -> list[tuple[int, int]]:
    """(reference index, hypothesis index) of each word the best alignment keeps."""
    table = _table(ref, hyp)
    pairs = []
    i, j = len(ref), len(hyp)
    while i and j:
        if ref[i - 1] == hyp[j - 1] and table[i][j] == table[i - 1][j - 1]:
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif table[i][j] == table[i - 1][j - 1] + 1:
            i, j = i - 1, j - 1
        elif table[i][j] == table[i - 1][j] + 1:
            i -= 1
        else:
            j -= 1
    return pairs[::-1]

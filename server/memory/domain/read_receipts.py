"""Read receipts: which revision of an item an answer carried.

A receipt joins two things. An op's answer names the items it carried (`Item`). The code
that held a row while the op ran noted the revision it held (`Noted`). `receipts` pairs
them. A revision comes from the answer or from a note made while the op ran, never from
a later read.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import NamedTuple

MEMORY = "memory"
DOCUMENT = "document"
# A namespace's skill: the key is its name, the version its revision.
SKILL = "skill"


class Item(NamedTuple):
    """One item of an answer. `version` is the version the answer carries for it: 0 when
    the read that produced it held none (a passage of the row, not the row), None when
    the answer names the row without a version."""

    kind: str
    namespace: str
    key: str
    version: int | None = None
    chunk_idx: int = -1


class Noted(NamedTuple):
    """The revision a read held: a memory row's version and content hash, or a document's
    revision and stored version. An empty hash and a zero version read as not recorded.
    `withheld` marks a hash the read left out on purpose (a redacted or high-sensitivity
    row): no other note of that version adds it. The mark stays in the notes and is never
    stored."""

    version: int = 0
    sha256: str = ""
    doc_version: int = 0
    withheld: bool = False


# The revisions noted for each (kind, namespace, key), by version: one key can hold a row
# for each writer and session, and one op can read the key more than once.
Notes = dict[tuple[str, str, str], dict[int, Noted]]

NOT_RECORDED = Noted()

# Two stored versions were noted for one document revision: which of them a chunk came
# from is not recorded. Kept in the notes so a third note cannot settle it; never stored.
_SEVERAL = -1


def add_note(notes: Notes, kind: str, namespace: str, key: str, noted: Noted) -> None:
    """Keep `noted` for the item. A second note of the same version adds what the first
    lacked: one leg reads a row's hash and another only its version. A hash either read
    withheld stays out: the row was redacted or labelled between the two reads."""
    held = notes.setdefault((kind, namespace, key), {})
    earlier = held.get(noted.version)
    if earlier is not None:
        noted = Noted(
            noted.version,
            earlier.sha256 or noted.sha256,
            _agreed(earlier.doc_version, noted.doc_version),
            earlier.withheld or noted.withheld,
        )
    held[noted.version] = noted._replace(sha256="") if noted.withheld else noted


def _agreed(earlier: int, later: int) -> int:
    """The stored version two notes of one revision agree on."""
    if not later or later == earlier:
        return earlier
    return later if not earlier else _SEVERAL


def _stored(noted: Noted) -> Noted:
    """`noted` as a receipt stores it: a stored version the notes disagree on is 0, and
    the mark of a withheld hash is dropped."""
    return noted._replace(doc_version=max(noted.doc_version, 0), withheld=False)


def revision_of(item: Item, notes: Notes) -> Noted | None:
    """The revision of `item`, or None when the answer names a row nobody noted.

    An answer that carries the item's version records that version, with what a note of
    it adds: the hash, or a document's stored version. An answer that names the row alone
    takes what the notes of its key agree on. One table's version of a row is not
    another's (a search document is rewritten at its own version), so the notes agree
    when they all carry one hash; the version is recorded when only one was noted. Notes
    that do not agree leave the revision not recorded."""
    held = notes.get((item.kind, item.namespace, item.key), {})
    if item.version is not None:
        return _stored(held.get(item.version) or Noted(item.version))
    rows = [noted for version, noted in held.items() if version]
    if not rows:
        return NOT_RECORDED if held else None
    if len(rows) == 1:
        return _stored(rows[0])
    hashes = {noted.sha256 for noted in rows}
    return Noted(0, hashes.pop()) if len(hashes) == 1 else NOT_RECORDED


def every_noted(notes: Notes) -> list[tuple[Item, Noted]]:
    """Every noted revision as an item of the answer: a key lookup notes exactly the rows
    it serves."""
    return [
        (Item(kind, namespace, key, noted.version), _stored(noted))
        for (kind, namespace, key), held in notes.items()
        for noted in held.values()
    ]


def receipts(items: Iterable[Item], notes: Notes) -> list[tuple[Item, Noted]]:
    """Each item of the answer with its revision, once per revision. An item whose
    revision is not recorded is left out when the answer also carries a recorded revision
    of it: a passage of a row beside the row itself."""
    paired: dict[tuple[str, str, str, int, Noted], Item] = {}
    for item in items:
        noted = revision_of(item, notes)
        if noted is not None:
            paired.setdefault((item.kind, item.namespace, item.key, item.chunk_idx, noted), item)
    recorded = {place[:4] for place in paired if place[4] != NOT_RECORDED}
    return [
        (item, place[4])
        for place, item in paired.items()
        if place[4] != NOT_RECORDED or place[:4] not in recorded
    ]


class ServedPair(NamedTuple):
    """One (version, content hash) pair an item's served receipts hold in a window, with
    its reads and the newest of them. A zero version and an empty hash are not recorded."""

    version: int
    sha256: str
    receipts: int
    last_served: datetime


class RevisionCounts(NamedTuple):
    """The served reads of one group of an item's pairs. `rev` is the group's number as
    the read was given it. `unlabelled` reads named no run; `runs` and `session_runs`
    count distinct labels, an MCP session's own run apart; `readers` counts distinct
    readers."""

    rev: int
    receipts: int
    unlabelled: int
    runs: int
    session_runs: int
    readers: int
    first_served: datetime
    last_served: datetime


class RunTally(NamedTuple):
    """The runs that were served one group of an item's pairs, counted by what the run
    rows of the namespaces read hold for each run label. `rev` is the group's number as
    the read was given it and `runs` its distinct labels, an MCP session's own run left
    out. A label is `readable` when one row holds it, `elsewhere` when none does and
    `ambiguous` when rows of two or more namespaces do. The grades and the reliance
    count the readable labels: `reported` and `retrieved_only` are the rows of the
    item's namespace that name the key in `memories_used` and that do not, and
    `reliance_unknown` the rows of another namespace. `listed` holds the readable labels
    served most recently, newest first."""

    rev: int
    runs: int
    readable: int
    elsewhere: int
    ambiguous: int
    passed: int
    failed: int
    ungraded: int
    reported: int
    retrieved_only: int
    reliance_unknown: int
    listed: tuple[str, ...]

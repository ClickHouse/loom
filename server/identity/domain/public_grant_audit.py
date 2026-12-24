"""A public grant's audit rows as a reader of the collection reads them. Pure.

The dry run's own record (`grants.public_preview`, its counts under `counts`) and the op's
row of a confirm (`grants.create`, under `previewed` and `applied`) hold counts taken over
what the dry run's caller reads. Every reader of the collection reads its audit rows
(`audit.list`, `erasure.export`, a snapshot's audit tail), so each is answered with what
that reader may be told. The counts of the collection's own rows and its feeding sources
stay as stored. `lapsed_withheld` names only the places the reader reads, and only when the
list was not cut: a cut list is the first places of the caller's reach, so which of them it
holds would change with a place the reader cannot read. `lapsed_withheld_truncated` and
`shadow_rows_withheld` depend on the caller's whole reach, which no check of the reader's
splits, and are withheld from every reader. The confirm reads its record's counts from the
store, as stored."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any, Final

# The event of a dry run's record.
PREVIEW_EVENT: Final = "grants.public_preview"
# The fields of each event's subject that hold counts; a `grants.create` row holds them
# only for a confirmed grant to `public`.
COUNTS_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    PREVIEW_EVENT: ("counts",),
    "grants.create": ("previewed", "applied"),
}
# The counts every reader of the collection is told as stored.
COUNTS_KEPT: Final = (
    "items_readable",
    "rows_readable",
    "feeding_sources",
    "feeding_sources_truncated",
)
# What a scoped view says in place of the counts it leaves out.
WITHHELD_MARK: Final = {"caller_counts": "withheld"}


def counted_places(event_type: str, subject: str) -> list[str]:
    """The places a public grant's audit row lists in a `lapsed_withheld` that was not
    cut: those a reader is told of only when it reads them. [] for any other row."""
    return [
        str(place["namespace"])
        for counts in _counts(event_type, _parsed(subject))
        for place in _uncut(counts) or ()
    ]


def scoped_subject(event_type: str, subject: str, readable: frozenset[str]) -> str:
    """`subject` as a reader who reads the namespaces `readable` is told it: each counts
    field `scoped_counts`. A row that holds no counts is answered as stored, byte for
    byte."""
    parsed = _parsed(subject)
    fields = [f for f in COUNTS_FIELDS.get(event_type, ()) if parsed.get(f) is not None]
    if not fields:
        return subject
    scoped = {name: scoped_counts(parsed[name], readable) for name in fields}
    return json.dumps({**parsed, **scoped}, sort_keys=True)


def scoped_counts(counts: Any, readable: frozenset[str]) -> dict[str, Any]:
    """`counts` for a reader who reads `readable`: the kept counts as stored, the places
    of an uncut `lapsed_withheld` it reads, and `WITHHELD_MARK`. A field in none of these
    is dropped, so one a later change adds is withheld until it is classed."""
    if not isinstance(counts, Mapping):
        return dict(WITHHELD_MARK)
    kept = {name: counts[name] for name in COUNTS_KEPT if name in counts}
    if (places := _uncut(counts)) is not None:
        kept["lapsed_withheld"] = [p for p in places if p["namespace"] in readable]
    return {**kept, **WITHHELD_MARK}


def _parsed(subject: str) -> dict[str, Any]:
    try:
        parsed = json.loads(subject)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _counts(event_type: str, parsed: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    for name in COUNTS_FIELDS.get(event_type, ()):
        counts = parsed.get(name)
        if isinstance(counts, Mapping):
            yield counts


def _uncut(counts: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """The places `counts` lists in `lapsed_withheld`, each with a name; None when the
    list was cut."""
    if counts.get("lapsed_withheld_truncated"):
        return None
    listed = counts.get("lapsed_withheld")
    if not isinstance(listed, list):
        return []
    return [p for p in listed if isinstance(p, Mapping) and isinstance(p.get("namespace"), str)]


__all__ = [
    "COUNTS_FIELDS",
    "COUNTS_KEPT",
    "PREVIEW_EVENT",
    "WITHHELD_MARK",
    "counted_places",
    "scoped_counts",
    "scoped_subject",
]

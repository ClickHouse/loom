"""How `knowledge.covering` ranks the sections that describe a path or a symbol: one
candidate per anchor row, the nearest anchor of each section, the order rows are served
in, and why a row is not one the coding plugins' file hook offers.

Nearest first: a section anchored on the symbol, then on the file, then on a glob (the
longest literal prefix, then the fewest wildcards). Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from server.memory.domain.instruction_lines import host_loads

RankClass = Literal["symbol", "file", "glob"]
NotInHook = Literal["", "not_taken_up", "host_loaded", "glob_without_prefix"]
CLASS_ORDER: Mapping[str, int] = {"symbol": 0, "file": 1, "glob": 2}
# the most deliberate declaration first
CHANNEL_ORDER: Mapping[str, int] = {"inline": 0, "frontmatter": 1, "automatic": 2}
CANDIDATES_MAX = 2000  # not a setting: bounds one read; far above any real file
SYMBOL_DEFINITIONS_MAX = 50  # not a setting: a bare name defined everywhere
# not a setting: the rows a symbol's definitions read keeps; overloads collapse after it,
# so SYMBOL_DEFINITIONS_MAX definitions usually survive
DEFINITIONS_READ_MAX = 4 * SYMBOL_DEFINITIONS_MAX
COVERING_TAKE_UP_MAX = 500  # not a setting: the IN set of one read
_ENCLOSING_MAX = 4  # not a setting: the enclosing names tried for one qualified name
_SEPARATOR = re.compile(r"\.|::")


@dataclass(frozen=True)
class Candidate:
    """One anchor row of the coverage read (`document_anchors.covering_candidates`)."""

    namespace: str
    source_uri: str
    section_key: str
    section_path: tuple[str, ...]
    section_sha256: str
    anchor_key: str
    channel: str
    kind: str
    declared: str
    path: str  # the file, or a glob's literal prefix ('' for none)
    qualified_name: str
    start_line: int
    end_line: int
    state: str
    glob_class: str
    glob_rank: int
    tracks: bool
    cited_names: tuple[str, ...]  # a file anchor: the names its section cites in the file

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> Candidate:
        return cls(
            namespace=str(row["namespace"]),
            source_uri=str(row["source_uri"]),
            section_key=str(row["section_key"]),
            section_path=tuple(row["section_path"] or ()),
            section_sha256=str(row["section_sha256"] or ""),
            anchor_key=str(row["anchor_key"]),
            channel=str(row["channel"]),
            kind=str(row["kind"]),
            declared=str(row["declared"]),
            path=str(row["path"]),
            qualified_name=str(row["qualified_name"]),
            start_line=int(row["start_line"] or 0),
            end_line=int(row["end_line"] or 0),
            state=str(row["state"]),
            glob_class=str(row["glob_class"] or ""),
            glob_rank=int(row["glob_rank"] or 0),
            tracks=bool(row["tracks"]),
            cited_names=tuple(row["cited_names"] or ()),
        )

    @property
    def rank_class(self) -> str:
        """The anchor's kind: a file anchor that cites names is still class `file`."""
        return self.kind


def anchor_order(c: Candidate) -> tuple[int, int, int, str]:
    """Which anchor of a section is the nearest: symbol, file, glob; inside the glob class
    the higher rank (longest literal prefix, then fewest wildcards); then the most
    deliberate channel; then the anchor key."""
    rank = c.glob_rank if c.kind == "glob" else 0
    return (
        CLASS_ORDER.get(c.rank_class, len(CLASS_ORDER)),
        -rank,
        CHANNEL_ORDER.get(c.channel, len(CHANNEL_ORDER)),
        c.anchor_key,
    )


def best_per_section(cands: Iterable[Candidate]) -> list[Candidate]:
    """The nearest candidate of each (namespace, source_uri, section_key), before any row
    is counted: a section three anchors match is one row."""
    best: dict[tuple[str, str, str], Candidate] = {}
    for c in cands:
        k = (c.namespace, c.source_uri, c.section_key)
        held = best.get(k)
        if held is None or anchor_order(c) < anchor_order(held):
            best[k] = c
    return list(best.values())


def row_order(
    *,
    rank_class: str,
    glob_rank: int,
    marked: bool,
    section_key: str,
    title: str,
    namespace: str,
    source_uri: str,
    section_path: Sequence[str],
    ordinal: int,
) -> tuple[Any, ...]:
    """Nearest first; inside a rank class (and a glob rank) marked sections first, then
    sections before the document level, then by title; the address breaks every tie."""
    return (
        CLASS_ORDER.get(rank_class, len(CLASS_ORDER)),
        -glob_rank if rank_class == "glob" else 0,
        0 if marked else 1,
        0 if section_key else 1,  # '' is the document level; '^' (the preamble) a section
        title.casefold(),
        namespace,
        source_uri,
        tuple(section_path),
        ordinal,
    )


def not_in_hook(
    *,
    namespace: str,
    hook_scope: Collection[str],
    own_repository_document: bool,
    repo_path: str,
    client: str,
    kind: str,
    anchor_path: str,
) -> NotInHook:
    """Why the coding plugins' file hook does not offer a row, '' when it does, the first
    reason that holds: its namespace is not one the session reads (taking it up is the one
    act that changes that), the host loads the file by itself (a document of the
    repository the session runs in), or its glob has no literal directory prefix."""
    if namespace not in hook_scope:
        return "not_taken_up"
    if own_repository_document and host_loads(client, repo_path):
        return "host_loaded"
    if kind == "glob" and anchor_path == "":
        return "glob_without_prefix"
    return ""


def enclosing(qualified_name: str) -> list[str]:
    """The names that contain `qualified_name`, nearest first, at most four:
    `pkg.Invoice.total` gives `pkg.Invoice` and `pkg`; `.` and `::` both separate."""
    cuts = [m.start() for m in _SEPARATOR.finditer(qualified_name) if m.start() > 0]
    return [qualified_name[:i] for i in reversed(cuts)][:_ENCLOSING_MAX]


__all__ = [
    "CANDIDATES_MAX",
    "CHANNEL_ORDER",
    "CLASS_ORDER",
    "COVERING_TAKE_UP_MAX",
    "DEFINITIONS_READ_MAX",
    "SYMBOL_DEFINITIONS_MAX",
    "Candidate",
    "NotInHook",
    "RankClass",
    "anchor_order",
    "best_per_section",
    "enclosing",
    "not_in_hook",
    "row_order",
]

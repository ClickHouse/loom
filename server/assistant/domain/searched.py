"""What an answer's searches covered: the filters each one ran with, in words, and the
union of the coverage blocks its reads returned.

Both come from the receipts of calls the answer made and the server accepted, never
from the answer's text. A source a search names is one its source filter matched by
name among the sources the caller reads, which refuses any other (`unknown_source`), so
a name in `searched` is the source's own name as the catalogue lists it. A page of a
search's hits (`page`) runs no search and resolves no source, so it names nothing, and
neither does a `search.query` whose `sections` leave the documents out. Pure: the
receipts are the app layer's (`server.assistant.app.tools.Receipt`).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import reduce
from typing import Any, Final, Protocol

from pydantic import AwareDatetime, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from server.core.past_time import Gap
from server.core.read_envelope import (
    NARROWING_REASONS,
    Coverage,
    CoverageNotes,
    LegCoverage,
    LegState,
    SourceCoverage,
    SourceState,
    TrimmedReason,
    WithheldReason,
    audience_marked,
    coverage_notes,
    coverage_withhold,
    finish_coverage,
    larger,
)

# What `searched` says for a search that names no source.
ALL_SOURCES: Final = "all sources"
# The search ops and the inputs of each that narrow what it reads: a search is named in
# `searched` by them, and a call's repeat key takes them as the search applies them
# (`server.assistant.domain.repeat.repeat_key`).
SEARCH_FILTERS: Final[Mapping[str, tuple[str, ...]]] = {
    "knowledge.search": ("sources", "kinds", "tags", "uri_prefix", "since", "until", "date"),
    "knowledge.grep": ("uri_prefix",),
    "search.query": ("sources", "kinds", "tags", "uri_prefix", "since", "until", "date"),
}
# The ops whose coverage blocks an answer's union joins: their answer carries the shared
# block, a `live.query` answer one leg per call (`live:<namespace>/<live source>`).
# `knowledge.get`'s `coverage` is a report of the document's extraction, not one.
UNION_OPS: Final = frozenset(
    {"knowledge.search", "memory.search", "insights.query", "search.query", "live.query"}
)

# How far each leg state falls short of a whole read: of one leg's entries in several
# blocks, the one that falls furthest short stands for the leg. A skip the request
# narrowed falls short of nothing, so it ranks below a search.
_LEG_RANK: Final[Mapping[LegState, int]] = {
    "searched": 0,
    "skipped": 1,
    "partial": 2,
    "not_found": 3,
    "rate_limited": 4,
    "cut_off": 5,
    "unavailable": 6,
    "refused": 7,
}
_NARROWED_RANK: Final = -1
_SOURCE_RANK: Final[Mapping[SourceState, int]] = {
    "current": 0,
    "behind": 1,
    "paused": 2,
    "not_syncing": 3,
    "unknown": 4,
}
_INSTANT: Final = TypeAdapter(AwareDatetime)


class ReceiptView(Protocol):
    """One call an answer made and the server answered."""

    @property
    def op(self) -> str: ...
    @property
    def arguments(self) -> Mapping[str, Any]: ...
    @property
    def result(self) -> Mapping[str, Any]: ...


def search_filters(op: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The filters of `op`'s `SEARCH_FILTERS` that `arguments` set, by name, each list as
    its distinct strings in sorted order, each path prefix stripped as the search strips
    it, each bound of the window that reads as an instant in UTC ISO form, and `date`
    only when it is `created` beside a window, the one case the search compares it, so
    two calls that select the same documents hold the same filters; none for an op not
    in the table."""
    out: dict[str, Any] = {}
    for name in SEARCH_FILTERS.get(op, ()):
        value = arguments.get(name)
        if isinstance(value, list):
            strings = (v for v in value if isinstance(v, str))
            if name == "uri_prefix":
                strings = (v.strip() for v in strings)
            value = sorted({v for v in strings if v})
        elif name in ("since", "until") and (instant := _utc(value)) is not None:
            value = instant.isoformat()
        if value not in (None, [], ""):
            out[name] = value
    if out.get("date") != "created" or not ("since" in out or "until" in out):
        out.pop("date", None)
    return out


def page_handle(arguments: Mapping[str, Any]) -> str:
    """The handle of the page of a search's hits a call reads; '' for a call that runs
    its search, a blank `page` included, as the search reads one."""
    page = arguments.get("page")
    return page.strip() if isinstance(page, str) else ""


def skips_documents(op: str, arguments: Mapping[str, Any]) -> bool:
    """Whether a call runs a `search.query` whose `sections` leave the documents
    (`knowledge`) out: it reads no source. A page of a search's hits runs no search."""
    sections = arguments.get("sections")
    return (
        op == "search.query"
        and not page_handle(arguments)
        and isinstance(sections, list)
        and "knowledge" not in sections
    )


def searched(receipts: Iterable[ReceiptView]) -> list[str]:
    """One entry per search receipt, each distinct entry once, in first-seen order: its
    `sources` joined by ", ", else `ALL_SOURCES`, then its other filters inside one pair
    of parentheses, joined by "; ": "kind <k>" per kind, "tag <t>" per tag, "under <p>"
    per prefix, then its window, "<date> <since> to <until>", "<date> since <since>" or
    "<date> until <until>", with each instant as its UTC date and <date> `modified` or
    `created`. A page of a search's hits is no entry: the search it continues is one. A
    search that leaves the documents out (`skips_documents`) is none either."""
    return list(
        dict.fromkeys(
            _entry(search_filters(r.op, r.arguments))
            for r in receipts
            if r.op in SEARCH_FILTERS
            and not page_handle(r.arguments)
            and not skips_documents(r.op, r.arguments)
        )
    )


def _entry(filters: Mapping[str, Any]) -> str:
    base = ", ".join(_listed(filters, "sources")) or ALL_SOURCES
    qualifiers = [
        *(f"kind {kind}" for kind in _listed(filters, "kinds")),
        *(f"tag {tag}" for tag in _listed(filters, "tags")),
        *(f"under {prefix}" for prefix in _listed(filters, "uri_prefix")),
    ]
    if window := _window(filters):
        qualifiers.append(window)
    return f"{base} ({'; '.join(qualifiers)})" if qualifiers else base


def _listed(filters: Mapping[str, Any], name: str) -> list[str]:
    value = filters.get(name)
    return value if isinstance(value, list) else []


def _window(filters: Mapping[str, Any]) -> str:
    since, until = filters.get("since"), filters.get("until")
    basis = "created" if filters.get("date") == "created" else "modified"
    if since and until:
        return f"{basis} {_day(since)} to {_day(until)}"
    if since:
        return f"{basis} since {_day(since)}"
    if until:
        return f"{basis} until {_day(until)}"
    return ""


def _day(value: Any) -> str:
    """An instant the search accepted, as its UTC date; as sent when it does not read as
    one."""
    instant = _utc(value)
    return str(value) if instant is None else instant.date().isoformat()


def _utc(value: Any) -> datetime | None:
    """`value` as an instant in UTC; None when it does not read as one."""
    try:
        return _INSTANT.validate_python(value).astimezone(UTC)
    except PydanticValidationError:
        return None


def coverage_union(
    receipts: Iterable[ReceiptView],
    extra_legs: Sequence[LegCoverage] = (),
    *,
    audience_withheld: int = 0,
    label_withheld: int = 0,
    audience_legs: Collection[str] = (),
    narrowed: bool = False,
) -> Coverage | None:
    """The union of the present-time coverage blocks of the `UNION_OPS` receipts, in the
    summary view, with `extra_legs`, the legs the answer reports that no receipt holds (a
    live request refused for load, the live sources the request left out), each one more
    entry of its leg, `audience_withheld`, the items of tool results withheld whole for
    the answer's audience, counted under `audience`, and `label_withheld`, the rows its
    tool reads left out for a label the asker reads and the audience does not, counted
    under `label`; None with no block that reads as `Coverage`, no leg and nothing
    withheld. `audience_legs`: the legs the answer's
    audience kept part of the asker's reach from, each read partly searched for the
    audience where it was searched whole (`audience_marked`) and skipped for it where no
    block or extra leg holds it. `narrowed`: the answer was read for an
    audience, so the summary names neither what it withheld for the audience nor a leg
    read partly or skipped for it (`finish_coverage`).

    A leg takes the entry that falls furthest short of a whole read (`_LEG_RANK`), with
    its reason and details, the hits summed and the longest time; its namespaces join
    only those of the entries with the same state and reason. A source takes its worst
    state, the earliest sync and the largest lag bound; a name is unique only in its
    namespace, so a block can list several sources of one name, and the name keeps as
    many entries as the block that lists it most often, each block's worst joined with
    the worst held. The withheld and trimmed counts take each reason's largest count,
    never a sum, since two searches can count one copy. Gaps and source notes are each
    kept once. The counts a summary view keeps in place of names (`sources_current`,
    `sources_more`, `source_notes_more`, a leg's `namespaces_more`) take the largest
    count among the blocks, since the names they stand for are gone, so
    `sources_current` can overstate: a source one block counts as current and another
    lists as behind is both counted and listed. `delegation` and `facet_counts_scope`
    are kept when every block holds the same one. A block that was not complete keeps
    the union incomplete."""
    blocks = [c for r in receipts if r.op in UNION_OPS and (c := _block(r.result)) is not None]
    withheld_apart = audience_withheld > 0 or label_withheld > 0
    if not blocks and not extra_legs and not audience_legs and not withheld_apart:
        return None
    legs: dict[str, LegCoverage] = {}
    sources: dict[str, list[SourceCoverage]] = {}
    withheld: dict[WithheldReason, int] = {}
    trimmed: dict[TrimmedReason, int] = {}
    gaps: dict[str, Gap] = {}
    notes = CoverageNotes()
    for leg in (*(leg for block in blocks for leg in block.legs), *extra_legs):
        held = legs.get(leg.leg)
        legs[leg.leg] = leg if held is None else _leg(held, leg)
    for name in audience_legs:
        held = legs.get(name)
        legs[name] = (
            LegCoverage(leg=name, state="skipped", reason="audience")
            if held is None
            else audience_marked(held, True)
        )
    for block in blocks:
        for name, listed in _by_name(block.sources).items():
            sources[name] = _sources(sources.get(name, []), listed)
        for reason, n in block.withheld.items():
            withheld[reason] = max(withheld.get(reason, 0), n)
        for why, n in block.trimmed.items():
            trimmed[why] = max(trimmed.get(why, 0), n)
        for gap in block.gaps:
            gaps.setdefault(gap.model_dump_json(), gap)
        notes.add(_notes(block))
    union = Coverage(
        complete=True,
        legs=list(legs.values()),
        sources=[source for listed in sources.values() for source in listed],
        sources_current=_most(b.sources_current for b in blocks),
        sources_more=_most(b.sources_more for b in blocks),
        withheld=withheld,
        trimmed=trimmed,
        gaps=list(gaps.values()),
        facet_counts_scope=_agreed(b.facet_counts_scope for b in blocks),
        delegation=_agreed(b.delegation for b in blocks),
        source_notes_more=_most(b.source_notes_more for b in blocks),
        summary="",
    )
    coverage_withhold(union, "audience", audience_withheld)
    coverage_withhold(union, "label", label_withheld)
    coverage_notes(union, notes)
    return finish_coverage(
        union,
        empty=sum(leg.hits or 0 for leg in union.legs) == 0,
        view="summary",
        # Not a past-time read: a false `past_complete` keeps the union incomplete when a
        # block was, even for a part that block's summary view cut.
        past_complete=False if any(not b.complete for b in blocks) else None,
        narrowed=narrowed,
    )


def _block(result: Mapping[str, Any]) -> Coverage | None:
    """`result`'s coverage block as a present-time `Coverage`; None for none, one that
    does not validate, or one of another time."""
    raw = result.get("coverage")
    if not isinstance(raw, Mapping):
        return None
    try:
        block = Coverage.model_validate(raw)
    except PydanticValidationError:
        return None
    return block if block.clock is None else None


def _leg_rank(leg: LegCoverage) -> int:
    if leg.state == "skipped" and leg.reason in NARROWING_REASONS:
        return _NARROWED_RANK
    return _LEG_RANK[leg.state]


def _leg(held: LegCoverage, more: LegCoverage) -> LegCoverage:
    worse = more if _leg_rank(more) > _leg_rank(held) else held
    update: dict[str, Any] = {"hits": _sum(held.hits, more.hits), "ms": larger(held.ms, more.ms)}
    # The namespaces are those the reason concerns, so only an entry with the same state
    # and reason adds its own; the count of names a summary view cut takes the largest.
    if (held.state, held.reason) == (more.state, more.reason):
        update["namespaces"] = _union(held.namespaces, more.namespaces)
        update["namespaces_more"] = larger(held.namespaces_more, more.namespaces_more)
    return worse.model_copy(update=update)


def _by_name(sources: Iterable[SourceCoverage]) -> dict[str, list[SourceCoverage]]:
    """One block's `sources` by name, each name's entries worst state first."""
    out: dict[str, list[SourceCoverage]] = {}
    for source in sources:
        out.setdefault(source.name, []).append(source)
    for listed in out.values():
        listed.sort(key=lambda s: _SOURCE_RANK[s.state], reverse=True)
    return out


def _sources(held: list[SourceCoverage], more: list[SourceCoverage]) -> list[SourceCoverage]:
    """One name's entries, worst first, joined with a block's: the worst of each with the
    worst of the other and so on, then the longer list's rest, still worst first."""
    joined = [_source(h, m) for h, m in zip(held, more, strict=False)]
    return [*joined, *held[len(more) :], *more[len(held) :]]


def _source(held: SourceCoverage, more: SourceCoverage) -> SourceCoverage:
    worse = more if _SOURCE_RANK[more.state] > _SOURCE_RANK[held.state] else held
    synced = [t for t in (held.last_synced_at, more.last_synced_at) if t is not None]
    return worse.model_copy(
        update={
            "last_synced_at": min(synced, default=None),
            "lag_bound_s": larger(held.lag_bound_s, more.lag_bound_s),
        }
    )


def _notes(block: Coverage) -> CoverageNotes:
    return CoverageNotes(
        sources=[
            *(("connect_to_read", note) for note in block.connect_to_read),
            *(("source_withheld", note) for note in block.source_withheld),
        ],
        rechecked=block.rechecked,
        recheck_unavailable=list(block.recheck_unavailable),
    )


def _most(counts: Iterable[int | None]) -> int | None:
    return reduce(larger, counts, None)


def _agreed(values: Iterable[str | None]) -> str | None:
    held = set(values)
    return held.pop() if len(held) == 1 else None


def _sum(a: int | None, b: int | None) -> int | None:
    return None if a is None and b is None else (a or 0) + (b or 0)


def _union(a: Sequence[str] | None, b: Sequence[str] | None) -> list[str] | None:
    return None if a is None and b is None else sorted({*(a or ()), *(b or ())})


__all__ = [
    "ALL_SOURCES",
    "SEARCH_FILTERS",
    "UNION_OPS",
    "ReceiptView",
    "coverage_union",
    "page_handle",
    "search_filters",
    "searched",
    "skips_documents",
]

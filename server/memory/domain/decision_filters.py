"""What a decision read keeps beyond its other filters: the decisions a person owns or
made, those of one origin, and those said within a window
(docs/architecture/decision-lineage.md, Filtering decisions). Pure: the filter value, the
form a person filter takes, the predicates a list adds to its statements (a search adds
those of the people and the origin alone: its own `since` and `until` bound the window),
and the same judgement on rows already read.

A person is matched through the people tags a decision's row carries, one per person key
of its owner and of its decision maker; an origin through the decision's live and kept
lineage edges, which store it: no origin tag is written, since a tags-only write is a new
memory version of every decision it tags. An edge that names a proposal as its version is
no source of the decision: it supports a change waiting for a reviewer.

A read that serves a `high` decision without its value serves none of its people tags
(`decision_schema.without_people_tags`), so a filter built here that names a person keeps
no `high` row: neither a person filter, nor a tag filter that names a people tag
(`people_tag_where`; `names_people` for a statement that builds its own tag predicate).
The origin and the window name no person and judge a `high` row as any other."""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from server.core import label_scope
from server.core.keyed_hash import CONTACT_RE
from server.core.label_scope import LabelScope
from server.core.tag_sql import TagFilter
from server.knowledge.domain.date_range import DateRange
from server.memory.domain.decision_schema import is_people_tag
from server.memory.domain.entity_kinds import parse_address
from server.memory.domain.lineage import EXTRACTOR_ROWS_SQL

# The origin of a decision with no live or kept lineage edge: one an agent or a person
# recorded, or a mined one whose sources are all gone.
RECORDED: Final = "recorded"
# The edges that give a decision an origin: one still read, or one a person kept.
_ORIGIN_STATES_SQL: Final = "state IN ('live', 'kept')"
# Not an edge that names a proposal as its version, which a placement writes alone
# (`decision_lineage_write._add_edge`): it supports a change waiting for a reviewer, not the
# decision (`decision_trust.own_edge` leaves it out the same way). `{where}` is the
# namespaces' condition on a bare `namespace` column. The table keeps every proposal a
# namespace's decisions had, settled ones included; the subquery reads its key columns
# alone, by the `(org, namespace)` prefix of its sort key.
_NOT_PROPOSAL_SQL: Final = (
    "NOT (length(record_ids) = 1 AND (namespace, memory_key, record_ids[1]) IN"
    " (SELECT namespace, memory_key, proposal_id FROM loom.decision_proposals"
    " WHERE org = {{org:String}} AND {where}))"
)

PersonForm = Literal["address", "email"]


def not_proposal_sql(where: str) -> str:
    """The condition on `loom.decision_sources` that keeps an edge naming no proposal as
    its version (`_NOT_PROPOSAL_SQL`), `where` the namespaces' condition on a bare
    `namespace` column. Reads the statement's `org`."""
    return _NOT_PROPOSAL_SQL.format(where=where)


@dataclass(frozen=True, slots=True)
class DecisionFilter:
    """What a decision read keeps, each part ANDed with the others and with the read's own
    filters: rows that carry a tag of every group of `tag_groups` (a person's people tags;
    a group with none keeps no row), rows of `origin` ('' for any), and rows dated inside
    `window` (None for any date)."""

    tag_groups: tuple[tuple[str, ...], ...] = ()
    origin: str = ""
    window: DateRange | None = None


def filter_of(
    tag_groups: Sequence[Sequence[str]], origin: str, window: DateRange | None
) -> DecisionFilter | None:
    """The filter of a read's decision fields; None when the read sent none."""
    if not tag_groups and not origin and window is None:
        return None
    return DecisionFilter(tuple(tuple(g) for g in tag_groups), origin, window)


def person_form(value: str) -> PersonForm | None:
    """The form of a person filter's value: a person address (`entity:<kind>/<key>`), an
    email, or None for any other text, a plain name among them."""
    if parse_address(value) is not None:
        return "address"
    return "email" if CONTACT_RE.fullmatch(value.strip()) else None


def passes(
    f: DecisionFilter, dated_at: datetime, of_origin: bool, tags: Collection[str], *, high: bool
) -> bool:
    """Whether a row passes `f`, as `filter_sql` decides it in a statement: `dated_at` is
    the row's `valid_at`, else its write time, `of_origin` whether its sources
    (`edge_rows_sql`) hold `f.origin`, or any origin for `RECORDED`, `tags` its tags, and
    `high` whether its sensitivity is `high`: such a row passes no tag group."""
    if f.tag_groups and high:
        return False
    if any(not set(tags).intersection(group) for group in f.tag_groups):
        return False
    if f.window is not None and not f.window.holds(dated_at):
        return False
    if not f.origin:
        return True
    if f.origin == RECORDED:
        return not of_origin  # `recorded` keeps a decision with no source left
    return of_origin


def edge_rows_sql(origin: str, params: dict[str, Any], *, where: str) -> str:
    """The condition on `loom.decision_sources` of the sources of the extractor's
    decisions in the namespaces `where` keeps (a condition on a bare `namespace` column),
    of `origin` or, for '' or `RECORDED`, of any origin: their live and kept edges, but one
    that names a proposal as its version (`_NOT_PROPOSAL_SQL`). Reads the statement's
    `org` and binds `df_origin`."""
    parts = [
        "org = {org:String}",
        where,
        EXTRACTOR_ROWS_SQL,
        _ORIGIN_STATES_SQL,
        not_proposal_sql(where),
    ]
    if origin and origin != RECORDED:
        parts.append("origin = {df_origin:String}")
        params["df_origin"] = origin
    return " AND ".join(parts)


def origin_sql(origin: str, label: LabelScope, params: dict[str, Any], *, alias: str = "") -> str:
    """The predicate over a table of memory rows (`alias.` on each column; "" for none)
    that keeps the rows of `origin`: a semi-join of the row's namespace, identity and key
    on the edges `edge_rows_sql` keeps of the names `label` reads (`label_scope.key_sql`,
    bound under `dfk_` names), among them for a mined origin, among none of them for
    `RECORDED`. An edge is stored under its decision row's own namespace. Reads the
    statement's `org`. The names are those a read of the memory rows reads, the widest
    any table of them renders, a shadow the reader reads its own rows of among them: an
    edge decides only the row it is of, which the statement's own condition judges.

    `identity()` keeps the edges out of the primary key analysis: ClickHouse prepares a
    subquery's set for the index at a cost that grows faster than the set
    (`server.memory.store.sql.INDEX_SET_CAP`), and an origin's edges can be most of a
    namespace's decisions. Over 100,000 edges a count by origin filtered unpruned in about
    60 ms and 15 MiB, where the index set took 0.3 to 1 s and 60 to 180 MiB."""
    col = f"{alias}." if alias else ""
    key = f"({col}namespace, {col}agent, {col}user_id, {col}session_id, {col}memory_key)"
    op = "NOT IN" if origin == RECORDED else "IN"
    names = label_scope.key_sql(label, params, prefix="dfk", table="loom.memory")
    edges = edge_rows_sql(origin, params, where=names)
    return (
        f"identity({key}) {op} (SELECT namespace, agent, user_id, session_id, memory_key"
        f" FROM loom.decision_sources FINAL WHERE {edges})"
    )


def people_origin_sql(
    f: DecisionFilter,
    label: LabelScope,
    params: dict[str, Any],
    *,
    alias: str = "",
    high_rows: bool = True,
) -> list[str]:
    """The predicates of `f`'s people and origin over a table of memory rows (`alias.` on
    each column; "" for none), their values bound in `params` under `df_` names: one
    `hasAny` per tag group, on a row that is not `high`, and the origin's (`origin_sql`,
    over the edges of the names `label` reads). Reads the statement's `org`. A search
    applies these alone: it bounds the window by its own `since` and `until`. `high_rows`
    is False for a table that holds no `high` row and no `sensitivity` column, the search
    copies: a `high` row is never embedded, and a head a search found is judged again as
    read (`passes`)."""
    col = f"{alias}." if alias else ""
    parts = []
    for i, group in enumerate(f.tag_groups):
        held = f"hasAny({col}tags, {{df_tags{i}:Array(String)}})"
        parts.append(f"({not_high_sql(alias)} AND {held})" if high_rows else held)
        params[f"df_tags{i}"] = list(group)
    if f.origin:
        parts.append(origin_sql(f.origin, label, params, alias=alias))
    return parts


def filter_sql(
    f: DecisionFilter, label: LabelScope, params: dict[str, Any], *, alias: str = ""
) -> list[str]:
    """The predicates of `f` over a table of memory rows (`alias.` on each column; "" for
    none), their values bound in `params` under `df_` names: its people's and its origin's
    (`people_origin_sql`), and the row's date, its `valid_at` else its write time, inside the
    window. Reads the statement's `org`."""
    col = f"{alias}." if alias else ""
    parts = people_origin_sql(f, label, params, alias=alias)
    if f.window is not None:
        dated = f"ifNull({col}valid_at, {col}created_at)"
        if f.window.since is not None:
            parts.append(f"{dated} >= {{df_since:DateTime}}")
            params["df_since"] = f.window.since
        if f.window.until is not None:
            parts.append(f"{dated} <= {{df_until:DateTime}}")
            params["df_until"] = f.window.until
    return parts


def not_high_sql(alias: str = "") -> str:
    """The predicate over a table of memory rows (`alias.` on the column; "" for none)
    that keeps the rows whose sensitivity is not `high`."""
    return f"{alias}.sensitivity != 'high'" if alias else "sensitivity != 'high'"


def _without_marks(tag: str) -> str:
    """`tag` in its compatibility decomposition, less its combining marks."""
    decomposed = unicodedata.normalize("NFKD", tag)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def names_people(tags: Iterable[str]) -> bool:
    """Whether one of `tags` names a people tag. The gate errs to the wide side: a tag
    that reaches a people prefix once its combining marks are dropped is judged as one
    (`decision_schema.is_people_tag` of `_without_marks`), whatever case mapping the store
    folds an asked tag with. A statement lowers the asked tags in ClickHouse, whose
    mapping of a letter may be an ASCII letter where Python's is that letter and a mark."""
    return any(is_people_tag(_without_marks(t)) for t in tags)


def keeps_high(tag_filter: TagFilter | None) -> bool:
    """Whether a `high` row may pass `tag_filter`: only a filter that names no people tag,
    among the tags it requires and those it leaves out, in any case. A read serves a
    `high` row without its people tags, so a filter that names one judges no `high` row,
    whichever of its tags the row carries."""
    return tag_filter is None or not names_people((*tag_filter.tags, *tag_filter.exclude))


def people_tag_where(tag_filter: TagFilter | None) -> list[str]:
    """The predicates a statement over memory rows adds beside `tag_where(tag_filter)`, on
    the bare column: no `high` row under a filter that names a people tag (`keeps_high`),
    and none for any other filter or for no filter. The table holds `sensitivity`, as
    `loom.memory` does."""
    return [] if keeps_high(tag_filter) else [not_high_sql()]


__all__ = [
    "RECORDED",
    "DecisionFilter",
    "PersonForm",
    "edge_rows_sql",
    "filter_of",
    "filter_sql",
    "keeps_high",
    "names_people",
    "not_high_sql",
    "not_proposal_sql",
    "origin_sql",
    "passes",
    "people_origin_sql",
    "people_tag_where",
    "person_form",
]

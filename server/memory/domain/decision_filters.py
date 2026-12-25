"""What a decision read keeps beyond its other filters: the decisions one person owns or
made, those of one origin, and those said within a window (docs/architecture/
decision-lineage.md, Filtering decisions). Pure: the filter value, the form a person
filter takes, and the predicates a list or a search adds to its statements. Resolving a
person to their keys is `server/memory/app/decision_filters.py`.

A person is matched by the people tags a decision's row carries (`decision:owner:<key>`,
`decision:maker:<key>`), which hold person keys only. An origin is matched through the
decision's live and kept lineage edges, which store it: no origin tag is written, since a
tags-only write is a new memory version of every decision it tags."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.keyed_hash import CONTACT_RE
from server.knowledge.domain.addresses import parse_entity
from server.knowledge.domain.date_range import DateRange
from server.memory.domain.decision_schema import MAKER_TAG, OWNER_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT

# How a person filter names its person.
PersonForm = Literal["address", "email"]
# The origin of a decision with no live or kept lineage edge: one an agent or a person
# recorded, or a mined one whose sources are all gone.
RECORDED: Final = "recorded"
# The people fields a read filters by, each with the tag prefix its person keys ride.
PERSON_FIELDS: Final = {"owner": OWNER_TAG, "decision_maker": MAKER_TAG}
# The edge states that give a decision an origin: an edge still read, or one a person kept.
_ORIGIN_STATES: Final = ("live", "kept")


def person_form(value: str) -> PersonForm | None:
    """How `value` names a person: a person address (`entity:<kind>/<key>`) or an email.
    None for any other value, such as a plain name, which a filter refuses: a name says
    nothing about which person it means."""
    text = value.strip()
    ref = parse_entity(text)
    if ref is not None and ref.key:
        return "address"
    return "email" if CONTACT_RE.fullmatch(text) else None


@dataclass(frozen=True, slots=True)
class DecisionFilter:
    """What a decision read keeps, each part ANDed with the others and with the read's own
    filters: rows carrying one tag of every group in `tag_groups`, matched as written (a
    group with no tag keeps no row), rows of `origin` ('' for any), and rows dated inside
    `window` (None for any date)."""

    tag_groups: tuple[tuple[str, ...], ...] = ()
    origin: str = ""
    window: DateRange | None = None


def filter_of(
    people: Mapping[str, Collection[str]], origin: str, window: DateRange | None
) -> DecisionFilter | None:
    """The filter of a read's decision fields: `people` maps each people field sent
    (`PERSON_FIELDS`) to the person keys its person resolved to. A person with no keys is
    a group no row carries, so the read runs as for a person with no decisions and answers
    alike. None when the read sent no decision field."""
    groups = tuple(
        tuple(sorted({f"{PERSON_FIELDS[name]}{k}" for k in keys if k}))
        for name, keys in sorted(people.items())
    )
    if not groups and not origin and window is None:
        return None
    return DecisionFilter(groups, origin, window)


def edge_keys_sql(origin: str, params: dict[str, Any], *, names: str) -> str:
    """The namespace, identity and key of the decisions whose lineage edges in the
    namespaces `names` names (a condition on a bare `namespace` column) are live or kept,
    of `origin` or, for '' or `RECORDED`, of any origin: a semi-join's subquery. An edge is
    stored under its decision row's own namespace, and the edges are the extractor's rows
    alone. Reads the statement's `org` and binds `df_origin`."""
    where = [
        "org = {org:String}",
        names,
        f"agent = '{EXTRACTOR_AGENT}'",
        "user_id = '-'",
        "session_id = '-'",
        f"state IN {_ORIGIN_STATES!r}",
    ]
    if origin and origin != RECORDED:
        where.append("origin = {df_origin:String}")
        params["df_origin"] = origin
    return (
        "SELECT namespace, agent, user_id, session_id, memory_key"
        " FROM loom.decision_sources FINAL"
        f" WHERE {' AND '.join(where)}"
    )


def filter_sql(
    f: DecisionFilter, params: dict[str, Any], *, names: str, alias: str = ""
) -> list[str]:
    """The predicates of `f` over a table of memory rows (`alias.` on each column; "" for
    none), their values bound in `params` under `df_` names: per tag group, the row
    carries one of its tags; for a mined origin, the row's namespace, identity and key are
    among the edges' of that origin (`edge_keys_sql`), for `RECORDED` among none of them;
    and the row's date, its `valid_at` else its write time, inside the window. `names` is
    the condition the edges' namespaces are read under. Reads the statement's `org`."""
    col = f"{alias}." if alias else ""
    parts: list[str] = []
    for i, group in enumerate(f.tag_groups):
        params[f"df_g{i}"] = list(group)
        parts.append(f"hasAny({col}tags, {{df_g{i}:Array(String)}})")
    if f.origin:
        identity = f"({col}namespace, {col}agent, {col}user_id, {col}session_id, {col}memory_key)"
        op = "NOT IN" if f.origin == RECORDED else "IN"
        parts.append(f"{identity} {op} ({edge_keys_sql(f.origin, params, names=names)})")
    if f.window is not None:
        dated = f"ifNull({col}valid_at, {col}created_at)"
        if f.window.since is not None:
            parts.append(f"{dated} >= {{df_since:DateTime}}")
            params["df_since"] = f.window.since
        if f.window.until is not None:
            parts.append(f"{dated} <= {{df_until:DateTime}}")
            params["df_until"] = f.window.until
    return parts


__all__ = [
    "PERSON_FIELDS",
    "RECORDED",
    "DecisionFilter",
    "PersonForm",
    "edge_keys_sql",
    "filter_of",
    "filter_sql",
    "person_form",
]

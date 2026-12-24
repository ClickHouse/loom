"""Facet filters and counts over a search's count set (docs/features/knowledge.md#facets):
the item a facet or chunk row counts as, the typed column a facet range compares and its
bounds, a condition's values in canonical form, the refusals of a field no source in scope
declares or that they declare under two types, and the counts statement's rows folded per
field. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core.errors import ValidationError
from server.knowledge.domain.docset import FacetBound, RangeColumn
from server.knowledge.domain.facets import FacetValue, parse, scalar_text

# The source id a mirror row is stored under, as `document_access.source_id` reads it:
# exactly one `source-id:` tag, and an address that ends in `#` and that id; '' else.
MIRROR_SID_SQL: Final = (
    "if(length(arrayFilter(t -> startsWith(t, 'source-id:'), tags)) = 1 "
    "AND endsWith(source_uri, concat('#', substring(arrayFirst(t -> startsWith(t, "
    "'source-id:'), tags), 11))), substring(arrayFirst(t -> startsWith(t, 'source-id:'), "
    "tags), 11), '')"
)

# A value as a request sends it.
type Scalar = str | int | float | bool

# not a setting: the declared fields an `unknown_facet` refusal names
DECLARED_NAMED_MAX: Final = 50

# The range column of each value type a range applies to.
_RANGE_COLUMNS: Final[Mapping[str, RangeColumn]] = {
    "number": "value_number",
    "duration": "value_number",
    "datetime": "value_time",
    "version": "value_version",
}


def item_key_sql(*, mirrors: bool) -> str:
    """The logical item of a row of `loom.document_facets` or `loom.chunks`: a mirror
    row's home namespace and its address without the `#<source id>` suffix (a 36-character
    id), else `(namespace, source_uri)`, so an item read through a mirror and its home
    counts once. With `mirrors`, the statement binds `{mirrors:Array(String)}` and the
    `<mirror>#<source id>` to home map as `{home_from:Array(String)}` and
    `{home_to:Array(String)}`."""
    if not mirrors:
        return "(namespace, source_uri)"
    return (
        "if(has({mirrors:Array(String)}, namespace), "
        "(transform(concat(namespace, '#', substring(source_uri, length(source_uri) - 35)), "
        "{home_from:Array(String)}, {home_to:Array(String)}, namespace), "
        "substring(source_uri, 1, length(source_uri) - 37)), "
        "(namespace, source_uri))"
    )


class DeclaredField(NamedTuple):
    """How the sources in scope declare one facet field: its value types and, for an
    enum, every value one of them lists, in the spelling it lists it."""

    types: frozenset[str]
    enum_values: frozenset[str] = frozenset()


def _named(types: Iterable[str]) -> str:
    return " or ".join(sorted(types))


def _parsed(value_type: str, text: str) -> FacetValue | None:
    found = parse(value_type, text)
    return found if isinstance(found, FacetValue) else None


def _stored(value_type: str, text: str, enum_values: Iterable[str]) -> set[str]:
    """The stored texts `text` matches as a value of `value_type`, parsed as a write
    parses it (`facets.parse`): an enum value in each spelling a source in scope lists
    it in, matched without regard to case; none for an enum value no source lists."""
    if value_type != "enum":
        found = _parsed(value_type, text)
        return set() if found is None else {found.value}
    return {v for v in enum_values if isinstance(parse(value_type, text, [v]), FacetValue)}


def declared_named(declared: Iterable[str]) -> tuple[list[str], int]:
    """The declared fields an `unknown_facet` refusal names, sorted, at most
    DECLARED_NAMED_MAX, and how many more it leaves out: its `declared` and
    `declared_more`."""
    names = sorted(declared)
    return names[:DECLARED_NAMED_MAX], max(len(names) - DECLARED_NAMED_MAX, 0)


def unknown_facet(field: str, declared: Mapping[str, DeclaredField]) -> ValidationError:
    """The refusal of `field`, which no source in scope declares: it names at most
    DECLARED_NAMED_MAX of the `declared` fields and counts the rest (`declared_named`)."""
    shown, more = declared_named(declared)
    if not shown:
        listed = "declare no facets"
    else:
        listed = "declare " + ", ".join(shown) + (f" and {more} more" if more else "")
    return ValidationError(
        f"unknown facet {field!r}: the sources in scope {listed}",
        reason="unknown_facet",
        field=field,
        declared=shown,
        declared_more=more,
    )


def _invalid(field: str, text: str, types: Iterable[str]) -> ValidationError:
    return ValidationError(
        f"facet {field!r} value {text!r} is not a valid {_named(types)}",
        reason="facet_value_invalid",
        field=field,
        types=sorted(types),
    )


def one_type(field: str, types: frozenset[str], *, narrow: str) -> str:
    """The one value type the sources in scope declare `field` under. A field declared
    under two refuses with `facet_type_conflict`, whose message ends with `narrow`, the
    fix the caller's request can make."""
    if len(types) > 1:
        raise ValidationError(
            f"facet {field!r} is declared as {_named(types)} by the sources in this scope; "
            + narrow,
            reason="facet_type_conflict",
            field=field,
            types=sorted(types),
        )
    (value_type,) = types
    return value_type


def range_column(field: str, types: frozenset[str]) -> tuple[RangeColumn, tuple[str, ...]]:
    """The typed column a range over `field` compares and the value type it reads: number
    or duration in `value_number`, datetime in `value_time`, version in `value_version`.
    A field declared under two types refuses with `facet_type_conflict` (`one_type`), any
    other type with `facet_range_type`."""
    value_type = one_type(
        field,
        types,
        narrow="narrow sources, kinds or the namespaces to sources that declare it with one type",
    )
    column = _RANGE_COLUMNS.get(value_type)
    if column is None:
        raise ValidationError(
            f"facet {field!r} is a {value_type} facet; a range applies to number, duration, "
            "datetime and version facets",
            reason="facet_range_type",
            field=field,
            types=[value_type],
        )
    return column, (value_type,)


def range_bound(field: str, value_type: str, raw: Scalar) -> FacetBound:
    """One bound of a range over `field` as its column compares it: seconds or a number,
    a UTC instant, or version parts. One that does not parse refuses with
    `facet_value_invalid`."""
    text = scalar_text(raw)
    parsed = _parsed(value_type, text)
    if parsed is None:
        raise _invalid(field, text, (value_type,))
    if value_type == "datetime":
        assert parsed.time is not None  # a datetime parse always sets it
        return parsed.time
    return parsed.version if value_type == "version" else parsed.number


def canonical_values(field: str, declared: DeclaredField, raw: Sequence[Scalar]) -> tuple[str, ...]:
    """The stored texts `raw` matches: each value parsed under every declared type of the
    field, an enum's against its declared values, the texts deduplicated and sorted. A
    value no type parses, an enum value no source lists among them, refuses with
    `facet_value_invalid`."""
    out: set[str] = set()
    for value in raw:
        text = scalar_text(value)
        found = {v for t in declared.types for v in _stored(t, text, declared.enum_values)}
        if not found:
            raise _invalid(field, text, declared.types)
        out |= found
    return tuple(sorted(out))


class FacetFold(NamedTuple):
    """One counted field: its listed values, the most frequent first, the value counts not
    listed, how many values it has and the items of the count set without one."""

    values: tuple[tuple[str, int], ...]
    other_count: int
    distinct_values: int
    missing: int


def fold_counts(rows: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> dict[str, FacetFold]:
    """The counts statement's rows folded per field of `fields`: the `v` rows of each
    field (its listed values, each carrying the field's `pairs`, `distinct_values` and
    `f`, its items with a value) and the `t` row (the count set's items). `other_count`
    is `pairs` less the listed counts, and `missing` the items without a value. A field
    with no row lists nothing and every item is missing."""
    total = 0
    listed: dict[str, list[tuple[str, int]]] = {f: [] for f in fields}
    sums: dict[str, tuple[int, int, int]] = {}
    for r in rows:
        if r["part"] == "t":
            total = int(r["n"])
            continue
        field = str(r["field"])
        listed.setdefault(field, []).append((str(r["value"]), int(r["n"])))
        sums[field] = (int(r["pairs"]), int(r["distinct_values"]), int(r["f"]))
    out: dict[str, FacetFold] = {}
    for field in fields:
        values = sorted(listed[field], key=lambda vn: (-vn[1], vn[0]))
        pairs, distinct, held = sums.get(field, (0, 0, 0))
        out[field] = FacetFold(
            tuple(values),
            pairs - sum(n for _, n in values),
            distinct,
            max(total - held, 0),
        )
    return out

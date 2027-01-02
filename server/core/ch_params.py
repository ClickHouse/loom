"""A list parameter cut to what one ClickHouse form field carries.

Each bound parameter is one HTTP field, and ClickHouse refuses a field longer than its
`http_max_field_value_size`, 128 KiB by default: "Field value too long". A read's
parameters move into the request's body once they pass 4 KiB in all (clickhouse-connect
does it); an `execute` keeps them in the URL, which holds 1 MiB at most
(`http_max_uri_size`), unless it passes `form_params` with a statement under 128 KiB. A
statement that binds a list whole (keys to read, groups to order last) takes it in chunks
that each fit, measured as the driver renders them. A list one statement must carry whole
(the names a listing leaves out before its `LIMIT`) is bound in as many parameters as it
needs, one term each (`none_of`, `one_of`, `has_one_of`, `any_one_of`), or one term over
all of them (`one_of_unfolded`, `has` over `arrayConcat` of the parameters, which
ClickHouse does not fold away when the list is empty), and so is a string longer than one
field (`text`) and a tuple of such strings (`text_tuple`).

A bound list of names compared with a value folded by `lowerUTF8` is folded in the
statement too, since Python's `str.lower()` keeps a few capitals `lowerUTF8` lowers
(U+A7DC): `folded_names` folds a list parameter and `spelled` tests a value folded so
against it, for a few names; `spelled_in` does it for a list of any length, bound in as
many parameters as it needs.

A parameter is sent only when UTF-8 can encode every string it holds (`encodes`), and
measuring one never raises on a string it cannot (`_utf8_len`), so the client is the one
that refuses it, with 422.

A list one statement reads whole however long it is travels instead as an external table
in the request's body (`column_file`), which no field limit bounds.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any
from urllib.parse import quote

from clickhouse_connect.driver.binding import format_bind_value

from server.core.hashing import valid_unicode

# Half the server's default field limit: room for the driver's quoting and for a
# server configured lower.
FIELD_BYTES = 64 * 1024  # not a setting: follows ClickHouse's default field limit
# The bytes one statement's parameters may take in its URL, percent-encoded: half of
# ClickHouse's `http_max_uri_size` (1 MiB), which leaves room for the statement's text, its
# other parameters and a server configured lower.
URL_PARAM_BYTES = 512 * 1024  # not a setting: follows ClickHouse's default URI limit


def _utf8_len(text: str) -> int:
    """The bytes of `text` in UTF-8, a lone surrogate counted as the three bytes a code
    point of its range takes. A parameter holding one is never sent: `ch.driver_params`
    refuses it with a ValidationError (422), which a UnicodeEncodeError raised while
    measuring would turn into an internal error."""
    return len(text.encode("utf-8", "surrogatepass"))


def rendered_width(value: object) -> int:
    """The bytes `value` adds to a bound list parameter: its rendering, and the `, `
    that separates it from its neighbour. Bytes, as the field is measured: a CJK
    character is three of them."""
    return _width(value) + 2


def _width(value: object) -> int:
    """The bytes of `value` as the driver renders it in a list (`format_bind_value`). The
    driver writes a number as `str` does and a list or a tuple as its elements joined by `, `
    in brackets, so those are counted without building the text: a long array of numbers
    takes a tenth of the time."""
    if type(value) is int or type(value) is float:
        return len(str(value))
    if type(value) is list or type(value) is tuple:
        return sum(map(_width, value)) + 2 * len(value) if value else 2
    return _utf8_len(format_bind_value(value, top_level=False))


def url_width(value: object) -> int:
    """The bytes `value` adds to a bound list parameter that rides a URL: its rendering and
    the `, ` that separates it from its neighbour, every byte but an unreserved one
    percent-encoded, as no client encodes more."""
    text = format_bind_value(value, top_level=False) + ", "
    return len(quote(text.encode("utf-8", "surrogatepass"), safe=""))


def chunks_multi[T](
    values: Sequence[T], *, widths: Callable[[T], Sequence[int]], limit: int = FIELD_BYTES
) -> Iterator[list[T]]:
    """`values` in order, in lists where the rendering of EVERY parameter they feed is
    at most `limit` bytes. `widths(value)` gives, in the order the statement binds its
    parameters, the bytes the value adds to each (see `rendered_width`); the brackets
    count once a list is opened. A value wider than `limit` on one parameter is a chunk
    alone — no cut of the list makes it fit — so it meets the bound's error itself
    instead of taking a neighbour with it."""
    chunk: list[T] = []
    sizes: list[int] = []
    for value in values:
        added = list(widths(value))
        if sizes and any(s + a > limit for s, a in zip(sizes, added, strict=True)):
            yield chunk
            chunk, sizes = [], []
        if not sizes:
            sizes = [2] * len(added)  # the brackets
        chunk.append(value)
        sizes = [s + a for s, a in zip(sizes, added, strict=True)]
    if chunk:
        yield chunk


def pair_widths(pair: tuple[object, object]) -> tuple[int, int]:
    """The `widths` of a pair whose two halves feed two list parameters, such as a key
    and its version."""
    return rendered_width(pair[0]), rendered_width(pair[1])


def chunks[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> Iterator[list[T]]:
    """`values` in order, in lists whose rendered parameter (`[v1, v2, ...]`) is at
    most `limit` bytes of UTF-8; a value longer than `limit` on its own is a chunk
    alone."""
    return _cut(values, map(rendered_width, values), limit)


def _cut[T](values: Iterable[T], widths: Iterable[int], limit: int) -> Iterator[list[T]]:
    """`chunks_multi` for one parameter, by each value's width (`rendered_width`) in
    `widths`: a loop of additions, where the general one builds lists for every value."""
    chunk: list[T] = []
    size = 2  # the brackets
    for value, width in zip(values, widths, strict=True):
        if chunk and size + width > limit:
            yield chunk
            chunk, size = [], 2
        chunk.append(value)
        size += width
    if chunk:
        yield chunk


def bound_rows(
    params: dict[str, Any],
    param: str,
    columns: Sequence[str],
    types: Sequence[str],
    rows: Sequence[tuple[Any, ...]],
) -> str:
    """`rows` as a table a statement reads: a SELECT of `columns`, of the ClickHouse
    `types`, over chunks that each fit one form field (`chunks`), chunk `n` bound in
    `params` as `{param}{n}`. No rows bind one empty chunk.

    The chunks join in one `arrayConcat`, so the table is one subquery however many chunks
    it takes: the server holds about the bytes of a statement's parameters for each of its
    subqueries, and a branch for each chunk would make that grow with the square of the
    list."""
    picks = ", ".join(f"tupleElement(p, {i}) AS {c}" for i, c in enumerate(columns, 1))
    array = bound_array(params, param, types, rows)
    return f"SELECT {picks} FROM (SELECT arrayJoin({array}) AS p)"


def bound_array(
    params: dict[str, Any], param: str, types: Sequence[str], rows: Sequence[tuple[Any, ...]]
) -> str:
    """`rows` as one array of tuples of the ClickHouse `types`, over chunks that each fit
    one form field (`chunks`), chunk `n` bound in `params` as `{param}{n}` and the chunks
    joined in one `arrayConcat`. No rows bind one empty chunk."""
    tuple_type = ", ".join(types)
    bound = []
    for n, some in enumerate(list(chunks(rows)) or [[]]):
        params[f"{param}{n}"] = some
        bound.append(f"{{{param}{n}:Array(Tuple({tuple_type}))}}")
    return bound[0] if len(bound) == 1 else f"arrayConcat({', '.join(bound)})"


def fitting[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> list[T]:
    """The leading values of `values` that one parameter of at most `limit` bytes
    carries (all of them when they fit)."""
    return next(chunks(values, limit=limit), [])


def fits[T](values: Sequence[T], *, limit: int = FIELD_BYTES) -> bool:
    """Whether one parameter of at most `limit` bytes carries all of `values`."""
    return _utf8_len(format_bind_value(list(values))) <= limit


def folded_names(param: str) -> str:
    """The names bound as `param` (`Array(String)`, lowered in Python) each folded with
    `lowerUTF8`: what a term compares a value folded with `lowerUTF8` with. `str.lower()`
    keeps some capitals `lowerUTF8` lowers (U+A7DC), so a stored name holding one would
    fold away from the name Python bound; folded on both sides, the two agree wherever
    `lowerUTF8` lowers what Python lowers."""
    return f"arrayMap(u -> lowerUTF8(u), {{{param}:Array(String)}})"


def spelled(value: str, param: str = "spellings") -> str:
    """A condition that `value` (SQL text) is one of the names bound as `param`, both
    folded with `lowerUTF8` (`folded_names`). `has` with the folded list on the left, which
    a bloom index on `lowerUTF8(value)` serves. As measured, `has` of the list folded in the
    statement checks each name for each row it reads, where `has` of a bound list runs as a
    set lookup. It suits a few names, such as a user's or a person's spellings; a longer
    list takes `spelled_in`."""
    return f"has({folded_names(param)}, lowerUTF8({value}))"


def spelled_in(value: str, names: Sequence[str], param: str) -> tuple[str, dict[str, list[str]]]:
    """A condition that `value` (SQL text) is one of `names`, both folded with `lowerUTF8`,
    and its parameters (`param`, `param_1`, ...), for a list that may pass one form field:
    `IN` of one subquery over every parameter, which builds one set. Over a directory
    page's 6,000 addresses it reads as fast as `IN` of the bound list, where `has` of the
    folded list (`spelled`) takes about 70 times as long."""
    terms, params = _terms(names, param, "String", "")
    return (
        f"lowerUTF8({value}) IN (SELECT lowerUTF8(arrayJoin(arrayConcat({', '.join(terms)}))))",
        params,
    )


def _terms[T](
    values: Sequence[T], name: str, of: str, before: str, after: str = ""
) -> tuple[list[str], dict[str, list[T]]]:
    """`{before}{parameter}{after}` for each parameter's worth of `values`, and the
    parameters: `name`, then `name_1`, `name_2`, ... A list that fits one parameter
    (`fits`) is bound whole, the empty list included; a longer one is cut by `chunks`. One
    list is bound the same way on every call. Each value is rendered once: a list renders
    as wide as its values' widths summed, so their sum says whether it fits."""
    widths = [rendered_width(value) for value in values]
    fit = sum(widths) <= FIELD_BYTES
    parts = [list(values)] if fit else list(_cut(values, widths, FIELD_BYTES))
    names = [name, *(f"{name}_{i}" for i in range(1, len(parts)))]
    terms = [f"{before}{{{n}:Array({of})}}{after}" for n in names]
    return terms, dict(zip(names, parts, strict=True))


def _joined(terms: list[str], word: str) -> str:
    """One term as it is; more inside parentheses, joined with `word`."""
    return terms[0] if len(terms) == 1 else f"({f' {word} '.join(terms)})"


def none_of[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where `column` is none of `values`, and its parameters, for a list
    one statement carries whole.

    A list that fits one form field is one term, `column NOT IN {name:Array(of)}`; an
    empty list binds one empty parameter, which keeps every row. A longer list is one
    term a parameter (`name`, `name_1`, ...) joined with `AND` inside parentheses: the
    parameters hold the list in its order, each value once. ClickHouse bounds the form
    fields of a request, and a statement past the bound is refused, so the call fails
    and shows nothing."""
    terms, params = _terms(values, name, of, f"{column} NOT IN ")
    return _joined(terms, "AND"), params


def one_of[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where `column` is one of `values`, and its parameters: `none_of`
    with `IN` terms joined with `OR`, over the same parameters. An empty list binds one
    empty parameter, which keeps no row."""
    terms, params = _terms(values, name, of, f"{column} IN ")
    return _joined(terms, "OR"), params


def one_of_unfolded[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """`one_of` that stays in the statement's plan when the list is empty: `has({name:
    Array(of)}, column)`, a longer list bound in the same parameters and joined with
    `arrayConcat`. ClickHouse folds `IN` over an empty list parameter to false when it plans
    the statement, and then reads no column the term names. It keeps `has` over an empty
    list, so the statement reads `column` whether the list is empty or not, and plans one
    over a list that holds values as the `IN` of a set: over 20,000,000 rows and 50,000
    values, `NOT has` and `NOT IN` plan the same filter and each took 0.10 to 0.17 s on
    clickhouse-local. A list read through a subquery (`IN (SELECT arrayJoin(...))`) is
    kept too, but the query condition cache keeps no filter that holds a subquery, so each
    run of such a statement reads every granule its other conditions leave."""
    listed, params = array_unfolded(values, name, of=of)
    return f"has({listed}, {column})", params


def array_unfolded[T](
    values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """`values` as one array of the statement, and its parameters: `{name:Array(of)}`,
    a list longer than one form field bound in as many parameters as it takes and joined
    with `arrayConcat` (`one_of_unfolded`'s list)."""
    terms, params = _terms(values, name, of, "")
    return (terms[0] if len(terms) == 1 else f"arrayConcat({', '.join(terms)})"), params


def one_of_by_statement[T](
    column: str, values: Sequence[T], name: str, *, of: str = "String"
) -> Iterator[tuple[str, dict[str, list[T]]]]:
    """`one_of` over `values` cut into as few statements as carry them in their URL
    (`URL_PARAM_BYTES`), for a statement whose parameters ride it, such as a mutation: the
    SQL and the parameters of each, in order. No values yield none."""
    for part in chunks_multi(values, widths=lambda v: (url_width(v),), limit=URL_PARAM_BYTES):
        yield one_of(column, part, name, of=of)


def has_one_of[T](
    array: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """SQL that holds where the array `array` holds one of `values`, and its parameters:
    `one_of` with `hasAny(array, {name:Array(of)})` terms, over the same parameters."""
    terms, params = _terms(values, name, of, f"hasAny({array}, ", ")")
    return _joined(terms, "OR"), params


def any_one_of[T](
    array: str, values: Sequence[T], name: str, *, of: str = "String"
) -> tuple[str, dict[str, list[T]]]:
    """`has_one_of` for a list of thousands: `arrayExists(v -> v IN {name:Array(of)}, array)`
    terms, over the same parameters. `hasAny` compares each element a row holds with its
    list value by value, so a row that holds none of 10,000 values costs 10,000 compares an
    element, where `IN` builds one set from its list for the statement. A bloom filter
    index on `array` prunes for `hasAny` alone, and a list this long passes nearly every
    granule anyway."""
    terms, params = _terms(values, name, of, "arrayExists(v -> v IN ", f", {array})")
    return _joined(terms, "OR"), params


def text(value: str, name: str, *, limit: int = FIELD_BYTES) -> tuple[str, dict[str, str]]:
    """SQL for the string `value`, and its parameters: `{name:String}` when it fits one
    form field, else `concat({name_0:String}, {name_1:String}, ...)` over parts that each
    render within `limit` bytes. A part ends between two characters, and concat joins the
    parts back byte for byte."""
    if _utf8_len(format_bind_value(value)) <= limit:
        return f"{{{name}:String}}", {name: value}
    parts: list[str] = []
    start = 0
    while start < len(value):
        end = min(len(value), start + limit)
        while end > start + 1 and _utf8_len(format_bind_value(value[start:end])) > limit:
            end = start + (end - start) // 2
        parts.append(value[start:end])
        start = end
    params = {f"{name}_{i}": part for i, part in enumerate(parts)}
    return f"concat({', '.join(f'{{{n}:String}}' for n in params)})", params


def text_tuple(values: Sequence[str], name: str) -> tuple[str, dict[str, str]]:
    """SQL for the tuple of the strings `values`, and its parameters: each element bound by
    `text` as `{name}{i}`, so a tuple of strings of any length compares as one."""
    terms: list[str] = []
    params: dict[str, str] = {}
    for i, value in enumerate(values):
        term, bound = text(value, f"{name}{i}")
        terms.append(term)
        params |= bound
    return f"tuple({', '.join(terms)})", params


def encodes(value: object) -> bool:
    """Whether UTF-8 can encode every string a bound parameter holds: the value itself,
    the items of a list or tuple, the keys and values of a map, at any depth. Bytes,
    numbers, dates and None hold none.

    A lone surrogate (half of a UTF-16 pair, which JSON can carry) is the string it
    cannot. The driver fails to plan a read that binds one, an internal error for what is
    a client's input, and sends a command's parameters in the URL, where the surrogate is
    dropped and the statement carries another string."""
    if isinstance(value, str):
        return value.isascii() or valid_unicode(value)
    if isinstance(value, (list, tuple)):
        # A loop with the string case inline: a key list is thousands of strings, and a
        # call for each costs more than the check.
        for item in value:
            if isinstance(item, str):
                if not (item.isascii() or valid_unicode(item)):
                    return False
            elif not encodes(item):
                return False
        return True
    if isinstance(value, dict):
        return all(encodes(key) and encodes(item) for key, item in value.items())
    return True


def column_file(name: str, column: str, values: Iterable[str]) -> dict[str, Any]:
    """`ExternalData` file arguments for the table `name` of one String `column`, as JSON
    lines, so a value of any bytes travels whole."""
    return columns_file(name, (column,), ((v,) for v in values))


def columns_file(
    name: str, columns: Sequence[str], rows: Iterable[Sequence[str]]
) -> dict[str, Any]:
    """`column_file` for a table of several String `columns`: each of `rows` holds a value
    for each column, in their order."""
    return {
        "file_name": name,
        "data": "\n".join(
            json.dumps(dict(zip(columns, row, strict=True))) for row in rows
        ).encode(),
        "fmt": "JSONEachRow",
        "structure": [f"{column} String" for column in columns],
    }

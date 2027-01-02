"""A list parameter is cut to what one ClickHouse form field carries: every chunk,
rendered as the driver sends it, fits the bound, and the chunks keep every value
in order. A list a statement binds in its URL is cut the same way into statements, each
measured percent-encoded. A parameter is sent only when UTF-8 can encode every string it
holds."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import ch_params
from server.core.ch import driver_params
from server.core.ch_params import (
    FIELD_BYTES,
    any_one_of,
    array_unfolded,
    chunks,
    encodes,
    fits,
    fitting,
    has_one_of,
    none_of,
    one_of,
    one_of_by_statement,
    one_of_unfolded,
    spelled_in,
    text,
    text_tuple,
    url_width,
)
from server.core.errors import ValidationError
from tests.unit import clickhouse_local

_binary = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


def _cell_key(i: int) -> tuple[str, ...]:
    """A stub key the size a cell's are: uuid-shaped org, namespace and user."""
    return (
        str(uuid.UUID(int=7)),
        f"cell-{uuid.UUID(int=i)}-{uuid.UUID(int=i + 1)}",
        f"agent-{uuid.UUID(int=i + 2)}",
        str(uuid.UUID(int=i + 3)),
        str(uuid.UUID(int=i + 4)),
        "private",
        "text-embedding-3-small",
        f"user_preference_{i:06d}_" + "x" * 24,
    )


def _bytes(value: object) -> int:
    """The parameter's size as the server measures its field: bytes of UTF-8."""
    return len(format_bind_value(value).encode())


def test_cell_shaped_keys_are_cut_into_parameters_that_fit() -> None:
    keys = [_cell_key(i) for i in range(1600)]
    assert _bytes(keys) > 2 * 128 * 1024  # whole, far over the server's field
    parts = list(chunks(keys))
    assert [k for part in parts for k in part] == keys  # every key, in order
    assert len(parts) > 1
    assert all(_bytes(part) <= FIELD_BYTES for part in parts)


def test_a_multi_byte_key_is_measured_in_bytes_not_characters() -> None:
    # 300 CJK characters a key: three bytes each, so characters would undercount 3x
    keys = [(f"ns-{i}", "記憶" * 150) for i in range(400)]
    parts = list(chunks(keys))
    assert [k for part in parts for k in part] == keys
    assert all(_bytes(part) <= FIELD_BYTES for part in parts)
    assert len(format_bind_value(parts[0])) < FIELD_BYTES // 2  # characters: far under


def test_fitting_takes_the_leading_values_one_parameter_carries() -> None:
    keys = [_cell_key(i) for i in range(1600)]
    head = fitting(keys)
    assert head == keys[: len(head)] and 0 < len(head) < len(keys)
    assert _bytes(head) <= FIELD_BYTES
    assert fitting(keys[:3]) == keys[:3]
    assert fitting([]) == []


def test_a_value_longer_than_the_bound_goes_alone() -> None:
    big, small = "x" * (FIELD_BYTES + 10), "y"
    assert list(chunks([small, big, small])) == [[small], [big], [small]]


def test_fits_measures_the_whole_parameter_as_rendered() -> None:
    assert fits([]) and fits(["a", "b"])
    # A value alone is measured too, where `chunks` yields it whatever its size.
    assert not fits(["x" * (FIELD_BYTES + 1)])
    # `[`, two quotes and `]` are four of the bytes.
    assert fits(["x" * (FIELD_BYTES - 4)]) and not fits(["x" * (FIELD_BYTES - 3)])
    # A quote is escaped: two bytes rendered for one character sent.
    quotes = ["'" * (FIELD_BYTES // 2)]
    assert len(quotes[0]) < FIELD_BYTES < _bytes(quotes) and not fits(quotes)
    keys = [_cell_key(i) for i in range(1600)]
    assert not fits(keys) and fits(fitting(keys))


@pytest.mark.parametrize(
    "value",
    [
        0,
        -7,
        (1 << 64) - 1,
        1.5,
        -0.0,
        1e300,
        float("inf"),
        float("nan"),
        True,
        None,
        "it's",
        "東京",
        uuid.UUID(int=9),
        [],
        (),
        [7],
        (7,),
        [1, 2.5, "a'b", None, True],
        [[1, 2], [], [(3, "x")], ((4, 5),)],
        [(ns, (1 << 63) + ns) for ns in range(100)],
    ],
)
def test_a_values_width_is_its_rendering_by_the_driver_and_a_separator(value: object) -> None:
    rendered = format_bind_value(value, top_level=False)
    assert ch_params.rendered_width(value) == len(rendered.encode()) + 2


def test_a_short_text_is_one_parameter() -> None:
    assert text("plan", "p") == ("{p:String}", {"p": "plan"})
    assert text("", "p") == ("{p:String}", {"p": ""})


@pytest.mark.parametrize(
    "piece",
    ["plain words ", "quotes ' and \\ backslashes\n\t", "記憶 and \U0001f600 "],
    ids=["ascii", "escaped", "multi-byte"],
)
def test_a_long_text_is_bound_in_parts_that_each_fit_and_join_to_it(piece: str) -> None:
    """Fails when a part renders past the bound, the parts lose or reorder a character,
    or the SQL is not one concat over every part in order."""
    value = piece * (3 * FIELD_BYTES // len(piece))
    sql, params = text(value, "p")
    assert len(params) > 2 and "".join(params.values()) == value
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in params.values())
    assert sql == f"concat({', '.join(f'{{p_{i}:String}}' for i in range(len(params)))})"
    assert list(params) == [f"p_{i}" for i in range(len(params))]


def test_a_tuple_binds_each_string_as_text_under_its_position() -> None:
    """Fails when an element of a tuple is bound whole past one form field, or out of its
    place: each is `text` under `{name}{i}`, a short one as one parameter and a longer one
    in parts that join back to it."""
    long = "\U0001f600" * FIELD_BYTES
    sql, params = text_tuple(["org", long, ""], "a")
    parts = [name for name in params if name.startswith("a1_")]
    assert len(parts) > 1 and "".join(params[name] for name in parts) == long
    assert (params["a0"], params["a2"]) == ("org", "") and "a1" not in params
    terms = ", ".join(f"{{{name}:String}}" for name in parts)
    assert sql == f"tuple({{a0:String}}, concat({terms}), {{a2:String}})"
    assert text_tuple(["x", "y"], "c") == (
        "tuple({c0:String}, {c1:String})",
        {"c0": "x", "c1": "y"},
    )


@pytest.mark.parametrize(
    "value",
    [
        "k\ud800",
        ["a", "k\udfff"],
        [("n", "k\ud800")],
        {"k\ud800": "v"},
        {"k": "v\ud800"},
    ],
    ids=["scalar", "list item", "tuple member", "map key", "map value"],
)
def test_a_parameter_holding_a_lone_surrogate_does_not_encode(value: object) -> None:
    """Fails when a string UTF-8 cannot encode passes at any depth the driver renders."""
    assert not encodes(value)


@pytest.mark.parametrize(
    "value",
    ["clé", "中文", "\U0001f600", "a\x00b", b"\xed\xa0\x80", [1, 2.5, None], []],
    ids=["accent", "cjk", "whole emoji", "nul", "bytes", "numbers and null", "empty list"],
)
def test_a_parameter_utf8_can_carry_encodes(value: object) -> None:
    """Fails when the check refuses text that encodes, bytes, or a value with no string."""
    assert encodes(value)


# 1,100 names of 64 characters: 74,800 bytes rendered, more than one field carries.
_LONG = [f"{i:04d}".ljust(64, "n") for i in range(1100)]


@pytest.mark.parametrize(
    "bind",
    [
        lambda: one_of("namespace", ["a", "gone\ud800"], "ns")[1],
        lambda: none_of("namespace", [*_LONG, "gone\ud800"], "ns")[1],
        lambda: has_one_of("tags", ["gone\ud800"], "tags")[1],
        lambda: {"keys": next(chunks(["gone\ud800"]))},
        lambda: text("gone\ud800" * 20_000, "body")[1],
    ],
    ids=["one of", "none of, cut", "has one of", "chunks", "text, in parts"],
)
def test_a_value_holding_a_lone_surrogate_is_bound_for_the_client_to_refuse(
    bind: Callable[[], dict[str, Any]],
) -> None:
    """Fails when measuring a value that holds a lone surrogate raises (an internal
    error) instead of binding it, so the client refuses it with 422."""
    with pytest.raises(ValidationError, match="lone surrogate"):
        driver_params(bind())


def test_a_list_that_fits_one_field_is_one_term_under_the_name_given() -> None:
    """Fails when a short list, or an empty one, is bound under another name or in
    another text than the one term a statement had."""
    assert none_of("namespace", ["a", "b"], "ns_hidden") == (
        "namespace NOT IN {ns_hidden:Array(String)}",
        {"ns_hidden": ["a", "b"]},
    )
    assert none_of("namespace", [], "ns_hidden") == (
        "namespace NOT IN {ns_hidden:Array(String)}",
        {"ns_hidden": []},
    )
    assert one_of("scope_value", ["a"], "hidden") == (
        "scope_value IN {hidden:Array(String)}",
        {"hidden": ["a"]},
    )
    assert one_of("scope_value", [], "hidden") == (
        "scope_value IN {hidden:Array(String)}",
        {"hidden": []},
    )


def test_a_longer_list_is_bound_in_parameters_that_each_fit_and_hold_it_whole() -> None:
    """Fails when a parameter is longer than a field, when the cut drops, repeats or
    reorders a name, or when the terms are not one parenthesized conjunction."""
    sql, params = none_of("namespace", _LONG, "ns_hidden")
    assert not fits(_LONG)
    assert list(params) == ["ns_hidden", "ns_hidden_1"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _LONG
    assert sql == (
        "(namespace NOT IN {ns_hidden:Array(String)}"
        " AND namespace NOT IN {ns_hidden_1:Array(String)})"
    )


def test_the_positive_form_of_a_longer_list_is_a_disjunction_over_the_same_parameters() -> None:
    """Fails when a value in a later parameter is not matched, or when the two forms
    cut one list differently, so a statement that names both binds two lists."""
    sql, params = one_of("scope_value", _LONG, "hidden")
    assert sql == (
        "(scope_value IN {hidden:Array(String)} OR scope_value IN {hidden_1:Array(String)})"
    )
    assert params == none_of("x", _LONG, "hidden")[1]


def test_the_array_form_is_one_hasany_term_or_a_disjunction_over_the_same_parameters() -> None:
    """Fails when a list that fits is bound in another text than the one `hasAny` term a
    statement had, or when a longer list is cut differently from the other two forms."""
    assert has_one_of("names", ["a"], "sp_hidden") == (
        "hasAny(names, {sp_hidden:Array(String)})",
        {"sp_hidden": ["a"]},
    )
    assert has_one_of("names", [], "sp_hidden") == (
        "hasAny(names, {sp_hidden:Array(String)})",
        {"sp_hidden": []},
    )
    sql, params = has_one_of("names", _LONG, "hidden")
    assert sql == (
        "(hasAny(names, {hidden:Array(String)}) OR hasAny(names, {hidden_1:Array(String)}))"
    )
    assert params == one_of("x", _LONG, "hidden")[1]


def test_the_set_form_tests_each_element_against_one_in_list_per_parameter() -> None:
    """Fails when a long list is bound in a `hasAny` term, which compares an element with
    each value in turn, or when it is cut differently from the array form."""
    assert any_one_of("e.entities", ["a"], "etype") == (
        "arrayExists(v -> v IN {etype:Array(String)}, e.entities)",
        {"etype": ["a"]},
    )
    assert any_one_of("e.entities", [], "etype")[1] == {"etype": []}
    sql, params = any_one_of("names", _LONG, "hidden")
    assert sql == (
        "(arrayExists(v -> v IN {hidden:Array(String)}, names) OR "
        "arrayExists(v -> v IN {hidden_1:Array(String)}, names))"
    )
    assert params == has_one_of("names", _LONG, "hidden")[1]


def test_the_unfolded_form_tests_one_list_over_the_parameters_of_the_positive_form() -> None:
    """Fails when the unfolded form binds a list in another text than one `has` over its
    parameter, or cuts a longer list differently from `one_of`, so a statement that names
    both binds two lists."""
    assert one_of_unfolded("c", [7], "p", of="UInt64") == ("has({p:Array(UInt64)}, c)", {"p": [7]})
    assert one_of_unfolded("c", [], "p")[1] == {"p": []}
    sql, params = one_of_unfolded("c", _LONG, "hidden")
    assert sql == "has(arrayConcat({hidden:Array(String)}, {hidden_1:Array(String)}), c)"
    assert params == one_of("x", _LONG, "hidden")[1]


def test_the_unfolded_array_is_one_parameter_or_the_concatenation_of_fitting_ones() -> None:
    """Fails when an empty list binds no parameter, so a statement that names the array
    cannot be sent; when a list that fits is cut, or bound in another text than its one
    parameter; or when a longer one holds a parameter past a field, drops, repeats or
    reorders a value, or is cut differently from `one_of`."""
    assert array_unfolded(list[str](), "p") == ("{p:Array(String)}", {"p": []})
    assert array_unfolded([7, 8], "p", of="UInt64") == ("{p:Array(UInt64)}", {"p": [7, 8]})
    sql, params = array_unfolded(_LONG, "hidden")
    assert sql == "arrayConcat({hidden:Array(String)}, {hidden_1:Array(String)})"
    assert all(fits(part) for part in params.values())
    assert [value for part in params.values() for value in part] == _LONG
    assert params == one_of("x", _LONG, "hidden")[1]


@_binary
def test_the_unfolded_form_holds_for_each_listed_value_and_an_empty_list_stays_planned() -> None:
    """On the `clickhouse` binary the unfolded form holds for a value of each parameter and
    for no other, and over an empty list it holds for none and stays in the plan as a
    filter on its column, with no subquery. Fails when the form is bound inline: ClickHouse
    folds `IN` over an empty list parameter to false, and a statement that leaves out what
    the list names then reads none of that column, so the columns it reads tell whether
    the list was empty. Fails too when the list is read through a subquery, since the
    query condition cache keeps no filter that holds one."""
    term, params = one_of_unfolded("name", _LONG, "p")
    probes = [_LONG[0], _LONG[-1], "absent"]
    rows = clickhouse_local.run(
        [],
        f"SELECT name, {term} AS listed FROM (SELECT arrayJoin({{probes:Array(String)}}) AS name)",
        {**params, "probes": probes},
    )
    assert {r["name"]: bool(r["listed"]) for r in rows} == {
        _LONG[0]: True,
        _LONG[-1]: True,
        "absent": False,
    }
    empty, none = one_of_unfolded("n", list[int](), "p", of="UInt64")
    plan = [
        r["explain"]
        for r in clickhouse_local.run(
            [
                "CREATE TABLE loom.t (n UInt64, v UInt64) ENGINE = MergeTree ORDER BY v",
                "INSERT INTO loom.t VALUES (1, 1), (2, 2)",
            ],
            f"EXPLAIN actions = 1 SELECT min(v) FROM loom.t WHERE NOT (v = 1 AND {empty})",
            none,
        )
    ]
    assert any("Filter column" in line and re.search(r"\bn\)", line) for line in plan), plan
    assert not any("subquery" in line for line in plan), plan


def test_spelled_in_tests_one_subquery_over_the_parameters_one_of_cuts() -> None:
    """Fails when `spelled_in` binds a list in another text than one `IN` subquery folding
    every parameter with `lowerUTF8`, or cuts a longer list differently from `one_of`."""
    assert spelled_in("c", [], "p") == (
        "lowerUTF8(c) IN (SELECT lowerUTF8(arrayJoin(arrayConcat({p:Array(String)}))))",
        {"p": []},
    )
    sql, params = spelled_in("c", _LONG, "hidden")
    assert sql == (
        "lowerUTF8(c) IN (SELECT lowerUTF8(arrayJoin(arrayConcat("
        "{hidden:Array(String)}, {hidden_1:Array(String)}))))"
    )
    assert params == one_of("x", _LONG, "hidden")[1]


@_binary
def test_spelled_in_holds_for_a_name_of_each_parameter_in_a_lowerutf8_case_and_none_of_an_empty_list() -> (
    None
):
    """On the `clickhouse` binary `spelled_in` holds for a value that is a name of any of
    its parameters in a case `lowerUTF8` folds onto it, U+019B against a name bound with
    U+A7DC included, and for no other value; over an empty list it holds for none. Fails
    when a parameter past the first is left out of the subquery, when one side is compared
    unfolded, or when an empty list binds no parameter."""
    clickhouse_local.assert_folds_apart()
    newer = f"{clickhouse_local.NEWER_CAPITAL}mile"
    term, params = spelled_in("name", [*_LONG, newer], "p")
    assert len(params) == 2
    other_case = f"{clickhouse_local.NEWER_CAPITAL_LOWERED}MILE"
    probes = [_LONG[0].upper(), _LONG[-1], other_case, "absent"]
    select = (
        "SELECT name, {term} AS listed FROM (SELECT arrayJoin({{probes:Array(String)}}) AS name)"
    )
    rows = clickhouse_local.run([], select.format(term=term), {**params, "probes": probes})
    assert {r["name"]: bool(r["listed"]) for r in rows} == {
        _LONG[0].upper(): True,
        _LONG[-1]: True,
        other_case: True,
        "absent": False,
    }
    empty, none = spelled_in("name", [], "p")
    rows = clickhouse_local.run([], select.format(term=empty), {**none, "probes": probes})
    assert [bool(r["listed"]) for r in rows] == [False] * len(probes)


def test_pairs_are_bound_as_tuples_in_parameters_that_each_fit() -> None:
    """Fails when a pair list is measured as strings, or bound under a string type."""
    pairs = [("org-" + "o" * 5, name) for name in _LONG]
    sql, params = none_of("(org, namespace)", pairs, "ns_hidden", of="Tuple(String, String)")
    assert len(params) > 1 and all(fits(part) for part in params.values())
    assert [pair for part in params.values() for pair in part] == pairs
    assert sql.startswith("((org, namespace) NOT IN {ns_hidden:Array(Tuple(String, String))} AND ")
    one = none_of("(org, namespace)", pairs[:2], "ns_hidden", of="Tuple(String, String)")
    assert one == (
        "(org, namespace) NOT IN {ns_hidden:Array(Tuple(String, String))}",
        {"ns_hidden": pairs[:2]},
    )


# 2,200 rows of a 64-character name and a number: three parameters.
_ROWS = [(f"{i:04d}".ljust(64, "m"), i) for i in range(2200)]
_PICKS = "SELECT tupleElement(p, 1) AS name, tupleElement(p, 2) AS n FROM (SELECT arrayJoin("


def test_rows_past_one_field_are_one_table_over_every_parameter() -> None:
    """Fails when the rows are cut into fields that do not fit, drop, repeat or reorder a
    row, or read as a SELECT for each field: the server holds the bytes of a statement's
    parameters for each of its subqueries."""
    params: dict[str, Any] = {}
    sql = ch_params.bound_rows(params, "r", ("name", "n"), ("String", "UInt32"), _ROWS)
    assert list(params) == ["r0", "r1", "r2"] and all(map(fits, params.values()))
    assert [row for part in params.values() for row in part] == _ROWS
    bound = ", ".join(f"{{r{n}:Array(Tuple(String, UInt32))}}" for n in range(3))
    assert sql == f"{_PICKS}arrayConcat({bound})) AS p)"


def test_rows_one_field_carries_bind_it_alone_and_no_rows_one_empty_field() -> None:
    for rows in (_ROWS[:2], []):
        params: dict[str, Any] = {}
        sql = ch_params.bound_rows(params, "r", ("name", "n"), ("String", "UInt32"), rows)
        assert params == {"r0": rows}
        assert sql == f"{_PICKS}{{r0:Array(Tuple(String, UInt32))}}) AS p)"


@_binary
def test_the_table_of_rows_past_one_field_reads_every_row_once() -> None:
    params: dict[str, Any] = {}
    table = ch_params.bound_rows(params, "r", ("name", "n"), ("String", "UInt32"), _ROWS)
    rows = clickhouse_local.run([], f"SELECT name, n FROM ({table}) ORDER BY n", params)
    assert [(r["name"], r["n"]) for r in rows] == _ROWS


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("abc", "%27abc%27%2C%20"),
        ("o'b", "%27o%5C%27b%27%2C%20"),
        ("漢", "%27%E6%BC%A2%27%2C%20"),
    ],
    ids=["ascii", "quote", "cjk"],
)
def test_a_value_in_a_url_is_measured_as_it_is_percent_encoded(value: str, sent: str) -> None:
    """Fails when a value bound in a URL is measured by its characters or its UTF-8 bytes
    rather than percent-encoded, with its quotes, its escape and the `, ` after it."""
    assert url_width(value) == len(sent)


def test_a_list_past_one_url_is_cut_into_statements_that_each_carry_their_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a statement's parameters take more of its URL than the bound, when the
    cut drops, repeats or reorders a value, or when an empty list yields a statement."""
    limit = 200
    monkeypatch.setattr(ch_params, "URL_PARAM_BYTES", limit)
    pairs = [(f"ns-{i}", uuid.UUID(int=i)) for i in range(20)]
    of = "Tuple(String, UUID)"
    statements = list(one_of_by_statement("(namespace, memory_id)", pairs, "memories", of=of))
    assert len(statements) > 1
    held = [list(params["memories"]) for _, params in statements]
    assert [pair for part in held for pair in part] == pairs
    for sql, params in statements:
        assert sql == "(namespace, memory_id) IN {memories:Array(Tuple(String, UUID))}"
        assert 2 + sum(url_width(pair) for pair in params["memories"]) <= limit
    assert list(one_of_by_statement("namespace", [], "memories")) == []


# The three forms: the helper, one term's text for the parameter `{}`, the connective.
_Form = tuple[Callable[..., tuple[str, dict[str, list[Any]]]], str, str]
_FORMS: list[_Form] = [
    (none_of, "c NOT IN {{{}:Array(String)}}", "AND"),
    (one_of, "c IN {{{}:Array(String)}}", "OR"),
    (has_one_of, "hasAny(c, {{{}:Array(String)}})", "OR"),
]
_FORM_IDS = ["none_of", "one_of", "has_one_of"]

# A list renders as an opening bracket and, for each name, its characters, two quotes
# and the `, ` or the closing bracket that follows it: 963 names of 64 characters and
# one of 48 are a whole field, to the byte.
_WHOLE_FIELD = [f"{i:04d}".ljust(64, "n") for i in range(963)] + ["z" * 48]


@pytest.mark.parametrize("form", _FORMS, ids=_FORM_IDS)
def test_a_list_that_fills_one_field_to_its_last_byte_is_one_term(form: _Form) -> None:
    """Fails when a list one parameter carries is bound in two, or under another text
    than the bare term, and when a list one byte longer is bound in one."""
    helper, term, word = form
    assert _bytes(_WHOLE_FIELD) == FIELD_BYTES and fits(_WHOLE_FIELD)
    assert helper("c", _WHOLE_FIELD, "p") == (term.format("p"), {"p": _WHOLE_FIELD})
    longer = [*_WHOLE_FIELD[:-1], "z" * 49]
    assert _bytes(longer) == FIELD_BYTES + 1
    sql, params = helper("c", longer, "p")
    assert list(params) == ["p", "p_1"] and all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == longer
    assert sql == f"({term.format('p')} {word} {term.format('p_1')})"


# 2,200 names of 64 characters: three parameters.
_THREE_FIELDS = [f"{i:04d}".ljust(64, "m") for i in range(2200)]


@pytest.mark.parametrize("form", _FORMS, ids=_FORM_IDS)
def test_a_list_of_three_parameters_is_one_term_for_each_inside_one_pair_of_parentheses(
    form: _Form,
) -> None:
    """Fails when a parameter past the second gets no name or no term, when the cut
    drops, repeats or reorders a name, or when the terms are joined another way."""
    helper, term, word = form
    sql, params = helper("c", _THREE_FIELDS, "p")
    assert list(params) == ["p", "p_1", "p_2"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _THREE_FIELDS
    assert sql == "(" + f" {word} ".join(term.format(name) for name in params) + ")"


def _answers(names: list[str], probes: list[str]) -> dict[str, tuple[bool, bool, bool]]:
    """For each probe, on the `clickhouse` binary: whether `none_of`, `one_of` and
    `has_one_of` over `names` hold for it."""
    none, params = none_of("name", names, "p")
    one, same = one_of("name", names, "p")
    has, also = has_one_of("[name]", names, "p")
    assert params == same == also
    rows = clickhouse_local.run(
        [],
        f"SELECT name, {none} AS none, {one} AS one, {has} AS has "
        "FROM (SELECT arrayJoin({probes:Array(String)}) AS name)",
        {**params, "probes": probes},
    )
    return {r["name"]: (bool(r["none"]), bool(r["one"]), bool(r["has"])) for r in rows}


@_binary
def test_a_name_of_the_first_the_middle_and_the_last_parameter_is_left_out() -> None:
    """Fails when a statement tests a name against some of the parameters only: a name
    of each parameter is left out by `none_of` and kept by `one_of` and `has_one_of`,
    and a name of none of them the other way round."""
    first, middle, last = (part[len(part) // 2] for part in chunks(_THREE_FIELDS))
    answers = _answers(_THREE_FIELDS, [first, middle, last, "readable"])
    assert answers == {
        first: (False, True, True),
        middle: (False, True, True),
        last: (False, True, True),
        "readable": (True, False, False),
    }


# Names the driver escapes: 30 quotes and 30 backslashes each, two bytes rendered for
# every one of them, so the list is two parameters where its characters are one.
_ESCAPED = [f"{i:04d}".ljust(34, "'").ljust(64, "\\") for i in range(600)]


def test_names_the_driver_escapes_are_cut_as_rendered() -> None:
    """Fails when the cut measures a name's characters and not its escaped rendering, or
    drops or repeats a name that holds a quote or a backslash."""
    assert fits([name.replace("'", "q").replace("\\", "b") for name in _ESCAPED])
    sql, params = none_of("namespace", _ESCAPED, "ns_hidden")
    assert list(params) == ["ns_hidden", "ns_hidden_1"]
    assert all(fits(part) for part in params.values())
    assert [name for part in params.values() for name in part] == _ESCAPED
    assert sql == (
        "(namespace NOT IN {ns_hidden:Array(String)}"
        " AND namespace NOT IN {ns_hidden_1:Array(String)})"
    )


@_binary
def test_a_statement_leaves_out_exactly_the_names_that_hold_a_quote_or_a_backslash() -> None:
    """Fails when a name that holds a quote or a backslash reaches the statement as
    another string: the names bound are left out, and a name that differs from one of
    them by a quote or a backslash is kept."""
    first, last = _ESCAPED[0], _ESCAPED[-1]
    near = [first[:-1], last[:-1], first.replace("'", "''", 1), last.replace("\\", "/"), "plain"]
    answers = _answers(_ESCAPED, [first, last, *near])
    assert {name for name, (kept, _, _) in answers.items() if kept} == set(near)
    assert {name for name, (_, one, has) in answers.items() if one and has} == {first, last}

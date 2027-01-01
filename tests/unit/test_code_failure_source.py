"""An exception class can lead to the validation rule and its inputs."""

from __future__ import annotations

import pytest

from server.code.app.search.failure_source import select_failure
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit

_QUESTION = (
    "I call parcel.route with a short postal code and no zone. "
    "How is the zone derived and which exception will I get?"
)
_RAISE = """def validate(address):
    if address.zone is None:
        populate(address)
    if not valid(address.zone):
        raise PostalCodeError(address.zone)
"""
_WRITE = """def populate(item):
    item.zone = region(item.code)
"""
_CONVERT = """def region(code):
    return code[:2]
"""


def _unit(
    name: str, start: int, body: str, *, kind: str = "function", path: str = "parcel/rules.py"
) -> CodeUnit:
    return CodeUnit(
        path=path,
        unit_id=f"{path}:{start}",
        symbol=path[:-3].replace("/", ".") + "::" + name if name else "",
        kind=kind,
        body=body,
        start_line=start,
        end_line=start + body.count("\n") - 1,
        via="both",
        vector_rank=4,
        lexical_rank=7,
    )


def _pool() -> list[CodeUnit]:
    return [
        _unit("route", 1, "def route(address):\n    return validate(address)\n"),
        _unit(
            "PostalCodeError",
            5,
            'class PostalCodeError(ValueError):\n    """The postal code has an invalid zone."""\n',
            kind="class_skeleton",
        ),
        _unit("region", 10, _CONVERT),
        _unit("populate", 20, _WRITE),
        _unit("validate", 30, _RAISE),
    ]


def test_uses_the_raising_branch_and_its_input_in_call_order() -> None:
    rows = _pool()
    rows.extend(
        [
            _unit("guide", 40, 'def guide():\n    """May raise PostalCodeError."""\n'),
            _unit("demo", 10, _RAISE.replace("validate", "demo"), path="tests/test_parcel.py"),
        ]
    )
    assert select_failure(rows, _QUESTION, []) == (4, 3, 2)


def test_checks_the_receiver_before_following_a_bound_setter() -> None:
    rows = _pool()
    rows[3].body = """def populate(item):
    put = assign.__get__(item)
    put('zone', region(item.code))
"""
    rows[3].end_line += 1
    rows.append(_unit("", 8, "assign = object.__setattr__\n", kind="other"))
    assert select_failure(rows, _QUESTION, []) == (4, 3, 2)
    rows[3].body = rows[3].body.replace("__get__(item)", "__get__(other)")
    assert select_failure(rows, _QUESTION, []) == (4,)


def test_a_conversion_can_supply_the_checked_value_directly() -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("populate(address)", "address.zone = region(address.code)")
    assert select_failure(rows, _QUESTION, []) == (4, 2)


@pytest.mark.parametrize(
    "query",
    [
        "Which exception will I see for an unknown postal code zone?",
        "What postal code and zone does parcel.route use?",
        "I call parcel.route. Which exception will I get?",
        _QUESTION + " Which files contain the code?",
        _QUESTION + " Which handler catches it?",
        _QUESTION + " Which helper wraps parcel.route?",
        _QUESTION + " Who calls parcel.route?",
        _QUESTION + " Which functions call it?",
        _QUESTION + " What if I also call parcel.dispatch?",
        _QUESTION.replace("parcel.route", "unrelated.route"),
    ],
)
def test_only_an_error_question_about_one_known_api_qualifies(query: str) -> None:
    assert select_failure(_pool(), query, []) == ()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("validate(address)", "validate(address, PostalCodeError)"),
        ("raise PostalCodeError", "return PostalCodeError"),
        ("raise PostalCodeError", "raise other.PostalCodeError"),
        ("valid(address.zone)", "valid(address.city)"),
        ("raise PostalCodeError", "def later(): raise PostalCodeError"),
        ("raise PostalCodeError", "# raise PostalCodeError"),
    ],
)
def test_the_current_function_must_raise_the_matched_exception(old: str, new: str) -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace(old, new)
    assert select_failure(rows, _QUESTION, []) == ()


def test_a_competing_raiser_or_class_keeps_the_order() -> None:
    rows = _pool()
    other = _unit("inspect", 55, _RAISE.replace("validate", "inspect"))
    assert select_failure([*rows, other], _QUESTION, []) == ()
    other = _unit(
        "UnknownPostalCodeError",
        60,
        rows[1].body.replace("PostalCodeError", "UnknownPostalCodeError"),
        kind="class_skeleton",
    )
    assert select_failure([*rows, other], _QUESTION, []) == ()


def test_a_later_piece_can_shadow_the_exception_but_cannot_supply_the_raise() -> None:
    rows = _pool()
    header = continuation_prefix("#") + "def validate(address):\n"
    tail = _unit("validate", 35, "    return address\n")
    tail.body = header + tail.body
    assert select_failure(rows, _QUESTION, [tail]) == (4, 3, 2)
    tail.body = header + "    PostalCodeError = CustomError\n"
    assert select_failure(rows, _QUESTION, [tail]) == ()
    tail.body = header + "    return address\n"
    tail.start_line = tail.end_line = 36
    assert select_failure(rows, _QUESTION, [tail]) == ()
    tail.start_line = tail.end_line = 35
    tail.body = "def validate(address): pass\n"
    assert select_failure(rows, _QUESTION, [tail]) == ()
    rows[4].body = _RAISE.partition("    if not")[0]
    rows[4].end_line -= 2
    tail.body = header + "    if not valid(address.zone):\n        raise PostalCodeError\n"
    tail.start_line, tail.end_line = 33, 34
    assert select_failure(rows, _QUESTION, [tail]) == ()


def test_an_inner_function_cannot_supply_the_validation_rule() -> None:
    lines = _RAISE.replace("validate", "inner").splitlines(keepends=True)
    rows = _pool()
    rows[4] = _unit("validate", 30, "def validate():\n" + "".join("    " + s for s in lines))
    assert select_failure(rows, _QUESTION, []) == ()


def test_a_sibling_error_type_needs_an_explicit_import() -> None:
    rows = _pool()
    rows[1] = _unit(
        "PostalCodeError", 1, rows[1].body, kind="class_skeleton", path="parcel/errors.py"
    )
    assert select_failure(rows, _QUESTION, []) == ()
    source = "    Address,\n)\nfrom .errors import (\n    PostalCodeError,\n)\n"
    rows.append(_unit("", 4, source, kind="other"))
    assert select_failure(rows, _QUESTION, []) == (4, 3, 2)
    rows[-1].body = source.replace(".errors", ".foreign")
    assert select_failure(rows, _QUESTION, []) == ()


@pytest.mark.parametrize(
    "source",
    [
        "assign = custom\n",
        "assign = object.__setattr__\nassign = custom\n",
        '"""\nassign = object.__setattr__\n"""\n',
        "object = custom\nassign = object.__setattr__\n",
    ],
)
def test_only_a_direct_descriptor_assignment_identifies_the_setter(source: str) -> None:
    rows = _pool()
    rows[3] = _unit(
        "populate",
        20,
        "def populate(item):\n    put = assign.__get__(item)\n    put('zone', region(item.code))\n",
    )
    rows.append(_unit("", 40, source, kind="other"))
    assert select_failure(rows, _QUESTION, []) == (4,)


def test_unrelated_or_shadowed_calls_do_not_supply_the_rejected_value() -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("validate(address)", "validate(address, populate)")
    assert select_failure(rows, _QUESTION, []) == (4,)
    rows[4].body = _RAISE
    rows[3].body = _WRITE.replace("item.zone", "item.city")
    assert select_failure(rows, _QUESTION, []) == (4,)
    rows[3].body = _WRITE.replace("region(item.code)", "other.region(item.code)")
    assert select_failure(rows, _QUESTION, []) == (4, 3)
    rows[3].body = _WRITE
    rows[2].body = _CONVERT.replace("code[:2]", "'fixed'")
    assert select_failure(rows, _QUESTION, []) == (4, 3)


def test_a_recursive_call_cannot_select_the_same_row_twice() -> None:
    rows = _pool()
    rows[4] = _unit("validate", 30, _RAISE + "    return address\n")
    rows[3].body = _WRITE.replace("region(item.code)", "validate(item.code)")
    assert select_failure(rows, _QUESTION, []) == (4, 3)


def test_a_second_raise_in_a_continuation_competes_with_a_visible_one() -> None:
    rows = _pool()
    rows.append(_unit("inspect", 50, "def inspect(item):\n    process(item)\n"))
    tail = _unit("inspect", 52, "    raise PostalCodeError\n")
    tail.body = continuation_prefix("#") + "def inspect(item):\n" + tail.body
    assert select_failure(rows, _QUESTION, [tail]) == ()


def test_a_later_public_piece_needs_the_matching_declaration() -> None:
    rows = _pool()
    head = _unit("route", 1, "def route(address):\n")
    rows[0] = _unit("route", 2, "    return validate(address)\n")
    rows[0].body = continuation_prefix("#") + "def route(address):\n" + rows[0].body
    assert select_failure(rows, _QUESTION, [head]) == (4, 3, 2)
    rows[0].body = rows[0].body.replace("def route", "def dispatch")
    assert select_failure(rows, _QUESTION, [head]) == ()


def test_a_missing_or_oversized_span_cannot_supply_a_helper() -> None:
    rows = _pool()
    rows[3].end_line += 1
    assert select_failure(rows, _QUESTION, []) == (4,)
    rows[3].end_line -= 1
    rows[3].body = "x" * 20000 + "\n" + _WRITE
    assert select_failure(rows, _QUESTION, []) == (4,)


def test_a_checked_argument_can_explain_the_failure_without_a_default() -> None:
    rows = _pool()
    rows[4] = _unit(
        "validate",
        30,
        "def validate(address):\n    if not valid(address.zone):\n        raise PostalCodeError(address.zone)\n",
    )
    assert select_failure(rows, _QUESTION, []) == (4,)
    rows[4].body = rows[4].body.replace("PostalCodeError(address.zone)", "PostalCodeError()")
    assert select_failure(rows, _QUESTION, []) == ()


def test_a_constant_attribute_name_can_identify_a_default_writer() -> None:
    rows = _pool()
    rows[3].body = "def populate(item):\n    setattr(item, 'zone', region(item.code))\n"
    assert select_failure(rows, _QUESTION, []) == (4, 3, 2)
    rows[3].body = rows[3].body.replace("'zone'", "key")
    assert select_failure(rows, _QUESTION, []) == (4,)


def test_a_second_definition_of_the_raiser_is_ambiguous() -> None:
    rows = _pool()
    rows.append(_unit("validate", 55, "def validate(address):\n    return address\n"))
    assert select_failure(rows, _QUESTION, []) == ()

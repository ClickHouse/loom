"""An exception class can lead to the validation rule and its inputs."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.failure_source import select_failure
from server.code.app.search.function_question import group_subject
from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.extract.chunker import chunk_file, continuation_prefix
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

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


def _helpers(rows: list[CodeUnit], query: str, hidden: list[CodeUnit]) -> tuple[int, ...]:
    evidence = select_failure(rows, query, hidden)
    return evidence.helpers if evidence else ()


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
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


def test_checks_the_receiver_before_following_a_bound_setter() -> None:
    rows = _pool()
    rows[3].body = """def populate(item):
    put = assign.__get__(item)
    put('zone', region(item.code))
"""
    rows[3].end_line += 1
    rows.append(_unit("", 8, "assign = object.__setattr__\n", kind="other"))
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows[3].body = rows[3].body.replace("__get__(item)", "__get__(other)")
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_a_conversion_can_supply_the_checked_value_directly() -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("populate(address)", "address.zone = region(address.code)")
    assert _helpers(rows, _QUESTION, []) == (4, 2)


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
    assert _helpers(_pool(), query, []) == ()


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
    assert _helpers(rows, _QUESTION, []) == ()


def test_a_competing_raiser_or_class_keeps_the_order() -> None:
    rows = _pool()
    other = _unit("inspect", 55, _RAISE.replace("validate", "inspect"))
    assert _helpers([*rows, other], _QUESTION, []) == ()
    other = _unit(
        "UnknownPostalCodeError",
        60,
        rows[1].body.replace("PostalCodeError", "UnknownPostalCodeError"),
        kind="class_skeleton",
    )
    assert _helpers([*rows, other], _QUESTION, []) == ()


@pytest.mark.parametrize(
    "branch",
    [
        "if is_short(address.code): raise PostalCodeError(address.code)",
        "if address.code.is_short(): raise PostalCodeError(address.code)",
        "if len(address.code) < 3: raise PostalCodeError('short postal code')",
        "if len(address.code) >= 3: address.code = address.code.strip()\n"
        "    else: raise PostalCodeError('short postal code')",
    ],
)
def test_a_second_check_in_the_same_function_can_match_the_question(branch: str) -> None:
    rows = _pool()
    source = _RAISE.replace("    if address.zone", f"    {branch}\n    if address.zone")
    rows[4] = _unit("validate", 30, source)
    assert _helpers(rows, _QUESTION, []) == ()
    rows[4].body = source.replace("short", "obsolete")
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


def test_a_check_can_reject_a_value_in_the_else_branch() -> None:
    rows = _pool()
    source = _RAISE.replace(
        "if not valid(address.zone):", "if valid(address.zone): return\n    else:"
    )
    rows[4] = _unit("validate", 30, source)
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


def test_a_qualified_raise_can_compete_with_the_imported_exception() -> None:
    rows = _pool()
    rows[1] = _unit(
        "PostalCodeError", 1, rows[1].body, kind="class_skeleton", path="parcel/errors.py"
    )
    rows.append(
        _unit(
            "", 1, "from . import errors\nfrom .errors import PostalCodeError\n", kind="file_header"
        )
    )
    rows[0] = _unit(
        "route",
        50,
        "def route(address):\n"
        "    if is_short(address.code): raise errors.PostalCodeError(address.code)\n"
        "    return validate(address)\n",
    )
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize(
    "body",
    [
        "    return 42\n",
        "    return 42\n    validate(address)\n",
        "    return str(address.code)\n",
        "    return unrelated(address)\n",
        "    def unused(): return validate(address)\n    return unrelated(address)\n",
        "    validate = unrelated\n    return validate(address)\n",
        "    return foreign.validate(address)\n",
        "    raise ValueError('no route')\n",
        "    raise RouteError('no route')\n",
        "    try: return validate(address)\n    except PostalCodeError: return None\n",
        "    try: return validate(address)\n    except PostalCodeError: raise ValueError\n",
        "    try: return validate(address)\n    except errors.PostalCodeError: return None\n",
        "    try: return validate(address)\n    except (KeyError, ValueError): raise LookupError\n",
        "    try: return validate(address)\n    except Exception: return None\n",
        "    try: return validate(address)\n    except BaseException: return None\n",
        "    try: return validate(address)\n    except: return None\n",
        "    try: return validate(address)\n    finally: return None\n",
        "    try: return validate(address)\n    finally: raise RuntimeError\n",
        "    with contextlib.suppress(PostalCodeError): return validate(address)\n",
        "    with suppress(ValueError): return validate(address)\n",
    ],
)
def test_the_public_function_can_rule_out_a_failure(body: str) -> None:
    rows = _pool()
    rows[0] = _unit("route", 1, "def route(address):\n" + body)
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize(
    ("base", "handler"), [("KeyError", "LookupError"), ("AddressError", "ValueError")]
)
def test_a_handler_can_catch_an_ancestor_of_the_declared_base(base: str, handler: str) -> None:
    rows = _pool()
    rows[1].body = rows[1].body.replace("ValueError", base)
    rows.append(
        _unit("AddressError", 3, "class AddressError(ValueError): pass\n", kind="class_skeleton")
    )
    rows[0] = _unit(
        "route",
        40,
        f"def route(address):\n    try: return validate(address)\n    except {handler}: return None\n",
    )
    assert _helpers(rows, _QUESTION, []) == ()
    rows[0].body = rows[0].body.replace(handler, "TypeError")
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


def test_a_method_can_also_raise_the_error() -> None:
    rows = _pool()
    rows[0] = _unit("route", 1, "def route(address):\n    return Router().dispatch(address)\n")
    rows.append(
        _unit(
            "Router::dispatch",
            46,
            "    def dispatch(self, address):\n        raise PostalCodeError('missing')\n",
        )
    )
    assert _helpers(rows, _QUESTION, []) == ()
    rows[-1] = _unit(
        "Router::dispatch",
        46,
        '    def dispatch(self, address):\n        """May raise PostalCodeError."""\n'
        "        return validate(address)\n",
    )
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    replacement = _unit("", 55, "Router = other.Router\n", kind="other")
    assert _helpers([*rows, replacement], _QUESTION, []) == ()
    rows[0].body = rows[0].body.replace("route(address)", "route(address, Router)")
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("call", ["Router(address)", "Router().dispatch(address)"])
def test_a_local_class_takes_precedence_over_a_sibling_class(call: str) -> None:
    rows = _pool()
    path = "parcel/api.py"
    rows[0] = _unit("route", 10, f"def route(address):\n    return {call}\n", path=path)
    method = "dispatch" if ".dispatch" in call else "__init__"
    rows.append(
        _unit(f"Router::{method}", 45, f"    def {method}(self, item):\n        validate(item)\n")
    )
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    local = _unit(
        "Router", 5, "class Router(NamedTuple):\n    code: str\n", path=path, kind="class_skeleton"
    )
    assert _helpers([*rows, local], _QUESTION, []) == ()
    assert _helpers(rows, _QUESTION, [local]) == ()


@pytest.mark.parametrize("handled", ["PostalCodeError", "ValueError"])
def test_a_handler_can_import_the_error_or_its_parent_under_an_alias(handled: str) -> None:
    rows = _pool()
    path = "parcel/api.py"
    rows[0] = _unit(
        "route",
        10,
        "def route(address):\n    try:\n        return validate(address)\n"
        "    except BadCode:\n        return None\n",
        path=path,
    )
    module = ".rules" if handled == "PostalCodeError" else "builtins"
    header = _unit(
        "",
        1,
        f"from .rules import validate\nfrom {module} import {handled} as BadCode\n",
        kind="file_header",
        path=path,
    )
    assert _helpers([*rows, header], _QUESTION, []) == ()
    assert _helpers(rows, _QUESTION, [header]) == ()
    header.body = header.body.replace(handled, "KeyError")
    assert _helpers([*rows, header], _QUESTION, []) == (4, 3, 2)


@pytest.mark.parametrize(
    ("imports", "action"),
    [
        (
            "from .rules import PostalCodeError as BadCode",
            "if len(address.code) < 3: raise BadCode('short postal code')\n"
            "    return validate(address)",
        ),
        (
            "from contextlib import suppress as ignore",
            "with ignore(ValueError): return validate(address)",
        ),
        (
            "Invalid = (ValueError, LookupError)",
            "try: return validate(address)\n    except Invalid: return None",
        ),
        (
            "from .rules import PostalCodeError as P\nInvalid = (P, LookupError)",
            "try: return validate(address)\n    except Invalid: return None",
        ),
    ],
)
def test_a_caller_can_raise_or_suppress_a_failure_under_another_name(
    imports: str, action: str
) -> None:
    rows = _pool()
    path = "parcel/api.py"
    rows[0] = _unit("route", 10, f"def route(address):\n    {action}\n", path=path)
    rows.append(
        _unit("", 1, f"from .rules import validate\n{imports}\n", kind="file_header", path=path)
    )
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("alias", ["import", "assignment", "local", "split"])
async def test_a_sibling_can_reject_the_input_using_an_alias_before_validation(alias: str) -> None:
    public, error, convert, writer, rule = _pool()
    path = "parcel/api.py"
    public = _unit(
        "route",
        10,
        "def route(address):\n    check(address)\n    return validate(address)\n",
        path=path,
    )
    source = "from .rules import PostalCodeError as BadCode\n"
    header = "from .rules import validate\n"
    body = "def check(item):\n"
    if alias == "local":
        body += f"    {source}"
    elif alias == "assignment":
        header += "from .rules import PostalCodeError\nBadCode = PostalCodeError\n"
    else:
        header += source
    body += "    if len(item.code) < 3:\n        raise BadCode('short postal code')\n"
    imports = _unit("", 1, header, path=path, kind="file_header")
    check = _unit("check", 20, body, path=path)
    hidden = []
    if alias == "split":
        check = _unit("check", 20, body.split("        raise")[0], path=path)
        tail = _unit("check", 22, "        raise BadCode('short postal code')\n", path=path)
        tail.body = continuation_prefix("#") + "def check(item):\n" + tail.body
        hidden.append(tail)
    rows = [public, error, check, writer, convert, rule, imports]
    assert await place_related(_state(), rows, _QUESTION, hidden) is rows
    imports.body = imports.body.replace("PostalCodeError", "LookupError")
    check.body = check.body.replace("PostalCodeError", "LookupError")
    assert _helpers(rows, _QUESTION, hidden) == (5, 3, 4)


@pytest.mark.parametrize("reverse", [True, False])
def test_a_handler_can_use_a_tuple_from_a_separately_ranked_import(reverse: bool) -> None:
    rows = _pool()
    path = "parcel/api.py"
    rows[0] = _unit(
        "route",
        20,
        "def route(address):\n    try: return validate(address)\n    except Invalid: return None\n",
        path=path,
    )
    header = _unit(
        "",
        1,
        "from .rules import validate\nfrom .rules import PostalCodeError as P\n",
        kind="file_header",
        path=path,
    )
    aliases = _unit(
        "", 6, "Invalid = (P, LookupError)\nIGNORED = (P, KeyError)\n", kind="other", path=path
    )
    snippets = [aliases, header] if reverse else [header, aliases]
    assert _helpers([*rows, *snippets], _QUESTION, []) == ()
    assert _helpers(rows, _QUESTION, snippets) == ()
    aliases.body = "Invalid = (BadCode, LookupError)\nIGNORED = (P, KeyError)\n"
    assert _helpers([*rows, *snippets], _QUESTION, []) == (4, 3, 2)
    middle = _unit("", 4, "BadCode = P\n", kind="other", path=path)
    assert _helpers([*rows, *snippets], _QUESTION, [middle]) == ()


def test_a_caller_may_catch_an_ancestor_of_an_imported_exception() -> None:
    rows = _pool()
    rows[0] = _unit(
        "route",
        44,
        "def route(address):\n    try: return validate(address)\n    except ValueError: return None\n",
    )
    rows[1].body = rows[1].body.replace("ValueError", "AddressError")
    rows.append(_unit("", 1, "from .base import AddressError\n", kind="file_header"))
    assert _helpers(rows, _QUESTION, []) == ()
    rows.append(
        _unit(
            "AddressError",
            1,
            "class AddressError(ValueError): pass\n",
            path="parcel/base.py",
            kind="class_skeleton",
        )
    )
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("target", [0, 4])
def test_calling_a_generator_does_not_execute_its_body(target: int) -> None:
    rows = _pool()
    rows[0] = _unit("route", 1, 'def route(address):\n    validate(address)\n    return "ok"\n')
    rows[target].body += "    yield address\n"
    rows[target].end_line += 1
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize(
    ("body", "immediate"),
    [
        ("return (validate(a) for a in addresses)", False),
        ("checks = (validate(a) for a in addresses)\n    return bool(checks)", False),
        ("return (a for a in addresses if bool(validate(a)))", False),
        ("return (k for a in addresses for k in validate(a))", False),
        ("return (a for a in validate(addresses))", True),
        ("type Checks = validate(addresses)\n    return Checks", False),
        ("code: Annotated[str, validate(addresses)] = addresses[0].code\n    return code", False),
        ("code: str = validate(addresses)\n    return code", True),
        ("return [validate(a) for a in addresses]", True),
        ("checks = (str(a) for a in addresses)\n    return validate(addresses[0])", True),
    ],
)
def test_only_eager_calls_can_connect_a_validator_to_an_entry(body: str, immediate: bool) -> None:
    rows = _pool()
    rows[0] = _unit("route", 1, f"def route(addresses):\n    {body}\n")
    assert _helpers(rows, _QUESTION, []) == ((4, 3, 2) if immediate else ())


def test_follow_returned_wrappers_through_a_constructor() -> None:
    rows = _pool()
    rows[0] = _unit(
        "route",
        10,
        "def route(address):\n"
        "    def build(item): return make(item)\n"
        "    def wrap(): return build(address)\n"
        "    return wrap\n",
        path="parcel/api.py",
    )
    rows.extend(
        [
            _unit(
                "make",
                50,
                "def make(item):\n"
                "    def construct(): return Router(item)\n"
                "    return construct()\n",
            ),
            _unit(
                "Router::__init__",
                60,
                "    def __init__(self, item):\n        validate(item)\n",
            ),
        ]
    )
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows.append(_unit("", 1, "from .rules import make\n", kind="file_header", path="parcel/api.py"))
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows[-1].body = "from .other import make\n"
    assert _helpers(rows, _QUESTION, []) == ()
    rows.pop()
    rows[5].body = rows[5].body.replace("return construct()", "return item")
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize(
    "body",
    [
        "def check(item): return check(item)\n",
        "def check(item, validate=None): return validate(item)\n",
        "def check(item):\n    try: return validate(item)\n    except ValueError: return None\n",
    ],
)
def test_an_intermediate_call_must_lead_to_the_exception(body: str) -> None:
    rows = _pool()
    rows[0].body = rows[0].body.replace("validate", "check")
    rows.append(_unit("check", 50, body))
    assert _helpers(rows, _QUESTION, []) == ()


def test_ambiguous_delegates_cannot_connect_the_public_call_to_a_raise() -> None:
    rows = _pool()
    rows[0].body = rows[0].body.replace("validate", "check")
    rows.append(_unit("check", 50, "def check(item): return validate(item)\n"))
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows.append(_unit("check", 10, "def check(item): return item\n", path="parcel/other.py"))
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("action", ["return", "raise ValueError", "break", "continue"])
def test_a_guard_can_exit_before_the_check_that_names_the_input(action: str) -> None:
    rows = _pool()
    rows[4] = _unit(
        "validate",
        30,
        "def validate(addresses):\n"
        "    for item in addresses:\n"
        "        if item.zone is None:\n"
        f"            {action}\n"
        "        if not valid(item.zone):\n"
        "            raise PostalCodeError(item.zone)\n",
    )
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[4].body = rows[4].body.replace("PostalCodeError(item.zone)", "PostalCodeError()")
    assert _helpers(rows, _QUESTION, []) == ()


def test_a_public_validator_can_catch_its_own_error() -> None:
    rows = _pool()[:-1]
    rows[0] = _unit(
        "route",
        30,
        "def route(addresses):\n"
        "    try:\n"
        "        for item in addresses:\n"
        "            if not valid(item.zone):\n"
        "                raise PostalCodeError(item.zone)\n"
        "    except ValueError: return None\n",
    )
    assert _helpers(rows, _QUESTION, []) == ()
    rows[0].body = rows[0].body.replace("return None", "raise")
    assert _helpers(rows, _QUESTION, []) == (0,)


@pytest.mark.parametrize(
    "handler",
    [
        "except PostalCodeError: raise",
        "except ValueError: raise",
        "except Exception: raise",
        "except Exception as exc: raise exc",
        "except KeyError: return None",
        "finally: cleanup()",
    ],
)
def test_a_handler_can_pass_the_error_to_the_caller(handler: str) -> None:
    rows = _pool()
    rows[0] = _unit(
        "route",
        1,
        f"def route(address):\n    try: return validate(address)\n    {handler}\n",
    )
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


def test_a_conversion_can_wrap_the_validation_call() -> None:
    rows = _pool()
    rows[0].body = "def route(address):\n    return str(validate(address))\n"
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


@pytest.mark.parametrize(
    ("source", "helpers"),
    [
        ("from elsewhere import PostalCodeError", ()),
        ("route = replacement", ()),
        ("validate = replacement", ()),
        ("populate = replacement", (4,)),
        ("region = lambda value: 'fixed'", (4, 3)),
        ("registered = [route, validate, populate, region]", (4, 3, 2)),
    ],
)
def test_a_module_binding_can_replace_a_definition(source: str, helpers: tuple[int, ...]) -> None:
    rows = _pool()
    rows.append(_unit("", 50, source + "\n", kind="other"))
    assert _helpers(rows, _QUESTION, []) == helpers


def test_an_explicit_export_can_point_to_a_different_module() -> None:
    rows = _pool()
    rows.append(
        _unit("", 1, "from .wire import route\n", kind="file_header", path="parcel/__init__.py")
    )
    assert _helpers(rows, _QUESTION, []) == ()
    rows[-1].body = "from .rules import route\n"
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


@pytest.mark.parametrize(
    "prefix",
    ["from .wire import route\nfrom .shared import (\n", "from .wire import (\n    route,\n"],
)
def test_a_split_import_can_hide_a_conflicting_export(prefix: str) -> None:
    path = "parcel/__init__.py"
    source = prefix + "    Address,\n    DefaultShippingAddress,\n    Field,\n)\n"
    pieces = chunk_file(parse_python(path, source.encode()))
    rows = _pool()
    rows.extend(_unit("", c.start_line, c.content, kind=c.kind, path=path) for c in pieces)
    assert _helpers(rows, _QUESTION, []) == ()


def test_a_nested_api_must_agree_with_the_named_packages_export() -> None:
    rows = [
        _unit(
            u.symbol.split("::")[-1],
            u.start_line,
            u.body,
            kind=u.kind,
            path="parcel/shipping/rules.py",
        )
        for u in _pool()
    ]
    rows.append(
        _unit("", 1, "from .wire import route\n", kind="file_header", path="parcel/__init__.py")
    )
    assert _helpers(rows, _QUESTION, []) == ()
    rows[-1].body = "from .shipping.rules import route\n"
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)


@pytest.mark.parametrize(
    "test",
    [
        "any(valid(address.zone) for address in others)",
        "(address := backup()) and valid(address.zone)",
    ],
)
def test_the_condition_must_check_the_same_receiver(test: str) -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("valid(address.zone)", test)
    assert _helpers(rows, _QUESTION, []) == ()


def test_an_unreachable_raise_cannot_supply_the_failure() -> None:
    rows = _pool()
    rows[4] = _unit("validate", 30, _RAISE.replace("raise ", "return\n        raise "))
    assert _helpers(rows, _QUESTION, []) == ()


def test_a_later_piece_can_shadow_the_exception_but_cannot_supply_the_raise() -> None:
    rows = _pool()
    header = continuation_prefix("#") + "def validate(address):\n"
    tail = _unit("validate", 35, "    return address\n")
    tail.body = header + tail.body
    assert _helpers(rows, _QUESTION, [tail]) == (4, 3, 2)
    tail.body = header + "    PostalCodeError = CustomError\n"
    assert _helpers(rows, _QUESTION, [tail]) == ()
    tail.body = header + "    return address\n"
    tail.start_line = tail.end_line = 36
    assert _helpers(rows, _QUESTION, [tail]) == ()
    tail.start_line = tail.end_line = 35
    tail.body = "def validate(address): pass\n"
    assert _helpers(rows, _QUESTION, [tail]) == ()
    rows[4].body = _RAISE.partition("    if not")[0]
    rows[4].end_line -= 2
    tail.body = header + "    if not valid(address.zone):\n        raise PostalCodeError\n"
    tail.start_line, tail.end_line = 33, 34
    assert _helpers(rows, _QUESTION, [tail]) == ()


def test_an_inner_function_cannot_supply_the_validation_rule() -> None:
    lines = _RAISE.replace("validate", "inner").splitlines(keepends=True)
    rows = _pool()
    rows[4] = _unit("validate", 30, "def validate():\n" + "".join("    " + s for s in lines))
    assert _helpers(rows, _QUESTION, []) == ()


def test_a_sibling_error_type_needs_an_explicit_import() -> None:
    rows = _pool()
    rows[1] = _unit(
        "PostalCodeError", 1, rows[1].body, kind="class_skeleton", path="parcel/errors.py"
    )
    assert _helpers(rows, _QUESTION, []) == ()
    source = "    Address,\n)\nfrom .errors import (\n    PostalCodeError,\n)\n"
    rows.append(_unit("", 4, source, kind="other"))
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows[-1].body = source.replace(".errors", ".foreign")
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("discarded", [True, False])
@pytest.mark.parametrize("path", ["parcel/__init__.py", "parcel/rules.py"])
def test_wildcard_after_an_export_can_replace_the_public_call(path: str, discarded: bool) -> None:
    rows = _pool()
    hidden: list[CodeUnit] = []
    rows.append(
        _unit("", 1, "from .rules import route\n", kind="file_header", path="parcel/__init__.py")
    )
    patch = _unit("", 44, "from .other import *\n", kind="other", path=path)
    (hidden if discarded else rows).append(patch)
    assert _helpers(rows, _QUESTION, hidden) == ()
    patch.body = "# from .other import *\n"
    assert _helpers(rows, _QUESTION, hidden) == (4, 3, 2)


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
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_unrelated_or_shadowed_calls_do_not_supply_the_rejected_value() -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("validate(address)", "validate(address, populate)")
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[4].body = _RAISE
    rows[3].body = _WRITE.replace("item.zone", "item.city")
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[3].body = _WRITE.replace("region(item.code)", "other.region(item.code)")
    assert _helpers(rows, _QUESTION, []) == (4, 3)
    rows[3].body = _WRITE
    rows[2].body = _CONVERT.replace("code[:2]", "'fixed'")
    assert _helpers(rows, _QUESTION, []) == (4, 3)


def test_a_recursive_call_cannot_select_the_same_row_twice() -> None:
    rows = _pool()
    rows[4] = _unit("validate", 30, _RAISE + "    return address\n")
    rows[3].body = _WRITE.replace("region(item.code)", "validate(item.code)")
    assert _helpers(rows, _QUESTION, []) == (4, 3)


def test_a_second_raise_in_a_continuation_competes_with_a_visible_one() -> None:
    rows = _pool()
    rows.append(_unit("inspect", 50, "def inspect(item):\n    process(item)\n"))
    tail = _unit("inspect", 52, "    raise PostalCodeError\n")
    tail.body = continuation_prefix("#") + "def inspect(item):\n" + tail.body
    assert _helpers(rows, _QUESTION, [tail]) == ()


def test_a_later_public_piece_needs_the_matching_declaration() -> None:
    rows = _pool()
    head = _unit("route", 1, "def route(address):\n")
    rows[0] = _unit("route", 2, "    return validate(address)\n")
    rows[0].body = continuation_prefix("#") + "def route(address):\n" + rows[0].body
    assert _helpers(rows, _QUESTION, [head]) == (4, 3, 2)
    rows[0].body = rows[0].body.replace("def route", "def dispatch")
    assert _helpers(rows, _QUESTION, [head]) == ()


def test_a_missing_or_oversized_span_cannot_supply_a_helper() -> None:
    rows = _pool()
    rows[3].end_line += 1
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[3].end_line -= 1
    rows[3].body = "x" * 20000 + "\n" + _WRITE
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_a_checked_argument_can_explain_the_failure_without_a_default() -> None:
    rows = _pool()
    rows[4] = _unit(
        "validate",
        30,
        "def validate(address):\n    if not valid(address.zone):\n        raise PostalCodeError(address.zone)\n",
    )
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[4].body = rows[4].body.replace("PostalCodeError(address.zone)", "PostalCodeError()")
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("exit_stmt", ["return fallback_route(address)", "raise MissingZoneError"])
def test_an_exit_on_a_missing_field_does_not_supply_a_default(exit_stmt: str) -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("populate(address)", exit_stmt).replace(
        "PostalCodeError(address.zone)", "PostalCodeError()"
    )
    assert _helpers(rows, _QUESTION, []) == ()


@pytest.mark.parametrize("logged", [False, True])
def test_a_helper_must_supply_the_field_unless_the_raise_names_it(logged: bool) -> None:
    rows = _pool()
    rows[4].body = _RAISE.replace("populate(address)", "log(address)")
    if logged:
        rows.append(_unit("log", 50, "def log(item): print(item.zone)\n"))
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[4].body = rows[4].body.replace("PostalCodeError(address.zone)", "PostalCodeError()")
    assert _helpers(rows, _QUESTION, []) == ()
    rows[4].body = rows[4].body.replace("log(address)", "address.zone = 'unknown'")
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_a_constant_attribute_name_can_identify_a_default_writer() -> None:
    rows = _pool()
    rows[3].body = "def populate(item):\n    setattr(item, 'zone', region(item.code))\n"
    assert _helpers(rows, _QUESTION, []) == (4, 3, 2)
    rows[3].body = rows[3].body.replace("'zone'", "key")
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_a_module_can_replace_the_builtin_setter() -> None:
    rows = _pool()
    rows[3].body = "def populate(item):\n    setattr(item, 'zone', region(item.code))\n"
    rows.append(_unit("", 8, "setattr = custom\n", kind="other"))
    assert _helpers(rows, _QUESTION, []) == (4,)
    rows[-1] = _unit("setattr", 8, "def setattr(*args): pass\n")
    assert _helpers(rows, _QUESTION, []) == (4,)


@pytest.mark.parametrize(
    "overwrite",
    ["item.zone = item.city = 'fixed'", "object.__setattr__(item, 'zone', 'fixed')"],
)
def test_a_second_write_can_replace_the_converted_value(overwrite: str) -> None:
    rows = _pool()
    rows[3] = _unit("populate", 20, _WRITE + f"    {overwrite}\n")
    assert _helpers(rows, _QUESTION, []) == (4,)


def test_a_second_definition_of_the_raiser_is_ambiguous() -> None:
    rows = _pool()
    rows.append(_unit("validate", 55, "def validate(address):\n    return address\n"))
    assert _helpers(rows, _QUESTION, []) == ()


def _state() -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={},
        model="m",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )


@pytest.mark.parametrize("entry", [1, 2, 3, 4])
async def test_the_validator_follows_the_named_entry_point(entry: int) -> None:
    public, error, convert, writer, rule = _pool()
    others = [_unit(f"other{i}", i, f"def other{i}(): pass\n") for i in range(45, 48)]
    rows = [error, *others, convert, writer, rule]
    rows.insert(entry, public)
    expected = [error, public, rule, writer, convert]
    state = _state()
    order = await place_related(state, rows, _QUESTION, [])
    assert order == [*expected, *others]
    assert state.body_group == (rule.unit_id, writer.unit_id, convert.unit_id)
    assert state.supporting_ids == (public.unit_id,)


async def test_larger_helper_cards_cannot_displace_an_affordable_public_name() -> None:
    public, error, convert, writer, rule = _pool()
    rule.description = "Validate the zone against a postal code or supply the default. " * 4
    others = [_unit(f"other{i}", i, f"def other{i}(): pass\n") for i in range(45, 48)]
    rows = [error, *others, public, convert, writer, rule]
    for i, row in enumerate(rows):
        row.score = 1 - i * 0.05
    _, cap = budget_units(rows[:5], 0, bodies="none")
    assert len(budget_units([error, rule, writer, convert, public], cap)[0]) < 5
    state = _state()
    order = await place_related(state, rows, _QUESTION, [])
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUESTION,
    )
    assert public.unit_id in {u.unit_id for u in state.result.units}


async def test_a_complete_raise_split_across_two_results_keeps_its_helpers_on_page_one() -> None:
    rows = _pool()
    rows.insert(2, _unit("other", 25, "def other():\n    pass\n"))
    tail = _unit("validate", 35, "    return address.zone\n")
    tail.body = continuation_prefix("#") + "def validate(address):\n" + tail.body
    state = _state()
    result = await place_related(state, rows, _QUESTION, [tail])
    assert result == [rows[i] for i in (0, 5, 4, 3, 1, 2)]
    assert state.body_group == tuple(rows[i].unit_id for i in (5, 4, 3))


async def test_a_direct_question_reserves_the_validator_and_its_inputs() -> None:
    query = (
        "Which exception does parcel.route raise for a short postal code and no zone, "
        "and how is the zone derived?"
    )
    state = _state()
    order = await place_related(state, _pool(), query, [])
    cap = sum(map(estimate_unit_tokens, order))
    assert budget_units(order, cap)[0][1].elided
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert state.result.units == order


async def test_a_package_name_can_also_be_a_function_in_the_results() -> None:
    rows = _pool()
    rows[0] = _unit("define", 1, "def define(address):\n    return validate(address)\n")
    rows[:2] = [
        _unit("lookup", 40, "def lookup():\n    pass\n"),
        _unit("parcel", 43, "def parcel():\n    pass\n"),
        rows[1],
        _unit("other", 46, "def other():\n    pass\n"),
        rows[0],
    ]
    query = (
        "I use parcel.define with a short postal code and no zone. "
        "What zone does parcel use and which exception will I get?"
    )
    state = _state()
    result = await place_related(state, rows, query, [])
    assert result[:5] == [rows[i] for i in (0, 4, 7, 6, 5)]
    assert state.body_group == tuple(rows[i].unit_id for i in (7, 6, 5))
    assert state.supporting_ids == (rows[4].unit_id,)
    ids = state.body_group + state.supporting_ids
    assert group_subject(query, result[:5], ids)
    assert not group_subject(query + " Which file defines it?", result[:5], ids)
    for other in ("parcel()", "the `parcel` function"):
        assert (
            await place_related(_state(), rows, query.replace("parcel use", f"{other} use"), [])
            is rows
        )

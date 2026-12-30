"""A wrapper and the method selected by its forwarded default must explain both questions."""

from __future__ import annotations

import ast
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from loom import file_forwarded_defaults, file_local_calls

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check
from tests.unit.test_sdk_file_local_calls import _catalog as _omitted

_SOURCE = """from .parcel import Parcel

def ship_by_manifest(order, *, verify=True) -> Parcel:
    return ship_order(order, verify=verify)

def ship_order(order, verify=False) -> Parcel:
    parcel = Parcel(order)
    if verify:
        parcel.inspect(order, check_labels=True, limit=order.limit)
    return parcel
"""
_PLAIN_RECEIVER = """class Container:
    def inspect(self, item, weight):
        pass

class Parcel:
    def inspect(self, order, check_labels=False, limit=None):
        if order.ready:
            self.validate(order, limit, check_labels)

    def validate(self, order, limit, check_labels):
        if not check_labels or limit is None:
            return
        if len(order.labels) > 1:
            raise ValueError()
"""
_INIT = "    def __init__(self, order): pass"
_RECEIVER = _PLAIN_RECEIVER.replace("class Parcel:", f"class Parcel:\n{_INIT}\n")
_REPORT = (
    "A shipment accepts a label via a manifest but returns the entire order directly. "
    "Which default controls this behavior? Why do several labels fail?"
)
_PAIR = ("shop/dispatch.py", "shop/parcel.py")


def _verify(
    source: str = _SOURCE,
    receiver: str = _RECEIVER,
    query: str = _REPORT,
    expected: tuple[str, ...] = (),
    **extra: str,
) -> None:
    files = {_PAIR[0]: source, _PAIR[1]: receiver, **extra}
    _check(files, query, expected, links=())


def test_a_default_can_control_a_check_on_another_object() -> None:
    _verify(expected=_PAIR)


def test_a_negated_guard_can_enable_the_wrapper_behavior() -> None:
    source = _SOURCE.replace("verify=True", "skip=False").replace("verify=False", "skip=True")
    source = source.replace("verify=verify", "skip=skip").replace("if verify:", "if not skip:")
    _verify(source=source, expected=_PAIR)


def test_a_factory_can_return_a_type_exported_by_its_package() -> None:
    source = "from .globals import shop\n" + _SOURCE.replace(".parcel", ".models").replace(
        "= Parcel(", "= shop.parcel_class("
    )
    files = {
        _PAIR[0]: source,
        "shop/models/parcel.py": _RECEIVER,
        "shop/models/__init__.py": "from .parcel import Parcel\n",
        "shop/config.py": "from .models import Parcel\nclass Shop:\n    parcel_class = Parcel\n",
    }
    _check(files, _REPORT, (_PAIR[0], "shop/models/parcel.py"), links=())


@pytest.mark.parametrize(
    "before, after",
    [
        ("verify=True", "verify=False"),
        ("verify=True", "verify=1"),
        ("verify=verify", "verify=True"),
        ("verify=verify", "verify=not verify"),
        ("verify=verify", "**options"),
        ("verify=verify", "verify=verify, extra=42"),
        ("return ship_order", "verify = True\n    return ship_order"),
        ("return ship_order", "ship_order = callback\n    return ship_order"),
        ("return ship_order", "return None\n    return ship_order"),
        ("if verify:", "if not verify:"),
        ("if verify:", "if verify: raise ValueError()\n    if verify:"),
        (
            "if verify:",
            "parcel.inspect(order, check_labels=True, limit=order.limit)\n    if verify:",
        ),
        ("return ship_order", "if verify: raise ValueError()\n    return ship_order"),
        ("if verify:", "if debug:"),
        ("if verify:", "if verify and debug:"),
        ("if verify:", "parcel = other\n    if verify:"),
        ("parcel.inspect", "other.inspect"),
        ("limit=order.limit", "size=order.limit"),
        ("check_labels=True", "check_labels=False"),
        ("return parcel", "return other"),
        ("Parcel(order)", "Container(order)"),
        ("from .parcel", "from .external"),
        ("def ship_order", "@decorate\ndef ship_order"),
    ],
)
def test_reject_uncertain_forwarding_and_dispatch(before: str, after: str) -> None:
    _verify(source=_SOURCE.replace(before, after))


@pytest.mark.parametrize(
    "before, after",
    [
        ("item, weight", "order, check_labels, limit"),
        ("self.validate(order", "another.validate(order"),
        ("self.validate(order, limit, check_labels)", "self.validate(order, limit, False)"),
        ("self.validate(order, limit, check_labels)", "self.validate(order, check_labels, limit)"),
        ("len(order.labels)", "len(order.items)"),
        ("len(order.labels)", "len(other.labels)"),
        ("len(order.labels)", "len(order.labels) and len(order.items)"),
        ("> 1", "> 2"),
        ("raise ValueError()", "return True"),
        ("if len", "return\n        if len"),
        ("if len", "len = size\n        if len"),
        ("def inspect", "@override\n    def inspect"),
        ("def validate", "@override\n    def validate"),
        ("if order.ready:", "if False:"),
    ],
)
def test_verify_the_matching_signature_and_rejection(before: str, after: str) -> None:
    _verify(receiver=_RECEIVER.replace(before, after))


@pytest.mark.parametrize(
    "before, after",
    [
        ("manifest", "depot"),
        ("label via", "sticker via"),
        ("entire order", "entire bag"),
        ("several labels", "several stamps"),
        ("several labels", "one label"),
        ("several labels", "empty labels"),
        ("fail?", "work?"),
        ("via a manifest", "via ExternalService"),
        ("Which default", "Under tests, which default"),
        ("Which default", "Which other default"),
        ("Which default", "Which policy"),
        ("accepts", "never accepts"),
        ("returns the entire order", "accepts the label on the order"),
        ("several labels", "several ſeparate labels"),
        ("several labels", "several unrelated labels in tests"),
    ],
)
def test_the_observation_and_both_requests_must_match(before: str, after: str) -> None:
    _verify(query=_REPORT.replace(before, after))


def test_a_duplicate_type_or_function_is_ambiguous() -> None:
    for source in ("def ship_order(): pass", "class Parcel: pass", _SOURCE):
        _verify(**{"shop/competing.py": source + "\n"})


def test_an_empty_collection_needs_a_different_predicate() -> None:
    source = (
        _SOURCE.replace("ship_by_manifest", "save_via_queue")
        .replace("ship_order", "save_record")
        .replace("labels", "tags")
    )
    receiver = _RECEIVER.replace("labels", "tags").replace("> 1", "== 0")
    query = (
        "A writer supports a tag through a queue but saves the whole record directly. "
        "What default setting accounts for this? Why are empty tags rejected?"
    )
    _verify(source, receiver, query, _PAIR)
    _verify(source, receiver, query.replace("empty", "multiple"))


def test_a_parameter_can_be_updated_after_the_decision() -> None:
    receiver = _RECEIVER + "        limit = recalculate(order)\n"
    _verify(receiver=receiver, expected=_PAIR)
    receiver = _RECEIVER.replace("if len", "limit = recalculate(order)\n        if len")
    _verify(receiver=receiver)


def test_another_changed_default_is_ambiguous() -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, clean=False")
        .replace("verify=False", "verify=False, clean=True")
        .replace("verify=verify", "verify=verify, clean=clean")
    )
    _verify(source=source)


@pytest.mark.parametrize(
    "before, after",
    [
        ("order.ready", "other.ready"),
        ("if not check_labels", "if check_labels"),
        ("not check_labels", "ignore"),
        ("if len", "if True or len"),
        ("labels) > 1:", "labels) > 1 or True:"),
        ("raise ValueError()", "raise ValueError()\n        yield order"),
        ("item, weight", "*args, **kwargs"),
        ("item, weight", "order, **kwargs"),
        ("limit=None", "limit=None, *, required"),
    ],
)
def test_an_incompatible_receiver_cannot_explain_the_check(before: str, after: str) -> None:
    _verify(receiver=_RECEIVER.replace(before, after))


def test_a_patch_in_a_sibling_can_replace_the_method() -> None:
    _verify(**{"shop/patch.py": "from .parcel import Parcel\nParcel.inspect = replacement\n"})


def test_query_limits_apply_to_cold_and_warm_lookups() -> None:
    files = dict(zip(_PAIR, (_SOURCE, _RECEIVER), strict=True))
    catalog = _catalog(files, links=())
    full = _REPORT.replace("shipment", "x" * (256 - len(_REPORT) + len("shipment")))
    long = full.replace("A ", "A x", 1)
    assert len(full) == 256
    reader = Mock(return_value=files)
    deferred = catalog.defer_sources(reader, expected_commit=_REV)
    eager = catalog.with_sources(files, expected_commit=_REV)
    assert deferred and eager
    assert not catalog.source_paths_for(long, expected_commit=_REV)
    assert not deferred.shortlist(long, expected_commit=_REV)
    reader.assert_not_called()
    for index in eager, deferred:
        assert index.shortlist(full, expected_commit=_REV) == _PAIR
        assert not index.shortlist(long, expected_commit=_REV)
    reader.assert_called_once_with(_REV, tuple(files))


def test_a_report_can_describe_a_filter_without_naming_either_file() -> None:
    source = (
        _SOURCE.replace("ship_by_manifest", "load_from_dashboard")
        .replace("ship_order", "load_dataset")
        .replace("labels", "filters")
    )
    receiver = _RECEIVER.replace("labels", "filters")
    question = (
        "A report respects a filter through the dashboard but returns the full dataset directly. "
        "Which default controls this behavior? Why do multiple filters fail?"
    )
    _verify(source, receiver, question, _PAIR)


def test_each_async_call_must_be_awaited() -> None:
    source = (
        _SOURCE.replace("def ship_", "async def ship_")
        .replace("return ship_order", "return await ship_order")
        .replace("parcel.inspect", "await parcel.inspect")
    )
    receiver = (
        _RECEIVER.replace("def inspect(", "async def inspect(")
        .replace("def validate(", "async def validate(")
        .replace("self.validate", "await self.validate")
    )
    _verify(source, receiver, expected=_PAIR)
    _verify(source.replace("await ship_order", "ship_order"), receiver)
    _verify(source.replace("await parcel", "parcel"), receiver)
    _verify(source, receiver.replace("await self", "self"))


def test_a_conflicting_indexed_method_keeps_the_choice_open() -> None:
    files = dict(zip(_PAIR, (_SOURCE, _RECEIVER), strict=True))
    _check(files, _REPORT, _PAIR, links=((0, 1, 1, 4),))
    _check(files, _REPORT, (), links=((0, 1, 1, 1),))


@pytest.mark.parametrize(
    "change",
    [
        "helpers.ship_by_manifest = replacement",
        "del helpers.ship_order",
        "Parcel.inſpect = replacement",
        "setattr(Parcel, 'vali' 'date', replacement)",
        "delattr(Parcel, field)",
        "Parcel.__class__ = Replacement",
        "data = Parcel.__dict__",
        "vars(Parcel).update(values)",
        "globals()[key] = replacement",
        "locals().pop(key)",
        "sys.modules[name] = other",
    ],
)
def test_an_undeclared_sibling_can_patch_any_step(change: str) -> None:
    _verify(**{"shop/patch.py": change + "\n"})


@pytest.mark.parametrize(
    "base",
    [
        "def __init__(self): self.weight = 0",
        "def __init__(self, order): pass",
        "def __init__(self): self.inspect = replacement",
        "def __init__(self): self.validate = replacement",
        "def __getattribute__(self, name): return replacement",
    ],
)
def test_an_imported_base_cannot_verify_named_construction(base: str) -> None:
    receiver = "from freight.base import Box as Crate\n" + _PLAIN_RECEIVER.replace(
        "class Parcel:", "class Parcel(Crate):"
    )
    files = {"freight/base.py": f"class Box:\n    {base}\n"}
    _verify(_SOURCE.replace("Parcel(order)", "Parcel()"), receiver, **files)
    _verify(_SOURCE, receiver, **files)


def test_writes_on_a_different_receiver_do_not_hide_the_method() -> None:
    other = "class Preview:\n    def __init__(self): self.validate = replacement\n"
    _verify(expected=_PAIR, **{"shop/preview.py": other})


def test_only_a_complete_chain_needs_a_package_check() -> None:
    with patch.object(file_local_calls, "method_scope", side_effect=AssertionError):
        _verify(receiver=_RECEIVER.replace("> 1", "> 2"))


def test_unrelated_attributes_need_no_receiver_walk() -> None:
    files = {
        _PAIR[0]: _SOURCE,
        _PAIR[1]: _RECEIVER.replace("        pass", "        self.weight = weight"),
        "shop/notes.py": "class Note:\n    def __init__(self): self.text = 'pending'\n",
    }
    catalog = _catalog(files, links=())
    with (
        patch.object(file_local_calls, "_instances", side_effect=AssertionError),
        patch.object(file_local_calls, "_mutations", wraps=file_local_calls._mutations) as writes,
    ):
        eager = catalog.with_sources(files, expected_commit=_REV)
    assert eager and eager.shortlist(_REPORT, expected_commit=_REV) == _PAIR
    assert writes.call_count == 2


@pytest.mark.parametrize("change,expected", [("", _PAIR), ("del Parcel.validate", ())])
def test_reuse_package_checks_when_links_are_omitted(
    change: str, expected: tuple[str, ...]
) -> None:
    files = {
        _PAIR[0]: _SOURCE,
        _PAIR[1]: _RECEIVER,
        "shop/__init__.py": "",
        "shop/boot.py": change + "\n",
    }
    catalog = _omitted(files)
    with patch.object(
        file_local_calls, "method_scope", wraps=file_local_calls.method_scope
    ) as scan:
        eager = catalog.with_sources(files, expected_commit=_REV)
    assert eager and eager.shortlist(_REPORT, expected_commit=_REV) == expected
    scan.assert_called_once()


def test_a_location_must_describe_the_reported_input() -> None:
    source = _SOURCE.replace("ship_by_manifest", "ship_by_folder")
    report = _REPORT.replace("manifest", "folder").replace("fail?", "fail in the folder case?")
    _verify(source=source, query=report, expected=_PAIR)
    _verify(source=source, query=report.replace("a folder", "a manifest"))


@pytest.mark.parametrize("step", ["if order.ready:", "if not check_labels"])
def test_a_method_docstring_does_not_change_its_checks(step: str) -> None:
    receiver = _RECEIVER.replace(step, '"""Check the order."""\n        ' + step)
    _verify(receiver=receiver, expected=_PAIR)


def test_a_docstring_on_its_own_has_no_check() -> None:
    receiver = _RECEIVER.split("        if order.ready:")[0] + '        """Check the order."""\n'
    _verify(receiver=receiver)


@pytest.mark.parametrize(
    "argument,condition,expected",
    [
        ("None", "limit is None", ()),
        ("0", "limit is None", _PAIR),
        ("False", "not limit", ()),
        ("0", "limit is None or limit == 0", ()),
        ("1", "limit is None or limit == 0", _PAIR),
    ],
)
def test_a_known_argument_must_reach_the_rejection(
    argument: str, condition: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace("limit=order.limit", "limit=" + argument)
    receiver = _RECEIVER.replace("limit is None", condition)
    _verify(source=source, receiver=receiver, expected=expected)


def test_a_module_factory_can_conflict_with_a_class_default() -> None:
    source = "from . import settings\n" + _SOURCE.replace("= Parcel(", "= settings.parcel_class(")
    settings = """from .parcel import Parcel

class Defaults:
    parcel_class = Parcel

class NoCheckParcel(Parcel):
    inspect = lambda self, order, check_labels, limit: None

parcel_class = NoCheckParcel
"""
    _verify(source=source, **{"shop/settings.py": settings})


def test_the_receiver_name_does_not_choose_between_methods() -> None:
    _verify(receiver=_RECEIVER.replace("self", "this"), expected=_PAIR)
    receiver = _RECEIVER.replace("self, item, weight", "this, order, check_labels, limit")
    _verify(receiver=receiver)


def test_failed_wrappers_also_count_toward_the_analysis_limit() -> None:
    prefix, direct = _SOURCE.split("def ship_order")
    wrapper = prefix[prefix.index("def ship_by_manifest") :]
    wrappers = "".join(wrapper.replace("manifest", suffix) for suffix in "abcdefghijklmnopq")
    source = (
        "from .parcel import Parcel\n"
        + wrappers
        + "def ship_order"
        + direct.replace("    parcel =", "    if verify:\n        fees = []\n    parcel =")
    )
    files = {_PAIR[0]: source, _PAIR[1]: _RECEIVER}
    catalog = _catalog(files, links=())
    with patch.object(
        file_forwarded_defaults, "_guard", wraps=file_forwarded_defaults._guard
    ) as guard:
        eager = catalog.with_sources(files, expected_commit=_REV)
    assert eager and not eager._forwarded_defaults
    guard.assert_not_called()


def _check_bindings(
    source: str,
    initializer: str = "",
    expected: tuple[str, ...] = (),
    *,
    receiver: str = _RECEIVER,
    receiver_path: str = _PAIR[1],
    constructor_body: str | None = "pass",
    query: str = _REPORT,
    **extra: str,
) -> None:
    if constructor_body is not None:
        receiver = receiver.replace(_INIT, f"    def __init__(self, order): {constructor_body}")
    files = {_PAIR[0]: source, receiver_path: receiver, "shop/__init__.py": initializer, **extra}
    for mode in "empty", "omitted":
        catalog = _omitted(files, mode)
        read = Mock(return_value=files)
        eager = catalog.with_sources(files, expected_commit=_REV)
        deferred = catalog.defer_sources(read, expected_commit=_REV)
        assert eager and deferred
        for index in eager, deferred:
            assert index.shortlist(query, expected_commit=_REV) == expected


@pytest.mark.parametrize(
    "wrapper,passed,expected",
    [
        ("", ", limit=None", ()),
        ("", "", ()),
        (", cap=None", ", limit=cap", ()),
        (", cap=3", ", limit=cap", _PAIR),
        ("", ", limit=3", _PAIR),
    ],
)
def test_forwarded_values_and_defaults_can_prevent_the_check(
    wrapper: str, passed: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=False", "verify=False, limit=None")
        .replace("verify=True", "verify=True" + wrapper)
        .replace("verify=verify)", "verify=verify" + passed + ")")
        .replace("limit=order.limit", "limit=limit")
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "assignment",
    ["limit = None", "cap = None\n    limit = cap", "limit = 1\n    limit = None"],
)
def test_an_unverified_local_argument_cannot_explain_the_check(assignment: str) -> None:
    source = _SOURCE.replace("parcel = Parcel", assignment + "\n    parcel = Parcel")
    _verify(source=source.replace("limit=order.limit", "limit=limit"))


@pytest.mark.parametrize(
    "replacement",
    [
        "dispatch.Parcel = Alternate",
        "alias = dispatch\nalias.Parcel = Alternate",
        "setattr(dispatch, 'Parcel', Alternate)",
    ],
)
def test_the_package_can_replace_the_imported_class(replacement: str) -> None:
    initializer = """from . import dispatch
from .parcel import Parcel
class Alternate(Parcel):
    inspect = lambda self, order, check_labels, limit: None
"""
    _check_bindings(_SOURCE, initializer + replacement + "\n")


def test_a_local_binding_cannot_replace_the_factory_receiver() -> None:
    source = "from .globals import shop\n" + _SOURCE.replace(
        "parcel = Parcel(", "shop = other\n    parcel = shop.parcel_class("
    )
    config = "from .parcel import Parcel\nclass Shop:\n    parcel_class = Parcel\n"
    _verify(source, **{"shop/config.py": config})
    source = "shop = Unrelated()\n" + _SOURCE.replace("= Parcel(", "= shop.parcel_class(")
    _verify(source, **{"shop/config.py": config})


@pytest.mark.parametrize("change", ["dispatch.shop = other", "shop.parcel_class = Other"])
def test_a_package_can_replace_the_factory_object_or_its_class(change: str) -> None:
    source = "from .globals import shop\n" + _SOURCE.replace("= Parcel(", "= shop.parcel_class(")
    config = "from .parcel import Parcel\nclass Shop:\n    parcel_class = Parcel\n"
    _verify(source, **{"shop/config.py": config, "shop/__init__.py": change + "\n"})


def test_every_branch_must_assign_the_local_input() -> None:
    source = _SOURCE.replace("limit=order.limit", "limit=limit")
    assignment = "limit = None\n    if order.ready:\n        limit = order.weight\n"
    _verify(source.replace("    parcel =", "    " + assignment + "    parcel ="))
    assignment += "    else:\n        limit = order.size\n"
    _verify(source.replace("    parcel =", "    " + assignment + "    parcel ="), expected=_PAIR)


def test_a_conversion_can_force_an_early_return() -> None:
    source = _SOURCE.replace("limit=order.limit", "limit='0'")
    receiver = _RECEIVER.replace(
        "self.validate(", "limit = int(limit)\n            self.validate("
    ).replace("limit is None", "limit is None or limit == 0")
    _check_bindings(source, receiver=receiver)


@pytest.mark.parametrize(
    "result,expected",
    [("'enabled'", _PAIR), ("None", ()), ("False", ()), ("other", ())],
)
def test_a_local_converter_must_prove_its_result(result: str, expected: tuple[str, ...]) -> None:
    receiver = _RECEIVER.replace(
        "self.validate(", "check_labels = normalize(check_labels)\n            self.validate("
    )
    receiver += f"\ndef normalize(value):\n    if value is True:\n        return {result}\n    return None\n"
    _check_bindings(_SOURCE, expected=expected, receiver=receiver)


@pytest.mark.parametrize("branch", ["else:", "elif order.empty:"])
def test_an_alternative_delegate_leaves_the_answer_open(branch: str) -> None:
    receiver = _RECEIVER.replace(
        "\n\n    def validate",
        f"\n        {branch}\n            return self.skip(order)\n\n    def skip(self, order):\n        pass\n\n    def validate",
    )
    _check_bindings(_SOURCE, receiver=receiver)


@pytest.mark.parametrize("other", [False, True])
def test_an_initializer_can_override_the_factory_class(other: bool) -> None:
    source = "from .globals import shop\n" + _SOURCE.replace("= Parcel(", "= shop.parcel_class(")
    config = """from .parcel import Parcel
class Alternate(Parcel):
    inspect = lambda self, order, check_labels, limit: None
class Shop:
    parcel_class = Parcel
"""
    if other:
        config += "class AnotherShop:\n"
    config += "    def __init__(self):\n        self.parcel_class = Alternate\n"
    config += "shop = AnotherShop()\n" if other else "shop = Shop()\n"
    _check_bindings(source, **{"shop/globals.py": config})


@pytest.mark.parametrize("strict,expected", [("False", ()), ("True", _PAIR)])
def test_another_default_can_change_through_a_renamed_argument(
    strict: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, strict=" + strict)
        .replace("verify=False", "verify=False, validate=True")
        .replace("verify=verify", "verify=verify, validate=strict")
        .replace(
            "    parcel =", "    if not validate: raise RuntimeError('disabled')\n    parcel ="
        )
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("shared", [False, True])
def test_wrappers_sharing_a_factory_check_it_once(shared: bool) -> None:
    prefix, direct = _SOURCE.split("def ship_order")
    wrapper = prefix[prefix.index("def ship_by_manifest") :]
    names = "abcdefghijklmnop"
    wrappers = "".join(
        wrapper.replace("manifest", suffix).replace(
            "ship_order", "ship_order" + ("" if shared else suffix)
        )
        for suffix in names
    )
    calls = "".join(
        "def ship_order" + suffix + direct + "\n" for suffix in ([""] if shared else names)
    )
    source = "from .parcel import Parcel\n" + wrappers + calls
    source = "from .globals import shop\n" + source.replace("= Parcel(", "= shop.parcel_class(")
    files = {
        _PAIR[0]: source,
        _PAIR[1]: _RECEIVER,
        "shop/globals.py": "from .parcel import Parcel\nclass Shop:\n    parcel_class = Parcel\nshop = Shop()\n",
    }
    catalog = _catalog(files, links=())
    with (
        patch.object(
            file_forwarded_defaults, "_rejection", wraps=file_forwarded_defaults._rejection
        ) as check,
        patch.object(
            file_forwarded_defaults, "_constructed", wraps=file_forwarded_defaults._constructed
        ) as construction,
        patch.object(
            file_forwarded_defaults,
            "_initializer_fields",
            wraps=file_forwarded_defaults._initializer_fields,
        ) as initializer,
    ):
        eager = catalog.with_sources(files, expected_commit=_REV)
    assert eager
    construction.assert_called_once()
    assert check.call_count == (1 if shared else 16)
    assert initializer.call_count == (1 if shared else 16)


def test_boolean_and_integer_literals_must_not_share_a_converter_result() -> None:
    prefix, direct = _SOURCE.split("def ship_order")
    prefix = prefix.replace("verify=verify)", "verify=verify, limit=True)")
    second = prefix[prefix.index("def ship_by_manifest") :].replace("manifest", "depot")
    source = (
        prefix
        + second.replace("limit=True", "limit=1")
        + "def ship_order"
        + direct.replace("verify=False", "verify=False, *, limit").replace(
            "limit=order.limit", "limit=limit"
        )
    )
    receiver = _RECEIVER.replace(
        "self.validate(", "limit = normalize(limit)\n            self.validate("
    )
    receiver += (
        "\ndef normalize(value):\n    if value is True:\n        return 3\n    return None\n"
    )
    _verify(source, receiver, expected=_PAIR)
    _verify(source, receiver, query=_REPORT.replace("manifest", "depot"))


@pytest.mark.parametrize(
    "change", ["parcel.normalize = other", "setattr(parcel, 'normalize', other)"]
)
def test_a_sibling_can_replace_a_checked_converter(change: str) -> None:
    receiver = _RECEIVER.replace(
        "self.validate(", "check_labels = normalize(check_labels)\n            self.validate("
    )
    receiver += (
        "\ndef normalize(value):\n    if value is True:\n        return 1\n    return None\n"
    )
    _check_bindings(_SOURCE, "from . import parcel\n" + change + "\n", receiver=receiver)


@pytest.mark.parametrize(
    "default,guard,expected",
    [
        ("False", "not strict", ()),
        ("True", "not strict", _PAIR),
        ("None", "strict is None", ()),
        ("0", "strict == 0", ()),
        ("1", "strict == 0", _PAIR),
        ("other", "not strict", ()),
    ],
)
def test_an_omitted_argument_can_prevent_validation(
    default: str, guard: str, expected: tuple[str, ...]
) -> None:
    receiver = _RECEIVER.replace(
        "def validate(self, order, limit, check_labels):",
        f"def validate(self, order, limit, check_labels, *, strict={default}):",
    ).replace("if not check_labels", f"if {guard} or not check_labels")
    _check_bindings(_SOURCE, expected=expected, receiver=receiver)


def test_an_unresolved_guard_cannot_prove_the_rejection() -> None:
    receiver = "strict = False\n" + _RECEIVER.replace(
        "if not check_labels", "if not strict or not check_labels"
    )
    _check_bindings(_SOURCE, receiver=receiver)


@pytest.mark.parametrize(
    "before,after",
    [
        ("return ship_order", "strict = False\n    return ship_order"),
        ("return ship_order", "if order.ready: strict = False\n    return ship_order"),
        ("if not validate:", "validate = False\n    if not validate:"),
    ],
)
def test_boolean_equivalence_needs_unchanged_parameters(before: str, after: str) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, strict=True")
        .replace("verify=False", "verify=False, validate=True")
        .replace("verify=verify", "verify=verify, validate=strict")
        .replace(
            "    parcel =", "    if not validate: raise RuntimeError('disabled')\n    parcel ="
        )
    )
    _check_bindings(source.replace(before, after))


@pytest.mark.parametrize("guard", ["if not strict:", "if strict is False:"])
def test_an_unchanged_boolean_can_still_force_an_exit(guard: str) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, strict=False")
        .replace("verify=False", "verify=False, strict=False")
        .replace("verify=verify", "verify=verify, strict=strict")
        .replace("    parcel =", f"    {guard} raise RuntimeError('disabled')\n    parcel =")
    )
    _check_bindings(source)


@pytest.mark.parametrize(
    "prefix,value,expected",
    [
        ("", "order.limit", _PAIR),
        ("order = other", "order.limit", ()),
        ("order.limit = None", "order.limit", ()),
        ("setattr(order, 'limit', None)", "order.limit", ()),
        ("alias = order", "alias.limit", ()),
        ("", "settings.limit", ()),
        ("", "order.options.limit", ()),
    ],
)
def test_an_unchanged_wrapper_input_can_supply_an_attribute(
    prefix: str, value: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=False", "verify=False, limit=None")
        .replace("limit=order.limit", "limit=limit")
        .replace("verify=verify)", f"verify=verify, limit={value})")
    )
    if prefix:
        source = source.replace("return ship_order", prefix + "\n    return ship_order")
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("strict,expected", [("False", ()), ("True", _PAIR)])
def test_a_required_boolean_uses_the_forwarded_value(
    strict: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, strict=" + strict)
        .replace("verify=False", "verify=False, *, validate")
        .replace("verify=verify", "verify=verify, validate=strict")
        .replace(
            "    parcel =", "    if not validate: raise RuntimeError('disabled')\n    parcel ="
        )
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("before", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "statement,expected",
    [
        ("order.limit = None", ()),
        ("alias = order\n    alias.limit = None", ()),
        ("setattr(order, 'limit', None)", ()),
        ("order.__dict__['limit'] = None", ()),
        ("order = other", ()),
        ("order.weight = None", _PAIR),
    ],
)
def test_a_direct_attribute_argument_must_be_unchanged(
    before: str, statement: str, expected: tuple[str, ...]
) -> None:
    _check_bindings(_SOURCE.replace(before, statement + "\n    " + before), expected=expected)


@pytest.mark.parametrize(
    "test,expected",
    [
        ("strict is not True", ()),
        ("True is not strict", ()),
        ("strict != True", ()),
        ("not (strict is True)", ()),
        ("not strict or order.bad", ()),
        ("True", ()),
        ("strict is True", _PAIR),
        ("strict != False", _PAIR),
        ("strict or order.bad", _PAIR),
    ],
)
def test_a_known_exit_can_prevent_the_guarded_call(test: str, expected: tuple[str, ...]) -> None:
    source = _SOURCE.replace("verify=False", "verify=False, strict=False").replace(
        "    parcel =", f"    if {test}: raise RuntimeError('disabled')\n    parcel ="
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "change",
    [
        "",
        "Parcel.validate = lambda self, order, limit, check_labels: None",
        "alias = Parcel\nalias.validate = replacement",
        "setattr(Parcel, 'validate', replacement)",
        "Parcel.inspect = replacement",
    ],
)
def test_the_callers_package_can_replace_either_method(change: str) -> None:
    path = "shop/models/parcel.py"
    _check_bindings(
        _SOURCE.replace(".parcel", ".models.parcel"),
        "from .models.parcel import Parcel\n" + change + "\n",
        () if change else (_PAIR[0], path),
        receiver_path=path,
        **{"shop/models/__init__.py": ""},
    )


@pytest.mark.parametrize("prefix,expected", [("", _PAIR), ("order.limit = None\n    ", ())])
def test_a_local_can_copy_a_changed_attribute(prefix: str, expected: tuple[str, ...]) -> None:
    source = _SOURCE.replace("limit=order.limit", "limit=cap").replace(
        "parcel = Parcel", prefix + "cap = order.limit\n    parcel = Parcel"
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "exit_step,expected",
    [
        ("if not strict:\n        if strict is False: raise RuntimeError", ()),
        ("if strict:\n        pass\n    elif strict != True: raise RuntimeError", ()),
        ("if order.bad: raise RuntimeError\n    else: raise ValueError", ()),
        ("if strict in (False,): raise ValueError", ()),
        ("if strict:\n        raise RuntimeError\n    elif order.bad: raise ValueError", _PAIR),
    ],
)
def test_the_wrapper_must_be_able_to_reach_the_forwarded_call(
    exit_step: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace("verify=True", "verify=True, strict=False").replace(
        "return ship_order", exit_step + "\n    return ship_order"
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("prefix,expected", [("", _PAIR), ("cap = None\n    ", ())])
def test_a_forwarded_literal_cannot_be_reassigned_before_a_guard(
    prefix: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, cap=2")
        .replace("verify=False", "verify=False, threshold=None")
        .replace("return ship_order", prefix + "return ship_order")
        .replace("verify=verify)", "verify=verify, threshold=cap)")
        .replace("    parcel =", "    if threshold is None: raise ValueError\n    parcel =")
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "wrapper,direct,passed,setup,expected",
    [
        ("", ", backup=None", "", "", ()),
        ("", "", "", "backup = None", ()),
        ("", "", "", "backup = order", ()),
        (", fallback=None", ", *, backup", ", backup=fallback", "", ()),
        (", fallback", ", *, backup", ", backup=fallback", "", _PAIR),
        (", fallback", ", *, backup", ", backup=fallback", "backup = None", ()),
    ],
)
def test_the_checked_object_needs_a_live_input(
    wrapper: str, direct: str, passed: str, setup: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True" + wrapper)
        .replace("verify=False", "verify=False" + direct)
        .replace("verify=verify)", "verify=verify" + passed + ")")
        .replace("parcel.inspect(order,", "parcel.inspect(backup,")
    )
    if setup:
        source = source.replace("if verify:", setup + "\n    if verify:")
    receiver = _RECEIVER.replace("if order.ready:\n            ", "").replace(
        "if not check_labels", "if order is None or not check_labels"
    )
    _check_bindings(source, expected=expected, receiver=receiver)


@pytest.mark.parametrize("before", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "statement",
    [
        "order.labels = []",
        "order.ready = False",
        "alias = order\n    alias.labels = []",
        "setattr(order, 'ready', False)",
        "order.labels.clear()",
        "order.labels[:] = []",
        "if len(order.labels) > 1: raise RuntimeError",
        "if not order.ready: raise RuntimeError",
        "assert strict",
        "try:\n        raise ValueError\n    finally:\n        pass",
    ],
)
def test_the_input_and_the_failure_must_reach_the_guard(before: str, statement: str) -> None:
    source = _SOURCE.replace("verify=True", "verify=True, strict=False").replace(
        "verify=False", "verify=False, strict=False"
    )
    _check_bindings(source.replace(before, statement + "\n    " + before))


@pytest.mark.parametrize(
    "call",
    [
        "saved = other.inspect",
        "parcel.validate(order, order.limit, True)",
        "result = parcel.validate(order, order.limit, True)",
        "validate(order)",
        "prepare(order.labels)",
    ],
)
def test_an_earlier_check_can_explain_the_failure(call: str) -> None:
    _check_bindings(_SOURCE.replace("if verify:", call + "\n    if verify:"))


def test_a_changed_attribute_can_feed_a_local_in_the_delegate() -> None:
    receiver = _RECEIVER.replace(
        "if len(order.labels)", "box = order.box\n        if len(box.labels)"
    )
    _check_bindings(_SOURCE, receiver=receiver, expected=_PAIR)
    _check_bindings(
        _SOURCE.replace("if verify:", "order.box = other\n    if verify:"), receiver=receiver
    )


@pytest.mark.parametrize(
    "runtime,initializer,expected",
    [
        ("current = CurrentOrder()", "", _PAIR),
        ("current = None", "", ()),
        ("current = CurrentOrder()\ncurrent = None", "", ()),
        ("current = CurrentOrder()", "from . import dispatch\ndispatch.current = None", ()),
    ],
)
def test_a_runtime_input_must_have_one_live_binding(
    runtime: str, initializer: str, expected: tuple[str, ...]
) -> None:
    source = "from .runtime import current\n" + _SOURCE.replace(
        "parcel.inspect(order,", "parcel.inspect(current,"
    )
    _check_bindings(
        source,
        initializer,
        expected,
        **{"shop/runtime.py": "from carriers import CurrentOrder\n" + runtime + "\n"},
    )


def test_large_preambles_cannot_expand_the_control_flow_search() -> None:
    source = _SOURCE.replace("    if verify:", "    note = 0\n" * 1024 + "    if verify:")
    _check_bindings(source)


@pytest.mark.parametrize(
    "expression", ["order.ready in ()", "order.ready and False", "order.ready == False == True"]
)
def test_an_unproven_guard_cannot_select_the_delegate(expression: str) -> None:
    _check_bindings(_SOURCE, receiver=_RECEIVER.replace("order.ready", expression))


@pytest.mark.parametrize("before", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "setup,guard,expected",
    [
        ("strict = False", "not strict", ()),
        ("strict = True", "not strict", _PAIR),
        ("strict: bool = False", "strict is not True", ()),
        ("strict = None", "strict is None", ()),
        ("strict = 0", "strict == 0", ()),
        ("enabled = False\n    strict = enabled", "not strict", ()),
        ("strict = True\n    strict = False", "not strict", ()),
        ("strict = False\n    strict = True", "not strict", _PAIR),
        ("strict = order.enabled", "not strict", _PAIR),
        ("strict = True\n    if order.reversed: strict = not order.active", "strict", _PAIR),
        ("if order.active: strict = order.active\n    else: strict = True", "strict", ()),
        ("strict = not True", "not strict", ()),
        ("if True: strict = False", "not strict", ()),
        ("strict = []", "not strict", ()),
        ("strict = 1 - 1", "not strict", ()),
        ("if order.ready: strict = False", "not strict", ()),
        ("if order.ready: strict = True\n    else: strict = True", "not strict", _PAIR),
    ],
)
def test_a_local_can_select_an_early_exit(
    before: str, setup: str, guard: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace(before, f"{setup}\n    if {guard}: raise RuntimeError\n    {before}")
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("base", ["", "(DefaultShop)"])
@pytest.mark.parametrize(
    "member",
    [
        "def parcel_class(self, order): return DifferentParcel(order)",
        "async def parcel_class(self, order): return DifferentParcel(order)",
        "@property\n    def parcel_class(self): return DifferentParcel",
        "from .parcel import Container as parcel_class",
        "class parcel_class: pass",
        "if enabled: parcel_class = DifferentParcel",
    ],
)
def test_another_class_can_supply_a_different_factory(base: str, member: str) -> None:
    source = "from .globals import shop\n" + _SOURCE.replace("= Parcel(", "= shop.parcel_class(")
    config = f"""from .parcel import Parcel
class DefaultShop:
    parcel_class = Parcel
class DifferentParcel(Parcel):
    inspect = lambda self, order, check_labels, limit: None
class ChosenShop{base}:
    {member}
shop = ChosenShop()
"""
    _check_bindings(source, **{"shop/globals.py": config})


@pytest.mark.parametrize(
    "selected,expected", [("DefaultShop", _PAIR), ("ChosenShop", _PAIR), ("Unrelated", ())]
)
def test_a_factory_can_use_an_unchanged_inherited_default(
    selected: str, expected: tuple[str, ...]
) -> None:
    source = "from .globals import shop\n" + _SOURCE.replace("= Parcel(", "= shop.parcel_class(")
    config = f"""from .parcel import Parcel
class DefaultShop:
    parcel_class = Parcel
class ChosenShop(DefaultShop):
    def another_factory(self, order): return Parcel(order)
class Unrelated: pass
shop = {selected}()
"""
    _check_bindings(source, expected=expected, **{"shop/globals.py": config})


@pytest.mark.parametrize(
    "guard,condition,expected",
    [
        ('order.status != "ready"', 'order.status != "ready"', ()),
        ('order.status == "waiting"', 'order.status != "ready"', ()),
        ('order.status in {"held", "sent"}', 'order.status != "ready"', ()),
        ("order.status", "order.status != False", ()),
        ("order.ready", 'order.status != "ready"', _PAIR),
        ('order.status != "held"', 'order.region != "home"', _PAIR),
    ],
)
def test_delegation_and_an_early_exit_need_independent_predicates(
    guard: str, condition: str, expected: tuple[str, ...]
) -> None:
    receiver = _RECEIVER.replace("order.ready", guard).replace(
        "if not check_labels", f"if {condition}: return\n        if not check_labels"
    )
    _check_bindings(_SOURCE, receiver=receiver, expected=expected)


@pytest.mark.parametrize(
    "guard,prefix",
    [
        ('order.labels == "x"', ""),
        (
            "order.status == None",
            "status = order.status\n        if status is None: return\n        ",
        ),
        ("order.ready", 'if order.labels != "x": return\n        '),
        (
            "order.ready",
            'if order.status != "held": return\n        if order.status != "sent": return\n        ',
        ),
    ],
)
def test_the_collection_check_needs_a_distinct_field(guard: str, prefix: str) -> None:
    receiver = _RECEIVER.replace("order.ready", guard).replace("if len", prefix + "if len")
    _check_bindings(_SOURCE, receiver=receiver)


@pytest.mark.parametrize("field,expected", [("labels", ()), ("items", _PAIR)])
def test_an_alias_can_exclude_empty_collections(field: str, expected: tuple[str, ...]) -> None:
    receiver = _RECEIVER.replace(
        "if len(order.labels) > 1:",
        f"items = order.{field}\n        if not items: return\n        if len(order.labels) == 0:",
    )
    _check_bindings(
        _SOURCE,
        receiver=receiver,
        expected=expected,
        query=_REPORT.replace("several labels", "empty labels"),
    )


@pytest.mark.parametrize("guard", ["order.ready", 'order.status != "held"'])
def test_distinct_attributes_on_the_same_child_can_be_checked(guard: str) -> None:
    receiver = _RECEIVER.replace("order.ready", guard).replace(
        "if len(order.labels)",
        'box = order.box\n        if box is None: return\n        if box.status != "open": return\n        if len(box.labels)',
    )
    _check_bindings(_SOURCE, receiver=receiver, expected=_PAIR)


@pytest.mark.parametrize("field,expected", [("limit", ()), ("size", _PAIR)])
@pytest.mark.parametrize("binding", ["direct", "local", "wrapper", "renamed", "branch"])
def test_a_keyword_field_cannot_also_select_the_delegate(
    binding: str, field: str, expected: tuple[str, ...]
) -> None:
    receiver = _RECEIVER.replace("if order.ready:", "if order.limit in (None,):")
    source = _SOURCE.replace("limit=order.limit", f"limit=order.{field}")
    if binding == "local":
        source = source.replace("if verify:", f"cap = order.{field}\n    if verify:").replace(
            f"limit=order.{field}", "limit=cap"
        )
    elif binding == "wrapper":
        source = (
            source.replace("verify=False", "verify=False, cap=None")
            .replace("verify=verify)", f"verify=verify, cap=order.{field})")
            .replace(f"limit=order.{field}", "limit=cap")
        )
    elif binding == "renamed":
        source = (
            source.replace("def ship_order(order,", "def ship_order(other,")
            .replace("Parcel(order)", "Parcel(other)")
            .replace("parcel.inspect(order,", "parcel.inspect(other,")
            .replace(f"limit=order.{field}", f"limit=other.{field}")
        )
    elif binding == "branch":
        source = source.replace(
            "if verify:",
            f"if order.active: cap = order.{field}\n    else: cap = order.weight\n    if verify:",
        ).replace(f"limit=order.{field}", "limit=cap")
    _check_bindings(source, expected=expected, receiver=receiver)


@pytest.mark.parametrize("field,expected", [("labels", ()), ("items", _PAIR)])
def test_a_keyword_check_can_rule_out_an_empty_collection(
    field: str, expected: tuple[str, ...]
) -> None:
    receiver = _RECEIVER.replace("limit is None", "not limit").replace("> 1", "== 0")
    _check_bindings(
        _SOURCE.replace("limit=order.limit", f"limit=order.{field}"),
        receiver=receiver,
        expected=expected,
        query=_REPORT.replace("several labels", "empty labels"),
    )


def test_the_delegate_can_read_the_keyword_field_through_an_alias() -> None:
    receiver = _RECEIVER.replace(
        "if len(order.labels)", "group = order.group\n        if len(group.labels)"
    )
    _check_bindings(_SOURCE.replace("order.limit", "order.group"), receiver=receiver)


def test_a_measured_local_cannot_hide_an_overlapping_input() -> None:
    source = _SOURCE.replace("limit=order.limit", "limit=cap").replace(
        "if verify:", "cap = order.box.size\n    if verify:"
    )
    _check_bindings(source, receiver=_RECEIVER.replace("order.ready", "order.box == None"))


@pytest.mark.parametrize("path", [_PAIR[1], "shop/models/parcel.py"])
@pytest.mark.parametrize(
    "statement,valid",
    [
        ("order.labels = []", False),
        ("order.labels.clear()", False),
        ("order.labels[:] = []", False),
        ("labels = order.labels; labels.clear()", False),
        ("order.ready = False", False),
        ("setattr(order, 'ready', False)", False),
        ("order.limit = None", False),
        ("self.labels = []", True),
        ("order.weight = 0", True),
    ],
)
def test_construction_can_change_a_field_used_by_the_delegate(
    path: str, statement: str, valid: bool
) -> None:
    source = _SOURCE if path == _PAIR[1] else _SOURCE.replace(".parcel", ".models.parcel")
    _check_bindings(
        source,
        expected=(_PAIR[0], path) if valid else (),
        receiver_path=path,
        constructor_body=statement,
        **{"shop/models/__init__.py": ""},
    )


@pytest.mark.parametrize("value,expected", [("order", ()), ("other", _PAIR)])
def test_the_checked_object_cannot_itself_be_a_keyword(
    value: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, other")
        .replace("verify=False", "verify=False, *, cap")
        .replace("verify=verify)", f"verify=verify, cap={value})")
        .replace("limit=order.limit", "limit=cap")
    )
    _check_bindings(source, expected=expected)


def test_a_constructor_can_receive_the_input_by_another_name() -> None:
    source = (
        _SOURCE.replace("verify=False", "verify=False, *, backup")
        .replace("verify=verify)", "verify=verify, backup=order)")
        .replace("= Parcel(order)", "= Parcel(backup)")
    )
    _check_bindings(source, expected=_PAIR)
    _check_bindings(source, constructor_body="order.ready = False")


@pytest.mark.parametrize("constructor", ["order", "copy"])
@pytest.mark.parametrize(
    "use",
    [
        "reset = copy.labels.clear()",
        "result = consume(copy)",
        "items = copy.labels\n    reset = items.clear()",
        "if copy.active: raise RuntimeError",
    ],
)
def test_a_second_binding_of_the_checked_input_cannot_feed_another_call_or_exit(
    constructor: str, use: str
) -> None:
    source = (
        _SOURCE.replace("verify=False", "verify=False, *, copy")
        .replace("verify=verify)", "verify=verify, copy=order)")
        .replace("Parcel(order)", f"Parcel({constructor})")
        .replace("if verify:", use + "\n    if verify:")
    )
    _check_bindings(source + "\ndef consume(item): item.labels.clear()\n")


@pytest.mark.parametrize(
    "declaration,arguments,constructor,keyword,expected",
    [
        ("copy", "order", "order", "copy.limit", ()),
        ("copy", "order", "copy", "order.limit", _PAIR),
        ("copy", "order", "order", "order.limit", ()),
        ("copy, extra", "order, order", "copy", "order.limit", ()),
    ],
)
def test_only_the_constructor_can_receive_a_duplicate_positional_input(
    declaration: str, arguments: str, constructor: str, keyword: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("def ship_order(order,", f"def ship_order(order, {declaration},")
        .replace("return ship_order(order,", f"return ship_order(order, {arguments},")
        .replace("Parcel(order)", f"Parcel({constructor})")
        .replace("limit=order.limit", f"limit={keyword}")
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("argument", ["order.labels", "order=order.labels", "*[order.labels]"])
def test_a_constructor_cannot_receive_the_checked_collection(argument: str) -> None:
    source = _SOURCE.replace("Parcel(order)", f"Parcel({argument})")
    _check_bindings(source, constructor_body="order.clear()")


def test_a_local_alias_can_hide_the_constructor_input() -> None:
    source = _SOURCE.replace(
        "parcel = Parcel(order)", "items = order.labels\n    parcel = Parcel(items)"
    )
    _check_bindings(source, constructor_body="order.clear()")
    source = (
        _SOURCE.replace("verify=False", "verify=False, *, items")
        .replace("verify=verify)", "verify=verify, items=order.labels)")
        .replace("Parcel(order)", "Parcel(items)")
    )
    _check_bindings(source, constructor_body="order.clear()")


@pytest.mark.parametrize(
    "declaration",
    [
        "def __init__(self, order): order.labels.clear()",
        "def __new__(cls, order): order.labels.clear()",
    ],
)
def test_a_base_class_can_mutate_the_input_during_construction(declaration: str) -> None:
    receiver = _PLAIN_RECEIVER.replace(
        "class Container:", "class Container:\n    " + declaration
    ).replace("class Parcel:", "class Parcel(Container):")
    _check_bindings(_SOURCE, receiver=receiver)


@pytest.mark.parametrize(
    "setup",
    [
        "def __new__(cls, order): order.labels.clear()",
        "__init__ = configure",
        "def __init__(self, order): normalize(order)",
        "def __init__(self, order): alias = order; normalize(alias)",
        "def __init__(self, order): self.handle(order)",
        "@configure\n    def __init__(self, order): pass",
    ],
)
def test_an_unverified_constructor_cannot_receive_the_input(setup: str) -> None:
    receiver = _PLAIN_RECEIVER.replace("class Parcel:", "class Parcel:\n    " + setup)
    _check_bindings(_SOURCE, receiver=receiver, constructor_body=None)


@pytest.mark.parametrize(
    "argument,condition,expected",
    [
        ("order.labels", "len(item) == 1", ()),
        ("order", "len(item.labels) == 1", ()),
        ("order", "item.ready", ()),
        ("order", "item.limit", ()),
        ("order", "another_check(item)", ()),
        ("order", "False", ()),
        ("order", "item.active", _PAIR),
        ("order", "'disabled' not in item.flags and 'active' in item.flags", _PAIR),
        ("order", "'active' not in item.flags and 'active' in item.flags", ()),
        ("order", "('paused' not in item.flags or fallback()) and 'active' in item.flags", _PAIR),
    ],
)
def test_a_precondition_needs_an_independent_path(
    argument: str, condition: str, expected: tuple[str, ...]
) -> None:
    receiver = _RECEIVER.replace(
        "if len", f"if not self.accepts({argument}): return\n        if len"
    )
    receiver += f"\n    def accepts(self, item): return {condition}\n"
    _check_bindings(_SOURCE, receiver=receiver, expected=expected)


def test_an_alias_cannot_hide_a_collection_passed_to_an_earlier_check() -> None:
    receiver = _RECEIVER.replace(
        "if len", "items = order.labels\n        if not self.accepts(items): return\n        if len"
    )
    receiver += "\n    def accepts(self, items): return len(items) == 1\n"
    _check_bindings(_SOURCE, receiver=receiver)


@pytest.mark.parametrize(
    "operation,expected", [('flags.append("configured")', _PAIR), ("accepts(other)", ())]
)
def test_result_setup_is_distinct_from_the_input_precondition(
    operation: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace("if verify:", f"if order.active: parcel.{operation}\n    if verify:")
    receiver = _RECEIVER.replace("if len", "if not self.accepts(order): return\n        if len")
    receiver += '\n    def accepts(self, item): return "enabled" in item.flags\n'
    _check_bindings(
        source, receiver=receiver, constructor_body="self.flags = []", expected=expected
    )


def test_forwarding_a_global_can_hide_an_inherited_constructor_write() -> None:
    source = "from .runtime import current\n" + (
        _SOURCE.replace("return ship_order(order,", "return ship_order(current,")
        .replace("parcel.inspect(order,", "parcel.inspect(current,")
        .replace("limit=order.limit", "limit=3")
    )
    receiver = _PLAIN_RECEIVER.replace(
        "class Container:", "class Container:\n    def __init__(self, order): order.labels.clear()"
    ).replace("class Parcel:", "class Parcel(Container):")
    _check_bindings(
        source,
        receiver=receiver,
        **{"shop/runtime.py": "from carriers import CurrentOrder\ncurrent = CurrentOrder()\n"},
    )


@pytest.mark.parametrize(
    "origin,setup,expected",
    [
        ("source", "", _PAIR),
        ("source", "sensor = open_meter(source)", _PAIR),
        ("source", "sensor = open_meter(unrelated)", ()),
        ("source", "sensor = open_meter()", ()),
        ("source", "sensor = open_meter(source)\n    sensor = other", ()),
        ("unrelated", "", ()),
        ("meter", "", ()),
    ],
)
def test_method_measurements_need_a_required_input(
    origin: str, setup: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, source, meter=None")
        .replace("verify=False", "verify=False, *, sensor")
        .replace("verify=verify)", f"verify=verify, sensor={origin})")
        .replace("limit=order.limit", "limit=cap")
    )
    if setup:
        source = source.replace("sensor=source", "sensor=sensor").replace(
            "return ship_order", setup + "\n    return ship_order"
        )
    source = source.replace("if verify:", "cap = sensor.read().size\n    if verify:")
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("input_name,expected", [("sensor", _PAIR), ("other", ())])
def test_measurement_branches_must_use_the_forwarded_input(
    input_name: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "verify=True, source")
        .replace("verify=False", "verify=False, *, sensor")
        .replace("verify=verify)", "verify=verify, sensor=value)")
        .replace(
            "return ship_order",
            "item = convert(str(source))\n    value = wrap(item)\n    return ship_order",
        )
        .replace("limit=order.limit", "limit=cap")
        .replace(
            "if verify:",
            f"if order.active:\n        cap = sensor.read().size\n    else:\n        meter = wrap({input_name})\n        cap = meter.read().count\n    if verify:",
        )
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "argument,receiver,valid",
    [
        ("order", _RECEIVER, True),
        ("", _PLAIN_RECEIVER, True),
        ("order", _PLAIN_RECEIVER, False),
        ("", _RECEIVER, False),
        ("", _RECEIVER.replace("self, order): pass", "self, order=None): pass"), True),
    ],
    ids=["one", "none", "unexpected", "missing", "optional"],
)
def test_constructor_arguments_match_the_executable_fixture(
    tmp_path: Path, argument: str, receiver: str, valid: bool
) -> None:
    source = _SOURCE.replace("Parcel(order)", f"Parcel({argument})")
    module = tmp_path / "shipment.py"
    module.write_text(receiver + "\n" + source.removeprefix("from .parcel import Parcel\n"))
    program = runpy.run_path(str(module))
    order = SimpleNamespace(ready=True, limit=1, labels=["a", "b"])
    direct, wrapped = program["ship_order"], program["ship_by_manifest"]
    if valid:
        assert isinstance(direct(order), program["Parcel"])
        with pytest.raises(ValueError):
            wrapped(order)
        order.labels.pop()
        assert isinstance(wrapped(order), program["Parcel"])
    else:
        for ship in direct, wrapped:
            with pytest.raises(TypeError):
                ship(order)
    _check_bindings(
        source, receiver=receiver, constructor_body=None, expected=_PAIR if valid else ()
    )


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize(
    "argument,statement,expected",
    [
        ("", "order.labels = []", ()),
        ("None", "order.weight = 0", ()),
        ("order", "other.weight = 0", ()),
        ("order, None", "other.weight = 0", ()),
        ("", "self.inspect = None", ()),
        ("order", "self.validate = None", ()),
        ("", "self.weight = 0", _PAIR),
        ("order", "order.weight = 0", _PAIR),
    ],
)
def test_a_constructor_can_write_only_to_a_supplied_object(
    imported: bool, argument: str, statement: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace("Parcel(order)", f"Parcel({argument})")
    receiver = _RECEIVER.replace(
        "self, order): pass", f"self, order=None, other=None): {statement}"
    )
    if imported:
        source = "from .runtime import current\n" + source.replace(
            "parcel.inspect(order,", "parcel.inspect(current,"
        )
    _check_bindings(
        source,
        receiver=receiver,
        expected=expected,
        **{"shop/runtime.py": "from carriers import CurrentOrder\ncurrent = CurrentOrder()\n"},
    )


@pytest.mark.parametrize("before", ["if verify:", "return ship_order"])
@pytest.mark.parametrize(
    "source,expected",
    [
        ("enabled = order.ready", ()),
        ("enabled: bool = order.ready", ()),
        ("active = order.ready\n    enabled = active", ()),
        ("enabled = order.ready is True", ()),
        ("enabled = order.labels", ()),
        ("enabled = order.active", _PAIR),
    ],
)
def test_an_exit_can_read_the_checked_field_through_a_local(
    before: str, source: str, expected: tuple[str, ...]
) -> None:
    setup = f"{source}\n    if enabled: raise RuntimeError\n    "
    _check_bindings(_SOURCE.replace(before, setup + before), expected=expected)


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("field,expected", [("ready", ()), ("active", _PAIR)])
def test_a_wrapper_can_supply_the_field_that_selects_an_exit(
    local: bool, reverse: bool, field: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=False", "verify=False, *, enabled")
        .replace("if verify:", "if enabled: raise RuntimeError\n    if verify:")
        .replace("verify=verify)", f"verify=verify, enabled=order.{field})")
    )
    if local:
        source = source.replace(f"enabled=order.{field}", "enabled=condition").replace(
            "return ship_order", f"condition = order.{field}\n    return ship_order"
        )
    if reverse:
        source = source.replace(
            "if enabled:",
            "active = enabled\n    if order.reversed: active = not active\n    if active:",
        )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "setup,expected",
    [
        ("cap = 0", ()),
        ("cap: int = 0", ()),
        ("cap = 1", _PAIR),
        ("limit = 0\n    cap = limit", ()),
        ("cap = 1\n    cap = 0", ()),
        ("cap = 0\n    cap = 1", _PAIR),
        ("cap = 0\n    cap = order.active", _PAIR),
        ("cap = 1\n    if order.active: cap = 0", ()),
        ("cap = 1 - 1", ()),
        ("cap = int(0)", ()),
        ("cap = 0\n    cap = int(cap)", ()),
    ],
)
def test_a_wrapper_local_can_select_an_exit_in_the_direct_function(
    setup: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("return ship_order", f"{setup}\n    return ship_order")
        .replace("verify=verify)", "verify=verify, threshold=cap)")
        .replace("verify=False", "verify=False, threshold=1")
        .replace("if verify:", "if threshold == 0: raise RuntimeError\n    if verify:")
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "default,setup,argument",
    [("", "cap = 0\n    ", "cap"), (", cap=0", "", "cap"), ("", "", "0")],
)
def test_a_later_assignment_cannot_hide_the_forwarded_exit_value(
    default: str, setup: str, argument: str
) -> None:
    source = (
        _SOURCE.replace("verify=True", f"verify=True{default}")
        .replace("return ship_order", f"{setup}return ship_order")
        .replace("verify=verify)", f"verify=verify, threshold={argument})")
        .replace("verify=False", "verify=False, threshold=1")
        .replace(
            "if verify:", "if threshold == 0: raise RuntimeError\n    threshold = 1\n    if verify:"
        )
    )
    _check_bindings(source)


@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize(
    "guard,expected",
    [
        ("if value is not None: raise RuntimeError", ()),
        ("amount = value\n    if amount is not None: raise RuntimeError", ()),
        ("if order.active: raise RuntimeError", _PAIR),
    ],
)
def test_a_required_keyword_cannot_also_select_an_earlier_exit(
    wrapper: bool, guard: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace("verify=True", "cap, verify=True")
        .replace("verify=verify)", "verify=verify, limit=cap)")
        .replace("verify=False", "verify=False, limit=None")
        .replace("limit=order.limit", "limit=limit")
    )
    point, name = ("return ship_order", "cap") if wrapper else ("if verify:", "limit")
    source = source.replace(point, guard.replace("value", name) + "\n    " + point)
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize(
    "before,after,expected",
    [
        ("", "threshold = 1", ()),
        ("", "if order.active: threshold = 1", ()),
        ("threshold = 1", "threshold = 0", _PAIR),
        ("if order.active: threshold = 0", "", ()),
        ("threshold = order.active", "", _PAIR),
        ("if order.extra: threshold = order.active", "", _PAIR),
    ],
)
def test_an_exit_reads_the_default_until_an_assignment_changes_it(
    wrapper: bool, before: str, after: str, expected: tuple[str, ...]
) -> None:
    default, point = (
        ("verify=True", "return ship_order") if wrapper else ("verify=False", "if verify:")
    )
    statements = [before, "if threshold == 0: raise RuntimeError", after, point]
    source = _SOURCE.replace(default, default + ", threshold=0").replace(
        point, "\n    ".join(step for step in statements if step)
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("base", ["object", "Container"])
@pytest.mark.parametrize(
    "argument,initializer,expected",
    [
        ("", "", _PAIR),
        ("", "def __init__(self): pass", _PAIR),
        ("", "def __init__(self, order=None): pass", _PAIR),
        ("", "def __init__(self, order): pass", ()),
        ("", "def __init__(self): raise RuntimeError", ()),
        ("", "def __new__(cls, order): pass", ()),
        ("", "def __new__(cls): raise RuntimeError", ()),
        ("order", "def __init__(self): pass", ()),
        ("order", "def __init__(self, order): order.labels.clear()", ()),
    ],
)
def test_a_subclass_can_supply_its_own_constructor(
    base: str, argument: str, initializer: str, expected: tuple[str, ...]
) -> None:
    receiver = _PLAIN_RECEIVER.replace("class Parcel:", f"class Parcel({base}):\n    {initializer}")
    source = _SOURCE.replace("Parcel(order)", f"Parcel({argument})")
    _check_bindings(
        source,
        receiver=receiver,
        constructor_body=None,
        expected=expected if base == "object" else (),
    )


@pytest.mark.parametrize(
    "step",
    [
        "parcel.primary = labels.pop()",
        "reset = labels.clear()",
        "reset = consume(labels)",
        "reset = consume(items=labels)",
        "items = labels\n    reset = consume(items)",
    ],
)
@pytest.mark.parametrize("field,expected", [("labels", ()), ("notes", _PAIR)])
def test_an_earlier_call_can_change_a_collection_through_an_alias(
    step: str, field: str, expected: tuple[str, ...]
) -> None:
    setup = f"labels = order.{field}\n    {step}\n    "
    source = _SOURCE.replace("if verify:", setup + "if verify:")
    _check_bindings(source, query=_REPORT.replace("several", "two"), expected=expected)


@pytest.mark.parametrize("wrapper", [True, False])
@pytest.mark.parametrize("field,expected", [("labels", ()), ("notes", _PAIR)])
def test_a_helper_can_receive_a_collection_named_in_the_wrapper(
    wrapper: bool, field: str, expected: tuple[str, ...]
) -> None:
    setup = f"items = order.{field}\n    "
    source = _SOURCE + "\ndef consume(items): items.clear()\n"
    if wrapper:
        setup += "reset = consume(items)\n    "
    else:
        source = (
            source.replace("verify=False", "verify=False, *, extras")
            .replace("verify=verify)", "verify=verify, extras=items)")
            .replace("if verify:", "reset = consume(extras)\n    if verify:")
        )
    _check_bindings(
        source.replace("return ship_order", setup + "return ship_order"), expected=expected
    )


@pytest.mark.parametrize(
    "base,initializer",
    [
        ("Container", "def __init__(self, order): pass"),
        ("Container", "def __new__(cls, order): pass"),
        ("object", "def __init__(self, order): pass"),
    ],
)
def test_a_named_base_can_change_the_constructor_signature(base: str, initializer: str) -> None:
    receiver = _PLAIN_RECEIVER.replace("class Container:", f"class {base}:\n    {initializer}")
    receiver = receiver.replace("class Parcel:", f"class Parcel({base}):")
    _check_bindings(_SOURCE.replace("Parcel(order)", "Parcel()"), receiver=receiver)


@pytest.mark.parametrize(
    "setup",
    [
        "parcel.pending = order.labels",
        "parcel.pending: list = order.labels",
        "items = order.labels\n    parcel.pending = items",
        "items = order.labels\n    copy = items\n    parcel.pending = copy",
    ],
)
def test_an_attribute_can_store_the_collection_before_a_call(setup: str) -> None:
    source = _SOURCE.replace(
        "if verify:", f"{setup}\n    result = parcel.pending.clear()\n    if verify:"
    )
    _check_bindings(source, query=_REPORT.replace("several", "two"))


@pytest.mark.parametrize(
    "setup",
    [
        "items = order.labels or []\n    result = items.clear()",
        "items = [order.labels]\n    result = items[0].clear()",
        "parcel.pending = [order]\n    result = parcel.pending[0].labels.clear()",
    ],
)
def test_an_expression_can_hide_an_input_passed_to_a_call(setup: str) -> None:
    _check_bindings(_SOURCE.replace("if verify:", setup + "\n    if verify:"))


@pytest.mark.parametrize("wrapper", [True, False])
@pytest.mark.parametrize(
    "default,condition",
    [
        ("threshold=-1", "threshold == -1"),
        ("threshold=-1", "threshold == -1 or order.active"),
        ("flags=()", "not flags"),
        ("flags=[]", "not flags"),
    ],
)
def test_an_unsupported_default_cannot_prove_an_exit_is_open(
    wrapper: bool, default: str, condition: str
) -> None:
    flag, point = (
        ("verify=True", "return ship_order") if wrapper else ("verify=False", "if verify:")
    )
    source = _SOURCE.replace(flag, f"{flag}, {default}").replace(
        point, f"if {condition}: raise ValueError\n    {point}"
    )
    _check_bindings(source)


@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize(
    "default,assignment,condition,expected",
    [
        ("False", "strict and order.active", "not enabled", ()),
        ("()", "strict and order.active", "not enabled", ()),
        ("True", "strict and order.active", "not enabled", _PAIR),
        ("False", "order.active and strict", "not enabled", ()),
        ("True", "strict or order.active", "enabled", ()),
        ("False", "strict or order.active", "enabled", _PAIR),
        ("0", "strict and order.active", "enabled is not False", ()),
        ("1", "strict or order.active", "enabled is not True", ()),
        ("0", "strict and order.active", "enabled is False", _PAIR),
        ("1", "strict or order.active", "enabled is True", _PAIR),
        ("False", "order.active if strict else False", "not enabled", ()),
        ("False", "strict if order.active else False", "not enabled", ()),
        ("False", "(strict and order.active) == True", "not enabled", ()),
        ("False", "strict and order.active", "order.extra", _PAIR),
        ("False", "not order.active", "enabled is not None", ()),
        ("False", "order.active is None", "None != enabled", ()),
        ("False", "strict or order.active is not None", "enabled is not None", ()),
        ("False", "not order.active or strict", "enabled is not None", ()),
        ("False", "not order.active", "enabled is None", _PAIR),
        ("False", "not order.active", "enabled is True", _PAIR),
        ("1", "not order.active", "enabled is strict", _PAIR),
        ("False", "not order.active", "enabled != 1", _PAIR),
        ("False", "order.active", "enabled is not None", _PAIR),
        ("False", "order.active == 1", "enabled is not None", _PAIR),
        ("False", "not order.active or None", "enabled is not None", _PAIR),
        ("False", "order.active or strict", "enabled is not None", ()),
        ("True", "order.active and strict", "enabled is not None", _PAIR),
        ("0", "order.active or strict", "enabled is not False", ()),
        ("1", "order.active and strict", "enabled is not True", ()),
        ("False", "order.active or strict", "enabled != 2", _PAIR),
        ("True", "order.active and strict", "enabled != 2", _PAIR),
        ("False", "(order.active and False) or order.reversed", "enabled", _PAIR),
        ("True", "(order.active or True) and order.reversed", "not enabled", _PAIR),
        ("False", "(order.active and strict) or order.reversed", "enabled", _PAIR),
        ("True", "(order.active or strict) and order.reversed", "not enabled", _PAIR),
        (
            "False",
            "order.reversed or (order.active and strict) or None",
            "enabled is not None",
            _PAIR,
        ),
        ("True", "order.reversed and (order.active or strict) and True", "enabled", _PAIR),
        ("False", "strict or (order.active and False)", "enabled is not None", _PAIR),
        ("False", "order.reversed or (order.active and strict)", "enabled", _PAIR),
        ("False", "order.reversed or (order.active and strict)", "enabled is not None", _PAIR),
        ("False", "order.reversed or ((not order.active) and strict)", "enabled is not None", ()),
        ("True", "order.reversed and (order.active or strict)", "not enabled", _PAIR),
        ("False", "order.active or (order.active and strict)", "enabled is not None", _PAIR),
    ],
)
def test_an_assigned_condition_can_block_the_call_despite_a_runtime_operand(
    wrapper: bool, default: str, assignment: str, condition: str, expected: tuple[str, ...]
) -> None:
    flag, point = (
        ("verify=True", "return ship_order") if wrapper else ("verify=False", "if verify:")
    )
    source = _SOURCE.replace(flag, f"{flag}, strict={default}").replace(
        point, f"enabled = {assignment}\n    if {condition}: raise RuntimeError\n    {point}"
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "expression,test,update,guard,expected",
    [
        ("order.active or (order.reversed and False)", "is None", "False", "is not None", ()),
        ("order.active or (order.reversed and False)", "is None", "not enabled", "is True", _PAIR),
        ("not order.active or (order.reversed and False)", "is False", "True", "is not False", ()),
        (
            "not order.active or (not order.reversed and None)",
            "is None",
            "False",
            "is not None",
            (),
        ),
        ("not order.active or (not order.reversed and None)", "== 0", "True", "!= 0", ()),
        ("not order.active or (not order.reversed and None)", "is True", "False", "is True", _PAIR),
    ],
)
def test_an_exit_can_depend_on_the_fallback_that_selected_an_update(
    point: str, expression: str, test: str, update: str, guard: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"enabled = {expression}\n    if enabled {test}: enabled = {update}\n    "
        f"if enabled {guard}: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "initial,fallback,selector,expected",
    [
        ("not order.other", "optional and None", "optional", ()),
        ("order.other", "optional and False", "optional is None", ()),
        ("order.other", "optional and False", "order.other is None", ()),
        ("not order.other", "optional and None", "alias", ()),
        ("not order.other", "optional and None", "alias or (not order.active and None)", ()),
        ("not order.other", "optional and None", "not alias", _PAIR),
        ("not order.other", "optional and None", "order.extra", _PAIR),
    ],
)
def test_a_branch_can_read_the_input_that_supplies_a_fallback(
    point: str, initial: str, fallback: str, selector: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"optional = {initial}\n    alias = optional\n    "
        f"enabled = (not order.active) or ({fallback})\n    "
        f"if {selector}: enabled = False\n    "
        "if enabled is not None: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("guard,expected", [("enabled is True", ()), ("order.extra", _PAIR)])
def test_repeated_fallbacks_can_exceed_the_limit_for_conditional_updates(
    guard: str, expected: tuple[str, ...]
) -> None:
    # The first fallback uses 25 combinations. A third field would need 125.
    setup = (
        "enabled = order.active or (order.reversed and False)\n    "
        "if enabled is None: enabled = False\n    "
        "enabled = enabled or (order.shipped and None)\n    "
        "if enabled is None: enabled = False\n    "
        f"if {guard}: raise RuntimeError\n    "
    )
    _check_bindings(
        _SOURCE.replace("return ship_order", setup + "return ship_order"), expected=expected
    )


@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize(
    "default,setup,test,expected",
    [
        ("False", "enabled = not order.active", "order.active or strict", ()),
        ("True", "enabled = not order.active", "order.active and strict", ()),
        ("False", "enabled = not (order.active or strict)", "order.active", ()),
        ("True", "enabled = not (order.active and strict)", "order.active", ()),
        ("0", "enabled = not not (order.active or strict)", "not order.active", ()),
        ("1", "alias = order.active and strict\n    enabled = not alias", "order.active", ()),
        ("False", "enabled = not order.active", "order.reversed or strict", _PAIR),
    ],
)
def test_a_short_circuit_can_preserve_the_truth_of_an_input(
    wrapper: bool, default: str, setup: str, test: str, expected: tuple[str, ...]
) -> None:
    flag, point = (
        ("verify=True", "return ship_order") if wrapper else ("verify=False", "if verify:")
    )
    source = _SOURCE.replace(flag, f"{flag}, strict={default}").replace(
        point,
        f"{setup}\n    if {test}: enabled = True\n    if enabled: raise RuntimeError\n    {point}",
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("point", ["if verify:", "return ship_order"])
@pytest.mark.parametrize(
    "initial,update,expression,guard,expected",
    [
        ("None", "not not order.active", "enabled or False", "is not False", _PAIR),
        ("None", "not not order.active", "enabled or False", "is not None", ()),
        ("None", "not not order.active", "enabled or 0", "is not False", ()),
        ("1", "not order.active", "enabled and True", "is not True", _PAIR),
        ("1", "not order.active", "enabled and 1", "is not True", ()),
        ("1", "not order.active", "enabled and None", "is not None", _PAIR),
        ("None", "not not order.active", "enabled or False and None", "is not None", ()),
        ("None", "not order.active", "(enabled or False) and 1", "is None", _PAIR),
    ],
)
def test_a_short_circuit_returns_the_selected_operand(
    point: str, initial: str, update: str, expression: str, guard: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"enabled = {initial}\n    if order.active: enabled = {update}\n    "
        f"flag = {expression}\n    if flag {guard}: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("point", ["if verify:", "return ship_order"])
@pytest.mark.parametrize(
    "initial,test,expected",
    [
        ("flag is None", "flag is not None", ()),
        ("True is not flag", "flag is True", ()),
        ("flag is False", "False is not flag", ()),
        ("not flag", "flag is not None", ()),
        ("flag is not None", "not flag", ()),
        ("flag is True", "not flag", _PAIR),
        ("flag is None", "order.reversed is not None", _PAIR),
        ("flag is True", "flag != True", _PAIR),
        ("sample(flag) is None", "sample(flag) is not None", _PAIR),
    ],
)
def test_truth_and_identity_can_test_the_same_input(
    point: str, initial: str, test: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"flag = order.active\n    enabled = {initial}\n    "
        f"if {test}: enabled = True\n    if enabled: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


def test_a_wrapper_can_pass_a_short_circuited_value_to_a_direct_exit() -> None:
    source = (
        _SOURCE.replace(
            "return ship_order", "enabled = False and order.active\n    return ship_order"
        )
        .replace("verify=verify)", "verify=verify, active=enabled)")
        .replace("verify=False", "verify=False, *, active")
        .replace("if verify:", "if not active: raise RuntimeError\n    if verify:")
    )
    _check_bindings(source)


@pytest.mark.parametrize("guard,expected", [("is not None", ()), ("is False", _PAIR)])
def test_a_forwarded_alias_keeps_the_boolean_result_of_negation(
    guard: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace(
            "return ship_order",
            "inactive = not order.active\n    flag = inactive\n    return ship_order",
        )
        .replace("verify=verify)", "verify=verify, enabled=flag)")
        .replace("verify=False", "verify=False, *, enabled")
        .replace("if verify:", f"if enabled {guard}: raise RuntimeError\n    if verify:")
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize(
    "argument,branch,guard",
    [
        ("not order.active", "if enabled", "enabled is False"),
        ("not order.active", "if not enabled", "enabled"),
        ("order.active", "if enabled is None", "enabled is not None"),
        ("not order.active", "flipped = enabled\n    if flipped", "enabled is False"),
        ("not order.active", "flipped = not enabled\n    if flipped", "enabled"),
        ("not order.active", "flipped = enabled is True\n    if flipped", "enabled is False"),
        ("not order.active", "if order.reversed", "enabled is False"),
        ("order.active", "if order.reversed", "enabled is not None"),
    ],
)
def test_a_reassigned_parameter_cannot_supply_its_own_input(
    argument: str, branch: str, guard: str
) -> None:
    source = (
        _SOURCE.replace("return ship_order", f"inactive = {argument}\n    return ship_order")
        .replace("verify=verify)", "verify=verify, enabled=inactive)")
        .replace("verify=False", "verify=False, *, enabled")
        .replace(
            "if verify:",
            f"{branch}: enabled = not enabled\n    if {guard}: raise RuntimeError\n    if verify:",
        )
    )
    _check_bindings(source)


@pytest.mark.parametrize(
    "parameter,field,expected",
    [("flag", "reversed", _PAIR), ("spin", "reversed", _PAIR), ("spin", "active", ())],
)
def test_a_forwarded_field_follows_its_binding(
    parameter: str, field: str, expected: tuple[str, ...]
) -> None:
    source = (
        _SOURCE.replace(
            "return ship_order",
            "flag = order.active\n    enabled = not flag\n    return ship_order",
        )
        .replace("verify=verify)", f"verify=verify, enabled=enabled, {parameter}=order.{field})")
        .replace("verify=False", f"verify=False, *, enabled, {parameter}")
        .replace(
            "if verify:",
            f"tmp = enabled\n    if {parameter}: tmp = not tmp\n    "
            "if tmp: raise RuntimeError\n    if verify:",
        )
    )
    _check_bindings(source, expected=expected)


def test_two_parameters_can_receive_the_same_boolean() -> None:
    source = (
        _SOURCE.replace("return ship_order", "inactive = not order.active\n    return ship_order")
        .replace("verify=verify)", "verify=verify, enabled=inactive, flipped=inactive)")
        .replace("verify=False", "verify=False, *, enabled, flipped")
        .replace(
            "if verify:",
            "if flipped: enabled = not enabled\n    if enabled is False: raise RuntimeError\n    if verify:",
        )
    )
    _check_bindings(source)


def _branch_assignments(count: int) -> list[str]:
    # The two booleans are distinct from the integers zero and one.
    steps = [
        "if order.reversed: enabled = (not order.active) or 1",
        "else: enabled = (not order.active) and 0",
    ]
    for number in range(2, count - 2):
        op = "and" if number % 2 else "or"
        steps.append(f"if order.option_{number}: enabled = (not order.active) {op} {number}")
    return steps


def test_a_fallback_can_pair_eight_branch_results_with_a_field() -> None:
    steps = _branch_assignments(8)
    steps.extend(
        [
            "enabled = enabled or (order.other and None)",
            "if enabled is not None: raise RuntimeError",
            "return ship_order",
        ]
    )
    _check_bindings(_SOURCE.replace("return ship_order", "\n    ".join(steps)), expected=_PAIR)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "count,guard,expected",
    [
        (4, "enabled is not None", ()),
        (4, "enabled is not False", _PAIR),
        (6, "enabled != 3", _PAIR),
        (8, "enabled != 5", _PAIR),
        (8, "enabled != 6", ()),
        (9, "enabled is not None", ()),
        (9, "enabled != 6", ()),
        (9, "order.suspended", _PAIR),
    ],
)
def test_a_large_set_of_branch_results_cannot_prove_an_exit_is_open(
    point: str, count: int, guard: str, expected: tuple[str, ...]
) -> None:
    steps = _branch_assignments(count)
    steps.extend([f"if {guard}: raise RuntimeError", point])
    _check_bindings(_SOURCE.replace(point, "\n    ".join(steps)), expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "initial,value,expected",
    [
        ("0", "(not order.active) or 0", ()),
        ("None", "(not order.active) or None", ()),
        ("False", "first and 1", ()),
        ("0", "order.active or 0", _PAIR),
        ("False", "first or 1", _PAIR),
    ],
)
def test_flags_assigned_together_can_keep_different_literal_types(
    point: str, initial: str, value: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"first = False\n    second = {initial}\n    if order.other:\n        "
        f"first = not order.active\n        second = {value}\n    "
        "if first: second = False\n    if not second: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "initial,value,second,guard,expected",
    [
        ("False", "not order.active", "not order.active", "not flag", ()),
        ("False", "not order.active", "order.active", "not flag", _PAIR),
        ("True", "not order.active", "order.active", "flag", ()),
        ("True", "not order.active", "not order.active", "flag", _PAIR),
        ("False", "order.active", "order.active", "not flag", ()),
        ("False", "order.active", "not order.active", "not flag", _PAIR),
        ("True", "order.active", "not order.active", "flag", ()),
        ("True", "order.active", "order.active", "flag", _PAIR),
    ],
)
def test_a_second_assignment_can_remove_the_only_way_to_set_a_flag(
    point: str, initial: str, value: str, second: str, guard: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"flag = {initial}\n    if order.other: flag = {value}\n    "
        f"if {second}: flag = {initial}\n    if {guard}: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "update,guard,expected",
    [
        ("if enabled is None: enabled = order.other or True", "enabled is not None", ()),
        ("if enabled is None: enabled = order.other or 'on'", "enabled is not None", ()),
        (
            "if enabled is not None: pass\n    else: enabled = order.other or True",
            "enabled is not None",
            (),
        ),
        ("if enabled is False: enabled = order.other or True", "enabled is not False", ()),
        ("if not enabled: enabled = order.other or True", "enabled", ()),
        ("if enabled: enabled = order.other and False", "not enabled", ()),
        ("if enabled is None: enabled = order.other or None", "enabled is not None", _PAIR),
        ("if order.reversed: enabled = order.other or True", "enabled is not None", _PAIR),
    ],
)
def test_a_conditional_replacement_keeps_only_values_that_skipped_the_write(
    point: str, update: str, guard: str, expected: tuple[str, ...]
) -> None:
    setup = f"enabled = order.active\n    {update}\n    if {guard}: raise RuntimeError\n    "
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "second,expected",
    [
        ("order.item and (order.other or True)", _PAIR),
        ("first", ()),
        ("order.item or (order.other and False)", ()),
        ("order.item or (order.other and None)", ()),
    ],
)
def test_two_expressions_over_the_same_inputs_can_select_different_receivers(
    point: str, second: str, expected: tuple[str, ...]
) -> None:
    setup = (
        "first = order.item or (order.other and False)\n    "
        f"second = {second}\n    first.active = True\n    "
        "if second.active: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


def test_repeated_field_lookups_do_not_rehash_the_receiver_history() -> None:
    hashes = 0

    def count_hash(arg: ast.arg) -> int:
        nonlocal hashes
        if arg.arg == "order":
            hashes += 1
        return object.__hash__(arg)

    def check(depth: int) -> int:
        before = hashes
        setup = (
            "item = order.item\n    "
            + "item = item.foo or (item.bar and False)\n    " * depth
            + "if item.done: raise RuntimeError\n    "
        )
        source = _SOURCE.replace("return ship_order", setup + "return ship_order")
        _check_bindings(source, expected=_PAIR)
        return hashes - before

    with patch.object(ast.arg, "__hash__", count_hash):
        short = check(4)
        assert check(8) <= 2 * short


def test_repeated_lookups_of_the_same_receiver_keep_the_same_identity() -> None:
    setup = (
        "first = order.item\n    second = order.item\n    "
        "first = first.foo or (first.bar and False)\n    "
        "second = second.foo or (second.bar and False)\n    "
        "enabled = not first.done\n    if second.done: enabled = True\n    "
        "if enabled: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace("return ship_order", setup + "return ship_order"))


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "initial,expected",
    [
        ("second = False\n    if order.reversed > 0: second = True", _PAIR),
        ("second = first", ()),
    ],
)
def test_unresolved_flags_with_the_same_choices_can_be_independent(
    point: str, initial: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"first = False\n    if order.active > 0: first = True\n    {initial}\n    "
        "if order.active:\n        first = not order.reversed\n        second = first\n    "
        "if first: second = not second\n    if not second: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


def test_two_unresolved_bindings_can_have_different_numbers_of_choices() -> None:
    setup = (
        "first = 0\n    second = False\n    "
        "if order.count > 0:\n        first = not order.ready\n        second = True\n    "
        "if order.active: pass\n    else:\n        first = order.reversed\n        "
        "second = order.reversed\n    if second: pass\n    else: first = not order.other\n    "
    )
    _check_bindings(
        _SOURCE.replace("return ship_order", setup + "return ship_order"), expected=_PAIR
    )


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "initial,exit_check",
    [
        ("first = False\n    if order.count > 0: first = True\n    second = False", ""),
        (
            "if order.extra > 0: first = True\n    else: first = False\n    second = True",
            "if first: raise RuntimeError\n    ",
        ),
    ],
)
def test_a_shared_assignment_can_follow_different_numbers_of_unresolved_choices(
    point: str, initial: str, exit_check: str
) -> None:
    setup = (
        f"{initial}\n    if order.active:\n        first = order.reversed\n        "
        f"second = order.reversed\n    if second: first = not order.other\n    {exit_check}"
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=_PAIR)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "left,right,singleton,expected",
    [
        ("0", "False", "False", _PAIR),
        ("1", "True", "True", _PAIR),
        ("(not order.extra) or 0", "(not order.extra) or False", "False", _PAIR),
        ("(not order.extra) and 1", "(not order.extra) and True", "True", _PAIR),
        ("False", "0", "False", ()),
        ("True", "1", "True", ()),
        ("(not order.extra) or False", "(not order.extra) or 0", "False", ()),
        ("False", "False", "False", ()),
        ("(not order.extra) or False", "(not order.extra) or False", "False", ()),
    ],
)
def test_a_shared_runtime_assignment_preserves_the_type_of_each_other_choice(
    point: str, left: str, right: str, singleton: str, expected: tuple[str, ...]
) -> None:
    setup = (
        f"first = {left}\n    second = {right}\n    "
        "if order.reversed:\n        first = order.active\n        second = order.active\n    "
        f"if first is {singleton}: second = not second\n    "
        f"if second is not {singleton}: raise RuntimeError\n    "
    )
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("location", ["wrapper", "direct", "forwarded"])
@pytest.mark.parametrize(
    "write,update,guard,expected",
    [
        ("order.active = True", "False", "not enabled", ()),
        ("order.active: bool = True", "False", "not enabled", ()),
        ("order.active = not order.active", "not enabled", "enabled", _PAIR),
        ("order.active: bool = not order.active", "not enabled", "enabled", _PAIR),
        ("order.active = enabled", "not enabled", "enabled", _PAIR),
        ("if order.active: order.active = False", "not enabled", "enabled", _PAIR),
        ("if order.reversed: order.active = not enabled", "True", "enabled", ()),
        ("if order.reversed: order.active = True", "not enabled", "not enabled", _PAIR),
        ("order.active = True if order.active else True", "False", "not enabled", ()),
        ("order.other = True", "False", "not enabled", _PAIR),
    ],
)
def test_a_field_write_preserves_the_value_captured_before_it(
    location: str, write: str, update: str, guard: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE
    setup = f"enabled = not order.active\n    {write}\n    "
    if location == "forwarded":
        source = (
            source.replace("return ship_order", setup + "return ship_order")
            .replace("verify=verify)", "verify=verify, saved=enabled)")
            .replace("verify=False", "verify=False, *, saved")
        )
        setup = "enabled = saved\n    "
    point = "return ship_order" if location == "wrapper" else "if verify:"
    setup += f"if order.active: enabled = {update}\n    if {guard}: raise RuntimeError\n    "
    _check_bindings(source.replace(point, setup + point), expected=expected)


@pytest.mark.parametrize("location", ["wrapper", "direct", "forwarded"])
@pytest.mark.parametrize(
    "setup,guard,expected",
    [
        ("enabled = order.active\n    if order.reversed: enabled = not enabled", "enabled", _PAIR),
        ("enabled = order.active\n    if not enabled: enabled = True", "enabled", ()),
        ("enabled = order.active\n    if order.active: enabled = not enabled", "not enabled", ()),
        ("enabled = order.active\n    if order.active: enabled = True", "enabled", _PAIR),
        ("enabled = order.active\n    if order.active: enabled = None", "enabled", _PAIR),
        (
            "enabled = order.active is not None\n    "
            "if order.active is not False: enabled = order.active is not False\n    "
            "if order.active is True: enabled = enabled and True",
            "enabled is None",
            _PAIR,
        ),
        (
            "flag = order.active\n    enabled = not flag\n    flag = order.reversed\n    "
            "if flag: enabled = not enabled",
            "enabled",
            _PAIR,
        ),
        (
            "flag = order.active\n    saved = flag\n    enabled = not saved\n    "
            "if flag: enabled = not enabled",
            "enabled",
            (),
        ),
        ("enabled = not order.active\n    if order.ready: enabled = True", "enabled", ()),
        ("enabled = not order.active\n    if order.labels: enabled = True", "enabled", ()),
        ("enabled = not order.active\n    if order.ready: other = True", "enabled", _PAIR),
        ("enabled = not order.active\n    if order.ready: enabled = enabled", "enabled", _PAIR),
        (
            "enabled = 999\n    if order.reversed: enabled = order.active\n    else: enabled = 999",
            "enabled is None",
            _PAIR,
        ),
        (
            "if order.reversed: enabled = 'in transit'\n    else: enabled = 'in transit'",
            "not enabled",
            _PAIR,
        ),
        ("enabled = not order.active\n    if enabled: enabled = not enabled", "enabled", _PAIR),
        ("enabled = not order.active\n    if enabled: enabled = order.other", "enabled", _PAIR),
        (
            "enabled = not order.active\n    if enabled: enabled = not order.other",
            "enabled",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    if order.active: enabled = not enabled",
            "enabled",
            (),
        ),
        (
            "enabled = not order.active\n    if enabled: enabled = not not order.active",
            "enabled",
            _PAIR,
        ),
        (
            "if order.reversed:\n        enabled = True\n        other = False\n    "
            "else:\n        enabled = False\n        other = True\n    "
            "if other: enabled = not enabled",
            "enabled is True",
            (),
        ),
        (
            "if order.reversed:\n        enabled = not order.active\n        other = enabled\n    "
            "else:\n        enabled = not not order.active\n        other = enabled\n    "
            "if not other: enabled = True",
            "enabled",
            (),
        ),
        (
            "enabled = 0\n    if order.reversed: enabled = not order.active\n    "
            "if order.shipped: enabled = enabled is None",
            "enabled",
            _PAIR,
        ),
        (
            "enabled = None\n    if order.reversed: enabled = not order.active\n    "
            "if not enabled: enabled = not order.active",
            "enabled is not None",
            (),
        ),
        (
            "enabled = None\n    alias = not order.shipped\n    if order.shipped: alias = not alias\n    "
            "if order.reversed: enabled = alias",
            "enabled",
            _PAIR,
        ),
        (
            "enabled = 0\n    if order.reversed: enabled = enabled is not None\n    "
            "if not enabled: enabled = not order.shipped",
            "enabled == 0",
            _PAIR,
        ),
        (
            "if order.reversed:\n        enabled = not order.active\n        other = not enabled\n    "
            "else:\n        enabled = not not order.active\n        other = not enabled\n    "
            "if other: enabled = True",
            "enabled is True",
            (),
        ),
        (
            "enabled = 0\n    if order.reversed: enabled = not order.active\n    "
            "if enabled: enabled = enabled is None",
            "enabled",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    if order.reversed: enabled = enabled is None",
            "enabled is None",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    if enabled: enabled = not enabled\n    "
            "if order.reversed: enabled = not enabled",
            "enabled is False",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    if enabled is None: enabled = False\n    "
            "if enabled is True: enabled = not enabled",
            "enabled is False",
            (),
        ),
        (
            "enabled = not order.active\n    if enabled is None: enabled = False\n    "
            "alias = enabled\n    if alias: enabled = not enabled",
            "enabled is False",
            (),
        ),
        (
            "enabled = not order.active\n    alias = enabled\n    if alias: enabled = not enabled",
            "enabled",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    reverse = not order.reversed\n    "
            "if reverse: enabled = not enabled",
            "enabled is False",
            _PAIR,
        ),
        (
            "enabled = not order.active\n    if enabled: enabled = not enabled",
            "enabled is False",
            (),
        ),
        ("enabled = not order.active\n    if not enabled: enabled = not enabled", "enabled", ()),
        (
            "enabled = not order.active\n    if order.reversed: enabled = not enabled",
            "enabled is False",
            _PAIR,
        ),
        (
            "enabled = order.active\n    if order.reversed: enabled = not enabled",
            "enabled is not None",
            _PAIR,
        ),
        (
            "if order.reversed: enabled = order.active\n    else: enabled = not order.suspended",
            "enabled is not None",
            _PAIR,
        ),
        (
            "if order.reversed: enabled = not order.active\n    else: enabled = not order.suspended",
            "enabled is not None",
            (),
        ),
        (
            "enabled = True\n    if order.reversed: enabled = not order.active",
            "enabled is not None",
            (),
        ),
        (
            "enabled = None\n    if order.reversed: enabled = not order.active",
            "enabled is None",
            _PAIR,
        ),
        (
            "enabled = None\n    if order.reversed: enabled = not order.active",
            "None is not enabled",
            _PAIR,
        ),
        ("enabled = 0\n    if order.reversed: enabled = not order.active", "enabled == 0", _PAIR),
        (
            "enabled = 0\n    if order.reversed: enabled = not order.active",
            "enabled is None",
            _PAIR,
        ),
        (
            "enabled = 0\n    if order.reversed: enabled = not order.active",
            "enabled is not None",
            (),
        ),
        ("if order.reversed: enabled = not order.active", "enabled", ()),
        ("if order.reversed: enabled = order.active", "enabled", ()),
    ],
)
def test_an_exit_needs_a_bound_value_on_both_branches(
    location: str, setup: str, guard: str, expected: tuple[str, ...]
) -> None:
    point = "if verify:" if location == "direct" else "return ship_order"
    check = f"if {guard}: raise RuntimeError"
    source = _SOURCE
    if location == "forwarded":
        source = (
            source.replace("verify=verify)", "verify=verify, enabled=enabled)")
            .replace("verify=False", "verify=False, *, enabled")
            .replace("if verify:", f"{check}\n    if verify:")
        )
    else:
        setup += f"\n    {check}"
    _check_bindings(source.replace(point, f"{setup}\n    {point}"), expected=expected)


@pytest.mark.parametrize(
    "assignment,expected",
    [
        ("Parcel.__init__ = lambda self, order: order.labels.clear()", ()),
        ("Parcel.__new__ = lambda cls, order: None", ()),
        ("Parcel.version = 1", _PAIR),
    ],
)
def test_a_module_can_replace_its_own_constructor(
    assignment: str, expected: tuple[str, ...]
) -> None:
    _check_bindings(_SOURCE, receiver=_RECEIVER + "\n" + assignment + "\n", expected=expected)


@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize(
    "test,expected",
    [
        ("(strict and order.active) is False", ()),
        ("False == (strict and order.active)", ()),
        ("strict in (False,) or order.active", ()),
        ("order.active or strict not in (True,)", ()),
        ("(0 if order.active else strict) == 0", ()),
        ("order.active or not order.active", ()),
        ("order.active == order.active", ()),
        ("strict or order.active", _PAIR),
        ("not strict and order.active", _PAIR),
        ("order.active is False", _PAIR),
        ("strict is True or order.active == 1", _PAIR),
    ],
)
def test_an_exit_needs_an_independent_runtime_condition(
    wrapper: bool, local: bool, test: str, expected: tuple[str, ...]
) -> None:
    flag, point = (
        ("verify=True", "return ship_order") if wrapper else ("verify=False", "if verify:")
    )
    condition = f"enabled = {test}\n    if enabled" if local else f"if {test}"
    source = _SOURCE.replace(flag, f"{flag}, strict=False").replace(
        point, f"{condition}: raise RuntimeError\n    {point}"
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("location", ["wrapper", "direct", "both"])
@pytest.mark.parametrize(
    "first,second",
    [
        (
            'if order.state != "pending": raise RuntimeError',
            'if order.state != "approved": raise RuntimeError',
        ),
        ("if order.active: raise RuntimeError", "if not order.active: raise RuntimeError"),
        (
            "ok = order.active\n    if ok: raise RuntimeError",
            "if not order.active: raise RuntimeError",
        ),
        ("if order.active: raise RuntimeError", "if order.approved: raise RuntimeError"),
    ],
)
def test_multiple_unresolved_input_exits_cannot_prove_reachability(
    location: str, first: str, second: str
) -> None:
    source = _SOURCE
    for step, point in (
        (first, "if verify:" if location == "direct" else "return ship_order"),
        (second, "return ship_order" if location == "wrapper" else "if verify:"),
    ):
        source = source.replace(point, step + "\n    " + point)
    _check_bindings(source)


@pytest.mark.parametrize("point", ["if verify:", "return ship_order"])
@pytest.mark.parametrize(
    "step",
    [
        "if not ENABLED: raise RuntimeError",
        "if ENABLED is False: raise RuntimeError",
        "enabled = ENABLED\n    if not enabled: raise RuntimeError",
        "enabled = ENABLED\n    allowed = enabled\n    if not allowed: raise RuntimeError",
        "enabled = ENABLED\n    if not enabled: raise RuntimeError\n    enabled = order.active",
        "if not ENABLED or order.active: raise RuntimeError",
        "if not settings.enabled: raise RuntimeError",
    ],
)
def test_a_global_cannot_supply_the_live_part_of_an_exit(point: str, step: str) -> None:
    source = _SOURCE.replace(point, step + "\n    " + point)
    _check_bindings(source + "\nENABLED = False\nclass settings:\n    enabled = False\n")


@pytest.mark.parametrize("alias", ["ENABLED", "settings.enabled"])
def test_a_global_cannot_supply_a_forwarded_parameter_used_for_an_exit(alias: str) -> None:
    source = (
        _SOURCE.replace("verify=verify)", f"verify=verify, enabled={alias})")
        .replace("verify=False", "verify=False, *, enabled")
        .replace("if verify:", "if not enabled: raise RuntimeError\n    if verify:")
    )
    _check_bindings(source + "\nENABLED = False\nclass settings:\n    enabled = False\n")


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "setup,check,expected",
    [
        ("item = (not order.active) and (order.item or True)", "item.valid()", _PAIR),
        ("item = (not order.active) or (order.item and False)", "item.available", _PAIR),
        (
            "key = order.key\n    value = lookup(key)\n    "
            "candidate = (not order.active) and (value or True)\n    item = candidate",
            "item.valid()",
            _PAIR,
        ),
        ("item = (not order.active) and (not order.item or True)", "item.valid()", ()),
    ],
)
def test_a_short_circuit_can_select_an_object_from_the_final_operand(
    point: str, setup: str, check: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace(point, f"{setup}\n    if not {check}: raise RuntimeError\n    {point}")
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("test", ["item.valid()", "item.active"])
def test_a_lookup_can_supply_an_object_before_a_literal_fallback(test: str) -> None:
    source = _SOURCE.replace("verify=True", "reference, verify=True").replace(
        "return ship_order",
        f"item = lookup(reference) or None\n    if not {test}: raise RuntimeError\n    return ship_order",
    )
    _check_bindings(source, expected=_PAIR)


@pytest.mark.parametrize(
    "second,expected",
    [
        ("item = prepare(raw)\n    if not item.valid()", _PAIR),
        ("item = classify(raw)[0] or DEFAULT_ITEM\n    if item is None", _PAIR),
        ("item = DEFAULT_ITEM\n    if item is None", ()),
        ("item = raw\n    if not item.valid()", ()),
        ("if not raw.valid()", ()),
        ("item = prepare(OTHER)\n    if not item.valid()", ()),
    ],
)
def test_only_separate_local_results_can_support_several_exit_checks(
    second: str, expected: tuple[str, ...]
) -> None:
    source = _SOURCE.replace("verify=True", "reference, verify=True").replace(
        "return ship_order",
        "raw = lookup(reference)\n    if raw is None: raise RuntimeError\n    "
        + second
        + ": raise RuntimeError\n    return ship_order",
    )
    _check_bindings(source, expected=expected)


@pytest.mark.parametrize("point", ["return ship_order", "if verify:"])
@pytest.mark.parametrize(
    "steps,expected",
    [
        ("if order.active or inactive", ()),
        ("alias = inactive\n    if alias or order.active", ()),
        ("enabled = order.active or inactive\n    if enabled", ()),
        ("if not (order.active and inactive)", ()),
        ("if False or inactive", _PAIR),
    ],
)
def test_an_alias_can_contradict_another_operand(
    point: str, steps: str, expected: tuple[str, ...]
) -> None:
    setup = f"inactive = not order.active\n    {steps}: raise RuntimeError\n    "
    _check_bindings(_SOURCE.replace(point, setup + point), expected=expected)

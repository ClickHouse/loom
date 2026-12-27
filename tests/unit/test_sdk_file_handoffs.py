"""Resolve two requests from the declarations on one catalogued call."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files

_REV = "a" * 40
_FILES = ("lib/outgoing.py", "lib/packing.py")
_CREATION = (
    "A shipment contains fragile items. "
    "Where does the shipment prepare the label and which helper validates the delivery zone?"
)
_SOURCE = {
    _FILES[0]: (
        "def prepare_shipment(shipment):\n"
        "    from .packing import validate_zone\n"
        "    return shipment.label(validate_zone(shipment.fragile))\n"
    ),
    _FILES[1]: ("def validate_zone(item):\n    return delivery_service.check_zone(item)\n"),
    "lib/notes.py": "def explain(): pass\n",
}


def _catalog(
    sources: dict[str, str], links: tuple[tuple[int, int, int, int], ...] = ((0, 0, 1, 0),)
) -> FileCatalog:
    files: list[dict[str, Any]] = []
    for path, text in sources.items():
        decls = []
        for node in ast.parse(text).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                decls.append(
                    {
                        "name": node.name,
                        "qualified_name": path[:-3].replace("/", ".") + "::" + node.name,
                        "tier": "treesitter",
                        "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                        "start_line": node.lineno,
                        "end_line": node.end_lineno,
                    }
                )
                if isinstance(node, ast.ClassDef):
                    owner = decls[-1]["qualified_name"]
                    for method in node.body:
                        if isinstance(method, ast.FunctionDef):
                            decls.append(
                                dict(
                                    name=method.name,
                                    qualified_name=owner + "::" + method.name,
                                    tier="treesitter",
                                    kind="function",
                                    start_line=method.lineno,
                                    end_line=method.end_lineno,
                                )
                            )
        files.append(
            dict(
                path=path,
                indexed_commit=_REV,
                loc=text.count("\n") + 1,
                size_bytes=len(text.encode()),
                declarations=decls,
                links=[],
            )
        )
    for a, b, c, d in links:
        files[a]["links"].append([b, c, d, "calls"])
    result = from_files(
        "main",
        "code-parcel",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"status": "fresh", "commit": _REV},
        },
        include_links=True,
    )
    assert result is not None
    return result


def _check(sources: dict[str, str], query: str, expected: tuple[str, ...], **kwargs: Any) -> None:
    catalog = _catalog(sources, **kwargs)
    local = catalog.with_sources(sources, expected_commit=_REV)
    read = Mock(return_value=sources)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert local and lazy
    for target in (local, lazy):
        assert not target.shortlist(query, expected_commit="c" * 40)
    read.assert_not_called()
    for target in (local, lazy):
        assert target.shortlist(query, expected_commit=_REV) == expected
    if expected:
        assert catalog.source_paths_for(query, expected_commit=_REV)
        read.assert_called_once_with(_REV, tuple(sources))


def test_a_report_can_identify_two_parts_of_a_cross_file_operation():
    _check(_SOURCE, _CREATION, _FILES)
    _check(
        _SOURCE,
        "A shipment contains fragile items. Which helper validates the delivery zone and where does the shipment prepare the label?",
        _FILES[::-1],
    )


@pytest.mark.parametrize("links", [(), ((1, 0, 0, 0),), ((0, 0, 1, 5),)])
def test_a_pair_needs_a_call_in_the_reported_direction(links):
    _check(_SOURCE, _CREATION, (), links=links)


def test_a_reference_in_the_next_function_cannot_support_a_call():
    sources = _SOURCE | {
        _FILES[1]: "def validate_zone(item): return item\n"
        + _SOURCE[_FILES[1]].replace("validate_zone", "inspect_zone")
    }
    _check(sources, _CREATION, ())


def test_multiple_linked_implementations_leave_the_choice_open():
    sources = _SOURCE | {"lib/second.py": _SOURCE[_FILES[1]]}
    _check(sources, _CREATION, (), links=((0, 0, 1, 0), (0, 0, 3, 0)))


@pytest.mark.parametrize(
    "query",
    [
        _CREATION.replace("validates the delivery zone", "charges for a refund"),
        _CREATION.replace("the delivery zone", "the insurance policy"),
        _CREATION.replace("validates", "deletes"),
        _CREATION.replace("which helper", "which test"),
        _CREATION.replace("which helper", "which other file, excluding packing,"),
        _CREATION.replace("which helper", "which external.Lookup"),
        _CREATION + " Where is it used?",
        _CREATION.replace("Where does", "In one file, where does"),
    ],
)
def test_two_claims_need_independent_evidence(query):
    _check(_SOURCE, query, ())


def test_observation_and_failure_belong_to_the_linked_functions():
    sources = _SOURCE | {
        _FILES[0]: (
            "def prepare_shipment(shipment):\n"
            "    from .packing import lookup_region\n"
            "    return shipment.label(lookup_region(shipment.code))\n"
        ),
        _FILES[1]: (
            "def lookup_region(code):\n"
            "    matches = region_codes(code)\n"
            "    if len(matches) != 1:\n"
            "        raise ValueError('Repeated delivery code')\n"
            "    return matches[0]\n"
        ),
    }
    query = (
        "Two shipments have a repeated region code. "
        "Where does the shipment prepare its label and which lookup rejects the repeated delivery code?"
    )
    _check(sources, query, _FILES)
    _check(sources, query.replace("rejects", "prints"), ())
    _check(
        sources,
        query.replace("Two shipments have a repeated region code", "Inspect region codes"),
        (),
    )


def test_uninvoked_nested_function_cannot_supply_the_call():
    nested = (
        "def prepare_shipment(shipment):\n"
        "    def unused():\n"
        "        return shipment.label(validate_zone(shipment.fragile))\n"
        "    return shipment.label(shipment.fragile)\n"
    )
    _check(_SOURCE | {_FILES[0]: nested}, _CREATION, ())


@pytest.mark.parametrize(
    "opening",
    [
        "Trace all shipment labels.",
        "Please walk through shipment labels.",
        "A shipment contains fragile OR rare items.",
        "A fragile shipment needs labels with VAT.",
        "A shipment doesn't contain fragile items.",
        "Please inspect fragile shipment labels.",
        "A shipment has no fragile items.",
    ],
)
def test_extra_requests_and_constraints_do_not_load_source(opening):
    catalog = _catalog(_SOURCE)
    query = opening + _CREATION[_CREATION.index(".") + 1 :]
    assert not catalog.source_paths_for(query, expected_commit=_REV)
    _check(_SOURCE, query, ())


def test_replacing_the_first_operation_does_not_match_unchanged_nouns():
    query = _CREATION.replace("the label", "the fragile label").replace(
        "delivery zone", "delivery service zone"
    )
    _check(_SOURCE, query, _FILES)
    _check(_SOURCE, query.replace("prepare", "discard"), ())


def test_raising_in_an_unrelated_method_does_not_prove_a_constructor_refusal():
    sources = _SOURCE | {
        _FILES[0]: (
            "def prepare_shipment(shipment):\n"
            "    from .packing import Region\n"
            "    return shipment.label(Region(shipment.fragile))\n"
        ),
        _FILES[1]: (
            "class Region:\n"
            "    def __init__(self, code):\n"
            "        self.code = code\n"
            "        if code is None: raise ValueError('Missing code')\n"
            "    def dispose(self):\n"
            "        raise ValueError('Repeated delivery code')\n"
        ),
    }
    _check(
        sources,
        _CREATION.replace("the label", "the fragile label").replace(
            "validates the delivery zone", "rejects the repeated delivery code"
        ),
        (),
    )


@pytest.mark.parametrize(
    "step",
    [
        "Where does the shipment discard fragile labels",
        "How does the shipment discard its fragile label",
        "What about fragile shipment labels",
    ],
)
def test_ambiguous_verb_or_unverified_operation_cannot_supply_a_step(step):
    _check(_SOURCE, _CREATION.replace("Where does the shipment prepare the label", step), ())


def test_coordinated_actions_need_source_on_both_sides():
    _check(_SOURCE, _CREATION.replace("zone?", "zone and prints the receipt?"), ())
    _check(_SOURCE, _CREATION.replace("zone?", "zone and checks the item?"), _FILES)
    _check(_SOURCE, _CREATION.replace("zone?", "zone and checks the invoice?"), ())


def test_a_mixed_checkout_does_not_trigger_a_python_only_read():
    catalog = _catalog(_SOURCE | {"lib/notes.go": "\n"})
    assert not catalog.source_paths_for(_CREATION, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        _CREATION.replace("delivery zone", "invoice and checks the delivery zone"),
        _CREATION.replace("the label", "the invoice").replace(
            "delivery zone", "delivery service zone"
        ),
    ],
)
def test_each_primary_action_needs_its_own_object(query):
    _check(_SOURCE, query, ())


def test_an_ambiguity_is_a_rejection_of_multiple_results():
    sources = _SOURCE | {
        _FILES[0]: (
            "def prepare_shipment(shipment):\n"
            "    from .packing import lookup_region\n"
            "    return shipment.label(lookup_region(shipment.code))\n"
        ),
        _FILES[1]: (
            "def lookup_region(code):\n"
            "    matches = region_codes(code)\n"
            "    if len(matches) > 1:\n"
            "        raise ValueError('Multiple entries. Please supply a region identifier.')\n"
            "    return matches[0]\n"
        ),
    }
    query = (
        "Several shipments share a region identifier. "
        "Where does the shipment prepare its label and which lookup rejects the ambiguity and asks for a region identifier?"
    )
    _check(sources, query, _FILES)
    for expr in ("len(matches) < 1", "len(matches) > 10", "len(matches) == 1"):
        wrong = sources[_FILES[1]].replace("len(matches) > 1", expr)
        _check(sources | {_FILES[1]: wrong}, query, ())


def test_a_second_file_question_can_refer_back_to_the_first_role():
    query = (
        "Which file prepares a fragile shipment label, and which one validates the delivery zone?"
    )
    _check(_SOURCE, query, _FILES)
    _check(_SOURCE, query.replace("validates", "deletes"), ())
    _check(_SOURCE, query.replace("one", "test"), ())
    _check(_SOURCE, query.replace("shipment", "shipment and prints a receipt"), ())


def test_initials_must_match_the_corresponding_function_and_the_module_must_participate():
    source = {
        _FILES[0]: _SOURCE[_FILES[0]].replace("validate_zone", "validate_zip_zone"),
        _FILES[1]: _SOURCE[_FILES[1]]
        .replace("validate_zone", "validate_zip_zone")
        .replace("delivery_service", "delivery_zip_service"),
    }
    query = (
        "I am tracing outgoing parcel dispatch. "
        "Which file prepares a fragile shipment label and which one validates a delivery ZIP zone?"
    )
    _check(source, query, _FILES)
    _check(source, query.replace("ZIP", "VAT"), ())
    _check(source, query.replace("outgoing", "invoices"), ())
    _check(source, query.replace("ZIP ", "").replace("shipment", "VAT shipment"), ())
    _check(source, query.replace("ZIP ", "").replace("shipment", "ZIP shipment"), ())


def test_initials_are_neither_stop_words_nor_plural_nouns():
    query = "Which file prepares a fragile shipment label, and which one validates the CAN delivery zone?"
    _check(_SOURCE, query, ())
    altered = {p: t.replace("validate_zone", "validate_http_zone") for p, t in _SOURCE.items()}
    _check(altered, query.replace("CAN", "HTTP"), _FILES)
    _check(altered, query.replace("CAN", "HTTPS"), ())


_NUMBER = {
    _FILES[0]: """\
from .packing import Number
def format_number(data: Number | str, *, remove_padding: bool = True):
    if isinstance(data, str):
        try:
            data = Number(data)
        except ValueError:
            return str(data)
    return str(data.shorten() if remove_padding else data)
""",
    _FILES[1]: """\
class Number:
    def shorten(self):
        series = self._series
        end = len(series)
        while end > 1 and series[end - 1] == 0:
            end -= 1
        if end == len(series):
            return self
        copy = Number.__new__(Number)
        copy._series = series[:end]
        return copy
""",
    "lib/other.py": "def alternate(): pass\n",
}
_SWITCH = (
    "Follow the choice in format_number to strip trailing zeros to the loop "
    "that retains one series component. Why does 4.0.0 end up as 4?"
)
_EDGE = ((0, 0, 1, 1),)


@pytest.mark.parametrize(
    "question",
    [
        _SWITCH,
        _SWITCH.partition(". ")[0] + ".",
        "Why does format_number turn 0.0 into 0? Trace the decision to remove trailing zeros to the loop that keeps one series component.",
        "I get 3.2 from format_number when I give it 3.2.0. Walk me from the option to trim trailing zeros to the loop that leaves one series component in place.",
    ],
)
def test_a_conditional_call_can_identify_the_loop_and_its_caller(question):
    _check(_NUMBER, question, _FILES, links=_EDGE)


@pytest.mark.parametrize(
    "before,after",
    [
        ("4.0.0", "4.1.0"),
        ("as 4?", "as 4.0?"),
        ("series", "width"),
        ("one", "two"),
        ("retains", "drops"),
        ("trailing", "leading"),
        ("strip", "keep"),
        ("choice", "comment"),
        ("format_number", "alternate"),
        ("zeros", "ones"),
        ("loop", "signature"),
        ("component.", "component and explain errors."),
    ],
)
def test_an_example_must_match_the_operation_and_its_bound(before, after):
    assert before in _SWITCH
    _check(_NUMBER, _SWITCH.replace(before, after), (), links=_EDGE)


@pytest.mark.parametrize(
    "before,after",
    [
        ("remove_padding: bool = True", "remove_padding: bool = False"),
        ("if remove_padding", "if not remove_padding"),
        ("if remove_padding", "if debug"),
        ("data.shorten()", "other.shorten()"),
        ("data = Number(data)", "data = Other(data)"),
        ("else data)", "else other)"),
        ("from .packing", "from .other"),
        ("def format_number", "str = format\ndef format_number"),
        ("class Number:", "len = sum\nclass Number:"),
        ("return copy", "return copy\nNumber.shorten = alternate"),
        ("return copy", "return copy\n    shorten = alternate"),
        ("end > 1", "end > 1.0"),
        ("end - 1", "end - 1.0"),
        ("end -= 1", "end -= 1.0"),
        ("end -= 1", "end -= True"),
        ("copy", "len"),
        ("return copy", "return copy\n    def __init__(self, value): self.shorten = lambda: self"),
        (
            "return copy",
            "return copy\n    def __init__(self, value): setattr(self, 'shorten', other)",
        ),
        (
            "return copy",
            "return copy\n    def __init__(self, value): self.__dict__['shorten'] = other",
        ),
        ("end > 1", "end > 0"),
        ("end > 1", "end > 2"),
        ("end - 1", "end - 2"),
        ("== 0", "!= 0"),
        ("== 0", "== 1"),
        ("end -= 1", "end -= 2"),
        ("series[:end]", "series[end:]"),
        ("series[:end]", "series[:1]"),
        ("copy._series", "copy._width"),
        ("return copy", "return self"),
        ("return copy", "copy._series = self._series\n        return copy"),
        ("if end ==", "if end !="),
        ("len(series)", "len(segments)"),
        ("self._series", "self._width"),
    ],
)
def test_a_matching_name_cannot_replace_the_decision_or_the_returned_slice(before, after):
    changed = {k: v.replace(before, after) for k, v in _NUMBER.items()}
    assert changed != _NUMBER
    changed[_FILES[1]] += "# " + _SWITCH + "\n"
    _check(changed, _SWITCH, (), links=_EDGE)


def test_a_local_base_can_supply_an_attribute_hook():
    for method, expected in (("display", _FILES), ("__getattribute__", ())):
        text = f"class Base:\n    def {method}(self, name): return other\n" + _NUMBER[
            _FILES[1]
        ].replace("class Number:", "class Number(Base):")
        _check(_NUMBER | {_FILES[1]: text}, _SWITCH, expected, links=((0, 0, 1, 3),))


def test_a_slice_trace_requires_the_indexed_call_in_the_forward_direction():
    for links in ((), ((0, 0, 1, 0),), ((1, 1, 0, 0),)):
        _check(_NUMBER, _SWITCH, (), links=links)


@pytest.mark.parametrize(
    "change",
    [
        "setattr(Number, 'shorten', lambda self: self)",
        "Number.__dict__['shorten'] = replacement",
        "delattr(Number, 'shorten')",
        "setattr(Number, '__getattribute__', trap)",
    ],
)
def test_the_importing_module_cannot_replace_the_trim_method(change):
    text = _NUMBER[_FILES[0]] + change + "\n"
    _check(_NUMBER | {_FILES[0]: text}, _SWITCH, (), links=_EDGE)


@pytest.mark.parametrize(
    "field,expected",
    [
        ("_series: tuple[int, ...]", _FILES),
        ("_series = property(get_values, append_zero)", ()),
        ("_series: tuple = property(get_values, append_zero)", ()),
        ("_series: tuple\n    _series = property(get_values, append_zero)", ()),
    ],
)
def test_plain_storage_is_required_even_with_an_inherited_type_hint(field, expected):
    base = f"class Base:\n    {field}\n"
    text = base + _NUMBER[_FILES[1]].replace("class Number:", "class Number(Base):")
    _check(_NUMBER | {_FILES[1]: text}, _SWITCH, expected, links=((0, 0, 1, 2),))

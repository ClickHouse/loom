"""Resolve two requests from the declarations on one catalogued call."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files
from loom.file_handoffs import _inspect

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
                    assert isinstance(owner, str)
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


_NAMED = {
    _FILES[0]: """from . import packing
class Deferred(Entry):
    def __init__(self, tag):
        self.tag = tag
    @property
    def model(self):
        tag = self.tag
        if not isinstance(tag, str):
            raise TypeError()
        else:
            model = packing.resolve(tag, multiple=False)
        return model
""",
    _FILES[1]: """from .errors import DuplicateName
def resolve(key, *, multiple=False):
    try:
        models = _registry[key]
    except KeyError:
        raise DuplicateName('missing')
    if len(models) > 1:
        if multiple:
            return models
        raise DuplicateName('several')
    return models[0]
""",
    "lib/errors.py": "class DuplicateName(Exception): pass\n",
    "examples/sample.py": "class StockModel: pass\n",
}
_NAMED_LINKS = ((0, 2, 1, 0),)
_DUPLICATE = (
    "After I loaded another module with its own StockModel, "
    "outgoing.Deferred('StockModel') started raising DuplicateName. "
    "Where does the entry look up the model by name, and where is the ambiguity flagged?"
)


@pytest.mark.parametrize(
    "question,expected",
    [
        (_DUPLICATE, _FILES),
        (
            'outgoing.Deferred("StockModel") raises DuplicateName. Where is the duplicate name rejected and which method resolves the model by name?',
            _FILES[::-1],
        ),
        (
            "outgoing.Deferred('StockModel') started throwing DuplicateName. How does the entry resolve the model by name, and which function detects the ambiguity?",
            _FILES,
        ),
    ],
)
def test_a_literal_and_exception_are_context_for_a_named_lookup(question, expected):
    assert not _catalog(_NAMED, _NAMED_LINKS).shortlist(question, expected_commit=_REV)
    _check(_NAMED, question, expected, links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("entry", "cache"),
        ("the model", "the template"),
        ("look up", "write"),
        ("by name", "by file"),
        ("DuplicateName", "AnotherException"),
        ("its own StockModel", "its own OtherModel"),
        ("raising", "never raising"),
        ("flagged?", "flagged and logged?"),
        ("flagged?", "flagged? What is the fix?"),
        ("ambiguity", "permission"),
    ],
)
def test_a_diagnostic_cannot_resolve_unrelated_operations(old, new):
    _check(_NAMED, _DUPLICATE.replace(old, new), (), links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "before,after",
    [
        ("multiple=False)", "multiple=True)"),
        ("packing.resolve(tag", "packing.resolve(other"),
        ("tag = self.tag", "tag = self.alt"),
        ("self.tag = tag", "self.tag = other"),
        ("if not isinstance(tag, str)", "if not isinstance(tag, int)"),
        ("len(models) > 1", "len(models) > 0"),
        ("len(models) > 1", "len(other) > 1"),
        ("_registry[key]", "_registry[other]"),
        ("raise DuplicateName('several')", "raise OtherError('several')"),
        ("from . import packing", "from . import remote as packing"),
        ("self, tag):", "other, tag):"),
        ("self, tag):", "self, tag, extra):"),
        ("self.tag = tag", "return\n        self.tag = tag"),
        ("def model(self):", "def model(other):"),
        ("tag = self.tag", "tag = self.tag\n        tag = 'other'"),
        ("tag = self.tag", "tag = self.tag\n        if isinstance(tag, str): return 0"),
        ("tag = self.tag", "return 0\n        tag = self.tag"),
        ("def resolve(key,", "def resolve(key, other,"),
        ("if len(models) > 1:", "if len(models) > True:"),
        ("if len(models) > 1:", "if len(models) > 1.0:"),
        ("from . import packing", "str = bytes\nfrom . import packing"),
        ("from . import packing", "isinstance = lambda *_: False\nfrom . import packing"),
        (
            "from .errors import DuplicateName",
            "len = lambda x: 1\nfrom .errors import DuplicateName",
        ),
        ("if multiple:", "if another:"),
    ],
)
def test_a_lookup_conflict_requires_both_ends_of_the_same_call(before, after):
    sources = {p: t.replace(before, after) for p, t in _NAMED.items()}
    assert sources != _NAMED
    _check(sources, _DUPLICATE, (), links=_NAMED_LINKS)


def test_no_unlinked_or_reversed_pair_from_a_diagnostic():
    for links in ((), ((1, 0, 0, 2),)):
        _check(_NAMED, _DUPLICATE, (), links=links)


@pytest.mark.parametrize(
    "cache,value,expected",
    [
        ("saved", "None", _FILES),
        ("saved", "'fixed'", ()),
        ("tag", "None", ()),
        ("other", "None", ()),
    ],
)
def test_a_string_only_reaches_an_empty_cache(cache, value, expected):
    original = _NAMED[_FILES[0]]
    text = original.replace("self.tag = tag", f"self.tag = tag\n        self.saved = {value}")
    before, _, after = text.partition("        tag = self.tag")
    text = (
        before
        + f"        if not self.{cache}:\n"
        + "\n".join("    " + line for line in ("        tag = self.tag" + after).splitlines())
        + "\n"
    )
    _check(_NAMED | {_FILES[0]: text}, _DUPLICATE, expected, links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "path,extra",
    [
        (_FILES[0], "packing.resolve = other"),
        (_FILES[0], "Deferred = other"),
        (_FILES[0], "    model = other"),
        (_FILES[1], "resolve = other"),
        (_FILES[1], "def resolve(key): return key"),
    ],
)
def test_a_replaced_lookup_is_no_longer_the_linked_call(path, extra):
    _check(_NAMED | {path: _NAMED[path] + extra + "\n"}, _DUPLICATE, (), links=_NAMED_LINKS)


@pytest.mark.parametrize("kind", ["exception", "duplicate name exception", "name conflict error"])
def test_the_mentioned_class_and_exception_can_be_the_requested_files(kind):
    question = f"outgoing.Deferred('item') raises DuplicateName. Which files contain the constructor and the {kind}?"
    catalog = _catalog(_NAMED, _NAMED_LINKS)
    read = Mock(return_value=_NAMED)
    for client in (
        catalog,
        catalog.with_sources(_NAMED, expected_commit=_REV),
        catalog.defer_sources(read, expected_commit=_REV),
    ):
        assert client and client.shortlist(question, expected_commit=_REV) == (
            _FILES[0],
            "lib/errors.py",
        )
    read.assert_not_called()


def test_an_ambiguous_owner_does_not_gain_confidence_after_loading_the_source():
    other = {"other/outgoing.py": "class Deferred: pass\n"}
    _check(_NAMED | other, _DUPLICATE, (), links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "before, after",
    [
        ("self.tag = tag", "if isinstance(tag, str): raise TypeError()\n        self.tag = tag"),
        ("self.tag = tag", "self.tag = tag\n        raise ValueError()"),
        ("@property", "__init__ = other\n    @property"),
        ("return model\n", "return model\nDeferred.model = other\n"),
        ("return models[0]", "return (yield models[0])"),
        ("import DuplicateName", "import DuplicateName\nDuplicateName = KeyError"),
        ("import DuplicateName", "import OtherError as DuplicateName"),
    ],
)
def test_a_lookup_requires_a_constructible_owner_and_a_direct_raise(before, after):
    sources = {
        p: t.replace(before, after) for p, t in _NAMED.items() if not p.startswith("examples/")
    }
    _check(sources, _DUPLICATE, (), links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "extra,expected",
    [
        ("if scope is None: raise TypeError()", ()),
        ("if scope is not None: raise TypeError()", _FILES),
        ("if scope is None and valid: raise TypeError()", ()),
        ("if not helper.accepts(scope): raise TypeError()", ()),
    ],
)
def test_a_default_choice_must_allow_initialization(extra, expected):
    left = _NAMED[_FILES[0]].replace(
        "def __init__(self, tag):", "def __init__(self, tag, *, scope=None):\n        " + extra
    )
    _check(_NAMED | {_FILES[0]: left}, _DUPLICATE, expected, links=_NAMED_LINKS)


def test_a_constructor_cannot_set_a_read_only_property():
    body = _NAMED[_FILES[0]] + "    @property\n    def tag(self): return 'other'\n"
    _check(_NAMED | {_FILES[0]: body}, _DUPLICATE, (), links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "test,linked,expected",
    [
        ("isinstance(items,tuple)", True, _FILES),
        ("isinstance(items,Sequence) and not isinstance(items,(str,bytes))", True, _FILES),
        ("isinstance(items,Sequence) and not isinstance(items,(str,bytes))", False, ()),
        ("isinstance(items,Sequence) and not isinstance(items, (tuple,bytes))", True, ()),
        ("isinstance(items, str)", True, ()),
        ("not isinstance(items,tuple)", True, ()),
        ("isinstance(items,tuple) and len(items)>0", True, ()),
    ],
)
def test_an_optional_collection_must_pass_the_linked_check(test, linked, expected):
    left = "from . import rules\n" + _NAMED[_FILES[0]].replace(
        "def __init__(self, tag):",
        "def __init__(self, tag, *, names=()):\n        if not rules.allowed(names): raise ValueError()\n        self.names = names",
    )
    rule = "from collections.abc import Sequence\ndef allowed(items):\n    return " + test + "\n"
    sources = _NAMED | {_FILES[0]: left, "lib/rules.py": rule}
    _check(sources, _DUPLICATE, expected, links=_NAMED_LINKS + (((0, 1, 4, 0),) if linked else ()))


@pytest.mark.parametrize(
    "question",
    [
        "Which file contains the constructor and which contains the duplicate name exception?",
        "Which contains the constructor and which contains the duplicate name exception?",
    ],
)
def test_the_issue_name_cannot_override_two_requests_for_definitions(question):
    catalog = _catalog(_NAMED, _NAMED_LINKS)
    text = "outgoing.Deferred('item') raises DuplicateName. " + question
    assert catalog.shortlist(text, expected_commit=_REV) == (_FILES[0], "lib/errors.py")


@pytest.mark.parametrize("kind", ["Sequence", "Iterable", "Collection", "Sized"])
def test_an_imported_type_could_already_cover_the_string_argument(kind):
    left = _NAMED[_FILES[0]].replace(
        "tag = self.tag",
        f"from collections.abc import {kind}\n        tag = self.tag\n        if isinstance(tag, {kind}): return tag",
    )
    _check(_NAMED | {_FILES[0]: left}, _DUPLICATE, (), links=_NAMED_LINKS)


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("class Package: pass", _FILES),
        ("Package = str", ()),
        ("class Package: pass\nPackage = str", ()),
        ("@replaced\nclass Package: pass", ()),
        ("class Package(metaclass=Dynamic): pass", ()),
    ],
)
def test_a_local_type_must_exclude_the_string_input(kind, expected):
    left = _NAMED[_FILES[0]].replace(
        "tag = self.tag",
        "from lib.packing import Package\n        tag = self.tag\n        if isinstance(tag, Package): return tag",
    )
    right = _NAMED[_FILES[1]] + kind + "\n"
    _check(_NAMED | {_FILES[0]: left, _FILES[1]: right}, _DUPLICATE, expected, links=_NAMED_LINKS)


def test_a_chained_receiver_can_contain_a_call_or_another_scope() -> None:
    for receiver in ("locate(request)", "(lambda: locate(request))()"):
        fn = ast.parse(f"def send(request): return {receiver}.outbox.deliver(4)").body[0]
        assert isinstance(fn, ast.FunctionDef)
        terms, calls = _inspect(fn, lambda text: iter(text.encode().split()))
        if receiver.startswith("locate"):
            assert terms == {b"locate", b"request", b"outbox", b"deliver", b"call"}
            assert calls == {"locate", "deliver"}
        else:
            assert not terms and not calls

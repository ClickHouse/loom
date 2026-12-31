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
    sources: dict[str, str],
    links: tuple[tuple[int, int, int, int], ...] = ((0, 0, 1, 0),),
    *,
    kind: str = "calls",
    function_kind: str = "function",
    nested: bool = False,
) -> FileCatalog:
    files: list[dict[str, Any]] = []
    for path, text in sources.items():
        decls = []
        for node in ast.parse(text).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                decls.append(
                    {
                        "name": node.name,
                        "qualified_name": path[:-3].replace("/", ".") + "::" + node.name,
                        "tier": "treesitter",
                        "kind": "class"
                        if isinstance(node, ast.ClassDef)
                        else function_kind
                        if not files
                        else "function",
                        "start_line": node.lineno,
                        "end_line": node.end_lineno,
                    }
                )
                if isinstance(node, ast.ClassDef) or nested:
                    owner = decls[-1]["qualified_name"]
                    assert isinstance(owner, str)
                    for method in node.body:
                        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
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
        files[a]["links"].append([b, c, d, kind])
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


@pytest.mark.parametrize(
    "symptom",
    [
        "A shipment of fragile items keeps timing out.",
        "A shipment with fragile items fails outside its delivery zone.",
        "A shipment with fragile items keeps failing.",
    ],
)
def test_an_observed_failure_keeps_the_verified_handoff(symptom):
    _check(
        _SOURCE,
        symptom
        + " Where does the shipment prepare the label and which helper validates the delivery zone?",
        _FILES,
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


_SETTING = (
    "I set ORDER_TRACE=1. Where is the environment setting read, "
    "and how does the caller use the result when the audit flag is omitted?"
)
_DEFAULT_VALUE = (
    "The client receives text/html without a style, yet the receipt uses ITEM-24. "
    "Which helper chooses the default, and which code assigns it to the new receipt?"
)
_CONFIG = {
    _FILES[0]: """from .packing import read_trace

def deliver(audit):
    trace = read_trace()
    if audit is None:
        audit = trace
    send_mail(audit)
""",
    _FILES[1]: """import os

def read_trace():
    value = os.environ.get("ORDER_TRACE")
    return bool(value and value.lower() not in {"0", "no"})
""",
}
_FORMAT = {
    _FILES[0]: """from .packing import choose_style

def make_receipt():
    receipt = Receipt()
    receipt.style = choose_style(receipt.headers)
    return receipt
""",
    _FILES[1]: """def choose_style(headers):
    media, attrs = parse(headers)
    if "style" in attrs:
        return attrs["style"]
    if "text" in media:
        return "ITEM-24"
    return "LABEL-1"
""",
}


@pytest.mark.parametrize(
    ("sources", "query"),
    [
        (_CONFIG, _SETTING),
        (
            _CONFIG,
            _SETTING.replace("caller", "mail").replace(
                "the audit flag is omitted", "I omit the audit option"
            ),
        ),
        (_FORMAT, _DEFAULT_VALUE),
        (
            _FORMAT,
            _DEFAULT_VALUE.replace(
                "Which helper chooses the default", "Where is that default chosen"
            ),
        ),
    ],
)
def test_link_a_default_to_its_assignment(sources: dict[str, str], query: str) -> None:
    _check(sources, query, _FILES[::-1])
    _check(sources, query, (), links=())


@pytest.mark.parametrize(
    ("sources", "query", "file", "old", "new"),
    [
        (_FORMAT, _DEFAULT_VALUE, 0, "receipt.headers", "receipt.payload"),
        (_FORMAT, _DEFAULT_VALUE, 0, "return receipt", "return invoice"),
        (
            _FORMAT,
            _DEFAULT_VALUE,
            0,
            "return receipt",
            "if ok: return invoice\n    else: raise ValueError\n    return receipt",
        ),
        (
            _CONFIG,
            _SETTING,
            0,
            "trace = read_trace()",
            "if audit is None: return\n    trace = read_trace()",
        ),
        (
            _CONFIG,
            _SETTING,
            0,
            "send_mail(audit)",
            "if not audit: return\n    else: raise ValueError\n    send_mail(audit)",
        ),
        (
            _CONFIG,
            _SETTING,
            0,
            "trace = read_trace()",
            "try:\n        return\n    finally:\n        pass\n    trace = read_trace()",
        ),
        (_FORMAT, _DEFAULT_VALUE, 0, "return receipt", "return invoice\n    return receipt"),
        (_FORMAT, _DEFAULT_VALUE, 0, "return receipt", "raise ValueError()\n    return receipt"),
        (_FORMAT, _DEFAULT_VALUE, 0, "return receipt", "receipt.style = None\n    return receipt"),
        (_FORMAT, _DEFAULT_VALUE, 1, "parse(headers)", "parse(other)"),
        (_FORMAT, _DEFAULT_VALUE, 1, "media, attrs", "attrs, media"),
        (_FORMAT, _DEFAULT_VALUE, 1, '"text" in media', '"text" in other'),
        (_FORMAT, _DEFAULT_VALUE, 1, 'attrs["style"]', 'attrs["style"].replace("a", "b")'),
        (_FORMAT, _DEFAULT_VALUE, 1, "media, attrs", "return None\n    media, attrs"),
        (_FORMAT, _DEFAULT_VALUE, 1, '"text" in media', r'"\ud800" in media'),
        (_CONFIG, _SETTING, 0, "send_mail(audit)", "send_mail(trace)"),
        (_CONFIG, _SETTING, 0, "send_mail(audit)", "return trace\n    send_mail(audit)"),
        (_CONFIG, _SETTING, 1, "value.lower()", "override.lower()"),
        (_CONFIG, _SETTING, 1, "value.lower()", "value.lower() or override"),
        (_CONFIG, _SETTING, 1, 'value and value.lower() not in {"0", "no"}', "value and flag"),
        (_FORMAT, _DEFAULT_VALUE, 0, "receipt.headers", "invoice.headers"),
        (_FORMAT, _DEFAULT_VALUE, 0, "receipt.style", "receipt.size"),
        (_FORMAT, _DEFAULT_VALUE, 0, "receipt = Receipt()", "receipt = previous()"),
        (_FORMAT, _DEFAULT_VALUE, 0, ".packing import", ".other import"),
        (_FORMAT, _DEFAULT_VALUE, 0, "def make_receipt():", "def make_receipt(choose_style):"),
        (
            _FORMAT,
            _DEFAULT_VALUE,
            0,
            "def make_receipt():",
            "choose_style = another\ndef make_receipt():",
        ),
        (_FORMAT, _DEFAULT_VALUE, 1, 'attrs["style"]', 'attrs["label"]'),
        (_FORMAT, _DEFAULT_VALUE, 1, '"style" in attrs', '"title" in attrs'),
        (_FORMAT, _DEFAULT_VALUE, 1, '"text" in media', '"image" in media'),
        (_FORMAT, _DEFAULT_VALUE, 1, '"ITEM-24"', '"LABEL-3"  # ITEM-24'),
        (_FORMAT, _DEFAULT_VALUE, 1, 'return "ITEM-24"', 'log("ITEM-24")'),
        (_FORMAT, _DEFAULT_VALUE, 1, 'return "ITEM-24"', 'return "ITEM-25"'),
        (_CONFIG, _SETTING, 0, "audit = trace", "audit = enabled"),
        (_CONFIG, _SETTING, 0, "audit is None", "audit is not None"),
        (_CONFIG, _SETTING, 0, "trace = read_trace()", "trace = other()\n    print(read_trace())"),
        (_CONFIG, _SETTING, 0, "trace = read_trace()", "trace = read_trace()\n    trace = False"),
        (_CONFIG, _SETTING, 0, "def deliver(audit):", "def deliver(audit, read_trace):"),
        (
            _CONFIG,
            _SETTING,
            0,
            "from .packing import read_trace",
            "from .packing import read_trace as fetch",
        ),
        (_CONFIG, _SETTING, 1, "import os", "import mock as os"),
        (_CONFIG, _SETTING, 1, "import os", "import os\nos = mock"),
        (_CONFIG, _SETTING, 1, "import os", "import os\nbool = mock"),
        (_CONFIG, _SETTING, 1, "ORDER_TRACE", "ORDER_DUMP"),
        (_CONFIG, _SETTING, 1, "value and", "setting and"),
        (_CONFIG, _SETTING, 1, "return bool", "return override"),
    ],
)
def test_a_literal_alone_cannot_verify_a_call(
    sources: dict[str, str], query: str, file: int, old: str, new: str
) -> None:
    path = _FILES[file]
    assert old in sources[path]
    _check({**sources, path: sources[path].replace(old, new)}, query, ())


@pytest.mark.parametrize(
    "query",
    [
        _SETTING.replace("I set", "I never set"),
        _SETTING.replace("I set", "I failed to set"),
        _SETTING.replace("I set", "After I set the setting, I failed to set"),
        _SETTING.replace("I set", "I tried to set"),
        _SETTING.replace("I set", "I cannot set"),
        _SETTING.replace("I set", "I didn't set"),
        _SETTING.replace("I set", "After I set").replace("=1.", "=1, show the handler."),
        _SETTING.replace("I set", "After I set").replace(
            "=1.", "=1, opening a file in another directory fails."
        ),
        _SETTING.replace("audit", "debug"),
        _SETTING.replace("ORDER_TRACE", "order_trace"),
        _SETTING.replace("ORDER_TRACE", "APP-ORDER_TRACE"),
        _SETTING.replace("=1", "=1-disabled"),
        _SETTING.replace("ORDER_TRACE", "INVOICE_TRACE"),
        _SETTING.replace("caller", "sender"),
        _SETTING.replace("read,", "read in another file,"),
        _SETTING.replace("flag is omitted", "flag is present"),
        _SETTING.replace("I set", "Find the logs and I set"),
        _SETTING.replace("I set", "I set a flag in another package and I set"),
        _SETTING.replace("?", " and where are the tests?"),
        _SETTING.replace("=1", "=1 and PRINT_DEBUG=1"),
        _SETTING.replace("I set", "I did not set"),
    ],
)
def test_a_setting_question_must_name_the_checked_option(query: str) -> None:
    _check(_CONFIG, query, ())


@pytest.mark.parametrize(
    "query",
    [
        _DEFAULT_VALUE.replace("the receipt uses", "the receipt never uses"),
        _DEFAULT_VALUE.replace("the receipt uses", "the receipt doesn't use"),
        _DEFAULT_VALUE.replace("the receipt uses", "the receipt excludes"),
        _DEFAULT_VALUE.replace("ITEM-24", "ITEM-25"),
        _DEFAULT_VALUE.replace("text/html", "x-text/html"),
        _DEFAULT_VALUE.replace("style", "style-header"),
        _DEFAULT_VALUE.replace("uses", "cannot use"),
        _DEFAULT_VALUE.replace(
            "the receipt uses ITEM-24",
            "the e-receipt uses ITEM-24 and the receipt remains blank",
        ),
        _DEFAULT_VALUE.replace("uses", "fails to use"),
        _DEFAULT_VALUE.replace("uses", "ignores"),
        _DEFAULT_VALUE.replace("style", "section"),
        _DEFAULT_VALUE.replace("text/html", "image/gif"),
        _DEFAULT_VALUE.replace("new receipt", "new invoice"),
        _DEFAULT_VALUE.replace("assigns", "rejects"),
        _DEFAULT_VALUE.replace("uses ITEM-24", "uses ITEM-24 or TYPE-2"),
        _DEFAULT_VALUE.replace("?", " and where is the decoder?"),
        _DEFAULT_VALUE.replace("The client", "The client in another package"),
    ],
)
def test_an_explicit_default_needs_a_matching_report_and_subject(query: str) -> None:
    _check(_FORMAT, query, ())


def test_two_consumers_cannot_resolve_a_setting_question() -> None:
    sources = {**_CONFIG, "lib/other.py": _CONFIG[_FILES[0]].replace("deliver", "archive")}
    _check(sources, _SETTING, (), links=((0, 0, 1, 0), (2, 0, 1, 0)))


@pytest.mark.parametrize(
    "read",
    [
        "return value",
        "return bool(value)",
        'return bool(value and value.lower() in ("yes", "true"))',
    ],
)
def test_a_setting_can_supply_a_default_before_the_caller_passes_the_option(read: str) -> None:
    query = (
        _SETTING.replace("I set", "After I set")
        .replace("=1.", "=1, saving a file sends mail.")
        .replace("caller", "mail")
    )
    sources = {
        _FILES[0]: _CONFIG[_FILES[0]].replace("send_mail(audit)", "send_mail(active=audit)"),
        _FILES[1]: _CONFIG[_FILES[1]].split("return bool")[0] + read + "\n",
    }
    _check(sources, query, _FILES[::-1])
    sources[_FILES[0]] = sources[_FILES[0]].replace(
        "send_mail(active=audit)", "send_mail(False)\n    save(audit)"
    )
    _check(sources, query, ())


def test_the_parsed_value_can_come_from_a_guarded_header() -> None:
    read = (
        _FORMAT[_FILES[1]]
        .replace(
            "    media, attrs = parse(headers)",
            '    raw = headers.get("format")\n    if not raw:\n        return None\n    media, attrs = parse(raw)',
        )
        .replace('attrs["style"]', 'attrs["style"].strip()')
    )
    _check({**_FORMAT, _FILES[1]: read}, _DEFAULT_VALUE, _FILES[::-1])
    for wrong in (
        read.replace("headers.get", "others.get"),
        read.replace("if not raw:", "if raw:"),
        read.replace("parse(raw)", "parse(another)"),
    ):
        _check({**_FORMAT, _FILES[1]: wrong}, _DEFAULT_VALUE, ())


@pytest.mark.parametrize("query", [_SETTING, _DEFAULT_VALUE])
def test_an_inheritance_link_cannot_supply_a_default(query: str) -> None:
    catalog = _catalog(
        {_FILES[0]: "class Credit(Entry): pass\n", _FILES[1]: "class Entry: pass\n"},
        kind="inherits",
    )
    assert len(catalog._links) == 1
    assert not catalog.source_paths_for(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "before",
    [
        "try:\n        if audit is None: raise ValueError\n    except ValueError:\n        return",
        "try:\n        if audit is None: return\n    finally:\n        pass",
        "try:\n        pass\n    finally:\n        if audit is None: return",
        "try:\n        pass\n    except ValueError: pass\n    else:\n        if audit is None: return",
    ],
)
def test_the_missing_option_must_reach_the_call(before: str) -> None:
    caller = _CONFIG[_FILES[0]].replace(
        "trace = read_trace()", before + "\n    trace = read_trace()"
    )
    _check({**_CONFIG, _FILES[0]: caller}, _SETTING, ())


def test_an_unrelated_failure_after_setting_a_value_can_still_locate_the_call() -> None:
    _check(
        _CONFIG,
        _SETTING.replace("I set", "After I set").replace("=1.", "=1, sending a message fails."),
        _FILES[::-1],
    )


def test_fixture_links_do_not_supply_a_default_to_either_reader() -> None:
    src = {
        **_CONFIG,
        _FILES[0]: _CONFIG[_FILES[0]].replace("def deliver", "@pytest.fixture\ndef deliver"),
    }
    catalog = _catalog(src, function_kind="fixture")
    assert catalog._links and not catalog.source_paths_for(_SETTING, expected_commit=_REV)
    _check(src, _SETTING, (), function_kind="fixture")


_ENV_REPORT = "With ORDER_TRACE=1 in my environment, a message is sent. "
_READ_OPTION = (
    "Where is that setting parsed, and what does the mail do with the result "
    "if I leave out the audit flag?"
)
_UNREAD = (
    "I haven't read the payload yet and the receipt already shows ITEM-24, "
    "even though the sender sent text/html with no style. "
)
_APPLY = "Where is this default selected, and where is it set on the new receipt?"


@pytest.mark.parametrize(
    "sources,query",
    [
        (_CONFIG, _ENV_REPORT + _READ_OPTION),
        (
            _CONFIG,
            _ENV_REPORT
            + _READ_OPTION.replace("what does the mail do with", "where does the caller apply"),
        ),
        (_CONFIG, _ENV_REPORT.replace(", a message is sent", "") + _READ_OPTION),
        (_CONFIG, _SETTING.replace("when", "if")),
        (_FORMAT, _UNREAD + _APPLY),
        (_FORMAT, _UNREAD + _APPLY.replace("set on", "on")),
        (
            _FORMAT,
            _UNREAD.replace("I haven't", "We have not").replace("even though", "although") + _APPLY,
        ),
        (_FORMAT, _DEFAULT_VALUE.split(". ")[0] + ". " + _APPLY),
    ],
)
def test_the_report_can_supply_the_environment_or_place_the_default_before_the_input(
    sources: dict[str, str], query: str
) -> None:
    _check(sources, query, _FILES[::-1])
    _check(sources, query, (), links=())


@pytest.mark.parametrize(
    "question",
    [
        _READ_OPTION,
        "I set ORDER_TRACE=1. " + _READ_OPTION,
        _ENV_REPORT.replace("environment", "profile") + _READ_OPTION,
        _ENV_REPORT.replace("a message is sent", "find every caller") + _READ_OPTION,
        _ENV_REPORT.replace("a message", "another module") + _READ_OPTION,
        _ENV_REPORT.replace("ORDER_TRACE", "PAYMENT_TRACE") + _READ_OPTION,
        _ENV_REPORT + _READ_OPTION.replace("mail", "ledger"),
        _ENV_REPORT + _READ_OPTION.replace("audit", "other"),
        _ENV_REPORT + _READ_OPTION.replace("leave out", "set"),
    ],
)
def test_the_environment_must_match_the_named_option_and_its_use(question: str) -> None:
    _check(_CONFIG, question, ())


@pytest.mark.parametrize(
    "question",
    [
        _APPLY,
        _UNREAD.replace("already shows", "doesn't show") + _APPLY,
        _UNREAD.replace("payload", "tests") + _APPLY,
        _UNREAD.replace("ITEM-24", "ITEM-25") + _APPLY,
        _UNREAD.replace("with no", "with some") + _APPLY,
        _UNREAD.replace("style", "color") + _APPLY,
        _UNREAD + _APPLY.replace("receipt", "invoice"),
        _UNREAD + _APPLY.replace("set on", "erased from"),
    ],
)
def test_an_observation_before_the_read_still_needs_a_positive_assignment(question: str) -> None:
    _check(_FORMAT, question, ())

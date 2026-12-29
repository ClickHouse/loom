"""A checked spelling needs a full-match validator and a caller retaining the input."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_RULE = "lib/syntax.py"
_USER = "lib/fields.py"
_OTHER = "lib/extra.py"
_PACKAGE = "lib/__init__.py"
_FIELDS = """\
import re

VALID = re.compile(r"[a-z0-9]|[a-z0-9][a-z0-9._-]*[a-z0-9]", re.ASCII | re.IGNORECASE)

def normalize(value: str, *, strict=False):
    if strict and not VALID.fullmatch(value):
        raise ValueError(value)
    return value.lower().replace("_", "-")
"""
_ORIGINAL = """\
from . import syntax

class Parcel:
    def label(self, raw: str) -> str:
        syntax.normalize(raw, strict=True)
        return raw
"""
_KEPT = {_RULE: _FIELDS, _USER: _ORIGINAL, _PACKAGE: ""}
_CHECK = (
    "Our validator accepts Red_Box as written but rejects Red_Box_. "
    "Which rule forbids the trailing underscore, and why does the accepted label keep its case?"
)
_FOLDED = """
    cleaned = value.strip().casefold()
    result = cleaned.replace("-", ".")
    while ".." in result:
        result = result.replace("..", ".")
    return cast("Reference", result)
"""
_FOLD = "from typing import cast\n" + _FIELDS.partition("    return value")[0] + _FOLDED


def test_a_validator_and_its_caller_with_or_without_an_indexed_call() -> None:
    _check(_KEPT, _CHECK, (_RULE, _USER), links=())
    _check(_KEPT, _CHECK, (_RULE, _USER), links=((1, 1, 0, 0),))
    _check(_KEPT, _CHECK.replace("Red_Box", "Other_Tag"), (_RULE, _USER), links=())


def test_a_report_can_name_the_indexed_class() -> None:
    """A named class keeps a report from the word ranking, not from this check."""
    _check(_KEPT, _CHECK.replace("Our validator", "Our Parcel"), (_RULE, _USER), links=())


def test_the_caller_can_come_first() -> None:
    query = (
        "Our form keeps North-West but rejects North-West-. "
        "Why does the label retain its spelling, and which pattern disallows the last hyphen?"
    )
    _check(_KEPT, query, (_USER, _RULE), links=())


@pytest.mark.parametrize(
    "source",
    [
        _FOLD,
        _FOLD.replace("from typing import cast", "import typing").replace(
            "return cast(", "return typing.cast("
        ),
        _FOLD.replace("from typing import cast", "from typing import cast as typed").replace(
            "return cast(", "return typed("
        ),
        _FOLD.replace('cast("Reference", result)', "result.upper()"),
        _FIELDS.replace("return value.lower()", "other = value.lower()\n    return other"),
    ],
)
def test_transformation_of_a_local_string_does_not_replace_the_input(source: str) -> None:
    _check(_KEPT | {_RULE: source}, _CHECK, (_RULE, _USER), links=())


def test_a_type_annotation_cannot_substitute_for_the_leading_consumer() -> None:
    files = _KEPT | {_RULE: _FOLD.replace('"Reference"', '"Label"')}
    _check(files, _CHECK, (), links=())


def test_a_long_transformation_is_not_partially_checked() -> None:
    source = _FIELDS.replace(
        "    return value", "    value = value.strip()\n" * 8 + "    return value"
    )
    _check(_KEPT | {_RULE: source}, _CHECK, (), links=())


@pytest.mark.parametrize(
    "old,new",
    [
        ('while ".." in result:', 'while "." in result:'),
        ('while ".." in result:', 'while ".." in cleaned:'),
        ('while ".." in result:', 'while ".." not in result:'),
        ('result.replace("..", ".")', 'result.replace("..", "--")'),
        ('result.replace("..", ".")', 'result.replace("..", "...")'),
        ('result.replace("..", ".")', 'cleaned.replace("..", ".")'),
        ("result = result.replace", "cleaned = result.replace"),
        ("result = result.replace", "verify(result)\n        result = result.replace"),
        ("value.strip()", "value.decode()"),
        ("cleaned.replace", "unknown.replace"),
        ("cleaned.replace", 'setattr(value, "text", "") or cleaned.replace'),
        ("from typing import cast", "from other import cast"),
        ("from typing import cast", "from .typing import cast"),
        ("from typing import cast", "from typing import cast as other"),
        ("from typing import cast", "from typing import cast\ncast = other"),
        ("from typing import cast", "def cast(kind, value): return value"),
        ("return cast(", "cast = result\n    return cast("),
        ("return cast(", "assert value.islower()\n    return cast("),
        ('"Reference", result', "factory(), result"),
        ('"Reference", result', '"Reference", verify(result)'),
    ],
)
def test_unsupported_string_operations_do_not_prove_acceptance(old: str, new: str) -> None:
    assert old in _FOLD
    _check(_KEPT | {_RULE: _FOLD.replace(old, new)}, _CHECK, (), links=())


@pytest.mark.parametrize(
    "path,change",
    [
        ("typing.py", "def cast(a,b): return b"),
        ("src/typing/__init__.py", ""),
        ("re.py", ""),
        (_OTHER, "import typing\ntyping.cast = other"),
        (_USER, "syntax.cast = other"),
    ],
)
def test_shadowed_standard_library_dependencies(path: str, change: str) -> None:
    files = _KEPT | {_RULE: _FOLD}
    files[path] = files.get(path, "") + "\n" + change + "\n"
    _check(files, _CHECK, (), links=())


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_RULE, "import re", "import custom as re"),
        (_RULE, "VALID.fullmatch", "VALID.match"),
        (_RULE, "[a-z0-9._-]*", "(.+)+"),
        (_RULE, "re.ASCII | re.IGNORECASE", "re.IGNORECASE | re.VERBOSE"),
        (_RULE, "not VALID", "VALID"),
        (_RULE, "0-9]", "0-9_]"),
        (_RULE, "re.ASCII | re.IGNORECASE", "re.ASCII"),
        (_RULE, "raise ValueError(value)", "return value"),
        (_RULE, "return value.lower()", "return verify(value)"),
        (_RULE, "return value.lower()", "return value.encode()"),
        (_RULE, "return value.lower()", "return (yield value.lower())"),
        (_RULE, "return value.lower()", "assert value.islower()\n    return value.lower()"),
        (_USER, "strict=True", "strict=False"),
        (_USER, "syntax.normalize", "raw = syntax.normalize"),
        (_USER, "return raw", "return raw.lower()"),
        (_USER, "from . import syntax", "from other import syntax"),
        (_USER, "class Parcel:", "syntax.normalize = str\nclass Parcel:"),
    ],
)
def test_the_rule_and_caller_must_agree(path: str, old: str, new: str) -> None:
    assert old in _KEPT[path]
    _check(_KEPT | {path: _KEPT[path].replace(old, new)}, _CHECK, (), links=())


def test_another_consumer_makes_the_spelling_ambiguous() -> None:
    _check(_KEPT | {_OTHER: _ORIGINAL.replace("Parcel", "Package")}, _CHECK, (), links=())


@pytest.mark.parametrize(
    "old,new",
    [
        ("keep its case", "strip its prefix and keep its case"),
        ("keep its case", "fail to keep its case"),
        ("does the accepted label", "doesn't the accepted label"),
        ("does the accepted label", "is the label unable to"),
        ("the accepted label", "the loss of the label"),
        ("does the accepted label", "does the label no longer"),
        ("forbids", "fails to forbid"),
        ("trailing underscore", "first trailing underscore and final digits"),
        ("trailing", "leading"),
        ("trailing", "leading and trailing"),
        ("trailing underscore", "trailing underscores and hyphens"),
        ("its case", "its case and remove the prefix"),
        ("keep its case", "keep its length"),
        ("validator accepts", "validator rejects"),
        ("Red_Box_", "Red_Box2"),
        ("Red_Box_", "red_box_"),
        ("rejects", "accepts"),
    ],
)
def test_a_nearby_rule_cannot_explain_different_observations(old: str, new: str) -> None:
    _check(_KEPT, _CHECK.replace(old, new), (), links=())


def test_a_spelling_does_not_relax_the_passage_reader_gate() -> None:
    catalog = _catalog(_KEPT, links=())
    read = Mock(return_value=_KEPT)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred and not deferred.shortlist("Red_Box or Red_Box_", expected_commit=_REV)
    read.assert_not_called()


def test_a_catalog_without_a_corresponding_call_does_not_walk_source() -> None:
    files = _KEPT | {_USER: _ORIGINAL.replace("strict=True", "strict=False")}
    with patch("loom.file_spelling_pairs.source_tree") as tree:
        _check(files, _CHECK, (), links=())
        tree.assert_not_called()


@pytest.mark.parametrize(
    "path,addition",
    [
        (_USER, "Parcel.label = lambda self, raw: raw"),
        (_USER, "Parcel.label.__code__ = (lambda self, raw: raw.lower()).__code__"),
        (_USER, "Parcel.__init__ = install"),
        (_USER, "Parcel.__bases__ = (Parent,)"),
        (_USER, "Parcel.__getattribute__ = other"),
        (_USER, "ns = locals()\nns['syntax'] = another"),
        (_USER, "read = globals\nread()['syntax'] = another"),
        (_RULE, "ns = globals()\nns['normalize'] = lambda value, *, strict=False: value"),
        (_RULE, "from builtins import globals as ns\nns()['VALID'] = other"),
        (_RULE, "ns = vars()\nns['normalize'] = other"),
        (_RULE, "ns = normalize.__globals__\nns['VALID'] = other"),
        (_RULE, "ns = getattr(normalize, '__globals__')\nns['VALID'] = other"),
        (_USER, "import builtins\nns = getattr(builtins, 'globals')()\nns['syntax'] = other"),
        (_OTHER, "from . import syntax\nns = syntax.normalize.__globals__\nns['VALID'] = other"),
        (_RULE, "setattr(normalize, '__code__', other.__code__)"),
        (_RULE, "VALID = another_pattern"),
        (_PACKAGE, "def __getattr__(name): return other"),
        (_PACKAGE, "syntax = other"),
        (_RULE, "re.compile = other"),
        (_USER, "setattr(syntax, key, other)"),
        (_USER, "syntax.VALID = syntax.re.compile('.*')"),
        (_USER, 'setattr(syntax, "VALID", other)'),
        (_USER, "syntax.re.compile = another"),
        (_USER, "syntax.re.IGNORECASE = 0"),
        (_RULE, "from . import fields\nfields.Parcel = another"),
        (_OTHER, "from . import syntax\nsyntax.normalize = other"),
        (_OTHER, "from . import syntax as s\nsetattr(s, key, other)"),
    ],
)
def test_a_replaced_binding_cannot_supply_spelling_evidence(path: str, addition: str) -> None:
    changed = _KEPT | {path: _KEPT.get(path, "") + "\n" + addition + "\n"}
    _check(changed, _CHECK, (), links=())


def test_an_inherited_initializer_can_shadow_the_method() -> None:
    files = _KEPT | {
        _OTHER: "class Parent:\n    def __init__(self):\n        self.label = str.lower\n",
        _USER: "from .extra import Parent\n" + _ORIGINAL.replace("Parcel:", "Parcel(Parent):"),
    }
    _check(files, _CHECK, (), links=())


@pytest.mark.parametrize(
    "imports,valid",
    [
        ("import typing\nfrom typing import Generic", True),
        ("import typing\nfrom other import Generic", False),
        ("import typing\nfrom typing import Generic\nGeneric = replaced", False),
        ("import other as typing\nfrom typing import Generic", False),
    ],
)
def test_only_a_verified_generic_base_is_transparent(imports: str, valid: bool) -> None:
    user = imports + '\nT = typing.TypeVar("T", covariant=True)\n'
    user += _ORIGINAL.replace("Parcel:", "Parcel(Generic[T]):")
    _check(_KEPT | {_USER: user}, _CHECK, (_RULE, _USER) if valid else (), links=())


def test_a_call_needs_the_exact_declaration_span() -> None:
    catalog = _catalog(_KEPT, links=())
    (row,) = catalog._owners["normalize"]
    stale = replace(
        catalog, _owners={**catalog._owners, "normalize": (replace(row, end=row.end + 1),)}
    )
    local = stale.with_sources(_KEPT, expected_commit=_REV)
    assert local and not local.shortlist(_CHECK, expected_commit=_REV)


def test_a_returning_check_can_reject_by_raising() -> None:
    guard = """\
    if not raw:
        raise ValueError()
    try:
        syntax.normalize(raw, strict=True)
    except ValueError:
        raise TypeError()
    else:
        return raw
"""
    user = _ORIGINAL.partition("        syntax.normalize")[0] + "".join(
        "    " + line for line in guard.splitlines(keepends=True)
    )
    _check(_KEPT | {_USER: user}, _CHECK, (_RULE, _USER), links=())


@pytest.mark.parametrize("mutation", ["", "untyped", "escape"])
def test_a_dictionary_writable_by_an_unrelated_receiver(mutation: str) -> None:
    source = """\

class Box:
    pass

class Property:
    def __get__(self, box: Box, owner):
        fields = box.__dict__
        fields[self.key] = self.value
"""
    if mutation == "untyped":
        source = source.replace("box: Box", "box")
    if mutation == "escape":
        source += "        publish(fields)\n"
    _check(
        _KEPT | {_USER: _ORIGINAL + source}, _CHECK, () if mutation else (_RULE, _USER), links=()
    )


def test_a_large_checkout_cannot_supply_spelling_evidence() -> None:
    files = _KEPT | {f"lib/notes{i}.py": "#" + "α" * 110_000 + "\n" for i in range(5)}
    _check(files, _CHECK, (), links=())


@pytest.mark.parametrize("competing", [False, True])
def test_a_character_class_needs_the_reported_consumer(competing: bool) -> None:
    query = (
        "Our invoice reader accepts LOT_CODE but rejects LOT_CODE_. "
        "Which pattern rejects the last underscore, and why does the invoice reader retain the original spelling?"
    )
    files = {
        _PACKAGE: "",
        _RULE: """\
import re

FORMAT = re.compile(r"[A-Z]|[A-Z][A-Z_]*[A-Z]")
def check_identifier(identifier, *, enforce=False):
    if enforce and not FORMAT.fullmatch(identifier):
        raise ValueError(identifier)
    return identifier.lower()
""",
        _USER: """\
from . import syntax
def read_invoice(identifier):
    syntax.check_identifier(identifier, enforce=True)
    return identifier
""",
    }
    if competing:
        files[_OTHER] = 'def invoice_reader(record): return record.invoice_code("LOT_CODE")\n'
    _check(files, query, () if competing else (_RULE, _USER), links=())


def test_a_sibling_writing_its_own_instance_does_not_patch_the_validator() -> None:
    extra = """\
from . import syntax
class Other:
    def store(self, key, value):
        setattr(self, key, value)
"""
    _check(_KEPT | {_OTHER: extra}, _CHECK, (_RULE, _USER), links=())

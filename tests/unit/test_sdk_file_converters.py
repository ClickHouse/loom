"""Converter lookup needs the key, the import and the guard on the converted input."""

from __future__ import annotations

import ast
from unittest.mock import Mock

import pytest
from loom.file_converters import entries
from loom.file_sources import _terms

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_TABLE = "parcel/rates.py"
_IMPL = "parcel/convert.py"
_SOURCE = {
    _TABLE: (
        "from . import convert\n"
        "class Parcel:\n"
        "    formats = {'weight_kg': convert.read_weight_kg}\n"
        "    def unpack(self, unit, amount):\n"
        "        return self.formats[unit](amount)\n"
    ),
    _IMPL: (
        "def read_weight_kg(amount):\n"
        "    if amount is None:\n"
        "        raise TypeError('missing')\n"
        "    total = int(amount)\n"
        "    return total * 1000\n"
    ),
    "parcel/__init__.py": "",
}
_ASK = (
    "A Parcel record uses weight_kg. "
    "Which converter rejects null values before scaling the input to grams?"
)


@pytest.mark.parametrize(
    ("guard", "label", "result"),
    [
        ("amount is None", "null values", "total * 1000"),
        ("amount == 0", "zero", "total * 1000"),
        ("isinstance(amount, bool)", "booleans", "total * 1000"),
        ("amount is True or amount is False", "boolean inputs", "wrap(total * 1000)"),
    ],
)
@pytest.mark.parametrize("bare", [True, False])
def test_a_class_table_references_a_guarded_conversion(
    guard: str, label: str, result: str, bare: bool
) -> None:
    files = dict(_SOURCE)
    files[_IMPL] = files[_IMPL].replace("amount is None", guard).replace("total * 1000", result)
    if bare:
        files[_TABLE] = (
            files[_TABLE]
            .replace("from . import convert", "from .convert import read_weight_kg")
            .replace("convert.read", "read")
        )
    catalog = _catalog(files, links=())
    query = _ASK.replace("null values", label)
    read = Mock(return_value=files)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    eager = catalog.with_sources(files, expected_commit=_REV)
    assert lazy and eager
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    assert catalog.source_paths_for(query, expected_commit=_REV) == tuple(files)
    for lookup in (lazy, eager, lazy):
        assert lookup.shortlist(query, expected_commit=_REV) == (_IMPL,)
    assert not catalog._links
    read.assert_called_once_with(_REV, tuple(files))
    assert "missing" not in repr(eager._converters)


@pytest.mark.parametrize(
    ("part", "before", "after"),
    [
        (_TABLE, "from . import convert", "from somewhere import convert"),
        (_TABLE, "from . import convert", "from . import convert\nconvert = other"),
        (_TABLE, "    formats", "    convert=other\n    formats"),
        (_TABLE, "'weight_kg':", "'weight_kg': other, 'weight_kg':"),
        (_TABLE, "'weight_kg':", "**other, 'weight_kg':"),
        (_TABLE, "'weight_kg':", "'size_kg':"),
        (_TABLE, "    def unpack", "    formats.clear()\n    def unpack"),
        (_TABLE, "    def unpack", "    formats['weight_kg'] = other\n    def unpack"),
        (_TABLE, "class Parcel", "@decorate\nclass Parcel"),
        (_TABLE, "class Parcel", "class ParcelAgain"),
        (_IMPL, "amount is None", "amount is not None"),
        (_IMPL, "amount is None", "other is None"),
        (_IMPL, "raise TypeError('missing')", "return TypeError('missing')  # not a raise"),
        (_IMPL, "int(amount)", "int(other)"),
        (_IMPL, "total * 1000", "other * 1000"),
        (_IMPL, "total * 1000", "total / 1000"),
        (_IMPL, "total * 1000", "total * 100"),
        (_IMPL, "total * 1000", "total"),
        (_IMPL, "def read", "@decorate\ndef read"),
        (_IMPL, "def read", "int = other\ndef read"),
        ("parcel/__init__.py", "", "convert = object()"),
    ],
)
def test_a_reference_alone_cannot_establish_the_answer(part: str, before: str, after: str) -> None:
    files = {**_SOURCE, part: _SOURCE[part].replace(before, after)}
    catalog = _catalog(files, links=())
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local
    assert not local.shortlist(_ASK, expected_commit=_REV)


@pytest.mark.parametrize(
    "extra",
    [
        "Parcel.formats['weight_kg'] = other\n",
        "dict.clear(Parcel.formats)\n",
        "dict.update(Parcel.formats, weight_kg=int)\n",
        "attr='formats'\nsetattr(Parcel,attr,{})\n",
        "Parcel.formats.clear()\n",
        "Parcel.formats = {}\n",
        "convert.read_weight_kg = other\n",
    ],
)
def test_a_replacement_in_a_sibling_disqualifies_the_entry(extra: str) -> None:
    files = {**_SOURCE, "parcel/settings.py": extra}
    catalog = _catalog(files, links=())
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_ASK, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        _ASK.replace("Parcel", "Packet"),
        _ASK.replace("before", "after"),
        _ASK.replace("before", "and where before"),
        _ASK.replace("rejects", "never rejects"),
        _ASK.replace("grams", "meters"),
        _ASK.replace("uses", "rejects zero and uses"),
    ],
)
def test_unresolved_or_contradictory_requests_do_not_load_the_checkout(query: str) -> None:
    catalog = _catalog(_SOURCE, links=())
    read = Mock(return_value=_SOURCE)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


def test_ambiguous_tables_or_stale_spans_do_not_pick_a_converter() -> None:
    files = {
        **_SOURCE,
        _TABLE: _SOURCE[_TABLE].replace(
            "    formats =", "    alternate = {'weight_kg': convert.read_weight_kg}\n    formats ="
        ),
    }
    catalog = _catalog(files, links=())
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_ASK, expected_commit=_REV)
    for path in (_TABLE, _IMPL):
        modified = {**_SOURCE, path: "\n" + _SOURCE[path]}
        assert not entries(_catalog(_SOURCE, links=()), modified, {}, _terms)


@pytest.mark.parametrize("phrase", ["weight_kg", "kilogram weights", "weight_gross_kg"])
@pytest.mark.parametrize("check", ["amount == 0", "other(amount)"])
def test_a_shorter_key_cannot_repair_a_failed_guard(phrase: str, check: str) -> None:
    original = _SOURCE[_IMPL]
    files = {
        **_SOURCE,
        _TABLE: _SOURCE[_TABLE]
        .replace("import convert", "import convert, generic")
        .replace(
            "convert.read_weight_kg}", "convert.read_weight_kg, 'weight': generic.read_weight}"
        ),
        _IMPL: original.replace("amount is None", check),
        "parcel/generic.py": original.replace("read_weight_kg", "read_weight"),
    }
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_ASK.replace("weight_kg", phrase), expected_commit=_REV)


def test_an_explicit_key_has_to_match_in_full() -> None:
    local = _catalog(_SOURCE, links=()).with_sources(_SOURCE, expected_commit=_REV)
    assert local and not local.shortlist(
        _ASK.replace("weight_kg", "weight_gross_kg"), expected_commit=_REV
    )


@pytest.mark.parametrize(
    "part,before,after",
    [
        (_TABLE, "    formats =", "    global formats\n    formats ="),
        (_IMPL, "def read", "def patch():\n    global bool\n    bool = str\npatch()\ndef read"),
        (_IMPL, "def read", "def patch():\n    global int\n    int = str\npatch()\ndef read"),
        (_IMPL, "total = int", "bool = int"),
        (_IMPL, "total = int", "int = int"),
        (_IMPL, "total = int", "isinstance = int"),
        (_IMPL, "amount", "bool"),
    ],
)
def test_redirected_tables_and_hidden_builtins_are_not_evidence(
    part: str, before: str, after: str
) -> None:
    files = {**_SOURCE, _IMPL: _SOURCE[_IMPL].replace("amount is None", "isinstance(amount, bool)")}
    files[part] = files[part].replace(before, after)
    if after.endswith(" = int"):
        files[_IMPL] = files[_IMPL].replace("return total", "return " + after.partition(" ")[0])
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(
        _ASK.replace("null values", "booleans"), expected_commit=_REV
    )


def test_an_escaped_surrogate_in_a_literal_does_not_break_source_lookup() -> None:
    files = {**_SOURCE, _TABLE: _SOURCE[_TABLE].replace("'weight_kg'", r"'weight_kg\ud800'")}
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_ASK, expected_commit=_REV)


@pytest.mark.parametrize("name", ["isinstance", "bool", "int"])
def test_a_write_to_the_helper_module_can_shadow_a_builtin(name: str) -> None:
    files = {
        **_SOURCE,
        _IMPL: _SOURCE[_IMPL].replace("amount is None", "isinstance(amount, bool)"),
        _TABLE: _SOURCE[_TABLE].replace("class Parcel:", f"convert.{name} = str\nclass Parcel:"),
    }
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(
        _ASK.replace("null values", "booleans"), expected_commit=_REV
    )


@pytest.mark.parametrize(
    ("part", "before", "after"),
    [
        (_TABLE, "{'weight_kg': convert.read_weight_kg}", "convert.read_weight_kg"),
        (_IMPL, "if amount is None:", "if not amount:"),
        (_IMPL, "raise TypeError('missing')", "return 0"),
    ],
)
def test_files_that_cannot_hold_a_match_are_not_parsed(
    monkeypatch: pytest.MonkeyPatch, part: str, before: str, after: str
) -> None:
    files = {**_SOURCE, part: _SOURCE[part].replace(before, after)}
    catalog = _catalog(files, links=())
    whole = _catalog(_SOURCE, links=())
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(ast, "parse", parse)
    assert not entries(catalog, files, {}, _terms)
    parse.assert_not_called()
    assert entries(whole, _SOURCE, {}, _terms)

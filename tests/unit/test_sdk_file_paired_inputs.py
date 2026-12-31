"""Pair a conversion with a second operation on the named result class."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _catalog, _listing

_OWNER = """class Shipment:
    def __init__(self, raw):
        decoded = decode(raw)
        if decoded.label is not None:
            self.label = Label.__new__(Label)
            self.label.content = normalize(decoded.label)
"""
_RESULT = """class Label:
    def render(self, mode):
        current_printer = default_printer()
        if mode == "packing_slip":
            current_printer |= options()
        return current_printer

    def __str__(self):
        if self._text is None:
            self._text = format_content(self.content)
        return self._text
"""
_FILES = {"src/orders.py": _OWNER, "src/display.py": _RESULT}
_SETTINGS = (
    "For a queued delivery, where in Shipment is the decoded value turned into a label object? "
    "I also need the part of Label that sets printer defaults when rendering a packing slip."
)
_CACHE = (
    "Which files should I read to see how Shipment builds a label from an already decoded "
    "expression and how Label caches its printable form?"
)


@pytest.mark.parametrize(
    "query",
    [
        _SETTINGS,
        _CACHE,
        "Where does Shipment create a label from a decoded value "
        "and where does Label apply printer defaults when rendering a packing slip?",
    ],
)
def test_both_owners_need_source_evidence(query: str) -> None:
    catalog = _catalog(_listing(_FILES))
    reader = Mock(return_value=_FILES)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit="b" * 40)
    reader.assert_not_called()
    assert local.shortlist(query, expected_commit=_COMMIT) == tuple(_FILES)
    reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    ("query", "before", "after"),
    [
        (_SETTINGS, "Label.__new__(Label)", "Other.__new__(Other)"),
        (_SETTINGS, "decoded.label is not None", "raw.label is not None"),
        (_SETTINGS, "normalize(decoded.label)", "normalize(raw.label)"),
        (_SETTINGS, 'mode == "packing_slip"', 'mode != "packing_slip"'),
        (_SETTINGS, "current_printer |=", "current_paper |="),
        (_SETTINGS, "current_printer |= options()", "current_printer = None"),
        (_SETTINGS, "current_printer |= options()", "current_printer = options()"),
        (_SETTINGS, "default_printer()", "printer()  # default_printer()"),
        (_SETTINGS, "def render(", "def print("),
        (_SETTINGS, "default_printer()", "default_paper()"),
        (_SETTINGS, "current_printer =", "other_printer ="),
        (_SETTINGS, "default_printer()", 'get("default_printer()")'),
        (_CACHE, "self._text is None", "self._text is not None"),
        (_CACHE, "return self._text", "return self.content"),
        (_CACHE, "self._text =", "self._other ="),
        (_CACHE, "format_content(self.content)", "None"),
    ],
)
def test_both_actions_must_match_their_own_method(query: str, before: str, after: str) -> None:
    files = {path: source.replace(before, after) for path, source in _FILES.items()}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _SETTINGS.replace("label object", "stamp object"),
        _SETTINGS.replace("sets printer", "never sets printer"),
        _SETTINGS.replace("Label that", "Label under billing that"),
        _SETTINGS.replace("queued delivery", "test fixture"),
        _SETTINGS.replace("queued delivery", "billing module"),
        _SETTINGS.replace("queued delivery", "legacy branch"),
        _SETTINGS.replace("decoded value", "decoded invoice"),
        _CACHE + " Find the other writer.",
        _SETTINGS.replace("printer defaults", "printer defaults and sends receipts"),
        _CACHE.replace("and how", "but not how"),
        _CACHE.replace("printable form", "printable form in tests"),
        _CACHE.replace("Shipment", "Parcel"),
    ],
)
def test_unsupported_requests_skip_the_read(query: str) -> None:
    reader = Mock(side_effect=AssertionError)
    index = _catalog(_listing(_FILES)).defer_sources(reader, expected_commit=_COMMIT)
    assert index
    assert not index.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize("where", [0, 1])
@pytest.mark.parametrize("cause", ["missing", "duplicate", "stale", "nested"])
def test_each_declaration_needs_one_direct_owner(where: int, cause: str) -> None:
    files = _FILES.copy()
    path = tuple(files)[where]
    if cause == "duplicate":
        files["src/copy.py"] = files[path]
    rows = _listing(files)
    declarations = rows[where]["declarations"]
    if cause == "missing":
        del declarations[1]
    elif cause == "stale":
        declarations[1]["end_line"] -= 1
    elif cause == "nested":
        declarations[0]["qualified_name"] = declarations[0]["qualified_name"].replace(
            "::", "::Nested::"
        )
    catalog = _catalog(rows)
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_SETTINGS, expected_commit=_COMMIT)


def test_a_constructor_can_take_the_checked_input_directly() -> None:
    owner = _OWNER.partition("Label.__new__")[0] + "Label(decoded.label)\n"
    files = {**_FILES, "src/orders.py": owner}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_CACHE, expected_commit=_COMMIT) == tuple(files)


def test_a_cast_preserves_the_value_updated_for_the_requested_mode() -> None:
    result = _RESULT.replace("default_printer()", "cast(Printer, default_printer())")
    files = {**_FILES, "src/display.py": result}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_SETTINGS, expected_commit=_COMMIT) == tuple(files)
    other = _SETTINGS.replace("packing slip", "shipping manifest")
    assert not local.shortlist(other, expected_commit=_COMMIT)

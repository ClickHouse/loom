"""A class can contribute only its own handler, field copy or match condition."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_COPY = """class Importer:
    def from_blob(self, record, body):
        record.raw = body
        record.title = record.raw.title
        return record
"""
_RETRY = """class Record:
    def read(self):
        if isinstance(self.title, bytes):
            try:
                text = self.title.decode("utf-8")
            except UnicodeDecodeError:
                text = self.title.decode("latin-1")
            return text
        return self.title
"""
_CATCH = """class Reader:
    def load(self, item):
        try:
            return convert(item)
        except UnicodeDecodeError as error:
            raise self.fail("invalid_utf8") from error
"""
_PATTERN = """class Predicate:
    def validate(self, value):
        if self.pattern.match(value) is None:
            raise ValueError()
        return value
"""
_ORIGIN = "Where does Importer get the title"
_FALLBACK = "which encoding does Record try if the bytes are not valid UTF-8"
_READING = _ORIGIN + ", and " + _FALLBACK + "?"
_FAILURE = "How does Reader report a decoding failure"
_MATCH = "where does Predicate check for a match at the start of the text"
_CHECKS = _FAILURE + " and " + _MATCH + "?"


def _check(query: str, first: str, second: str, expected: tuple[str, ...]) -> None:
    sources = dict(zip(_PAIR, (first, second), strict=True))
    catalog = _catalog(_listing(sources))
    reader = Mock(return_value=sources)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert lazy and eager
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    reader.assert_not_called()
    assert eager.shortlist(query, expected_commit=_COMMIT) == expected
    assert lazy.shortlist(query, expected_commit=_COMMIT) == expected
    if expected:
        reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "origin, fallback, report",
    [
        (_ORIGIN, _FALLBACK, ""),
        (_ORIGIN, _FALLBACK, "Our logs show an unexpected title in an IO error. "),
        (_ORIGIN, _FALLBACK, "A warning in my log shows a short title. "),
        (
            _ORIGIN.replace("get the title", "pull that title from"),
            "if the bytes fail to decode as UTF-8, what encoding does Record use",
            "The title looks unusual. ",
        ),
        (
            _ORIGIN.replace("get", "copy"),
            "what codec does Record try when these bytes aren't valid utf8",
            "Our title contains accents. ",
        ),
    ],
)
def test_copy_and_retry_require_the_same_field(origin: str, fallback: str, report: str) -> None:
    _check(report + origin + ", and " + fallback + "?", _COPY, _RETRY, _PAIR)
    _check(
        report
        + fallback[0].upper()
        + fallback[1:]
        + " and "
        + origin[0].lower()
        + origin[1:]
        + "?",
        _COPY,
        _RETRY,
        _PAIR[::-1],
    )


@pytest.mark.parametrize(
    "error, pattern, report",
    [
        (_FAILURE, _MATCH, ""),
        (
            _FAILURE.replace("report a decoding failure", "signal a decode error"),
            "where does Predicate test whether the input starts with a match",
            "My reader rejects invalid UTF-8 but accepts trailing spaces. ",
        ),
        (
            _FAILURE,
            "how does Predicate check if the string begins with a match",
            "Our filter allows suffixes but flags invalid utf8. ",
        ),
    ],
)
def test_failure_and_start_check_are_independent(error: str, pattern: str, report: str) -> None:
    _check(report + error + " and " + pattern + "?", _CATCH, _PATTERN, _PAIR)
    _check(report + pattern + " and " + error + "?", _CATCH, _PATTERN, _PAIR[::-1])


@pytest.mark.parametrize(
    "old,new",
    [
        ("record.raw.title", "record.raw.subtitle"),
        ("record.raw.title", "source.raw.title"),
        ("record.title =", "record.summary ="),
        ("utf-8", "ascii"),
        ("latin-1", "UTF_8"),
        ("latin-1", "unknown-codec"),
        ('text = self.title.decode("latin-1")', 'text = self.body.decode("latin-1")'),
        ('text = self.title.decode("latin-1")', 'other = self.title.decode("latin-1")'),
        ("UnicodeDecodeError", "LookupError"),
    ],
)
def test_copy_and_retry_cannot_come_from_another_operand(old: str, new: str) -> None:
    assert old in _COPY + _RETRY
    _check(_READING, _COPY.replace(old, new), _RETRY.replace(old, new), ())


@pytest.mark.parametrize(
    "old,new",
    [
        ("match(value)", "search(value)"),
        ("match(value)", "fullmatch(value)"),
        ("match(value)", "match(value, 3)"),
        ("is None", "is not None"),
        ("raise ValueError()", "return False"),
        ("UnicodeDecodeError", "ValueError"),
        ('raise self.fail("invalid_utf8") from error', 'return self.fail("invalid_utf8")'),
        ("convert(item)", "None"),
        ("self.pattern", "self.cache"),
    ],
)
def test_the_direct_methods_must_handle_both_failures(old: str, new: str) -> None:
    assert old in _CATCH + _PATTERN
    _check(_CHECKS, _CATCH.replace(old, new), _PATTERN.replace(old, new), ())


@pytest.mark.parametrize(
    "query",
    [
        _READING.replace("Importer", "Unknown"),
        _READING.replace("Record", "Importer"),
        _READING.replace("the title", "that title"),
        _READING.replace("get the title", "ignore the title"),
        _READING.replace("UTF-8", "UTF-8 in another file"),
        "Find the caller. " + _READING,
        "The body is empty. " + _READING,
        "Our title uses ASCII. " + _READING,
        _CHECKS.replace("start", "end"),
        _CHECKS.replace("match", "match in tests"),
        _CHECKS.replace("?", " and what does the caller return?"),
        "The tests reject invalid UTF-8. " + _CHECKS,
    ],
)
def test_an_extra_request_or_scope_cannot_trigger_the_read(query: str) -> None:
    catalog = _catalog(_listing(dict(zip(_PAIR, (_COPY + _CATCH, _RETRY + _PATTERN), strict=True))))
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)


def test_names_and_comments_cannot_supply_the_handler() -> None:
    _check(_CHECKS, _CATCH.replace("return convert(item)", 'return "convert(item)"'), _PATTERN, ())
    _check(_READING, _COPY.replace("record.title =", "# record.title ="), _RETRY, ())
    _check("The reader reports invalid ASCII. " + _CHECKS, _CATCH, _PATTERN, ())


def test_nested_and_competing_methods_do_not_resolve_the_action() -> None:
    nested = _PATTERN.replace("        if ", "        def run():\n            if ").replace(
        "            raise", "                raise"
    )
    _check(_CHECKS, _CATCH, nested, ())
    _check(
        _READING,
        _COPY,
        _RETRY + _RETRY[_RETRY.index("    def") :].replace("def read", "def other"),
        (),
    )


def test_the_source_span_must_still_match_the_direct_method() -> None:
    sources = dict(zip(_PAIR, (_COPY, _RETRY), strict=True))
    catalog = _catalog(_listing(sources))
    changed = {**sources, _PAIR[0]: "\n" + _COPY.removesuffix("\n")}
    eager = catalog.with_sources(changed, expected_commit=_COMMIT)
    assert eager
    assert not eager.shortlist(_READING, expected_commit=_COMMIT)


def test_compound_names_cannot_prove_the_copy() -> None:
    question = _READING.replace("Importer", "BlobImporter").replace("Record", "LogRecord")
    first = _COPY.replace("Importer", "BlobImporter")
    second = _RETRY.replace("Record", "LogRecord")
    _check(question, first, second, _PAIR)
    _check(question, first.replace("raw.title", "raw.id"), second, ())


def test_classes_in_another_directory_cannot_supply_a_missing_owner() -> None:
    files = {_PAIR[0]: _COPY, _PAIR[1]: _RETRY, "lib/other.py": _RETRY}
    catalog = _catalog(_listing(files))
    assert not catalog.source_paths_for(_READING, expected_commit=_COMMIT)

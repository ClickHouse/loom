"""A class can contribute only its own handler, field copy or match condition."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from loom import file_class_handlers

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
        ("latin-1", "iso88591"),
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


def test_unrelated_methods_skip_handler_scope_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    sources = {
        _PAIR[0]: """class Reader:
    def load(self, item):
        value = item.raw.title
        try:
            return convert(value)
        except ValueError:
            return item
""",
        _PAIR[1]: """class Predicate:
    def validate(self, item):
        self.last = item
        if item.size is None:
            raise ValueError()
        return item
""",
    }
    catalog = _catalog(_listing(sources))
    for name in ("_bindings", "_scope", "replacements"):
        monkeypatch.setattr(file_class_handlers, name, Mock(side_effect=AssertionError(name)))
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local and len(local._branches.direct) == 2 and not local._handlers


def test_a_match_in_an_else_arm_still_checks_writes_in_other_classes() -> None:
    text = _PATTERN.replace(
        "if self.pattern", "if empty(value): return None\n        elif self.pattern"
    )
    _check(_CHECKS, _CATCH, text, _PAIR)
    change = "class Setup:\n    def install(self):\n        Predicate.validate = other\n"
    _check(_CHECKS, _CATCH, text + change, ())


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
    files = _listing(sources)
    files[0]["declarations"][1]["end_line"] -= 1
    catalog = _catalog(files)
    assert catalog.source_paths_for(_READING, expected_commit=_COMMIT)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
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


@pytest.mark.parametrize(
    "pattern",
    ["test for a match at the start of the text", "test whether the input starts with a match"],
)
def test_the_verb_test_still_means_a_check_with_two_compound_names(pattern: str) -> None:
    first = _CATCH.replace("Reader", "ItemReader")
    second = _PATTERN.replace("Predicate", "TextPredicate")
    left = _FAILURE.replace("Reader", "ItemReader")
    right = "where does TextPredicate " + pattern
    _check(left + " and " + right + "?", first, second, _PAIR)
    _check(right + " and " + left + "?", first, second, _PAIR[::-1])
    _check(left + " and " + right.replace("test ", "test  ") + "?", first, second, _PAIR)
    _check(
        left + " and " + right.replace("test ", "write tests to check ") + "?", first, second, ()
    )


def test_a_passive_request_cannot_be_used_as_an_observation() -> None:
    files = {_PAIR[0]: _CATCH, _PAIR[1]: _PATTERN, "lib/helper.py": "class Helper:\n    pass\n"}
    catalog = _catalog(_listing(files))
    question = "The definition of Helper must be included. " + _CHECKS
    assert not catalog.source_paths_for(question, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert lazy and not lazy.shortlist(question, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize("operand", ["None", "True", "0", "42", "self", "other"])
def test_only_a_method_input_supports_the_prefix_check(operand: str) -> None:
    _check(_CHECKS, _CATCH, _PATTERN.replace("match(value)", f"match({operand})"), ())


def test_a_typed_input_is_still_an_argument() -> None:
    _check(_CHECKS, _CATCH, _PATTERN.replace("self, value", "self, value: str"), _PAIR)


def test_an_earlier_exit_cannot_support_a_later_operation() -> None:
    _check(
        _READING,
        _COPY.replace("record.title =", "return record\n        record.title ="),
        _RETRY,
        (),
    )
    _check(_READING, _COPY, _RETRY.replace("try:", "raise ValueError()\n            try:"), ())
    _check(_CHECKS, _CATCH.replace("try:", "return None\n        try:"), _PATTERN, ())
    _check(
        _CHECKS,
        _CATCH,
        _PATTERN.replace("if self.pattern", "return value\n        if self.pattern"),
        (),
    )


def test_compound_names_do_not_erase_a_conflicting_codec() -> None:
    query = "Our title uses ASCII. " + _READING.replace("Importer", "BlobImporter").replace(
        "Record", "LogRecord"
    )
    _check(
        query, _COPY.replace("Importer", "BlobImporter"), _RETRY.replace("Record", "LogRecord"), ()
    )


def test_a_report_can_describe_a_code_as_input() -> None:
    query = "Our reader accepts characters after a valid code. " + _CHECKS
    _check(query, _CATCH, _PATTERN, _PAIR)
    _check("The source code must be included. " + _CHECKS, _CATCH, _PATTERN, ())


@pytest.mark.parametrize(
    "before",
    [
        'value = "constant"',
        "if value:\n            return True\n        else:\n            return False",
        "if (True): return value",
    ],
)
def test_prefix_requires_an_unchanged_input_and_reachable_check(before: str) -> None:
    changed = _PATTERN.replace("if self.pattern", before + "\n        if self.pattern")
    _check(_CHECKS, _CATCH, changed, ())


def test_a_parenthesized_false_guard_cannot_supply_the_check() -> None:
    changed = _PATTERN.replace(
        "if self.pattern", "if (False):\n            if self.pattern"
    ).replace("            raise", "                raise")
    _check(_CHECKS, _CATCH, changed, ())


@pytest.mark.parametrize("auxiliary", ["does not", "doesn't", "doesn’t", "didn't"])
def test_a_negated_report_cannot_supply_the_handler(auxiliary: str) -> None:
    _check(f"The reader {auxiliary} report invalid UTF-8. " + _CHECKS, _CATCH, _PATTERN, ())


def test_no_reader_is_needed_when_a_class_has_no_indexed_method() -> None:
    sources = {_PAIR[0]: "class Reader:\n    pass\n", _PAIR[1]: _PATTERN}
    catalog = _catalog(_listing(sources))
    assert not catalog.source_paths_for(_CHECKS, expected_commit=_COMMIT)


@pytest.mark.parametrize("oversized", [False, True])
def test_unavailable_checks_preserve_compound_names(
    oversized: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = {
        _PAIR[0]: _COPY.replace("Importer", "BlobImporter"),
        _PAIR[1]: _RETRY.replace("Record", "LogRecord"),
    }
    query = _READING.replace("Importer", "BlobImporter").replace("Record", "LogRecord")
    if oversized:
        for i in range(4):
            sources[f"lib/auxiliary{i}.py"] = "#" * (256 * 1024)
    else:
        monkeypatch.setattr("loom.file_behaviors._parser", lambda _: None)
    catalog = _catalog(_listing(sources))
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and lazy
    for owner in (catalog, eager, lazy):
        assert owner.shortlist(query, expected_commit=_COMMIT) == _PAIR
    reader.assert_not_called()


@pytest.mark.parametrize(
    "replacement",
    [
        "except UnicodeDecodeError as self:",
        "except LookupError:",
    ],
)
def test_retry_needs_an_unchanged_receiver_and_exception(replacement: str) -> None:
    _check(_READING, _COPY, _RETRY.replace("except UnicodeDecodeError:", replacement), ())


def test_exception_must_not_be_rebound_in_the_module() -> None:
    _check(_READING, _COPY, "UnicodeDecodeError = LookupError\n" + _RETRY, ())


def test_unmodeled_try_cannot_establish_a_later_match() -> None:
    altered = _PATTERN.replace(
        "if self.pattern",
        "try:\n            return value\n        finally:\n            pass\n        if self.pattern",
    )
    _check(_CHECKS, _CATCH, altered, ())


def test_the_condition_precedes_both_exits() -> None:
    changed = _PATTERN.replace("        return value", "        else:\n            return value")
    _check(_CHECKS, _CATCH, changed, _PAIR)


@pytest.mark.parametrize("codec", ["UTF-16LE", "UTF-16-BE", "other-utf16", "utf16x"])
def test_a_longer_codec_name_cannot_confirm_the_first_decoder(codec: str) -> None:
    question = f"Our title uses {codec}. " + _READING.replace("UTF-8", "UTF-16")
    _check(question, _COPY, _RETRY.replace("utf-8", "utf-16"), ())


@pytest.mark.parametrize(
    "replacement",
    [
        "    def load_default(self, item): return item\n    load = load_default\n",
        "    del load\n",
        "Reader.load = other\n",
    ],
)
def test_a_replaced_handler_cannot_supply_the_location(replacement: str) -> None:
    _check(_CHECKS, _CATCH + replacement, _PATTERN, ())


def test_a_nested_try_can_exit_on_every_path_before_the_match() -> None:
    source = _PATTERN.replace(
        "        if self.pattern",
        """        if value:
            try:
                return int(value)
            except ValueError:
                return False
        else:
            return None
        if self.pattern""",
    )
    _check(_CHECKS, _CATCH, source, ())


def test_parenthesized_field_reads_do_not_depend_on_comments() -> None:
    source = _COPY.replace("record.raw.title", "(record.raw.title)")
    for comment in ("", "# .match\n"):
        _check(_READING, source + comment, _RETRY, _PAIR)


def test_type_overloads_before_the_implementation_are_not_replacements() -> None:
    second = _PATTERN.replace(
        "    def validate",
        """    @typing.overload
    def validate(self, value: str) -> str: ...
    @typing.overload
    def validate(self, value: bytes) -> bytes: ...
    def validate""",
    )
    sources = dict(zip(_PAIR, (_CATCH, "import typing\n" + second), strict=True))
    files = _listing(sources)
    # The index retains the concrete declaration.
    del files[1]["declarations"][1:3]
    catalog = _catalog(files)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local and local.shortlist(_CHECKS, expected_commit=_COMMIT) == _PAIR


def test_only_a_global_in_the_class_can_redirect_the_method() -> None:
    changed = _CATCH.replace("    def load", "    global load\n    def load")
    _check(_CHECKS, changed, _PATTERN, ())
    for unrelated in (
        "class Other:\n    global load\n    load = None\n",
        "    def reset(self):\n        global load\n        load = None\n",
    ):
        _check(_CHECKS, _CATCH + unrelated, _PATTERN, _PAIR)


def test_an_indented_comment_is_part_of_the_indexed_range() -> None:
    source = _CATCH + "        # End of input.\n"
    sources = dict(zip(_PAIR, (source, _PATTERN), strict=True))
    files = _listing(sources)
    for row in files[0]["declarations"]:
        row["end_line"] = len(source.splitlines())
    catalog = _catalog(files)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(Mock(return_value=sources), expected_commit=_COMMIT)
    assert local and local.shortlist(_CHECKS, expected_commit=_COMMIT) == _PAIR
    assert lazy and lazy.shortlist(_CHECKS, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize(
    "alias", ["US-ASCII", "us_ascii", "ASCII-encoded bytes", "US-ASCII-encoded text"]
)
def test_the_report_can_use_an_alias_for_the_first_decoder(alias: str) -> None:
    report = f"Our title uses {alias}. "
    _check(report + _READING, _COPY, _RETRY, ())
    question = report + _READING.replace("UTF-8", "ASCII")
    _check(question, _COPY, _RETRY.replace("utf-8", "ascii"), _PAIR)


@pytest.mark.parametrize(
    "guard",
    [
        "True or value",
        "value or 1",
        "value or not False",
        "not (False and value)",
        "True or (value and self)",
        "(True or value) is True",
        "(False and value) is False",
        "bool(True or value)",
        "True if True else value",
    ],
)
def test_a_name_in_a_short_circuited_test_does_not_make_a_later_match_reachable(guard: str) -> None:
    changed = _PATTERN.replace(
        "        if self.pattern", f"        if {guard}: return value\n        if self.pattern"
    )
    _check(_CHECKS, _CATCH, changed, ())


@pytest.mark.parametrize(
    "prefix,guard",
    [
        ("", "False and self.title"),
        ("", "not True and self.title"),
        ("from typing import TYPE_CHECKING\n", "TYPE_CHECKING"),
        ("import typing as t\n", "t.TYPE_CHECKING"),
        ("from typing import TYPE_CHECKING as checking\n", "checking and self.title"),
    ],
)
def test_a_disabled_retry_cannot_supply_evidence(prefix: str, guard: str) -> None:
    changed = prefix + _RETRY.replace("isinstance(self.title, bytes)", guard)
    _check(_READING, _COPY, changed, ())


def test_a_private_method_can_also_be_replaced_by_its_mangled_name() -> None:
    first = _CATCH.replace("def load", "def __load") + "Reader._Reader__load = other\n"
    _check(_CHECKS, first, _PATTERN, ())


def test_a_hyphenated_encoding_in_the_report_must_match_the_error() -> None:
    _check("The reader reports invalid ASCII-encoded text. " + _CHECKS, _CATCH, _PATTERN, ())
    _check("The reader reports invalid UTF-8-encoded text. " + _CHECKS, _CATCH, _PATTERN, _PAIR)
    _check("Our title uses ASCII-only bytes. " + _READING, _COPY, _RETRY, ())

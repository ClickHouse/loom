"""Identifier rules per language, and the whole-word scan a rename plan reads unparsed
files with."""

from __future__ import annotations

import pytest

from server.code.domain.identifiers import (
    identifier_columns,
    invalid_reason,
    is_valid_identifier,
    word_regex,
)

JS_GRAMMARS = ("typescript", "tsx", "javascript")


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("Account", ""),
        ("_private", ""),
        ("naïve", ""),
        ("match", ""),  # soft keywords stay names
        ("case", ""),
        ("type", ""),
        ("_", ""),
        ("class", "reserved_word"),
        ("None", "reserved_word"),
        ("async", "reserved_word"),
        ("1st", "not_an_identifier"),
        ("a-b", "not_an_identifier"),
        ("a b", "not_an_identifier"),
        ("$x", "not_an_identifier"),
        ("", "not_an_identifier"),
        ("ﬁle", "not_nfkc"),  # U+FB01 folds to "fi"
        ("ｃｌａｓｓ", "not_nfkc"),  # full-width letters fold to the keyword
        ("__init__", "dunder_name"),
    ],
)
def test_python_new_names(name: str, reason: str) -> None:
    assert invalid_reason(name, "python", old="Foo") == reason
    assert is_valid_identifier(name, "python") == (reason in ("", "dunder_name"))


def test_python_same_name_dunder_old_and_mangling() -> None:
    assert invalid_reason("Foo", "python", old="Foo") == "same_name"
    assert invalid_reason("eq", "python", old="__eq__", scope="member") == "dunder_name"
    # A leading __ on a member turns mangling on or off: refused either way, for members only.
    assert invalid_reason("__x", "python", old="_x", scope="member") == "mangled_name"
    assert invalid_reason("x", "python", old="__x", scope="member") == "mangled_name"
    assert invalid_reason("__y", "python", old="__x", scope="member") == ""
    assert invalid_reason("__x", "python", old="_x", scope="module") == ""
    assert invalid_reason("__x", "python", old="_x", scope="nested") == ""


@pytest.mark.parametrize("lang", JS_GRAMMARS)
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("$x", ""),
        ("_x", ""),
        ("x$y", ""),
        ("$", ""),
        ("x‌", ""),  # ZWNJ continues a name
        ("x‍y", ""),
        ("café", ""),
        ("1x", "not_an_identifier"),
        ("a-b", "not_an_identifier"),
        ("‌x", "not_an_identifier"),
        ("", "not_an_identifier"),
        ("default", "reserved_word"),
        ("class", "reserved_word"),
        ("await", "reserved_word"),
        ("let", "reserved_word"),
        ("implements", "reserved_word"),
        ("arguments", "reserved_word"),
        ("eval", "reserved_word"),
        ("from", ""),  # contextual keywords stay names
        ("of", ""),
        ("async", ""),
    ],
)
def test_js_new_names(lang: str, name: str, reason: str) -> None:
    assert invalid_reason(name, lang, old="Foo") == reason
    assert is_valid_identifier(name, lang) == (reason == "")


def test_ts_type_reserved_words_apply_to_type_kinds_in_typescript_only() -> None:
    for kind in ("class", "interface", "type", "enum"):
        for lang in ("typescript", "tsx"):
            assert invalid_reason("string", lang, kind=kind, old="Foo") == "reserved_word"
        assert invalid_reason("string", "javascript", kind=kind, old="Foo") == ""
    assert invalid_reason("string", "typescript", kind="function", old="foo") == ""
    assert invalid_reason("unknown", "typescript", kind="const", old="foo") == ""
    assert is_valid_identifier("string", "typescript")


@pytest.mark.parametrize("lang", JS_GRAMMARS)
def test_js_member_machinery_names_are_reserved_as_old_and_new(lang: str) -> None:
    for name in ("constructor", "prototype", "__proto__"):
        assert invalid_reason(name, lang, old="save", scope="member") == "reserved_word"
        assert invalid_reason("save", lang, old=name, scope="member") == "reserved_word"
        assert invalid_reason(name, lang, old="save", scope="module") == ""
    assert invalid_reason("Foo", lang, old="Foo") == "same_name"


def test_an_unknown_language_has_no_rules() -> None:
    with pytest.raises(ValueError, match="no identifier rules for 'go'"):
        is_valid_identifier("x", "go")


def test_identifier_columns_match_the_exact_name_only() -> None:
    text = "Foo foo FooBar Foo_ _Foo Fooé $Foo\nx = Foo()  # Foo\n"
    # `$Foo` is `Foo` after a `$` in Python, one name in JavaScript; `é` is two bytes.
    assert identifier_columns(text, "Foo", "python") == [(1, 0), (1, 32), (2, 4), (2, 13)]
    assert identifier_columns(text, "Foo", "javascript") == [(1, 0), (2, 4), (2, 13)]
    assert identifier_columns(text, "foo", "python") == [(1, 4)]
    assert identifier_columns(text, "FooBar", "python") == [(1, 8)]
    assert identifier_columns(text, "Bar", "python") == []


def test_identifier_columns_are_byte_columns_on_any_line_ending() -> None:
    text = "é = Foo\r\n\r\n\n  Foo.x\n"
    assert identifier_columns(text, "Foo", "python") == [(1, 5), (4, 2)]
    assert identifier_columns("Foo", "Foo", "python") == [(1, 0)]
    assert identifier_columns("", "Foo", "python") == []


def test_word_regex_reads_a_js_name_literally() -> None:
    pattern = word_regex("a$b", "javascript")
    assert [m.start() for m in pattern.finditer(b"a$b ab a$bc xa$b (a$b)")] == [0, 18]

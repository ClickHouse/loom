"""Name Unicode characters in questions about source branches."""

from __future__ import annotations

import pytest
from loom.file_catalog import from_files

_REV = "8" * 40
_PATH = "src/PageEncoder.java"
_QUERY = (
    "With JSON escaping enabled, the encoder escapes Unicode leftwards and rightwards arrows. "
    "Which branch handles them?"
)
_TOGGLE = (
    "I turned off JSON escaping, but the encoder still escapes the Unicode leftwards arrow "
    "and rightwards arrow. Which branch takes care of both?"
)
_BOTH = (
    "I switched on JSON escaping and the encoder still escapes both the Unicode leftwards arrow "
    "and the Unicode rightwards arrow. Could you show me the branch responsible?"
)
_BODY = r"""  private void emit(String text) {
    String[] table = jsonMode ? JSON_TABLE : BASIC;
    for (int i = 0; i < text.length(); i++) {
      char ch = text.charAt(i);
      String out;
      if (ch < 128) {
        out = table[ch];
      } else if (ch == '\u2190') {
        out = "\\u2190";
      } else if (ch == '\u2192') {
        out = "\\u2192";
      } else {
        continue;
      }
      sink.append(out);
    }
  }"""


def _local(body=_BODY, *, other="  public void emit() {\n  }", second=False, **metadata):
    sources = {}
    files = []
    for name, method in (("PageEncoder", body), ("OtherEncoder", other)):
        path = "src/" + name + ".java"
        sources[path] = text = "class " + name + " {\n" + method + "\n}\n"
        decl = dict(
            name="emit",
            qualified_name=f"src.{name}::{name}.emit",
            kind="function",
            tier="treesitter",
            start_line=2,
            end_line=2 + method.count("\n"),
        )
        if path == _PATH:
            decl.update(metadata)
        declarations = [decl]
        if second and path == _PATH:
            declarations.append(
                dict(decl, name="show", qualified_name="src.PageEncoder::PageEncoder.show")
            )
        files.append(
            dict(
                path=path,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                indexed_commit=_REV,
                declarations=declarations,
            )
        )
    catalog = from_files(
        "org",
        "code-test",
        dict(files=files, total=2, truncated=False, as_of=dict(status="fresh", commit=_REV)),
    )
    assert catalog
    local = catalog.with_sources(sources, expected_commit=_REV)
    assert local
    return local, sources


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _TOGGLE,
        _BOTH,
        _BOTH.replace("the Unicode rightwards arrow", "rightwards arrow"),
        _BOTH.replace("Could you show me", "Find"),
        _TOGGLE.replace("I turned off", "We switched on").replace("but", "yet"),
        _TOGGLE.replace("still ", "").replace("takes care of both", "handles them"),
        _QUERY.replace("escapes", "still escapes").replace("them", "both characters"),
        _QUERY.replace("With JSON escaping enabled", "Even with JSON escaping disabled").replace(
            "them", "those two characters"
        ),
        "Where does the encoder escape Unicode rightwards arrow and leftwards arrow?",
        "Which branch escapes the Unicode leftwards and rightwards arrows?",
        "Where does PageEncoder escape the Unicode leftwards arrow?",
    ],
)
def test_unicode_names_identify_the_writing_branch_in_eager_and_deferred_catalogs(query):
    local, sources = _local()
    assert not local.catalog.shortlist(query, expected_commit=_REV)
    assert local.shortlist(query, expected_commit=_REV) == (_PATH,)
    assert not local.shortlist(query, expected_commit="a" * 40)
    assert "jsonMode" not in repr(local)
    assert "2190" not in repr(local)
    calls = []

    def loader(revision, paths):
        calls.append((revision, paths))
        return sources

    lazy = local.catalog.defer_sources(loader, expected_commit=_REV)
    assert lazy
    assert not lazy.shortlist(query, expected_commit="e" * 40)
    assert not calls
    assert lazy.shortlist(query, expected_commit=_REV) == (_PATH,)
    assert calls == [(_REV, tuple(sources))]


def test_full_character_names_also_work_without_a_shared_suffix():
    body = _BODY.replace("2190", "2014").replace("2192", "00a9")
    local, _ = _local(body)
    assert local.shortlist(
        "Where does the encoder escape Unicode em dash and copyright sign?", expected_commit=_REV
    ) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        _BOTH.replace("the encoder", "the decoder"),
        _BOTH.replace("and the Unicode rightwards arrow", "and a rightwards arrow in another file"),
        _BOTH.replace("on JSON", "on Plain"),
        _BOTH.replace("and the Unicode rightwards arrow", "and the Unicode leftwards arrow"),
        _BOTH.replace("responsible?", "responsible for decoding?"),
        _BOTH.replace("still escapes", "no longer escapes"),
        _QUERY.replace("encoder", "decoder"),
        _QUERY.replace("JSON", "Markdown"),
        _QUERY.replace("rightwards", "downwards"),
        _QUERY.replace("rightwards", "other"),
        _QUERY.replace("leftwards", "rightwards"),
        _QUERY.replace("escapes", "does not escape"),
        _QUERY.replace("them", "them in tests"),
        _QUERY.replace("enabled", "enabled and folded"),
        _QUERY.replace("them", "them and logs the result"),
        _QUERY + " What about the input?",
        "Where does the encoder decode Unicode leftwards and rightwards arrows?",
        "Which branches escape Unicode leftwards and rightwards arrows in different files?",
        "Where does the encoder escape the Unicode leftwards arrow in examples?",
    ],
)
def test_unproved_targets_and_extra_requests_do_not_use_the_escape_branch(query):
    local, _ = _local()
    assert not local.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        _TOGGLE.replace("JSON", "Markdown"),
        _TOGGLE.replace("turned off", "did not turn off"),
        _TOGGLE.replace("but", "but with JSON mode enabled,"),
        _TOGGLE.replace("but", "but with CSV mode enabled,"),
        _TOGGLE.replace("I turned off JSON escaping, but ", ""),
        _TOGGLE.replace("encoder", "decoder"),
        _TOGGLE.replace("still escapes", "no longer escapes"),
        _TOGGLE.replace("escapes", "decodes"),
        _TOGGLE.replace("rightwards", "leftwards"),
        _TOGGLE.replace("rightwards", "downwards"),
        _TOGGLE.replace(" and rightwards arrow", ""),
        _TOGGLE.replace("both?", "both in tests?"),
        _TOGGLE.replace("both?", "both and records the result?"),
    ],
)
def test_a_mode_change_cannot_replace_evidence_for_both_characters(query):
    local, sources = _local()
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_REV)
    assert deferred
    for client in (local, deferred):
        assert not client.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "changes",
    [
        dict(body=_BODY.replace("jsonMode", "webMode")),
        dict(body=_BODY.replace(r'"\\u2190"', r'"\\u2192"')),
        dict(body=_BODY.replace(r"== '\u2190'", r"!= '\u2190'")),
        dict(body=_BODY.replace("out = ", "word = ", 1)),
        dict(body=_BODY.replace("append(out)", "append(ch)")),
        dict(body=_BODY.replace("else if (ch == ", "else if (another == ", 1)),
        dict(body=_BODY.replace("      sink", '      out = "X";\n      sink')),
        dict(body=_BODY.replace("      sink", "      continue;\n      sink")),
        dict(body=_BODY.replace("    for (", "    if (jsonMode) return;\n    for (")),
        dict(body=_BODY.replace("    for (", "    /*\n    for (").replace("  }", "  }\n    */", 1)),
        dict(body='  String sample = """\n' + _BODY + '\n  """;'),
        dict(body=_BODY.replace("  private void emit(", "  private void send(")),
        dict(tier="scip"),
        dict(start_line=3),
        dict(end_line=9),
        dict(qualified_name="src.Other::Other.emit"),
        dict(other=_BODY),
    ],
)
def test_ambiguous_or_incomplete_escape_mappings_do_not_choose_a_file(changes):
    local, _ = _local(**changes)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "body",
    [
        _BODY.replace("ch < 128", "ch < 50000"),
        _BODY.replace("table[ch]", "table[x]"),
        _BODY.replace("table[ch]", "another[ch]"),
        _BODY.replace("table[ch]", "table[ch];\n        throw new Error()"),
        _BODY.replace("char ch =", "char ignored ="),
        _BODY.replace("char ch = text.charAt(i);", "char ch = '1';"),
        _BODY.replace("      sink", "      if (unrelated) { out = null; }\n      sink"),
        _BODY.replace("ch < 128", "ch == ch"),
        _BODY.replace("    for (", "    table = BASIC;\n    for ("),
        _BODY.replace("jsonMode ? JSON_TABLE : BASIC", "jsonMode ? BASIC : BASIC"),
        _BODY.replace("for (int i = 0; i < text.length(); i++)", "for (int i = 0; !jsonMode; i++)"),
    ],
)
def test_the_mode_must_select_the_table_for_the_same_character(body):
    local, _ = _local(body)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_an_unavailable_optional_parser_leaves_the_normal_catalog_usable(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    local, _ = _local()
    assert not local.shortlist(_QUERY, expected_commit=_REV)
    assert local.catalog.source_paths


@pytest.mark.parametrize(
    ("code", "label"),
    [
        ("00A0", "no-break space"),
        ("2042", "asterism"),
        ("2122", "trade mark sign"),
        ("03BB", "Greek small letter lamda"),
        ("0627", "Arabic letter alef"),
        ("2642", "male sign"),
        ("02DA", "ring above"),
        ("3002", "ideographic full stop"),
        ("20AC", "euro sign"),
        ("2602", "umbrella"),
    ],
)
def test_a_single_escape_needs_no_table_when_no_mode_was_requested(code, label):
    # These characters have unrelated scripts and names. No table is supplied.
    method = r"""  void emit(String input) {
    for (int j = 0; j < input.length(); ++j) {
      char scalar = input.charAt(j);
      String token;
      if (scalar == '\uXXXX') {
        token = "\\uXXXX";
      } else {
        continue;
      }
      output.write(token);
    }
  }""".replace("XXXX", code)
    local, _ = _local(method)
    assert local.shortlist(f"Which branch escapes Unicode {label}?", expected_commit=_REV) == (
        _PATH,
    )
    assert not local.shortlist(
        f"With custom mode enabled, which branch escapes Unicode {label}?", expected_commit=_REV
    )


def test_genuine_escapes_in_an_unsupported_rival_are_not_unique():
    local, _ = _local(other=_BODY.replace("void emit", "void write"))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_second_class_cannot_supply_half_a_character_pair():
    first = _BODY.replace("2190", "2014")
    local, _ = _local(first, other=_BODY.replace("2192", "2013"))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "second",
    [
        _BODY.replace(r"'\u2190'", "0x2190").replace(r"'\u2192'", "0x2192"),
        _BODY.replace(r"'\u2190'", "'←'").replace(r"'\u2192'", "'→'"),
    ],
)
def test_outputs_can_compete_even_if_the_input_is_not_escaped(second):
    local, _ = _local(other=second)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "source",
    [
        _BODY.replace("    for (", "    String[] spare = table = BASIC;\n    for ("),
        _BODY.replace("for (int i = 0;", "int i = 0;\n    for (table = BASIC;"),
        _BODY.replace("i < text.length()", "i < 0"),
        _BODY.replace("i < text.length()", "i < other.length()"),
        _BODY.replace("i < text.length()", "i < none").replace(
            "    for (", "    int none = 0;\n    for ("
        ),
        _BODY.replace("i++", "i--"),
        _BODY.replace("charAt(i)", "charAt(first)"),
    ],
)
def test_unrelated_loop_bounds_and_table_overwrites_are_unsupported(source):
    local, _ = _local(source)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_two_branches_on_the_same_line_can_be_in_different_methods():
    a = _BODY.replace("2192", "2013")
    b = _BODY.replace("2190", "2014").replace("emit(", "show(")
    local, _ = _local(" ".join((a + " " + b).split()), second=True)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("error", [OSError, TypeError, ValueError])
def test_incompatible_java_grammar_does_not_break_catalog_setup(error, monkeypatch):
    import tree_sitter_java

    def fail():
        raise error("unsupported Java grammar")

    monkeypatch.setattr(tree_sitter_java, "language", fail)
    local, _ = _local()
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_one_character_name_takes_precedence_over_its_two_parts():
    query = "Which branch escapes Unicode Latin capital letter U with diaeresis and macron?"
    parts = _BODY.replace("2190", "00DC").replace("2192", "00AF")
    whole = _BODY.replace("2190", "01D5").replace("2192", "01D6")
    local, _ = _local(parts, other=whole)
    assert local.shortlist(query, expected_commit=_REV) == ("src/OtherEncoder.java",)
    assert not _local(parts)[0].shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize("update", ["i++, table = BASIC", "i++, i = 0"])
def test_a_second_loop_update_invalidates_the_escape_scan(update):
    local, _ = _local(_BODY.replace("i++)", update + ")"))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("after", ["table = BASIC;", "i--;", "text = other;", "break;"])
def test_a_write_does_not_hide_a_later_change_to_the_loop(after):
    local, _ = _local(_BODY.replace("sink.append(out);", "sink.append(out); " + after))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("escaped", [r"\u000a", r"\uuu000D", r"\u000A"])
def test_java_unicode_translation_can_end_a_comment_before_tokenization(escaped):
    body = _BODY.replace("      sink", "      //" + escaped + ' out = "??";\n      sink')
    assert not _local(body)[0].shortlist(_QUERY, expected_commit=_REV)


def test_a_character_can_be_written_by_concatenating_two_constants():
    other = _BODY.replace(r'"\\u', r'"\\u" + "')
    assert not _local(other=other)[0].shortlist(_QUERY, expected_commit=_REV)


_FLUSH = _BODY.replace("    for (", "    int start = 0;\n    for (").replace(
    "      sink.append(out);",
    """      if (start < i) {
        sink.write(text, start, i - start);
      }
      sink.write(out);
      start = i + 1;""",
)


def test_a_flush_can_only_advance_the_start_of_the_unwritten_range():
    assert _local(_FLUSH)[0].shortlist(_QUERY, expected_commit=_REV) == (_PATH,)
    for changed in ("i", "text", "table", "unrelated"):
        local, _ = _local(_FLUSH.replace("start = i + 1", changed + " = i + 1"))
        assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_documenting_input_characters_does_not_count_as_escaping_them():
    method = _BODY.replace("    for (", r"    // Handles '\u2190'" + "\n    for (")
    assert _local(method)[0].shortlist(_QUERY, expected_commit=_REV) == (_PATH,)


def test_an_unmatched_character_cannot_change_the_table_for_later_iterations():
    method = _BODY.replace("continue;", "table = BASIC; continue;")
    assert not _local(method)[0].shortlist(_QUERY, expected_commit=_REV)


def test_an_unrelated_escape_does_not_suppress_an_existing_source_answer():
    other = r"""  void emit(String text) {
    // Escapes the Unicode EURO SIGN.
    for (char ch : text.toCharArray()) if (ch == 0x20ac) sink.write("\\u20ac");
  }"""
    local, _ = _local(other=other)
    for question in (
        "Which branch escapes Unicode euro sign?",
        "Where does the encoder escape Unicode euro sign?",
    ):
        assert local.shortlist(question, expected_commit=_REV) == ("src/OtherEncoder.java",)


@pytest.mark.parametrize("length", [2, 3, 4, 5])
def test_only_an_odd_run_of_backslashes_allows_a_line_terminator(length):
    injection = "//" + "\\" * length + 'u000a out = "XX";\n'
    body = _BODY.replace("      sink", injection + "      sink")
    local, _ = _local(body)
    assert local.shortlist(_QUERY, expected_commit=_REV) == (() if length % 2 else (_PATH,))

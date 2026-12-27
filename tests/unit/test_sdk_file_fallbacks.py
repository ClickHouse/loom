"""A retry and a bounded read must belong to the same input."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_HEAD = "c" * 40
_CALLER = "code/demo/Envelope.java"
_HELPER = "code/demo/codec/Beacon2Decoder.java"
_SOURCE = """package demo;
import demo.codec.Beacon2Decoder;
public final class Envelope {
  public String unpack(PacketReader source) {
    String payload = source.getText();
    for (Filter filter : filters) {
      try {
        return filter.decode(payload);
      } catch (IllegalArgumentException invalid) {
        // Let the next filter handle it.
      }
    }
    return Beacon2Decoder.unpack(payload);
  }
}
"""
_TARGET = """package demo.codec;
public final class Beacon2Decoder {
  public static String unpack(String text) {
    int cursor = 0;
    int stop = endOfSymbols(text, cursor + 1);
    int bound = Math.min(stop, cursor + 4);
    String label = take(text, cursor, bound);
    cursor = stop;
    return label;
  }
}
"""
_TEXT = {_CALLER: _SOURCE, _HELPER: _TARGET}
_ASK = "Where does the reader fall back to Beacon-2 when filters fail and where does it skip surplus symbols?"
_WIDE = "An envelope with 8 label symbols is truncated. " + _ASK


def _file(path: str, text: str) -> dict[str, Any]:
    name = path.rsplit("/", 1)[-1][:-5]
    qualified = path[:-5].replace("/", ".") + "::" + name
    lines = text.splitlines()
    declarations = []
    for i, line in enumerate(lines, start=1):
        if " class " in line:
            key, kind, end = name, "class", len(lines)
        elif line.startswith(("  public ", "  private ")) and "(" in line:
            key = line.partition("(")[0].split()[-1]
            kind = "function"
            end = lines.index("  }", i) + 1
        else:
            continue
        declarations.append(
            dict(
                name=key,
                qualified_name=qualified + ("." + key if kind == "function" else ""),
                kind=kind,
                tier="treesitter",
                start_line=i,
                end_line=end,
            )
        )
    return dict(
        path=path,
        size_bytes=len(text.encode()),
        indexed_commit=_HEAD,
        loc=text.count("\n") + 1,
        declarations=declarations,
    )


def _catalog(texts: dict[str, str], *, stale: bool = False) -> FileCatalog:
    files = [_file(p, text) for p, text in texts.items()]
    if stale:
        files[1]["declarations"][1]["start_line"] += 1
    catalog = from_files(
        "org",
        "code-demo",
        dict(
            files=files,
            total=len(files),
            truncated=False,
            as_of={"commit": _HEAD, "status": "fresh"},
        ),
    )
    assert catalog
    return catalog


def test_checked_retry_and_range_are_available_on_first_local_read() -> None:
    catalog = _catalog(_TEXT)
    reads = []

    def read(sha: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((sha, paths))
        return _TEXT

    assert not catalog.shortlist(_ASK, expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    lazy = catalog.defer_sources(read, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        assert not index.shortlist(_ASK, expected_commit="d" * 40)
        for question in _ASK, _WIDE:
            assert index.shortlist(question, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert reads == [(_HEAD, tuple(_TEXT))]
    reported = (
        "A token containing seven label symbols loses data when we read it as a String. " + _ASK
    )
    assert eager.shortlist(reported, expected_commit=_HEAD) == (_CALLER, _HELPER)
    for ask in reported.replace("String", "Object"), reported.replace("read it", "write it"):
        assert not eager.shortlist(ask, expected_commit=_HEAD)


def test_checked_wrapper_may_forward_to_a_local_static_method() -> None:
    source = _SOURCE.replace("for (Filter", "synchronized (filters) {\n    for (Filter").replace(
        "    return Beacon2Decoder.unpack(payload);",
        """    }
    try {
      return Beacon2Decoder.unpack(payload);
    } catch (IllegalArgumentException e) {
      throw new IllegalStateException(e);
    }""",
    )
    target = _TARGET.replace(
        "    int cursor = 0;",
        """    Position state = new Position(0);
    String result = Beacon2Decoder.extract(text, state);
    return result;
  }
  private static String extract(String text, Position state) {
    int cursor = state.start();""",
    )
    texts = {
        _CALLER: source,
        _HELPER: target.replace("Symbols", "Bytes").replace("cursor + 4", "cursor + 12"),
    }
    ask = "Where does the reader use Beacon2Decoder if the filters fail, and where are excess bytes dropped?"
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(ask, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert not local.shortlist(
        "A message with 11 bytes is truncated. " + ask, expected_commit=_HEAD
    )
    for extra in (
        "result.append(text);",
        "consume(text.substring(1));",
        "if (invalid) return text;",
    ):
        changed = {
            **texts,
            _HELPER: texts[_HELPER].replace("return result;", extra + " return result;"),
        }
        index = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert index and not index.shortlist(ask, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_CALLER, "demo.codec.Beacon2Decoder", "other.Beacon2Decoder"),
        (_CALLER, "String payload", "Object Beacon2Decoder = spare; String payload"),
        (_CALLER, "class Envelope", "class Envelope<Beacon2Decoder>"),
        (_CALLER, "filter.decode(payload)", "filter.decode(other)"),
        (_CALLER, "return filter", "if (ready) return filter"),
        (_CALLER, "// Let", "return null; // Let"),
        (_CALLER, "unpack(payload)", "unpack(second)"),
        (_CALLER, "return Beacon", "payload = second; return Beacon"),
        (
            _CALLER,
            "return Beacon2Decoder.unpack(payload);",
            "return null; // return Beacon2Decoder.unpack(payload);",
        ),
        (_HELPER, "package demo.codec;", "package demo.backup;"),
        (_HELPER, "public static String", "public String"),
        (_HELPER, "String text", "Object text"),
        (_HELPER, "int stop =", "// int stop ="),
        (_HELPER, "endOfSymbols", "startOfSymbols"),
        (_HELPER, "int cursor = 0;", "if (text.length() > 4) return text; int cursor = 0;"),
        (_HELPER, "int cursor = 0;", "int cursor = text.length();"),
        (_HELPER, "return label;", "label = other; return label;"),
        (_HELPER, "Math.min", "Math.max"),
        (_HELPER, "int cursor", "Object Math = other; int cursor"),
        (_HELPER, "package demo.codec;", "package demo.codec; import other.Math;"),
        (_HELPER, "package demo.codec;", "package demo.codec; import static other.Ops.*;"),
        (_HELPER, "package demo.codec;", "package demo.codec; import other.String;"),
        (_HELPER, "public final class", "final class"),
        (_HELPER, "return label;", "return null;"),
        (_HELPER, "cursor = stop;", "switch (other) { default: return label; } cursor = stop;"),
        (
            _HELPER,
            _TARGET,
            _TARGET.replace("int stop", "if (false) { int stop").replace(
                "cursor = stop;", "cursor = stop; }"
            ),
        ),
        (_CALLER, "package demo;", "package demo; import other.String;"),
        (_HELPER, "cursor + 4", "other + 4"),
        (_HELPER, "take(text", "take(other"),
        (_HELPER, "cursor, bound", "cursor, stop"),
        (_HELPER, "cursor = stop", "cursor = bound"),
        (_HELPER, "cursor = stop", "stop = bound; cursor = stop"),
        (_HELPER, "int cursor = 0;", "text = other; int cursor = 0;"),
        (
            _HELPER,
            "  }\n}",
            "  }\n  public static String unpack(int i) {\n    return null;\n  }\n}",
        ),
    ],
)
def test_no_pair_from_an_unverified_operation(path: str, old: str, new: str) -> None:
    assert old in _TEXT[path]
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ASK, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "ask",
    [
        _WIDE.replace("8", "4"),
        _WIDE.replace("8", "unknown"),
        _WIDE.replace("Beacon-2", "B"),
        _WIDE.replace("label", "footer"),
        _WIDE.replace("symbols", "numbers", 1),
        _WIDE.replace("reader", "writer"),
        _WIDE.replace("2", "22"),
        _WIDE.replace("filters", "policies"),
        _WIDE.replace("fail", "succeed"),
        _WIDE.replace("skip", "never skip"),
        _WIDE.replace("surplus symbols", "surplus tokens"),
        _WIDE.replace("?", " before sending a message?"),
        _WIDE.replace("?", " and where is it logged?"),
        _WIDE.replace("?", " in tests?"),
    ],
)
def test_qualifiers_and_both_operations_need_evidence(ask: str) -> None:
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(ask, expected_commit=_HEAD)


def test_no_pair_with_conflicting_or_missing_declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    for extra in (
        {"code/other/Envelope.java": _SOURCE.replace("package demo;", "package other;")},
        {"code/demo/Other.java": _SOURCE.replace("Envelope", "Other")},
        {
            "code/other/Beacon2Decoder.java": _TARGET.replace(
                "package demo.codec;", "package other;"
            )
        },
    ):
        texts = {**_TEXT, **extra}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local and not local.shortlist(_ASK, expected_commit=_HEAD)
    stale = _catalog(_TEXT, stale=True).with_sources(_TEXT, expected_commit=_HEAD)
    assert stale and not stale.shortlist(_ASK, expected_commit=_HEAD)
    catalog = _catalog(_TEXT)
    assert not catalog.with_sources({_CALLER: _SOURCE}, expected_commit=_HEAD)
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    deferred = catalog.defer_sources(
        lambda *_: pytest.fail("unavailable grammar"), expected_commit=_HEAD
    )
    assert deferred and not deferred.shortlist(_ASK, expected_commit=_HEAD)
    local = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_ASK, expected_commit=_HEAD)


def test_a_loader_may_recover_after_cleaning_up_each_attempt() -> None:
    helper = "code/demo/codec/Atlas.java"
    base = "code/demo/io/LoaderBase.java"
    source = (
        _SOURCE.replace("Beacon2Decoder", "Atlas")
        .replace(
            "import demo.codec",
            "import demo.io.LoaderBase;\nimport demo.types.Entry;\nimport demo.codec",
        )
        .replace("class Envelope", "class Envelope extends LoaderBase")
        .replace("PacketReader", "QueueLoader")
        .replace("filters", "codecs")
        .replace("public String unpack", "public Entry unpack")
        .replace("      try {", "      State state = filter.state();\n      try {")
        .replace(
            "      }\n    }", "      } finally {\n        filter.restore(state);\n      }\n    }"
        )
    )
    target = (
        _TARGET.replace("Beacon2Decoder", "Atlas")
        .replace("package demo.codec;", "package demo.codec;\nimport demo.types.Entry;")
        .replace("public static String", "public static Entry")
        .replace("endOfSymbols", "findEndOfChunks")
        .replace(
            "    cursor = stop;",
            """    int size;
    switch (bound - cursor) {
      case 1: size = label.length(); break;
      default: size = 0;
    }
    cursor = stop;""",
        )
        .replace("return label;", "return new Entry(size);")
    )
    texts = {
        _CALLER: source,
        helper: target,
        base: "package demo.io;\npublic abstract class LoaderBase {\n}\n",
    }
    query = (
        "Where does the loader try Atlas after codecs fail, and where are remaining chunks ignored?"
    )
    index = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert index and index.shortlist(query, expected_commit=_HEAD) == (_CALLER, helper)
    for path, before, after in (
        (base, "}", "  protected Codec Atlas;\n}"),
        (base, "LoaderBase", "LoaderBase extends Unknown"),
        (helper, "demo.types.Entry", "demo.other.Entry"),
        (helper, "label.length()", "text.length()"),
        (_CALLER, "filter.restore(state);", "return null;"),
    ):
        changed = {**texts, path: texts[path].replace(before, after)}
        assert changed != texts
        local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert local and not local.shortlist(query, expected_commit=_HEAD)


def test_oversized_fallbacks_do_not_start_a_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = {**_TEXT, _HELPER: "//" + "x" * 33_000 + "\n" + _TARGET}
    monkeypatch.setattr("loom.file_fallbacks._parser", lambda: pytest.fail("oversized source"))
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ASK, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "replacement",
    [
        "System.out.println(label); return text;",
        "return label + text.substring(bound, stop);",
        "return restore(label, text);",
        "return text.length() <= 4 ? label : text;",
        "return label + suffix;",
        "cursor = bound; return label;",
        "use(text.substring(bound, cursor)); return label;",
    ],
)
def test_a_reference_to_the_clipped_value_cannot_prove_a_clipped_result(replacement: str) -> None:
    texts = {**_TEXT, _HELPER: _TARGET.replace("return label;", replacement)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_WIDE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "guard",
    [
        "text.length() <= 4",
        "text.length() < 8",
        "enabled",
        "hasPermission(text)",
    ],
)
def test_an_unproved_guard_cannot_explain_the_reported_width(guard: str) -> None:
    target = _TARGET.replace("int stop", f"if ({guard}) {{ int stop").replace(
        "return label;", "return label; } return text;"
    )
    texts = {**_TEXT, _HELPER: target}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_WIDE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "statement",
    [
        "return Beacon2Decoder.unpack( payload );",
        "return\n      Beacon2Decoder . unpack (payload) ;",
        "return Beacon2Decoder /* input */ . unpack(/* source */ payload);",
    ],
)
def test_call_spacing_does_not_change_the_number_of_callers(statement: str) -> None:
    caller = _SOURCE.replace("return Beacon2Decoder.unpack(payload);", statement)
    texts = {**_TEXT, _CALLER: caller}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_WIDE, expected_commit=_HEAD) == (_CALLER, _HELPER)
    texts = {**_TEXT, "code/demo/Other.java": caller.replace("Envelope", "Other")}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_WIDE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "call",
    [
        "Beacon2Decoder.unpack((payload))",
        "demo.codec.Beacon2Decoder.unpack(payload)",
        "Beacon2Decoder.unpack(source.getText())",
        "other(Beacon2Decoder.unpack(payload))",
    ],
)
def test_an_unsupported_competitor_cannot_make_another_caller_unique(call: str) -> None:
    other = _SOURCE.replace("Envelope", "Other").replace("Beacon2Decoder.unpack(payload)", call)
    texts = {**_TEXT, "code/demo/Other.java": other}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_WIDE, expected_commit=_HEAD)


def test_a_comment_about_a_helper_is_not_a_possible_caller() -> None:
    other = _SOURCE.replace("Envelope", "Other").replace("import demo.codec.Beacon2Decoder;", "")
    other = other.replace(
        "Beacon2Decoder.unpack(payload)", "payload /* Beacon2Decoder.unpack(payload) */"
    )
    texts = {**_TEXT, "code/demo/Other.java": other}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_WIDE, expected_commit=_HEAD) == (_CALLER, _HELPER)


def test_a_guarded_component_must_reach_the_returned_object() -> None:
    def typed(text: str) -> str:
        return text.replace(";\n", ";\nimport demo.types.Entry;\n", 1).replace(
            "String unpack", "Entry unpack"
        )

    caller = typed(_SOURCE)
    target = (
        typed(_TARGET)
        .replace(
            "int stop",
            """int size = 0;
    if (text.length() > cursor) {
      int stop""",
        )
        .replace(
            "cursor = stop;\n    return label;",
            """switch (bound - cursor) {
        case 1: size = 0; break;
        default: size = label.length();
      }
      cursor = stop;
    }
    EntryBuilder result = new EntryBuilder();
    result.setSize(size);
    return result.getEntry();""",
        )
    )
    texts = {_CALLER: caller, _HELPER: target}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_WIDE, expected_commit=_HEAD) == (_CALLER, _HELPER)
    for before, after in (
        ("int cursor = 0;", "int cursor = text.length();"),
        ("int cursor = 0;", "int cursor = input.start();"),
        ("int stop", "cursor = text.length(); int stop"),
        ("int stop", "cursor += text.length(); int stop"),
        ("int stop", "cursor += 8; int stop"),
        ("int stop", "log(text, cursor, cursor += 8); int stop"),
        ("int stop", "cursor++; int stop"),
        ("int stop", "--cursor; int stop"),
        ("if (text.length()", "cursor = text.length(); if (text.length()"),
        ("return result", "result.setSize(cursor); return result"),
        ("return result", "other.setSize(cursor); return result"),
        ("text.length() > cursor", "text.length() <= 4"),
        ("text.length() > cursor", "isEnabled()"),
        ("int cursor", "if (text.length() > 4) return recover(text); int cursor"),
        ("EntryBuilder result", "cursor = 0; recover(text.substring(cursor)); EntryBuilder result"),
        ("size = label.length();", "log(label); size = 0;"),
        ("size = label.length();", "size = text.length();"),
        ("cursor = stop;", "cursor = stop; inspect(text.substring(bound));"),
        ("EntryBuilder result", "--cursor; recover(text.substring(cursor)); EntryBuilder result"),
        ("EntryBuilder result", "cursor--; recover(text.substring(cursor)); EntryBuilder result"),
        ("result.setSize(size);", "log(size); result.setSize(0);"),
        ("result.setSize(size);", "size = 123; result.setSize(size);"),
        ("result.setSize(size);", "result.setSize(size); result.setSize(0);"),
        ("return result", "return other"),
    ):
        changed = {**texts, _HELPER: target.replace(before, after)}
        assert changed != texts
        local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert local and not local.shortlist(_WIDE, expected_commit=_HEAD), after

    wrapped = target.replace(
        "    int cursor = 0;",
        """    Position position = new Position(0);
    Entry entry = Beacon2Decoder.extract(text, position);
    return entry;
  }
  private static Entry extract(String text, Position state) {
    int cursor = state.getOffset();
    String header = take(text, cursor, cursor += 2);
    if (matches(text, cursor, '|')) {
      cursor += 1;
    }""",
    ).replace("return result.getEntry();", "state.setOffset(cursor); return result.getEntry();")
    texts[_HELPER] = wrapped
    index = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert index and index.shortlist(_WIDE, expected_commit=_HEAD) == (_CALLER, _HELPER)
    for before, after in (
        ("cursor += 1;", "cursor += 1; cursor += 1;"),
        ("state.setOffset", "result.setSize"),
        ("state.setOffset", "other.setOffset"),
        ("state.setOffset", "state.setSize"),
        ("state.getOffset()", "other.getOffset()"),
        ("int stop", "state = other; int stop"),
    ):
        changed = {**texts, _HELPER: wrapped.replace(before, after)}
        assert changed != texts
        index = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert index and not index.shortlist(_WIDE, expected_commit=_HEAD), after

"""Only requested endpoints belong in a trace suggestion."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_HEAD = "d" * 40
_CALLER = "src/demo/PacketStore.java"
_HELPER = "src/demo/io/PacketCodec.java"
_INPUT = "src/demo/types/InputBuffer.java"
_OUTPUT = "src/demo/types/MissingItem.java"
_QUERY = (
    "Trace PacketStore.loadEntry with an InputBuffer. Where is the offset saved, "
    "and which helper handles a blank message by returning MissingItem?"
)
_SOURCE = """package demo;
import demo.io.PacketCodec;
import demo.types.InputBuffer;
public final class PacketStore {
  public static Object loadEntry(String path) {
    return null;
  }
  public static Object loadEntry(InputBuffer data) {
    int offset = data.position();
    return PacketCodec.unpack(data);
  }
}
"""
_TARGET = """package demo.io;
import demo.types.InputBuffer;
import demo.types.MissingItem;
public final class PacketCodec {
  public static Object unpack(InputBuffer data) {
    if (data.isBlank()) {
      return MissingItem.NONE;
    }
    return data.read();
  }
}
"""
_TEXT = {
    _CALLER: _SOURCE,
    _HELPER: _TARGET,
    _INPUT: """package demo.types;
public abstract class InputBuffer {
  public abstract int position();
  public abstract boolean isBlank();
  public abstract Object read();
  public abstract int getLimit();
  public abstract void setLimit(int value);
  public abstract Object peek() throws java.net.SocketTimeoutException;
}
""",
    _OUTPUT: """package demo.types;
public class MissingItem {
  public static final MissingItem NONE = new MissingItem();
}
""",
}


def _file(path: str, text: str, *methods: tuple[str, int, int]) -> dict[str, Any]:
    name = path.rsplit("/", 1)[1][:-5]
    loc = text.count("\n") + 1
    return {
        "path": path,
        "size_bytes": len(text.encode()),
        "indexed_commit": _HEAD,
        "loc": loc,
        "declarations": [
            dict(
                name=leaf or name,
                qualified_name=path[:-5].replace("/", ".")
                + "::"
                + name
                + ("." + leaf if leaf else ""),
                kind="function" if leaf else "class",
                tier="treesitter",
                start_line=start,
                end_line=end,
            )
            for leaf, start, end in [("", 4 if methods else 2, loc - 1), *methods]
        ],
    }


def _catalog(texts: dict[str, str], *, other: str = "", bad_span: bool = False) -> FileCatalog:
    rows = [
        _file(
            _CALLER,
            texts[_CALLER],
            ("loadEntry", 5, 7),
            ("loadEntry", 8, texts[_CALLER].count("\n") - 1),
        ),
        _file(_HELPER, texts[_HELPER], ("unpack", 5, texts[_HELPER].count("\n") - 1)),
        _file(_INPUT, texts[_INPUT]),
        _file(_OUTPUT, texts[_OUTPUT]),
    ]
    if other:
        rows.append(_file(other, texts[other]))
    if bad_span:
        rows[1]["declarations"][1]["end_line"] -= 1
    catalog = from_files(
        "org",
        "code-lib",
        dict(
            files=rows, total=len(rows), truncated=False, as_of={"commit": _HEAD, "status": "fresh"}
        ),
    )
    assert catalog
    return catalog


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _QUERY.replace("InputBuffer", "`InputBuffer`").replace("MissingItem", "`MissingItem`"),
        "Follow PacketStore.loadEntry using InputBuffer. What called method returns MissingItem?",
        "Trace PacketStore.loadEntry with an InputBuffer. Which helper decodes the request?",
        "Trace PacketStore.loadEntry. Which function returns MissingItem?",
    ],
)
def test_argument_and_result_names_are_not_the_requested_helpers(query: str) -> None:
    catalog = _catalog(_TEXT)
    assert not catalog.shortlist(query, expected_commit=_HEAD)


def test_explicit_named_endpoints_still_resolve_in_order() -> None:
    catalog = _catalog(_TEXT)
    for query in (
        "Trace PacketStore.loadEntry to PacketCodec.unpack",
        "Where do PacketStore.loadEntry and PacketCodec.unpack meet?",
    ):
        assert catalog.shortlist(query, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert catalog.shortlist(
        "Where are InputBuffer and MissingItem declared?", expected_commit=_HEAD
    ) == (_INPUT, _OUTPUT)
    assert catalog.shortlist(
        "Which helper in PacketCodec returns MissingItem, and where is MissingItem declared?",
        expected_commit=_HEAD,
    ) == (_HELPER, _OUTPUT)
    assert catalog.shortlist(
        "Where is InputBuffer defined, and which helper in PacketCodec is called with InputBuffer?",
        expected_commit=_HEAD,
    ) == (_INPUT, _HELPER)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "Follow PacketStore.loadEntry using InputBuffer. What called method returns MissingItem?",
    ],
)
def test_the_actual_call_and_matching_return_supply_both_endpoints(query: str) -> None:
    catalog = _catalog(_TEXT)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(_TEXT)
    reads = []

    def read(sha: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((sha, paths))
        return _TEXT

    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    lazy = catalog.defer_sources(read, expected_commit=_HEAD)
    assert eager and lazy
    for local in eager, lazy:
        assert not local.shortlist(query, expected_commit="f" * 40)
        assert local.shortlist(query, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert reads == [(_HEAD, tuple(_TEXT))]


def test_thin_installs_wait_for_live_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    catalog = _catalog(_TEXT)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert eager and not eager.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_CALLER, "import demo.io.PacketCodec;", "import other.io.PacketCodec;"),
        (_CALLER, "import demo.io.PacketCodec;", "// import demo.io.PacketCodec;"),
        (_CALLER, "import demo.io.PacketCodec;", "import demo.io.*;"),
        (_CALLER, "int offset = data.position();", "int offset = 1; Object PacketCodec = other;"),
        (_CALLER, "unpack(data)", "unpack(other)"),
        (_CALLER, "unpack(data)", "unpack(data.peek())"),
        (_CALLER, "int offset = data.position();", "data = other; int offset = data.position();"),
        (_CALLER, "int offset = data.position();", "Other.unpack(data); int offset = 2;"),
        (_CALLER, "int offset", "Other.unpack((data)); int offset"),
        (_CALLER, "int offset", "InputBuffer alias = data; Other.unpack(alias); int offset"),
        (_CALLER, "int offset", "Other.unpack((InputBuffer) data); int offset"),
        (_CALLER, "return PacketCodec.unpack(data);", 'return "return PacketCodec.unpack(data);";'),
        (
            _CALLER,
            "return PacketCodec.unpack(data);",
            "/*return PacketCodec.unpack(data);*/ return null;",
        ),
        (
            _CALLER,
            "public final class PacketStore {",
            "public final class PacketStore extends Other {",
        ),
        (_CALLER, "String path", "InputBuffer path"),
        (_CALLER, "String path", "final InputBuffer path"),
        (_HELPER, "package demo.io;", "package demo.backup;"),
        (_HELPER, "import demo.types.InputBuffer;", "import other.InputBuffer;"),
        (_HELPER, "public static Object unpack", "public Object unpack"),
        (_HELPER, "InputBuffer data", "Reader data"),
        (_HELPER, "return MissingItem.NONE;", "// return MissingItem.NONE;"),
        (_HELPER, "return MissingItem.NONE;", 'return "return MissingItem.NONE;";'),
        (_HELPER, "return MissingItem.NONE;", "return SomethingElse.NONE;"),
        (_HELPER, "return MissingItem.NONE;", "return other(MissingItem.NONE);"),
        (_HELPER, "MissingItem.NONE", "MissingItem.class"),
        (_HELPER, "data.isBlank()", "!data.isBlank()"),
        (_HELPER, "data.isBlank()", "data.isNotBlank()"),
        (_HELPER, "data.isBlank()", "false && data.isBlank()"),
        (_HELPER, "data.isBlank()", "data.isBlank() || true"),
        (_HELPER, "data.isBlank()", "data.position() == 0 /* isBlank */"),
        (
            _HELPER,
            _TARGET,
            _TARGET.replace("MissingItem.NONE", "data.read()", 1).replace(
                "    return data.read();\n  }", "    return MissingItem.NONE;\n  }"
            ),
        ),
        (_INPUT, "package demo.types;", "/*package demo.types;*/ package unrelated;"),
        (_OUTPUT, "package demo.types;", "package foreign;"),
        (_HELPER, "return MissingItem.NONE;", "return null; // return MissingItem.NONE;"),
        (_HELPER, "return MissingItem.NONE;", "return MissingItem.NONE; }"),
        (_HELPER, "if (data.isBlank()) {", "if (data.isBlank()) { Object MissingItem = data;"),
        (_HELPER, "  }\n}\n", "  }\n  public static Object unpack(String s) {return s;}\n}\n"),
    ],
)
def test_no_pair_without_an_unambiguous_forwarded_input_and_direct_return(
    path: str, old: str, new: str
) -> None:
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    assert texts[path] != _TEXT[path]
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("offset", "currency"),
        _QUERY.replace("InputBuffer.", "InputBuffer. Include the cipher."),
        _QUERY.replace("offset saved", "offset saved in the database"),
        _QUERY.replace("offset saved", "offset saved after writing the body"),
        _QUERY.replace("blank message", "blank message with compression"),
        _QUERY.replace("helper handles", "helper logs errors. It handles"),
        _QUERY.replace("blank", "encrypted"),
        _QUERY.replace("returning", "never returning"),
        _QUERY.replace("InputBuffer", "UnknownBuffer"),
        _QUERY.replace("MissingItem", "DifferentItem"),
        _QUERY.replace("which helper", "which test helper"),
        _QUERY + " Where are backups written?",
        _QUERY + " How do I start the application?",
        _QUERY.replace("MissingItem?", "MissingItem if a backup expires?"),
        _QUERY.replace("MissingItem?", "MissingItem with Archive?"),
        _QUERY.replace("MissingItem?", "MissingItem plus its status?"),
        _QUERY.replace("?", " on timeout?"),
        _QUERY.replace("?", " only for malformed input?"),
        _QUERY.replace("?", " by retrying twice?"),
        _QUERY.replace("saved", "restored"),
        _QUERY.split(". Where")[0]
        + ". Where is data encrypted, and which helper decrypts corrupted data by returning MissingItem?",
    ],
)
def test_unsupported_or_mixed_intents_need_live_search(query: str) -> None:
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


def test_the_action_word_does_not_prove_what_was_saved() -> None:
    texts = {**_TEXT, _CALLER: _SOURCE.replace("int offset", "int saved")}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(
        _QUERY.replace("offset", "currency"), expected_commit=_HEAD
    )


def test_ambiguous_helper_or_wrong_parser_span_defers() -> None:
    other = "src/extra/PacketCodec.java"
    texts = {**_TEXT, other: "package extra;\npublic class PacketCodec {}\n"}
    for catalog, sources in (
        (_catalog(texts, other=other), texts),
        (_catalog(_TEXT, bad_span=True), _TEXT),
    ):
        local = catalog.with_sources(sources, expected_commit=_HEAD)
        assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_an_oversized_candidate_skips_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = {**_TEXT, _CALLER: _SOURCE.replace("int offset", "/*" + "x" * 33000 + "*/ int offset")}
    catalog = _catalog(texts)
    monkeypatch.setattr("loom.file_endpoints._parser", lambda: pytest.fail("unbounded parse"))
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


_CONTRAST = (
    "Follow PacketStore.loadEntry using InputBuffer. Where is the limit restored, "
    "and which method separates a blank packet returning MissingItem from a read timeout?"
)
_SAVED = _SOURCE.replace(
    "int offset = data.position();\n    return PacketCodec.unpack(data);",
    """int original = data.getLimit();
    try {
      return PacketCodec.unpack(data);
    } finally {
      data.setLimit(original);
    }""",
)
_CHECKED = _TARGET.replace(
    "if (data.isBlank()) {\n      return MissingItem.NONE;\n    }\n    return data.read();",
    """boolean blank = true;
    try {
      data.peek();
      blank = false;
      return data.read();
    } catch (java.net.SocketTimeoutException e) {
      if (blank) {
        return MissingItem.NONE;
      }
      throw new IllegalStateException(e);
    }""",
)


def test_a_restoration_and_an_exception_contrast_have_separate_evidence() -> None:
    texts = {**_TEXT, _CALLER: _SAVED, _HELPER: _CHECKED}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_CONTRAST, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert local.shortlist(
        _CONTRAST.replace("read timeout", "socket timeout"), expected_commit=_HEAD
    ) == (_CALLER, _HELPER)
    for question in (
        _CONTRAST.replace("timeout", "failure"),
        _CONTRAST.replace("read timeout", "socket corruption"),
        _CONTRAST.replace("read timeout", "socket disconnection"),
        _CONTRAST.replace("read timeout", "socket timeout during a write"),
        _CONTRAST.replace("read timeout", "timeout recovery"),
        _CONTRAST.replace("blank", "corrupt"),
        _CONTRAST.replace("limit", "position"),
        _CONTRAST.replace("separates", "returns"),
        _CONTRAST.replace("?", " by retrying twice?"),
    ):
        assert not local.shortlist(question, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_CALLER, "data.setLimit(original)", "data.setLimit(7)"),
        (_CALLER, "data.getLimit()", "data.position()"),
        (_CALLER, "data.setLimit(original)", "if (false) data.setLimit(original)"),
        (_CALLER, "data.setLimit(original)", "original = 0; data.setLimit(original)"),
        (_CALLER, "try {", "original++; try {"),
        (_HELPER, "if (blank)", "if (!blank)"),
        (_HELPER, "blank = false", "blank = true"),
        (_HELPER, "blank = true", "blank = false"),
        (_HELPER, "data.peek();", "int x = 1;"),
        (_HELPER, "throw new IllegalStateException(e);", "return data.read();"),
        (_HELPER, "SocketTimeoutException", "IOException"),
    ],
)
def test_a_contrast_needs_the_positive_guard_throw_and_restoration(
    path: str, old: str, new: str
) -> None:
    texts = {**_TEXT, _CALLER: _SAVED, _HELPER: _CHECKED}
    assert old in texts[path]
    texts[path] = texts[path].replace(old, new)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONTRAST, expected_commit=_HEAD)

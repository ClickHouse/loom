"""A returned object's constructor must receive the value that the guard checks."""

from __future__ import annotations

import re
import sys
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_HEAD = "f" * 40
_OWNER = "code/demo/ParcelQueue.java"
_WRAPPER = "code/demo/io/CheckedView.java"
_STYLE = "code/demo/LabelOptions.java"
_QUEUE = """package demo;
import demo.io.CheckedView;
import java.util.ArrayList;
import java.util.List;
public final class ParcelQueue {
  private final ArrayList<Parcel> entries = new ArrayList<>();
  public List<Parcel> contents() {
    return new CheckedView<>(entries);
  }
}
"""
_VIEW = """package demo.io;
import java.util.AbstractList;
import java.util.ArrayList;
import java.util.Objects;
public class CheckedView<T> extends AbstractList<T> {
  private final ArrayList<T> data;
  public CheckedView(ArrayList<T> source) {
    this.data = Objects.requireNonNull(source);
  }
  private T check(T value) {
    if (value == null) {
      throw new NullPointerException("missing");
    }
    return value;
  }
  public void add(int slot, T item) {
    data.add(slot, check(item));
  }
  public T set(int slot, T item) {
    return data.set(slot, check(item));
  }
  public T get(int slot) {
    return data.get(slot);
  }
  public int size() {
    return data.size();
  }
}
"""
_OPTIONS = r"""package demo;
import java.util.Objects;
public final class LabelOptions {
  private final String prefix;
  private final String boundary;
  /** A preset for compact output. */
  public static final LabelOptions COMPACT = new LabelOptions("", ",");
  private LabelOptions(String prefix, String boundary) {
    Objects.requireNonNull(boundary);
    if (!prefix.matches("[\r\n]*")) {
      throw new IllegalArgumentException();
    }
    if (!boundary.matches("[.,]*")) {
      throw new IllegalArgumentException("invalid separator");
    }
    this.prefix = prefix;
    this.boundary = boundary;
  }
  public LabelOptions setBoundary(String separator) {
    return new LabelOptions(this.prefix, separator);
  }
  public LabelOptions setPrefix(String text) {
    return new LabelOptions(text, this.boundary);
  }
}
"""
_TEXT = {_OWNER: _QUEUE, _WRAPPER: _VIEW, _STYLE: _OPTIONS}
_INSERT = (
    "Adding null at index 3 to the list view of a parcel queue fails. "
    "Where is the view built and where does it reject the item before changing the underlying list?"
)
_ADD_CALL = (
    "Calling add(2, null) on the list I got from ParcelQueue.contents() fails. "
    "Can you show me both where the live list view is built and where indexed insertion rejects null?"
)
_SET_CALL = (
    "ParcelQueue.contents().set(3,null) throws. "
    "Where is the list view returned, and where does indexed replacement reject Java null?"
)
_INVALID = (
    "When I give slashes to setBoundary for compact output, "
    "where is the value validated to accept only commas and dots?"
)


def _file(path: str, text: str, stale: str) -> dict[str, Any]:
    lines = text.splitlines()
    name = path.split("/")[-1][:-5]
    qualified = path[:-5].replace("/", ".") + "::" + name
    declarations = []
    for i, line in enumerate(lines, 1):
        if line.startswith("public ") and " class " in line:
            key, end = name, len(lines)
            address, kind = qualified, "class"
        elif line.startswith(("  public ", "  private ")) and re.search(r"\w+\(.*\) \{$", line):
            key = line.split("(")[0].split()[-1]
            end = lines.index("  }", i) + 1
            address, kind = qualified + "." + key, "function"
        else:
            continue
        declarations.append(
            dict(
                name=key,
                qualified_name=address,
                kind=kind,
                start_line=i,
                end_line=end - int(bool(stale) and address.endswith(stale)),
                tier="treesitter",
            )
        )
    return dict(
        path=path,
        size_bytes=len(text.encode()),
        loc=len(lines) + 1,
        indexed_commit=_HEAD,
        declarations=declarations,
    )


def _catalog(texts: dict[str, str], stale: str = "") -> FileCatalog:
    rows = [_file(path, source, stale) for path, source in texts.items()]
    catalog = from_files(
        "org",
        "code-demo",
        dict(
            files=rows, total=len(rows), truncated=False, as_of={"status": "fresh", "commit": _HEAD}
        ),
    )
    assert catalog
    return catalog


@pytest.mark.parametrize(
    "query,expected",
    [
        (_INSERT, (_OWNER, _WRAPPER)),
        (_ADD_CALL, (_OWNER, _WRAPPER)),
        (_SET_CALL, (_OWNER, _WRAPPER)),
        (
            _INSERT.replace("Adding", "Setting").replace("parcel queue", "ParcelQueue"),
            (_OWNER, _WRAPPER),
        ),
        (_INVALID, (_STYLE,)),
        (
            "I pass dots to setPrefix. Where is the input checked to permit only line feeds and carriage returns?",
            (_STYLE,),
        ),
    ],
)
def test_only_the_sites_that_create_and_guard_the_value_are_selected(
    query: str, expected: tuple[str, ...]
) -> None:
    catalog = _catalog(_TEXT)
    reads = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return _TEXT

    assert not catalog.shortlist(query, expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    lazy = catalog.defer_sources(read, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        assert not index.shortlist(query, expected_commit="b" * 40)
        assert index.shortlist(query, expected_commit=_HEAD) == expected
    assert reads == [(_HEAD, tuple(_TEXT))]


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_OWNER, "import demo.io.CheckedView;", "import other.CheckedView;"),
        (
            _OWNER,
            "return new CheckedView<>(entries);",
            "return entries; // return new CheckedView<>(entries);",
        ),
        (_OWNER, "CheckedView<>(entries)", "CheckedView<>(copy(entries))"),
        (_OWNER, "CheckedView<>(entries)", "CheckedView<>(other)"),
        (_OWNER, "List<Parcel> contents", "List<Other> contents"),
        (_OWNER, "public List<Parcel> contents", "private List<Parcel> contents"),
        (_OWNER, "public List<Parcel> contents", "public static List<Parcel> contents"),
        (_OWNER, "class ParcelQueue", "class ParcelQueue<CheckedView>"),
        (
            _OWNER,
            "  public List<Parcel>",
            "  public List <Parcel> other() {\n    return entries;\n  }\n  public List<Parcel>",
        ),
        (
            _OWNER,
            "  public List<Parcel>",
            "  public CheckedView<Parcel> second() {\n    return new CheckedView<>(entries);\n  }\n  public List<Parcel>",
        ),
        (
            _OWNER,
            "entries = new ArrayList<>();",
            "entries;\n  public ParcelQueue() {\n    entries = null;\n  }",
        ),
        (_WRAPPER, "package demo.io;", "package other;"),
        (_WRAPPER, "public class CheckedView", "public abstract class CheckedView"),
        (_WRAPPER, "public void add", "public static void add"),
        (_WRAPPER, "public CheckedView", "private CheckedView"),
        (_WRAPPER, "CheckedView<T>", "CheckedView<U>"),
        (
            _WRAPPER,
            "T item) {\n    data.add(slot, check(item));",
            "T data) {\n    data.add(slot, check(data));",
        ),
        (
            _WRAPPER,
            "  public CheckedView",
            "  public CheckedView(String source) {\n    throw new IllegalArgumentException();\n  }\n  public CheckedView",
        ),
        (_WRAPPER, "java.util.Objects", "other.Objects"),
        (_WRAPPER, "Objects.requireNonNull(source)", "new ArrayList<>(source)"),
        (_WRAPPER, "Objects.requireNonNull(source)", "Objects.requireNonNull(other)"),
        (_WRAPPER, "data.add", "copy.add"),
        (_WRAPPER, "data.add(slot, check(item));", "data.add(slot, item); check(item);"),
        (_WRAPPER, "check(item)", "check(other)"),
        (_WRAPPER, "check(item)", "item"),
        (_WRAPPER, "data.add(slot", "data.add(2"),
        (_WRAPPER, "value == null", "value != null"),
        (_WRAPPER, "throw new NullPointerException", "// throw new NullPointerException"),
        (_WRAPPER, "return value;", "return other;"),
        (_STYLE, "package demo;", "package other;"),
        (_STYLE, 'new LabelOptions("", ",")', "null"),
        (_STYLE, "A preset for compact output", "Not for compact output"),
        (_STYLE, "COMPACT =", "ALTERNATE ="),
        (_STYLE, "import java.util.Objects;", "import other.String;\nimport java.util.Objects;"),
        (_STYLE, "private final String boundary;", "private final Object boundary;"),
        (_STYLE, "class LabelOptions", "class LabelOptions<String>"),
        (_STYLE, "public LabelOptions setBoundary", "private LabelOptions setBoundary"),
        (_STYLE, "this.prefix, separator", "separator, this.boundary"),
        (_STYLE, "this.prefix, separator", "this.prefix, separator.trim()"),
        (_STYLE, "this.prefix, separator", "this.prefix, this.boundary"),
        (_STYLE, "!boundary.matches", "boundary.matches"),
        (_STYLE, "!boundary.matches", "!prefix.matches"),
        (_STYLE, "[.,]*", "[., ]*"),
        (_STYLE, "[.,]*", "[^.,]*"),
        (_STYLE, "[.,]*", "[.-z]*"),
        (_STYLE, "if (!boundary", "boundary = other; if (!boundary"),
        (_STYLE, "if (!boundary", "if (enabled) if (!boundary"),
        (_STYLE, 'throw new IllegalArgumentException("invalid separator");', "return;"),
        (_STYLE, "this.boundary = boundary;", "this.boundary = prefix;"),
    ],
)
def test_no_advice_when_the_forwarded_value_or_the_guard_changes(
    path: str, old: str, new: str
) -> None:
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    assert texts != _TEXT
    index = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert index and not index.shortlist(
        _INVALID if path == _STYLE else _INSERT, expected_commit=_HEAD
    )
    if path != _STYLE:
        assert not index.shortlist(_ADD_CALL, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _ADD_CALL.replace("ParcelQueue", "OtherQueue"),
        _ADD_CALL.replace("contents", "other"),
        _ADD_CALL.replace("contents()", "contents(1)"),
        _ADD_CALL.replace("2, null", "null, 2"),
        _ADD_CALL.replace("2, null", "null"),
        _ADD_CALL.replace("2, null", "-1, null"),
        _ADD_CALL.replace("2, null", "4294967296, null"),
        _ADD_CALL.replace("2, null", "1, value"),
        _ADD_CALL.replace("indexed insertion", "indexed replacement"),
        _ADD_CALL.replace("add(", "put("),
        _ADD_CALL.replace("live list", "copied list"),
        _ADD_CALL.replace("rejects", "accepts"),
        _SET_CALL.replace("indexed replacement", "indexed insertion"),
        _SET_CALL.replace("Java null?", "Java null and how is the failure logged?"),
        _INSERT.replace("null", "a blank string"),
        _INSERT.replace("parcel queue", "outbox"),
        _INSERT.replace("parcel queue", "par celqueue"),
        _INSERT.replace("index 3", "index -1"),
        _INSERT.replace("item", "price"),
        _INSERT.replace("list view", "set view"),
        _INSERT.replace("before", "after"),
        _INSERT.replace("reject", "accept"),
        _INSERT.replace("?", " and where is it logged?"),
        _INVALID.replace("slashes", "dots"),
        _INVALID.replace("commas", "spaces"),
        _INVALID.replace("commas", "periods"),
        _INVALID.replace("slashes", "backslashes"),
        _INVALID.replace("only", "everything except"),
        _INVALID.replace("compact output", "text encoding"),
        _INVALID.replace("setBoundary", "setPrefix"),
        _INVALID.replace("?", " in the examples?"),
    ],
)
def test_contradictions_and_mixed_requests_need_live_search(query: str) -> None:
    index = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert index and not index.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "name,query",
    [
        (".contents", _INSERT),
        (".contents", _SET_CALL),
        (".set", _SET_CALL),
        (".add", _ADD_CALL),
        (".check", _ADD_CALL),
        (".CheckedView", _INSERT),
        (".add", _INSERT),
        (".check", _INSERT),
        (".setBoundary", _INVALID),
        (".LabelOptions", _INVALID),
    ],
)
def test_the_indexed_declarations_must_match_the_checkout(name: str, query: str) -> None:
    index = _catalog(_TEXT, stale=name).with_sources(_TEXT, expected_commit=_HEAD)
    assert index and not index.shortlist(query, expected_commit=_HEAD)


def test_missing_source_or_grammar_never_supplies_a_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _catalog(_TEXT)
    assert not catalog.with_sources({_OWNER: _QUEUE}, expected_commit=_HEAD)
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    index = catalog.defer_sources(lambda *_: pytest.fail("no Java grammar"), expected_commit=_HEAD)
    assert index
    for query in _INVALID, _INSERT:
        assert not index.shortlist(query, expected_commit=_HEAD)


def test_an_inline_guard_keeps_the_same_insertion_order() -> None:
    texts = {
        **_TEXT,
        _WRAPPER: _VIEW.replace("check(item)", "Objects.requireNonNull(item)").replace(
            "Objects.requireNonNull(source)", "source"
        ),
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_INSERT, expected_commit=_HEAD) == (_OWNER, _WRAPPER)


def test_duplicate_owners_and_large_candidates_do_not_supply_a_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for extra, query in (
        ("code/other/CheckedView.java", _INSERT),
        ("code/other/LabelOptions.java", _INVALID),
    ):
        texts = {**_TEXT, extra: _VIEW if query == _INSERT else _OPTIONS}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local and not local.shortlist(query, expected_commit=_HEAD)
    texts = {**_TEXT, _WRAPPER: "//" + "x" * 33_000 + "\n" + _VIEW}
    monkeypatch.setattr("loom.file_construction._parser", lambda: pytest.fail("unbounded parse"))
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_INSERT, expected_commit=_HEAD)


def test_each_initializer_must_create_the_field_passed_to_the_view() -> None:
    queue = _QUEUE.replace(
        "entries = new ArrayList<>();",
        """entries;
  public ParcelQueue() {
    entries = new ArrayList<>();
  }
  public ParcelQueue(int capacity) {
    entries = new ArrayList<>(capacity);
  }""",
    )
    for replacement, stale, expected in (
        ("capacity", "", (_OWNER, _WRAPPER)),
        ("capacity", ".ParcelQueue", ()),
        ("null", "", ()),
    ):
        texts = {**_TEXT, _OWNER: queue.replace("<>(capacity)", f"<>({replacement})")}
        local = _catalog(texts, stale).with_sources(texts, expected_commit=_HEAD)
        assert local and local.shortlist(_INSERT, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(
    "other,expected",
    [
        ("public SecondView<Parcel> other()", ()),
        ("public demo.io.SecondView <Parcel> other()", ()),
        ("public SecondView<Parcel> other(int index)", (_OWNER, _WRAPPER)),
    ],
)
def test_concrete_return_types_count_toward_view_ambiguity(
    other: str, expected: tuple[str, ...]
) -> None:
    queue = _QUEUE.replace(
        "import demo.io.CheckedView;", "import demo.io.CheckedView;\nimport demo.io.SecondView;"
    )
    queue = queue.replace(
        "  public List<Parcel>",
        f"  {other} {{\n    return new SecondView<>(entries);\n  }}\n  public List<Parcel>",
    )
    texts = {
        **_TEXT,
        _OWNER: queue,
        "code/demo/io/SecondView.java": _VIEW.replace("CheckedView", "SecondView"),
    }
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        assert index.shortlist(_INSERT, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(
    "result,body,expected",
    [
        ("SecondView<Parcel>", "return new SecondView<>(entries);", ()),
        ("SecondView<Parcel>", "return new SecondView<>(new ArrayList<>());", ()),
        ("SecondView", "return new SecondView<>((this.entries));", ()),
        ("SecondView", "ArrayList<Parcel> data = entries; return new SecondView<>(data);", ()),
        ("Iterator<Parcel>", "return entries.iterator();", (_OWNER, _WRAPPER)),
        ("Parcel", "return entries.get(0);", (_OWNER, _WRAPPER)),
        ("int", "return entries.size();", (_OWNER, _WRAPPER)),
        ("String", "return entries.toString();", (_OWNER, _WRAPPER)),
        ("Number", "return entries.size();", (_OWNER, _WRAPPER)),
        ("ParcelQueue", "return new ParcelQueue();", (_OWNER, _WRAPPER)),
    ],
)
def test_a_subclass_can_expose_a_second_view_without_declaring_a_list(
    result: str, body: str, expected: tuple[str, ...]
) -> None:
    queue = _QUEUE.replace(
        "import demo.io.CheckedView;",
        "import demo.io.CheckedView;\nimport demo.io.SecondView;\nimport java.util.Iterator;",
    ).replace(
        "  public List<Parcel>",
        f"  public {result} other() {{\n    {body}\n  }}\n  public List<Parcel>",
    )
    texts = {
        **_TEXT,
        _OWNER: queue,
        "code/demo/io/SecondView.java": """package demo.io;
import java.util.ArrayList;
import java.util.Objects;
public class SecondView<T> extends CheckedView<T> {
  public SecondView(ArrayList<T> source) {
    super(source);
  }
  public void add(int slot, T item) {
    super.add(slot, Objects.requireNonNull(item));
  }
}
""",
    }
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        assert index.shortlist(_INSERT, expected_commit=_HEAD) == expected


@pytest.mark.parametrize("name", ["SecondView", "Number", "BigDecimal"])
def test_a_cached_wrapper_can_compete_without_mentioning_the_backing_field(name: str) -> None:
    queue = _QUEUE.replace(
        "import demo.io.CheckedView;", f"import demo.io.CheckedView;\nimport demo.io.{name};"
    ).replace(
        "  public List<Parcel>",
        f"""  private final {name} cached = new {name}(entries);
  public {name} other() {{
    return cached;
  }}
  public List<Parcel>""",
    )
    texts = {
        **_TEXT,
        _OWNER: queue,
        f"code/demo/io/{name}.java": f"""package demo.io;
import demo.Parcel;
import java.util.ArrayList;
import java.util.Objects;
public class {name} extends CheckedView<Parcel> {{
  public {name}(ArrayList<Parcel> source) {{
    super(source);
  }}
  public void add(int slot, Parcel item) {{
    super.add(slot, Objects.requireNonNull(item));
  }}
}}
""",
    }
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        assert not index.shortlist(_INSERT, expected_commit=_HEAD)

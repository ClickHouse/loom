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
        if " class " in line or " interface " in line:
            key, kind, end = name, "interface" if " interface " in line else "class", len(lines)
        elif line.startswith(("  public ", "  private ")) and "(" in line:
            key = line.partition("(")[0].split()[-1]
            kind = "function"
            end = i if line.endswith(";") else lines.index("  }", i) + 1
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


@pytest.mark.parametrize("name", ["filterList", "filterChain"])
def test_a_retry_can_name_the_contents_of_the_collection(name: str) -> None:
    texts = {**_TEXT, _CALLER: _SOURCE.replace("filters", name)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    for question in _ASK, _WIDE:
        assert local.shortlist(question, expected_commit=_HEAD) == (_CALLER, _HELPER)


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


_DECIMAL = {
    _CALLER: """package demo;
import demo.codec.Beacon2Decoder;
import demo.types.Entry;
import demo.api.Engine;
public final class Envelope {
  private Envelope(Engine engine, String timePattern) {
    timeFormats.add(new Format(timePattern));
  }
  public Entry read(PacketReader source) {
    String value = source.getText();
    for (Format format : timeFormats) {
      try {
        return format.parse(value);
      } catch (IllegalArgumentException invalid) {}
    }
    return Beacon2Decoder.parseValue(value);
  }
}
""",
    _HELPER: """package demo.codec;
import demo.types.Entry;
public final class Beacon2Decoder {
  public static Entry parseValue(String text) {
    int cursor = 0;
    int ticks = 0;
    if (matches(text, cursor, '.')) {
      cursor += 1;
      int end = endOfDigits(text, cursor);
      int bound = Math.min(end, cursor + 3);
      int part = readDigits(text, cursor, bound);
      switch (bound - cursor) {
        case 1: ticks = part * 100; break;
        case 2: ticks = part * 10; break;
        default: ticks = part;
      }
      cursor = end;
    }
    char tag = text.charAt(cursor);
    if (tag == 'Q') { cursor += 1; }
    Builder result = new Builder();
    result.set(Unit.MILLISECOND, ticks);
    return result.getEntry();
  }
}
""",
    "code/demo/api/Engine.java": "package demo.api;\npublic final class Engine {\n}\n",
}
_OBSERVED = (
    "Engine reads a Beacon timestamp ending with .04589Q as a demo.types.Entry "
    "although my time pattern doesn't match. "
    "Where does it switch parsers and what makes the result end up at 45 milliseconds?"
)


def test_reported_decimal_matches_the_full_width_arm_and_destination() -> None:
    catalog = _catalog(_DECIMAL)
    eager = catalog.with_sources(_DECIMAL, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: _DECIMAL, expected_commit=_HEAD)
    assert eager and lazy
    for index in eager, lazy:
        for question in (
            _OBSERVED,
            "Envelope reads a Beacon-2 time ending in .80751Q into an Entry "
            "even though the configured formats fail. "
            "Which method switches parsers, and where is the value truncated to 807 ms?",
            "The reader parses a Beacon value with the suffix `.00089Q` as an Entry "
            "when my pattern fails. "
            "Where does the reader fall back to another parser, and what produces 0 ms?",
        ):
            assert index.shortlist(question, expected_commit=_HEAD) == (_CALLER, _HELPER)

    changed = {
        **_DECIMAL,
        _HELPER: _DECIMAL[_HELPER]
        .replace("cursor + 3", "cursor + 2")
        .replace("case 2: ticks = part * 10;", "case 2: ticks = part;")
        .replace("MILLISECOND", "CENT"),
    }
    amount = _OBSERVED.replace("timestamp", "value").replace("45 milliseconds", "4 cents")
    local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
    assert local and local.shortlist(amount, expected_commit=_HEAD) == (_CALLER, _HELPER)
    assert not local.shortlist(_OBSERVED, expected_commit=_HEAD)


def test_a_decimal_alone_cannot_establish_the_requested_operations() -> None:
    catalog = _catalog(_DECIMAL)
    index = catalog.with_sources(_DECIMAL, expected_commit=_HEAD)
    assert index
    for wrong in ("46 milliseconds", "4589 milliseconds", "no milliseconds"):
        question = _OBSERVED.replace("45 milliseconds", wrong)
        assert not catalog.source_paths_for(question, expected_commit=_HEAD)
    for old, new in (
        ("Engine", "OtherEngine"),
        ("reads", "writes"),
        ("Beacon", "Beacon-3"),
        (".04589", ".045"),
        (".04589Q", ".04589X"),
        ("demo.types.Entry", "other.types.Entry"),
        ("demo.types.Entry", "Result"),
        ("time pattern", "date pattern"),
        ("time pattern", "time"),
        ("doesn't match", "matches"),
        ("switch parsers", "never switch parsers"),
        ("switch parsers", "switch writers"),
        ("switch parsers", ""),
        ("end up at", "round down to"),
        ("45 milliseconds", "46 milliseconds"),
        ("45 milliseconds", "45 microseconds"),
        ("?", " and which method logs it?"),
        ("?", " in tests?"),
    ):
        question = _OBSERVED.replace(old, new)
        assert question != _OBSERVED
        assert not index.shortlist(question, expected_commit=_HEAD), question


def test_a_decimal_needs_a_matching_source_path() -> None:
    for path, old, new in (
        (_CALLER, "Engine engine, ", ""),
        (_CALLER, "class Envelope", "class Envelope<Engine>"),
        (_CALLER, "private Envelope(", "private <Engine> Envelope("),
        (_CALLER, "timeFormats.add", "otherFormats.add"),
        (_CALLER, "timeFormats.add", "timePattern = defaultPattern; timeFormats.add"),
        (_CALLER, "format.parse", "format.format"),
        (_HELPER, "'.'", "','"),
        (_HELPER, "endOfDigits", "endOfSymbols"),
        (_HELPER, "readDigits", "round"),
        (_HELPER, "cursor + 3", "cursor + 4"),
        (_HELPER, "default: ticks = part;", "default: ticks = part * 10;"),
        (_HELPER, "default: ticks = part;", "case 3: ticks = 0; break; default: ticks = part;"),
        (_HELPER, "Unit.MILLISECOND", "Unit.MICROSECOND"),
        (_HELPER, "tag == 'Q'", "tag == 'X'"),
        (_HELPER, "if (tag", "tag = 'X'; if (tag"),
        (_HELPER, "char tag", "cursor += 1; char tag"),
        (_HELPER, "cursor += 1; }", "throw new IllegalArgumentException(); }"),
    ):
        changed = {**_DECIMAL, path: _DECIMAL[path].replace(old, new)}
        assert changed != _DECIMAL
        index = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert index and not index.shortlist(_OBSERVED, expected_commit=_HEAD), new


def test_an_imported_front_end_must_be_tied_to_the_reader() -> None:
    source = _DECIMAL[_CALLER].replace(
        "private Envelope(Engine engine, String timePattern)",
        """public static Envelope create(Engine engine, String spec) {
    return new Envelope(spec);
  }
  private Envelope(String timePattern)""",
    )
    for body, expected in (
        ("return new Envelope(spec);", (_CALLER, _HELPER)),
        ('return new Envelope("fixed");', ()),
        ("return new Envelope();", ()),
        ("return null; // new Envelope(spec)", ()),
    ):
        texts = {**_DECIMAL, _CALLER: source.replace("return new Envelope(spec);", body)}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local and local.shortlist(_OBSERVED, expected_commit=_HEAD) == expected

    shadowed = source.replace("public static Envelope", "public static <Engine> Envelope")
    texts = {**_DECIMAL, _CALLER: shadowed}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD)


def test_the_returned_factory_must_receive_the_configured_constructor() -> None:
    contract = "code/demo/api/Channel.java"
    source = (
        _DECIMAL[_CALLER]
        .replace("import demo.api.Engine;", "import demo.api.Engine;\nimport demo.api.Channel;")
        .replace(
            "private Envelope(Engine engine, String timePattern)",
            """public static Channel create(String spec) {
    return wrap(new Envelope(spec));
  }
  private static Channel wrap(Envelope reader) {
    return Registry.bind(reader);
  }
  private Envelope(String timePattern)""",
        )
    )
    texts = {
        **_DECIMAL,
        _CALLER: source,
        contract: """package demo.api;
import demo.Envelope;
public interface Channel {
  public Envelope open(Engine engine);
}
""",
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_OBSERVED, expected_commit=_HEAD) == (_CALLER, _HELPER)
    for path, old, new in (
        (_CALLER, "bind(reader)", "bind(other)"),
        (_CALLER, "new Envelope(spec)", "new Envelope()"),
        (contract, "Engine engine", "Other engine"),
        (contract, "Envelope open", "String open"),
        (contract, "import demo.Envelope;", "import partner.Envelope;"),
        (contract, "import demo.Envelope;", ""),
        (contract, "public interface", "import partner.Engine;\npublic interface"),
        (contract, "interface Channel", "interface Channel<Engine>"),
        (contract, "interface Channel", "interface Channel<Envelope>"),
        (contract, "public Envelope open", "public <Engine> Envelope open"),
        (contract, "public Envelope open", "public <Envelope> Envelope open"),
    ):
        changed = {**texts, path: texts[path].replace(old, new)}
        local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD), new


@pytest.mark.parametrize(
    "old,new",
    [
        (
            "Engine engine, String timePattern",
            "Engine engine) {}\n  private Envelope(String timePattern",
        ),
        ("timeFormats.add", "List<Format> timeFormats = new ArrayList<>(); timeFormats.add"),
        ("timeFormats.add", "var alias = timeFormats; timeFormats.add"),
        ("new Format(timePattern));", "new Format(timePattern)); timeFormats.clear();"),
        ("new Format(timePattern));", "new Format(timePattern)); timeFormats = replacement;"),
    ],
)
def test_the_setting_must_reach_the_readers_collection(old: str, new: str) -> None:
    texts = {**_DECIMAL, _CALLER: _DECIMAL[_CALLER].replace(old, new)}
    assert texts != _DECIMAL
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD)


def test_a_missing_marker_requires_a_path_that_accepts_the_bare_fraction() -> None:
    query = _OBSERVED.replace(".04589Q", ".04589")
    marker = "char tag = text.charAt(cursor);\n    if (tag == 'Q') { cursor += 1; }"
    for replacement, expected in (
        ("", (_CALLER, _HELPER)),
        (marker.replace("cursor += 1;", "throw new IllegalArgumentException();"), ()),
        ("char tag = text.charAt(cursor);", ()),
    ):
        texts = {**_DECIMAL, _HELPER: _DECIMAL[_HELPER].replace(marker, replacement)}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local and local.shortlist(query, expected_commit=_HEAD) == expected


@pytest.mark.parametrize("operator,accepted", [(">", True), ("==", False), ("<=", False)])
def test_the_marker_must_not_reject_the_reported_end(operator: str, accepted: bool) -> None:
    suffix = f"if (text.length() {operator} cursor) {{ throw new IllegalArgumentException(); }}"
    helper = _DECIMAL[_HELPER].replace("cursor += 1; }", "cursor += 1; " + suffix + " }")
    texts = {**_DECIMAL, _HELPER: helper}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and bool(local.shortlist(_OBSERVED, expected_commit=_HEAD)) == accepted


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

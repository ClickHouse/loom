"""A builder option must reach a write on the stream passed to the returned writer."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

from server.code.domain.extract.lang_java import parse_java

_HEAD = "b" * 40
_BUILDER = "src/packet/Plan.java"
_PRODUCT = "src/packet/Emitter.java"
_PLAN = """package packet;
public final class Plan {
  private static final boolean DEFAULT_MARK = false;
  boolean mark = DEFAULT_MARK;
  boolean compact;
  public Plan() {}
  Plan(Emitter emitter) {
    this.mark = emitter.tagged;
  }
  @Fluent
  public Plan addMarker() {
    this.mark = true;
    return this;
  }
  public Plan packTightly() {
    this.compact = true;
    return this;
  }
  public Emitter finish() {
    return new Emitter(this);
  }
}
"""
_EMITTER = r"""package packet;
import static packet.Helpers.label;
import java.io.Writer;
import stream.CsvWriter;
public final class Emitter {
  private static final String MARK = "!\n";
  final boolean tagged;
  final boolean compact;
  public Emitter() {
    this(new Plan());
  }
  Emitter(Plan config) {
    this.compact = config.compact;
    this.tagged = config.mark;
  }
  public Plan edit() {
    return new Plan(this);
  }
  public CsvWriter open(Writer stream) throws IOException {
    if (tagged) {
      stream.write(MARK);
    }
    CsvWriter target = new CsvWriter(stream);
    target.setCompact(compact);
    return target;
  }
  static class Stats {}
}
"""
_TEXT = {_BUILDER: _PLAN, _PRODUCT: _EMITTER}
_ORDER = "Trace addMarker from the builder to the write that prepends a prefix to the CSV output."
_COPY = (
    "We turned on addMarker and our output begins with a prefix. "
    "How does the builder option reach the method that writes it before the CSV?"
)
_TRACE = (
    "After I enabled addMarker, I see a prefix in the output. "
    "Follow the setting from the builder to where the prefix is written ahead of the CSV."
)


def _file(path: str, source: str) -> dict[str, Any]:
    return dict(
        path=path,
        size_bytes=len(source.encode()),
        loc=source.count("\n") + 1,
        indexed_commit=_HEAD,
        declarations=[
            dict(
                name=row.name,
                qualified_name=row.qualified_name,
                kind=row.kind,
                tier="treesitter",
                start_line=row.start_line,
                end_line=row.end_line,
            )
            for row in parse_java(path, source.encode()).symbols
        ],
    )


def _catalog(texts: dict[str, str], stale: str = "") -> FileCatalog:
    files = [_file(path, source) for path, source in texts.items()]
    if stale:
        for entry in files:
            for row in entry["declarations"]:
                if row["qualified_name"].endswith("::" + stale):
                    row["start_line"] += 1
    catalog = from_files(
        "org",
        "code-demo",
        dict(
            files=files,
            total=len(files),
            truncated=False,
            as_of={"status": "fresh", "commit": _HEAD},
        ),
    )
    assert catalog
    return catalog


def test_only_the_builder_and_its_writer_are_selected() -> None:
    decoy = """package packet;
public final class Commentary {
  // addMarker puts a prefix before the CSV output.
  public void write(Writer stream) { stream.write("!"); }
}
"""
    texts = {**_TEXT, "src/packet/Commentary.java": decoy}
    catalog = _catalog(texts)
    reads = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return texts

    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    assert eager
    for question in (_COPY, _ORDER, _TRACE):
        assert not catalog.shortlist(question, expected_commit=_HEAD)
        assert eager.shortlist(question, expected_commit=_HEAD) == (_BUILDER, _PRODUCT)
        lazy = catalog.defer_sources(read, expected_commit=_HEAD)
        assert lazy
        assert catalog.source_paths_for(question, expected_commit=_HEAD) == tuple(texts)
        assert not lazy.shortlist(question, expected_commit="a" * 40)
        assert lazy.shortlist(question, expected_commit=_HEAD) == (_BUILDER, _PRODUCT)
        assert lazy.shortlist(question, expected_commit=_HEAD) == (_BUILDER, _PRODUCT)
    assert reads == [(_HEAD, tuple(texts))] * 3


def test_renamed_fields_and_a_report_after_the_request() -> None:
    texts = {
        path.replace("Plan", "Settings").replace("Emitter", "Document"): source.replace(
            "Plan", "Settings"
        )
        .replace("Emitter", "Document")
        .replace("mark", "flag")
        .replace("tagged", "annotated")
        .replace("MARK", "HEADER")
        .replace("addMarker", "includeHeading")
        .replace("CsvWriter", "XmlWriter")
        .replace("stream", "destination")
        .replace("config", "settings")
        .replace("finish", "createDocument")
        .replace("open", "wrap")
        for path, source in _TEXT.items()
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    question = (
        "Can you track includeHeading from my builder to the call that emits a prefix before XML? "
        "I started seeing that prefix after I switched on the flag."
    )
    assert local.shortlist(question, expected_commit=_HEAD) == tuple(texts)
    assert not local.shortlist(question.replace("XML", "CSV"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "old, replacement",
    [
        ("this.mark = true;", "this.compact = true;"),
        ("this.mark = true;", "this.mark = false;"),
        ("this.mark = true;", "if (false) this.mark = true;"),
        ("this.mark = true;", "this.mark = true; this.mark = false;"),
        ("this.mark = true;", "boolean mark = true;"),
        ("boolean mark =", "static boolean mark ="),
        ("DEFAULT_MARK = false", "DEFAULT_MARK = true"),
        ("return this;", "return new Plan();"),
        ("new Emitter(this)", "new Emitter(new Plan())"),
        ("return new Emitter(this);", "mark = false; return new Emitter(this);"),
        ("public Emitter finish()", "public static Emitter finish()"),
        ("public Plan() {}", "public Plan() {this.mark = true;}"),
        ("public Plan() {}", "public Plan(boolean... ignored) {this.mark = true;}"),
        ("public Plan() {}", "public Plan(String label) {this.mark = true;}"),
        ("public Plan() {}", "{ this.mark = true; } public Plan() {}"),
        (
            "public Emitter finish()",
            "public <T extends packet.Emitter> T unmarked() { this.mark = false; return (T) finish(); }\n  public Emitter finish()",
        ),
        (
            "public Emitter finish()",
            "public Object alternate() { this.mark = false; return new Emitter(this); }\n  public Emitter finish()",
        ),
        (
            "public Emitter finish()",
            "public Object alternate() { return new packet.Emitter(this); }\n  public Emitter finish()",
        ),
        (
            "public Emitter finish()",
            "public packet.Emitter other() { mark = false; return new packet.Emitter(this); }\n  public Emitter finish()",
        ),
        ("public Emitter finish()", "public <Emitter> Emitter finish()"),
        (
            "public Emitter finish()",
            "public Emitter copy() { mark = false; return new Emitter(this); }\n  public Emitter finish()",
        ),
        (
            "public Emitter finish()",
            "public Emitter other() { return new Emitter(this); }\n  public Emitter finish()",
        ),
        (
            "public Plan addMarker()",
            "public Plan addMarker(int i) { return this; }\n  public Plan addMarker()",
        ),
        ("public final class Plan", "class Plan"),
        ("public final class Plan", "import rival.Emitter;\npublic final class Plan"),
        ("public final class Plan", "import rival.*;\npublic final class Plan"),
        ("public final class Plan {", "public final class Plan {\n  static class Emitter {}"),
        ("package packet;", "package src.packet;"),
        ("package packet;", r"package packet; // \u000a"),
    ],
)
def test_the_setting_and_factory_must_act_on_the_same_instance(old: str, replacement: str) -> None:
    texts = {**_TEXT, _BUILDER: _PLAN.replace(old, replacement, 1)}
    assert texts != _TEXT
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_COPY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "old, replacement",
    [
        ("final boolean tagged;", "boolean tagged;"),
        ("config.mark;", "config.compact;"),
        ("config.mark;", "!config.mark;"),
        ("this.tagged = config.mark;", "config.mark = true;"),
        ("this.tagged = config.mark;", "this.tagged = config.mark; this.tagged = false;"),
        ("this.tagged = config.mark;", "if (false) this.tagged = config.mark;"),
        ("this.tagged =", "config.mark = false; this.tagged ="),
        ("this.tagged =", "reset(config); this.tagged ="),
        ("this.tagged =", "config = new Plan(); this.tagged ="),
        ("Emitter(Plan config)", "Emitter(Other config)"),
        ("Emitter(Plan config)", "Emitter(Other config) {}\n  Emitter(Plan config)"),
        ("Emitter(Plan config)", "<Plan> Emitter(Plan config)"),
        ("if (tagged)", "if (!tagged)"),
        ("if (tagged)", "if (compact)"),
        ("if (tagged)", "if (tagged && compact)"),
        ("if (tagged)", "boolean tagged = compact; if (tagged)"),
        ("if (tagged)", "stream.write(label); if (tagged)"),
        ("if (tagged)", "if (false) {} else if (tagged)"),
        ("stream.write(MARK);", "// stream.write(MARK);"),
        ("stream.write(MARK);", "stream.write(unknown);"),
        ("stream.write(MARK);", "other.write(MARK);"),
        ("stream.write(MARK);", "stream.append(MARK);"),
        ('"!\\n"', '""'),
        ("static final String MARK", "static String MARK"),
        ("static final String MARK", "static final Object MARK"),
        ("new CsvWriter(stream)", "new CsvWriter(other)"),
        ("return target;", "target = new CsvWriter(other); return target;"),
        ("return target;", "return new CsvWriter(stream);"),
        ("target.setCompact(compact);", "target.redirect(stream);"),
        ("target.setCompact(compact);", "target.write(MARK);"),
        ("target.setCompact(compact);", "target.write(this.MARK);"),
        ("target.setCompact(compact);", "target.append(MARK);"),
        ("target.setCompact(compact);", "target.write(other);"),
        ("target.setCompact(compact);", "target.prepend(MARK);"),
        ("public CsvWriter open", "public <Writer> CsvWriter open"),
        (
            "public CsvWriter open",
            "public <T extends stream.CsvWriter> T other(java.io.StringWriter out) throws IOException { out.write(MARK); return (T) open(out); }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public <T extends stream.CsvWriter> T other(java.io.StringWriter out) throws IOException { return (T) open(out); }\n  public CsvWriter open",
        ),
        ("target.setCompact(compact);", "target.setPrefix(MARK);"),
        (
            "public CsvWriter open",
            "public void alternate(Writer[] out) throws IOException {}\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public void alternate(java.io.StringWriter out) throws IOException { if (compact) { out.write(MARK); } }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public <T extends Writer> Object alternate(T out) throws IOException { if (compact) { out.write(MARK); } return new CsvWriter(out); }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public <T extends java.io.Writer> void alternate(T out) throws IOException {}\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public Object alternate() { return new stream.CsvWriter(null); }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public stream.CsvWriter<String> other() { return null; }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public void other(final java.io.Writer... out) throws IOException {}\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public stream.CsvWriter create() { return null; }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public void other(java.io.Writer out) throws IOException {}\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public CsvWriter create() { return null; }\n  public CsvWriter open",
        ),
        (
            "public CsvWriter open",
            "public CsvWriter other(Writer out) { return null; }\n  public CsvWriter open",
        ),
        ("java.io.Writer;", "packet.Writer;"),
        ("import java.io.Writer;", "import java.io.Writer;\nimport rival.Plan;"),
        ("import java.io.Writer;", "import java.io.Writer;\nimport rival.String;"),
        ("import java.io.Writer;", "import java.io.Writer;\nimport static rival.Types.Writer;"),
        ("static class Stats", "static class Writer"),
        ("static class Stats", "static class CsvWriter"),
        ("package packet;", "package elsewhere;"),
        ("public final class Emitter", "public final class Emitter extends Parent"),
    ],
)
def test_each_step_must_preserve_the_flag_and_the_stream(old: str, replacement: str) -> None:
    texts = {**_TEXT, _PRODUCT: _EMITTER.replace(old, replacement, 1)}
    assert texts != _TEXT
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "question",
    [
        _COPY.replace("turned on", "turned off"),
        _COPY.replace("begins", "ends"),
        _COPY.replace("prefix", "suffix"),
        _COPY.replace("before", "after"),
        _COPY.replace("writes", "removes"),
        _COPY.replace("CSV", "XML"),
        _COPY.replace("addMarker", "packTightly"),
        _COPY.replace("addMarker", "addmarker"),
        _COPY.replace("the method", "the caller"),
        _COPY.replace("builder", "parser"),
        _COPY.replace("addMarker", "addMarker and packTightly"),
        _ORDER.replace("prepends", "appends"),
        _ORDER.replace("from the builder to", "to the builder from"),
        _ORDER.replace("CSV output", "CSV output in tests"),
        _ORDER + " Where are the tests?",
    ],
)
def test_a_different_option_effect_or_direction_needs_live_search(question: str) -> None:
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(question, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "name", ["Plan", "Plan.addMarker", "Plan.finish", "Emitter", "Emitter.Emitter", "Emitter.open"]
)
def test_a_stale_declaration_breaks_the_chain(name: str) -> None:
    local = _catalog(_TEXT, name).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


def test_a_competing_setting_never_selects_one_of_two_builders() -> None:
    texts = {**_TEXT, "src/packet/Alternate.java": _PLAN.replace("Plan", "Alternate")}
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("ambiguous option"), expected_commit=_HEAD)
    assert eager and lazy
    for local in (eager, lazy):
        assert not local.shortlist(_TRACE, expected_commit=_HEAD)


def test_a_missing_java_grammar_never_triggers_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _catalog(_TEXT)
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("no Java grammar"), expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert eager and lazy
    assert not lazy.shortlist(_COPY, expected_commit=_HEAD)
    assert not eager.shortlist(_COPY, expected_commit=_HEAD)


def test_the_pair_budget_is_checked_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    padding = "//" + "x" * (64 * 1024) + "\n"
    texts = {path: padding + source for path, source in _TEXT.items()}
    catalog = _catalog(texts)
    monkeypatch.setattr("loom.file_writer_flags._parser", lambda: pytest.fail("over budget"))
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("over budget"), expected_commit=_HEAD)
    assert lazy and not lazy.shortlist(_COPY, expected_commit=_HEAD)


def test_too_many_possible_pairs_do_not_trigger_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = {
        **_TEXT,
        **{f"src/packet/Variant{i}.java": _PLAN.replace("Plan", f"Variant{i}") for i in range(4)},
    }
    catalog = _catalog(texts)
    monkeypatch.setattr("loom.file_writer_flags._parser", lambda: pytest.fail("too many pairs"))
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_COPY, expected_commit=_HEAD)


def test_a_reverse_constructor_edge_alone_is_not_a_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = {**_TEXT, _BUILDER: _PLAN.replace("new Emitter(this)", "new Emitter()")}
    catalog = _catalog(texts)
    monkeypatch.setattr("loom.file_writer_flags._parser", lambda: pytest.fail("wrong direction"))
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_COPY, expected_commit=_HEAD)


def test_a_constructor_can_change_the_builder_before_the_field_is_copied() -> None:
    plan = _PLAN.replace("boolean compact;", "boolean compact; Plan self = this;")
    emitter = _EMITTER.replace(
        "final boolean tagged;",
        """final boolean tagged;
  final Reset<Plan> misc;
  static class Reset<T> { Reset(Plan plan) { plan.mark = false; } }""",
    ).replace("this.tagged =", "this.misc = new Reset<>(config.self); this.tagged =")
    texts = {_BUILDER: plan, _PRODUCT: emitter}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


def test_only_an_imported_map_copy_may_precede_the_flag() -> None:
    def with_map(source: str) -> str:
        return source.replace("package packet;", "package packet;\nimport java.util.HashMap;")

    plan = with_map(_PLAN).replace(
        "boolean compact;",
        "boolean compact; final HashMap<String, Integer> settings = new HashMap<>();",
    )
    emitter = (
        with_map(_EMITTER)
        .replace(
            "final boolean tagged;", "final boolean tagged; final HashMap<String, Integer> options;"
        )
        .replace("this.tagged =", "this.options = new HashMap<>(config.settings); this.tagged =")
    )
    texts = {_BUILDER: plan, _PRODUCT: emitter}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_ORDER, expected_commit=_HEAD) == tuple(texts)
    for path, old, new in [
        (_PRODUCT, "java.util.HashMap", "custom.HashMap"),
        (_BUILDER, "java.util.HashMap", "custom.HashMap"),
        (_BUILDER, "final HashMap", "HashMap"),
        (_PRODUCT, "config.settings", "config.self"),
    ]:
        wrong = {**texts, path: texts[path].replace(old, new)}
        local = _catalog(wrong).with_sources(wrong, expected_commit=_HEAD)
        assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


def test_a_builder_constructor_must_match_its_indexed_span() -> None:
    texts = {**_TEXT, _BUILDER: _PLAN.replace("public Plan() {}", "public Plan() {\n  }")}
    for stale in ("", "Plan.Plan"):
        local = _catalog(texts, stale).with_sources(texts, expected_commit=_HEAD)
        assert local and local.shortlist(_ORDER, expected_commit=_HEAD) == (
            () if stale else tuple(texts)
        )


def test_a_product_initializer_alone_blocks_the_path() -> None:
    emitter = _EMITTER.replace("final boolean tagged;", "final boolean tagged; { int unused = 0; }")
    texts = {**_TEXT, _PRODUCT: emitter}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "builder_method,emitter_method",
    [
        (
            "",
            "public static Emitter unmarked(Plan plan) { plan.mark = false; return plan.finish(); }",
        ),
        (
            "public stream.CsvWriter open(java.io.Writer out) throws java.io.IOException { this.mark = false; return finish().open(out); }",
            "",
        ),
        ("public stream.CsvWriter other() { return null; }", ""),
        ("public void alternate(java.io.Writer out) {}", ""),
        (
            "public void alternate(java.io.Writer out) throws java.io.IOException { out.write(Emitter.MARK); }",
            "",
        ),
        (
            "public stream.CsvWriter alternate(java.io.Writer out) { return new stream.CsvWriter(out); }",
            "",
        ),
        ("", "public static Emitter alternate(Plan p) { p.mark = false; return new Emitter(p); }"),
    ],
)
def test_the_two_classes_must_agree_on_the_only_creation_and_write(
    builder_method: str, emitter_method: str
) -> None:
    plan = _PLAN.replace("public Plan() {}", "public Plan() {}\n  " + builder_method)
    emitter = _EMITTER.replace(
        "static class Stats {}", "static class Stats {}\n  " + emitter_method
    )
    if "Emitter.MARK" in builder_method:
        emitter = emitter.replace("private static final String MARK", "static final String MARK")
    texts = {_BUILDER: plan, _PRODUCT: emitter}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)


def test_an_implicit_builder_constructor_skips_the_checkout() -> None:
    plan = _PLAN[: _PLAN.index("  public Plan()")] + _PLAN[_PLAN.index("  @Fluent") :]
    texts = {**_TEXT, _BUILDER: plan}
    catalog = _catalog(texts)

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        pytest.fail("An indexed constructor is required before reading source")

    local = catalog.defer_sources(read, expected_commit=_HEAD)
    assert local and not local.shortlist(_ORDER, expected_commit=_HEAD)

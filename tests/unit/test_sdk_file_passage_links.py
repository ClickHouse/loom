"""Passage links must have witnesses inside the verified source view."""

from __future__ import annotations

from collections.abc import Iterator
from hashlib import sha256
from math import sqrt

import pytest
from loom import file_passage_links
from loom.file_catalog import FileCatalog, from_files
from loom.file_passage_links import Link, Links, build


def _digest(name: str) -> bytes:
    return sha256(name.encode()).digest()


def _terms(name: str) -> set[bytes]:
    return {_digest(part) for part in name.lower().split("_")}


def _links(catalog: FileCatalog, sources: dict[str, str]) -> Links:
    return build(catalog, sources, _digest, terms=_terms, masks={})


def _catalog(
    sources: dict[str, str],
    names: tuple[str, ...],
    *,
    calls: tuple[int, ...] = (),
    end: int | None = None,
    classes: tuple[int, ...] = (),
) -> FileCatalog:
    rows = []
    for i, (path, source) in enumerate(sources.items()):
        name = names[i]
        lines = source.count("\n") + 1
        rows.append(
            dict(
                path=path,
                indexed_commit="a" * 40,
                size_bytes=len(source.encode()),
                loc=lines,
                declarations=[
                    dict(
                        name=name,
                        kind="class" if i in classes else "function",
                        tier="treesitter",
                        qualified_name=path.rsplit(".", 1)[0].replace("/", ".") + "::" + name,
                        start_line=1,
                        end_line=end if end and i == 0 else lines,
                    )
                ],
                links=[[0, target, 0, "calls"] for target in calls] if i == 0 else [],
            )
        )
    result = from_files(
        "org",
        "code-a",
        dict(
            files=rows,
            total=len(rows),
            truncated=False,
            as_of={"commit": "a" * 40, "status": "fresh"},
        ),
        include_links=True,
    )
    assert result is not None
    return result


@pytest.mark.parametrize("line,expected", [(8, (0, 1)), (9, (0, 2)), (16, (0, 2)), (17, (1, 3))])
def test_calls_locate_overlapping_passages_in_path_order(
    line: int, expected: tuple[int, int]
) -> None:
    sources = {
        "z.py": "def route():\n" + "\n" * (line - 2) + "    return prepare()\n",
        "a.py": "def prepare():\n" + "\n" * 15 + "    return 1\n",
    }
    cat = _catalog(sources, ("route", "prepare"), calls=(1,))
    links = _links(cat, sources)
    assert links == {
        ("a.py", "z.py"): (
            Link(
                "a.py",
                "z.py",
                ((0, 3),),
                (expected,),
                "typed",
                0.85,
                _digest("prepare"),
                frozenset(_terms("prepare")),
                False,
            ),
        )
    }
    assert "prepare" not in repr(links)


def test_same_name_needs_one_indexed_target_in_the_caller() -> None:
    sources = {
        "a.py": "def route():\n    left.emit_record()\n",
        "b.py": "def emit_record(): pass\n",
        "c.py": "def emit_record(): pass\n",
    }
    names = ("route", "emit_record", "emit_record")
    assert not _links(_catalog(sources, names), sources)
    assert not _links(_catalog(sources, names, calls=(1, 2)), sources)
    linked = _links(_catalog(sources, names, calls=(2,)), sources)
    assert set(linked) == {("a.py", "c.py")} and linked["a.py", "c.py"][0].kind == "typed"
    assert linked["a.py", "c.py"][0].weight == 0.85 / sqrt(2)
    sources["a.py"] = "def route(): pass\ndef unrelated(): left.emit_record()\n"
    assert not _links(_catalog(sources, names, calls=(2,), end=1), sources)


@pytest.mark.parametrize(
    ("ext", "source"),
    [
        (
            "py",
            'def route():\n    # prepare()\n    text = """\nprepare()\n"""\n    return "prepare()"',
        ),
        ("py", 'def route():\n    return f"prepare() {prepare()}"\n'),
        ("go", "func route() { /* prepare() */ value := `line\nprepare()` }"),
        ("go", "func route() { /*/ prepare() */ }"),
        ("java", 'void route() { String value = """\nprepare()\n"""; }'),
        ("ts", "function route() { const text = `prepare()`; /* prepare() */ }"),
        ("js", "function route() { const text = /prepare()/g; }"),
        ("js", 'const msg = 3/4 + "cost: \\\nprepare()";'),
        ("ts", 'const msg = 3/4 + "cost: \\\r\nprepare()";'),
        ("js", 'const msg = `${format("}", `prepare()`)}`;'),
        ("ts", "const message = `value is ${render(`prepare()`)}`"),
        ("js", "const fraction = size / count /*\nprepare()\n*/"),
        ("rs", 'fn route() { let note = r##" "\nprepare()\n"##; /* /* ok */ prepare() */ }'),
        ("rs", 'fn route() { let note = "a\\" prepare()"; // prepare()\n}'),
    ],
)
def test_comments_and_literals_are_not_calls(ext: str, source: str) -> None:
    sources = {"a." + ext: source, "b." + ext: "fn prepare() {}\n"}
    cat = _catalog(sources, ("route", "prepare"), calls=(1,))
    assert not _links(cat, sources)


def test_the_first_call_after_a_go_block_comment_is_visible() -> None:
    sources = {
        "a.go": "func route() { /* path /*/ prepare() }\n",
        "b.go": "func prepare() {}\n",
    }
    assert _links(_catalog(sources, ("route", "prepare")), sources)


@pytest.mark.parametrize("ext", ["rs", "java", "ts", "go"])
def test_exact_invocation_name_after_a_comment_is_a_hint(ext: str) -> None:
    paths = "a." + ext, "b." + ext
    sources = {
        paths[0]: "/*\n" + "\n" * 15 + "*/ prepare(); prepare();\n",
        paths[1]: "fn prepare() {}",
    }
    result = _links(_catalog(sources, ("route", "prepare")), sources)
    assert result == {
        paths: (
            Link(
                *paths,
                ((1, 3),),
                ((0, 1),),
                "named",
                0.85,
                _digest("prepare"),
                frozenset(_terms("prepare")),
                True,
            ),
        )
    }


def test_shared_field_uses_the_write_and_the_read_only() -> None:
    sources = {
        "z.py": "def save(item):\n    print(item.pending_value)\n"
        + "\n" * 14
        + "    item.pending_value = 3",
        "a.py": "def read(item):\n    return item.pending_value",
    }
    cat = _catalog(sources, ("save", "read"))
    assert _links(cat, sources) == {
        ("a.py", "z.py"): (
            Link(
                "a.py",
                "z.py",
                ((0, 1),),
                ((1, 3),),
                "state",
                1.0,
                _digest("pending_value"),
                frozenset(),
                False,
            ),
        )
    }
    sources["c.py"] = "def reset(item):\n    item.pending_value = 0"
    assert not _links(_catalog(sources, ("save", "read", "reset")), sources)


@pytest.mark.parametrize(
    "expr",
    [
        "item.pending_value == 3",
        "item.pending_value()",
        "item.pending_value != 3",
        "'item.pending_value = 3'",
        "item.pending_value >= 3",
        "item.pending_value: int  # value = 3",
        'item.pending_value: "value = 3"',
        "item.pending_value",
    ],
)
def test_a_shared_read_alone_cannot_link_two_files(expr: str) -> None:
    sources = {
        "a.py": "def save(item):\n    " + expr,
        "b.py": "def read(item):\n    return item.pending_value",
    }
    assert not _links(_catalog(sources, ("save", "read")), sources)


def test_an_incomplete_or_non_source_view_does_not_create_evidence() -> None:
    sources = {"a.py": "def load(): return prepare()", "b.py": "def prepare(): pass"}
    cat = _catalog(sources, ("load", "prepare"))
    assert not _links(cat, {"a.py": sources["a.py"]})
    for prefix in ("docs/", "examples/", "tests/"):
        other = {"a.py": sources["a.py"], prefix + "b.py": sources["b.py"]}
        assert not _links(_catalog(other, ("load", "prepare"), calls=(1,)), other)


def test_truncated_python_source_loses_the_evidence() -> None:
    sources = {"a.py": "def route():\n    prepare()\n    value = (", "b.py": "def prepare(): pass"}
    assert not _links(_catalog(sources, ("route", "prepare")), sources)


def test_an_annotation_can_be_a_write_but_a_branch_cannot() -> None:
    sources = {
        "a.py": "def save(item):\n    item.pending_value: list[int] = []",
        "b.py": "def read(item):\n    return item.pending_value",
    }
    names = ("save", "read")
    links = _links(_catalog(sources, names), sources)
    assert links["a.py", "b.py"][0].kind == "state"
    sources["a.py"] = "def save(item):\n    if item.pending_value: flag = True"
    assert not _links(_catalog(sources, names), sources)


def test_a_keyword_argument_is_not_a_shared_write() -> None:
    sources = {"a.py": "configure(RETRY_LIMIT=3)", "b.py": "delay = RETRY_LIMIT"}
    assert not _links(_catalog(sources, ("save", "read")), sources)


def test_an_import_is_not_a_read() -> None:
    sources = {"a.py": "RETRY_LIMIT = 3", "b.py": "from a import (\n    RETRY_LIMIT,\n)"}
    assert not _links(_catalog(sources, ("save", "read")), sources)


def test_a_declaration_is_not_evidence_for_a_call() -> None:
    sources = {"a.py": "@decorate\ndef prepare(): pass", "b.py": "def prepare(): pass"}
    cat = _catalog(sources, ("prepare", "prepare"), calls=(1,))
    assert not _links(cat, sources)


def test_shared_spellings_across_languages_are_not_evidence() -> None:
    sources = {
        "a.py": "def route(item):\n    item.pending_value = prepare()",
        "b.go": "func prepare() { return item.pending_value }",
    }
    assert not _links(_catalog(sources, ("route", "prepare")), sources)


@pytest.mark.parametrize("budget", ["_MAX_SITES", "_MAX_LINKS", "_MAX_PAIR"])
def test_budgets_do_not_return_a_partial_relation(
    budget: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(file_passage_links, budget, 1)
    sources = {
        "a.py": "def route():\n    prepare()\n" + "\n" * 8 + "    prepare()",
        "b.py": "def prepare(): pass",
    }
    cat = _catalog(sources, ("route", "prepare"))
    masks: dict[str, bytearray] = {}
    assert not build(cat, sources, _digest, terms=_terms, masks=masks)
    assert not masks


def test_interpolated_text_cannot_claim_a_body_match() -> None:
    sources = {
        "a.py": 'def route(x): return f"invoice {{due}} {x} payment"',
        "b.py": "def prepare(): pass",
    }
    masks: dict[str, bytearray] = {}
    cat = _catalog(sources, ("route", "prepare"))
    build(cat, sources, _digest, terms=_terms, masks=masks)
    for word in ("invoice", "payment", "due"):
        assert masks["a.py"][sources["a.py"].index(word)] == 2
    assert masks["a.py"][sources["a.py"].index("route")] == 1


def test_only_an_indexed_constructor_in_a_single_destination_qualifies() -> None:
    sources = {"a.py": "def route(): return Entry()", "b.py": "class Entry: pass"}
    names = ("route", "Entry")
    assert not _links(_catalog(sources, names, classes=(1,)), sources)
    cat = _catalog(sources, names, calls=(1,), classes=(1,))
    (edge,) = _links(cat, sources)["a.py", "b.py"]
    assert edge.kind == "construct" and edge.from_left
    assert edge.terms == frozenset({_digest("entry")})
    sources["a.py"] = 'def route(): return "Entry()"'
    assert not _links(_catalog(sources, names, calls=(1,), classes=(1,)), sources)
    sources["a.py"] = "def route(): return Entry(other())"
    sources["c.py"] = "def other(): pass"
    cat = _catalog(sources, (*names, "other"), calls=(1, 2), classes=(1,))
    assert set(_links(cat, sources)) == {("a.py", "c.py")}


def test_repeated_calls_share_hashed_terms_without_revisiting_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = {
        "a.py": "def route():\n    emit_record()\n" + "\n" * 16 + "    emit_record()",
        "b.py": "def emit_record(): pass",
    }
    visits = []
    words = file_passage_links._words

    def scan(
        path: str, text: str, regions: file_passage_links._Regions
    ) -> Iterator[tuple[int, str, str, str]]:
        visits.append(path)
        yield from words(path, text, regions)

    monkeypatch.setattr(file_passage_links, "_words", scan)
    calls = []

    def count(name: str) -> set[bytes]:
        calls.append(name)
        return _terms(name)

    cat = _catalog(sources, ("route", "emit_record"), calls=(1,))
    links = build(cat, sources, _digest, terms=count, masks={})
    first, second = links["a.py", "b.py"]
    assert first.left != second.left
    assert first.terms is second.terms
    assert first.terms == frozenset({_digest("emit"), _digest("record")})
    assert visits == sorted(sources)
    assert calls == ["emit_record"]
    assert "emit_record" not in repr(links)


@pytest.mark.parametrize(
    "source",
    [
        "configure(\n    RETRY_LIMIT=3,\n)",
        "def fetch(\n    RETRY_LIMIT: int = 3,\n): pass",
        "options = [configure(\n    RETRY_LIMIT=3,\n)]",
    ],
)
def test_a_wrapped_argument_is_not_a_write(source: str) -> None:
    text = {"a.py": source, "b.py": "delay = RETRY_LIMIT"}
    assert not _links(_catalog(text, ("save", "read")), text)


@pytest.mark.parametrize(
    "source",
    [
        'import {\n RETRY_LIMIT,\n} from "./a"',
        'import { "field" as item,\n RETRY_LIMIT,\n} from "./a";',
        'import type {\n RETRY_LIMIT,\n} from "./a";',
        'import\n{ RETRY_LIMIT } from "./a";',
        'import { // tune delays\n RETRY_LIMIT\n} from "./a"',
    ],
)
def test_a_wrapped_import_is_not_a_shared_read(source: str) -> None:
    text = {"a.ts": "const RETRY_LIMIT = 3;", "b.ts": source}
    assert not _links(_catalog(text, ("save", "read")), text)


def test_a_wrapped_import_ends_before_the_first_read() -> None:
    text = {
        "a.ts": "const RETRY_LIMIT = 3;",
        "b.ts": 'import {\n RETRY_LIMIT\n} from "./a"\nlet delay = RETRY_LIMIT',
    }
    assert _links(_catalog(text, ("save", "read")), text)


@pytest.mark.parametrize(
    ("ext", "writer", "reader"),
    [
        ("py", "def route():\n    RETRY_LIMIT = 3", "def pause(RETRY_LIMIT): pass"),
        ("py", "RETRY_LIMIT = 3", "def pause(\n    RETRY_LIMIT,\n): pass"),
        ("py", "def route():\n    RETRY_LIMIT = 3", "wait = RETRY_LIMIT"),
        ("py", "RETRY_LIMIT = 3", "val = lambda RETRY_LIMIT: 0"),
        ("ts", "function route(order, RETRY_LIMIT = 3) {}", "let delay = RETRY_LIMIT;"),
        ("ts", "const RETRY_LIMIT = 3;", 'export { RETRY_LIMIT } from "./a";'),
        ("js", "const RETRY_LIMIT = 3;", 'export {\n RETRY_LIMIT as delay\n} from "./a";'),
        ("js", "const RETRY_LIMIT = 3;", "const choose = (RETRY_LIMIT) => 0;"),
        ("js", "const RETRY_LIMIT = 3;", "const choose = RETRY_LIMIT => 0;"),
        ("ts", "const RETRY_LIMIT = 3;", "const choose = RETRY_LIMIT /* msg */ => 0;"),
        ("ts", "const RETRY_LIMIT = 3;", "const choose = RETRY_LIMIT" + " " * 67 + "=> 0;"),
        ("js", "const RETRY_LIMIT = 3;", "function pause(RETRY_LIMIT) {}"),
    ],
)
def test_local_bindings_and_exports_do_not_connect_modules(
    ext: str, writer: str, reader: str
) -> None:
    text = {"a." + ext: writer, "b." + ext: reader}
    assert not _links(_catalog(text, ("route", "pause")), text)


@pytest.mark.parametrize(
    "template",
    [
        '`a ${format("}", `prepare()`)}`',
        '`a ${a ? `b ${b}` : "{"}`',
        "`a ${/* } */ call()}`",
    ],
)
def test_the_first_call_after_a_script_template_is_visible(template: str) -> None:
    sources = {
        "a.ts": "const note = " + template + ";\nprepare();",
        "b.ts": "function prepare() {}",
    }
    assert _links(_catalog(sources, ("route", "prepare")), sources)


def test_an_imported_lookup_key_links_to_the_module_definition() -> None:
    sources = {
        "a.py": "EVENT_NAME = 'ready'\n",
        "b.py": "from a import EVENT_NAME\nif callbacks[EVENT_NAME]: run()",
    }
    assert _links(_catalog(sources, ("route", "prepare")), sources)

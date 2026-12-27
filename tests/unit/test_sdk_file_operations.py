"""A pair of operations must share one indexed and observed call."""

from __future__ import annotations

import sys

import pytest
from loom.file_catalog import from_files

from server.code.domain.extract.lang_go import parse_go

_SHA = "c" * 40
_LEFT = """package drawing

type Canvas struct {
    palette []string
    layout Layout
    panes []*Pane
    title []string
    captions []string
}
type Pane struct {
    palette []string
    layout Layout
}

func (c *Canvas) Preview() *Pane {
    pane := &Pane{layout: copyLayout(c.layout), palette: c.palette}
    c.attach(pane)
    return pane
}

func (c *Canvas) attach(p *Pane) *Canvas {
    c.panes = append(c.panes, p)
    return c
}

func (c *Canvas) SaveText(text []string) error {
    if err := compare(text, c.title); err != nil {
        return err
    }
    c.captions = text
    return nil
}
"""
_RIGHT = """package drawing

import "fmt"

type Layout struct {
    columns []string
    keys []string
}

func copyLayout(in Layout) Layout {
    out := in
    out.columns = make([]string, len(in.columns))
    copy(out.columns, in.columns)
    out.keys = make([]string, len(in.keys))
    copy(out.keys, in.keys)
    return out
}

func compare(a, b []string) error {
    if len(a) != len(b) {
        return fmt.Errorf("width mismatch")
    }
    return nil
}
"""
_STORE = (
    "The preview uses the same palette. "
    "Where is the pane attached and how are its columns and keys copied?"
)
_CHECK = "Show where saving captions checks the title and where the width mismatch is reported."


def _catalog(left=_LEFT, right=_RIGHT, *, links=True, stale="", reverse=False):
    texts = {"view.go": left, "support.go": right}
    if reverse:
        texts = dict(reversed(list(texts.items())))
    files = []
    indices = {}
    for i, (path, text) in enumerate(texts.items()):
        rows = []
        for row in parse_go(path, text.encode()).symbols:
            if row.kind not in ("struct", "function"):
                continue
            indices[row.name] = (i, len(rows))
            rows.append(
                dict(
                    name=row.name,
                    qualified_name=row.qualified_name,
                    kind=row.kind,
                    tier="treesitter",
                    start_line=row.start_line,
                    end_line=row.end_line + int(row.name == stale),
                )
            )
        files.append(
            dict(
                path=path,
                indexed_commit=_SHA,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                declarations=rows,
                links=[],
            )
        )
    if links:
        for sender, helper in [
            ("Preview", "copyLayout"),
            ("SaveText", "compare"),
            ("SaveEntry", "compare"),
        ]:
            if sender not in indices:
                continue
            i, n = indices[sender]
            files[i]["links"].append([n, *indices[helper], "calls"])
    catalog = from_files(
        "org",
        "ns",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_SHA)
        ),
        include_links=True,
    )
    assert catalog
    return catalog, texts


@pytest.mark.parametrize("query", [_STORE, _CHECK])
@pytest.mark.parametrize("reverse", [False, True])
def test_operations_use_the_same_call_in_both_loading_modes(query, reverse):
    catalog, texts = _catalog(reverse=reverse)
    assert not catalog.shortlist(query, expected_commit=_SHA)
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(texts)
    for client in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert client
        assert not client.shortlist(query, expected_commit="b" * 40)
        assert client.shortlist(query, expected_commit=_SHA) == ("view.go", "support.go")


@pytest.mark.parametrize(
    ("query", "changes"),
    [
        (_STORE, {"links": False}),
        (_STORE, {"stale": "Preview"}),
        (_CHECK, {"stale": "compare"}),
        (_STORE, {"left": _LEFT.replace("c.attach(pane)", "// c.attach(pane)")}),
        (_STORE, {"right": _RIGHT.replace("copy(out.keys", "// copy(out.keys")}),
        (_STORE, {"left": _LEFT.replace("copyLayout(c.layout)", "c.layout")}),
        (_CHECK, {"left": _LEFT.replace("compare(text, c.title)", "compare(text, c.captions)")}),
        (_CHECK, {"left": _LEFT.replace("return err", "return nil")}),
        (_CHECK, {"left": _LEFT.replace("if err :=", "compare := other; if err :=")}),
        (_CHECK, {"left": _LEFT.replace("if err :=", "return nil; if err :=")}),
        (_CHECK, {"right": _RIGHT.replace("len(b)", "len(a)")}),
        (_CHECK, {"right": _RIGHT.replace("len(b)", "len(/* b */a)")}),
        (_CHECK, {"right": _RIGHT.replace("len(a) != len(b)", "false")}),
        (_CHECK, {"right": _RIGHT.replace("len(b)", "len(b) && false")}),
        (_STORE, {"right": _RIGHT.replace("return out", "out = in; return out")}),
        (_STORE, {"right": _RIGHT.replace("return out", "out.keys = in.keys; return out")}),
        (
            _STORE,
            {"right": _RIGHT.replace("copy(out.keys, in.keys)", "copy(out.keys, in.columns)")},
        ),
        (_STORE, {"right": _RIGHT.replace("return out", "return in")}),
        (_STORE, {"left": _LEFT.replace("palette: c.palette", "palette: c.title")}),
        (_STORE, {"left": _LEFT.replace("append(c.panes, p)", "append(c.panes, nil)")}),
        (
            _CHECK,
            {
                "right": _RIGHT.replace(
                    'return fmt.Errorf("width mismatch")', "return nil // width mismatch"
                )
            },
        ),
        (_STORE.replace("keys", "cells"), {}),
        (_STORE.replace("keys", "key bindings"), {}),
        (_STORE.replace("keys", "key columns"), {}),
        (_STORE.replace("keys", "key patterns"), {}),
        (_STORE.replace("keys", "columns"), {}),
        (
            _STORE.replace("keys", "key bindings"),
            {"right": _RIGHT.replace("keys []string", "keys []string; keyBindings []string")},
        ),
        (_STORE.replace("same palette", "same style"), {}),
        (_STORE.replace("its columns", "the widget's columns"), {}),
        (_STORE.replace("pane", "brush"), {}),
        (_STORE.replace("attached", "removed"), {}),
        (_CHECK.replace("saving", "loading"), {}),
        (_CHECK.replace("width", "color"), {}),
        (_CHECK.replace("reported", "ignored"), {}),
        (_CHECK.replace("the title", "the title or footer"), {}),
        (_CHECK.replace("checks", "never checks"), {}),
        (_CHECK.replace("where the width", "where tests show the width"), {}),
        (
            _STORE.replace(
                "how are its columns and keys copied", "where the width mismatch is reported"
            ),
            {},
        ),
    ],
)
def test_operations_cannot_borrow_missing_evidence(query, changes):
    catalog, texts = _catalog(**changes)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


def test_an_element_operation_must_use_the_corresponding_input_field():
    source = (
        _RIGHT.replace("len(in.keys)", "0").replace(
            "copy(out.keys, in.keys)",
            "for _, token := range in.keys { out.keys = append(out.keys, copyToken(token)) }",
        )
        + "\nfunc copyToken(s string) string { return s }\n"
    )
    query = _STORE.replace("same palette", "source’s palette").replace(
        "its columns", "the source’s columns"
    )
    catalog, texts = _catalog(right=source)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(query, expected_commit=_SHA) == tuple(texts)
    catalog, texts = _catalog(right=source.replace("range in.keys", "range in.columns"))
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


def test_the_write_must_be_reachable_after_the_check():
    left = (
        _LEFT.replace("title []string", "title *struct{ letters []string }")
        .replace(
            "if err := compare(text, c.title)",
            "if c.title != nil { if err := compare(text, c.title.letters)",
        )
        .replace("c.captions = text", "}\n    c.captions = text")
    )
    right = _RIGHT.replace(
        "if len(a) != len(b)", "for _, x := range a { for _, y := range b { if x == y"
    ).replace("return nil", "}}\n    return nil")
    catalog, texts = _catalog(left=left, right=right)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(_CHECK, expected_commit=_SHA) == tuple(texts)
    split = left.replace("}\n    c.captions = text", "} else { c.captions = text }")
    catalog, texts = _catalog(left=split, right=right)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_CHECK, expected_commit=_SHA)


def test_two_matching_callers_are_ambiguous_even_in_the_same_file():
    method = _LEFT[_LEFT.index("func (c *Canvas) SaveText") :]
    catalog, texts = _catalog(left=_LEFT + method.replace("SaveText", "SaveEntry"))
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_CHECK, expected_commit=_SHA)


def test_missing_go_parser_keeps_the_deferred_reader_idle(monkeypatch):
    catalog, _ = _catalog()
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    lazy = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected source read"), expected_commit=_SHA
    )
    assert lazy and not lazy.shortlist(_STORE, expected_commit=_SHA)
    assert not lazy.shortlist(_CHECK, expected_commit=_SHA)


def test_qualifier_has_to_agree_with_the_copied_field():
    right = _RIGHT.replace("keys", "keyBindings")
    catalog, texts = _catalog(right=right)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local
    assert local.shortlist(_STORE.replace("keys", "key bindings"), expected_commit=_SHA) == tuple(
        texts
    )
    assert not local.shortlist(_STORE.replace("keys", "key events"), expected_commit=_SHA)


@pytest.mark.parametrize(
    "sharing",
    (
        "shares the palette with its parent",
        "shares its parent’s palette",
        "uses the same palette as its parent",
    ),
)
def test_parent_ownership_can_be_stated_before_or_after_the_shared_field(sharing):
    catalog, texts = _catalog()
    query = _STORE.replace("uses the same palette", sharing)
    for client in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert client and client.shortlist(query, expected_commit=_SHA) == tuple(texts)
        assert client.shortlist(
            query.replace("its columns", "the parent's columns"), expected_commit=_SHA
        ) == tuple(texts)
        assert not client.shortlist(query.replace("parent", "sibling"), expected_commit=_SHA)
        assert not client.shortlist(
            query.replace("its columns", "the source's columns"), expected_commit=_SHA
        )


_SHARED = _LEFT.replace("palette", "namedColors")
_COPIED = _RIGHT.replace("keys", "keyBindings")
_LOOKUP = (
    "I can look up a preview's named colors from the parent. "
    "Where is that link set up when the preview is created, "
    "and how are the parent's key bindings and columns copied over?"
)
_CHILD = (
    "A preview shares named colors with its parent but has its own list of columns. "
    "Where is the child registered, and how are the parent's columns and key bindings copied for it?"
)


@pytest.mark.parametrize(
    "query",
    (
        _LOOKUP,
        _LOOKUP.replace("look up", "find")
        .replace("from the", "through its")
        .replace("that link set up", "the connection made")
        .replace("when the preview is created", "when I build a preview"),
        _LOOKUP.replace("I can look up", "The parent can see").replace(" from the parent", ""),
        _CHILD,
        _CHILD.replace("columns and key bindings", "key bindings and columns"),
        _CHILD.replace("copied for it", "copied over"),
    ),
)
def test_shared_and_copied_fields_use_the_same_constructor(query):
    catalog, texts = _catalog(_SHARED, _COPIED)
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(texts)
    for client in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert client and client.shortlist(query, expected_commit=_SHA) == tuple(texts)


@pytest.mark.parametrize(
    "query",
    (
        _LOOKUP.replace("preview's", "parent's").replace("from the parent", "from the preview"),
        _LOOKUP.replace("from the parent", "from the sibling"),
        _LOOKUP.replace("the preview is created", "the canvas is created"),
        _LOOKUP.replace("when", "before"),
        _LOOKUP.replace("the parent's", "the child's"),
        _LOOKUP.replace("named colors", "named columns"),
        _LOOKUP.replace("key bindings", "key colors"),
        _LOOKUP.replace("key bindings", "other bindings"),
        _LOOKUP.replace("link", "cache"),
        _LOOKUP.replace("can look up", "can't look up"),
        _LOOKUP.replace("set up", "not set up"),
        _LOOKUP.replace("copied over", "never copied over"),
        _LOOKUP.replace("copied over", "copied over and cleared"),
        _LOOKUP.replace("copied over", "copied over in tests"),
        _LOOKUP + " Who invalidates the cache?",
        _CHILD.replace("own list of columns", "own list of named colors"),
        _CHILD.replace("shares named colors", "copies named colors"),
    ),
)
def test_a_shared_field_cannot_supply_the_subject_of_a_copy(query):
    catalog, texts = _catalog(_SHARED, _COPIED)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    "changes",
    (
        {"links": False},
        {"stale": "copyLayout"},
        {"left": _SHARED.replace("namedColors: c.namedColors", "namedColors: c.title")},
        {"left": _SHARED.replace("c.attach(pane)", "if enabled { c.attach(pane) }")},
        {"right": _COPIED.replace("in.keyBindings)", "in.columns)")},
        {"right": _COPIED.replace("len(in.keyBindings)", "0")},
        {"right": _COPIED.replace("len(in.keyBindings)", "len(in.columns)")},
        {"right": _COPIED.replace("out := in", "out := in; if reset { in = Layout{} }")},
        {"right": _COPIED.replace("out := in", "out := in; in.columns = in.keyBindings")},
        {
            "left": _SHARED.replace("layout Layout", "layout *Layout"),
            "right": _COPIED.replace("(in Layout) Layout", "(in *Layout) *Layout"),
        },
        {"right": _COPIED.replace("out := in", "out := in; clear(in.columns)")},
        {"right": _COPIED.replace("out := in", "out := in; copy(in.columns, in.keyBindings)")},
        {"right": _COPIED.replace("out := in", "out := in; if reset { clear((in.columns)) }")},
        {"right": _COPIED.replace("out := in", "out := in; if reset { return in }")},
        {
            "right": _COPIED.replace(
                "return out", "if reset { out.columns = in.columns }; return out"
            )
        },
    ),
)
def test_a_lookup_needs_direct_evidence_for_both_fields(changes):
    catalog, texts = _catalog(**({"left": _SHARED, "right": _COPIED} | changes))
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_LOOKUP, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("before", "write"),
    (
        ("out.columns = make", "clear(out.columns)"),
        ("out.columns = make", "copy(out.columns, in.keyBindings)"),
        ("out.columns = make", 'if len(out.columns) != 0 { out.columns[0] = "" }'),
        ("out.keyBindings = make", "clear((out.keyBindings)[:])"),
        ("out.keyBindings = make", "copy(out.keyBindings, in.columns)"),
    ),
)
def test_the_output_slice_still_aliases_the_input_until_its_allocation(before, write):
    right = _COPIED.replace(before, write + "; " + before)
    catalog, texts = _catalog(_SHARED, right)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_LOOKUP, expected_commit=_SHA)


_DUPLICATE = """    for _, item := range a {
        for _, prior := range b {
            if item == prior {
                return fmt.Errorf("duplicate variable %s", item)
            }
        }
    }
"""
_COMPARE = _RIGHT[: _RIGHT.index("    if len(a)")] + _DUPLICATE + "    return nil\n}\n"
_ACTIVE = (
    "We configured Title before Captions and reused {label} in both templates. "
    "Where does saving the captions run the check against the title, "
    "and where does the helper compare the names and report the duplicate?"
)


def _active(query, expected=(), *, source=_COMPARE, caller=_LEFT):
    catalog, texts = _catalog(left=caller, right=source)
    for index in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert index
        assert index.shortlist(query, expected_commit=_SHA) == expected


def test_a_reported_order_can_identify_the_two_operands_of_a_comparison():
    _active(_ACTIVE, ("view.go", "support.go"))
    _active(
        _ACTIVE.split(". ")[1].replace("run the check against", "compare with"),
        ("view.go", "support.go"),
    )
    _active(_ACTIVE.replace("Title before Captions", "Captions before Title"))
    _active(_ACTIVE.replace("Title before Captions", "Title before Author"))
    _active(_ACTIVE.replace("against the title", "against the author"))
    _active(_ACTIVE.replace("names", "sizes"))
    _active(_ACTIVE.replace("names", "values"))
    _active(_ACTIVE.replace("names", "other"))
    _active(_ACTIVE.replace("names", "x"))
    _active(_ACTIVE.replace("saving", "deleting"))
    _active(_ACTIVE.replace("report the duplicate", "ignore the duplicate"))
    _active(_ACTIVE.replace("report the duplicate", "report the missing value"))
    _active(_ACTIVE.replace("check against", "check without"))
    _active(_ACTIVE.replace("reused", "did not reuse"))


@pytest.mark.parametrize("operator", ("!=", ">", "<", "<=", ">="))
def test_only_equal_elements_can_establish_a_duplicate_name(operator):
    _active(_ACTIVE, source=_COMPARE.replace("item == prior", "item " + operator + " prior"))


@pytest.mark.parametrize(
    ("original", "change"),
    [
        ("item == prior", "len(item) == len(prior)"),
        ("item == prior", "item == item"),
        ("range b", "range item"),
        ("range b", "range a"),
        ("prior := range b", "item := range b"),
        ("duplicate variable", "not a duplicate variable"),
        ("if item == prior", "if prior := item; item == prior"),
    ],
)
def test_duplicate_evidence_needs_both_original_inputs(original, change):
    _active(_ACTIVE, source=_COMPARE.replace(original, change))


@pytest.mark.parametrize("diagnostic", ("duplicate_name", "duplicateName", "DUPLICATE_NAME"))
def test_duplicate_operands_use_the_same_terms_as_the_diagnostic(diagnostic):
    source = _COMPARE.replace("duplicate variable", diagnostic)
    _active(_ACTIVE, ("view.go", "support.go"), source=source)
    _active(_ACTIVE, source=source.replace("item == prior", "item != prior"))


@pytest.mark.parametrize(
    "change", ("text = c.title", "c.title = text", "text, err := c.title, 1", "text = other")
)
def test_changed_operands_cannot_prove_order(change):
    _active(_ACTIVE, caller=_LEFT.replace("if err :=", change + "; if err :="))


@pytest.mark.parametrize(
    "write",
    (
        "c.palette = append(make([]string, 0, len(text)), text...)",
        "clear(c.palette[:len(c.title)])",
        "lists := [][]string{c.palette}; clear(lists[len(text) % len(lists)])",
    ),
)
def test_a_size_or_index_expression_does_not_receive_the_write(write):
    caller = _LEFT.replace("if err :=", write + "; if err :=")
    _active(_ACTIVE, ("view.go", "support.go"), caller=caller)


@pytest.mark.parametrize("write", ("clear((c).title[:])", "copy((text)[:], c.palette)"))
def test_a_slice_of_a_comparison_operand_still_receives_the_write(write):
    _active(_ACTIVE, caller=_LEFT.replace("if err :=", write + "; if err :="))


def test_unrelated_logging_does_not_change_a_comparison():
    for source in (
        _RIGHT.replace("if len(a)", 'if fmt.Println("checking width"); len(a)'),
        _RIGHT.replace(
            'width mismatch")\n    }',
            'width mismatch")\n    } else {fmt.Println("widths match")}',
        ),
    ):
        assert source != _RIGHT
        _active(_CHECK, ("view.go", "support.go"), source=source)


def test_the_width_comparison_can_follow_a_modified_input():
    caller = _LEFT.replace("if err :=", 'text = append(text, "extra"); if err :=')
    _active(_CHECK, ("view.go", "support.go"), source=_RIGHT, caller=caller)


@pytest.mark.parametrize(
    "style",
    (
        "var text = c.title",
        "text := append([]string(nil), c.title...)",
        "text := c.title",
        "text := copyOf(c.title)",
    ),
)
def test_a_new_local_cannot_represent_both_sides_of_the_comparison(style):
    caller = _LEFT.replace("SaveText(text []string)", "SaveText()").replace(
        "if err :=", style + "; if err :="
    )
    _active(_ACTIVE, caller=caller)


def test_an_enclosing_initializer_can_shadow_the_new_value():
    caller = _LEFT.replace("if err :=", "if text := c.title; text != nil { if err :=").replace(
        "c.captions = text", "c.captions = text }"
    )
    _active(_ACTIVE, caller=caller)


@pytest.mark.parametrize(
    "negative",
    ("not_duplicate_name", "noDuplicateName", "NOT_DUPLICATE_NAME", "non-duplicate name"),
)
def test_spelling_cannot_hide_a_negation(negative):
    _active(_ACTIVE, source=_COMPARE.replace("duplicate variable", negative))


@pytest.mark.parametrize(
    ("parameter", "prefix", "expected"),
    [
        ("raw []string", "", ("view.go", "support.go")),
        ("", "raw := c.title; ", ()),
        ("raw []string", "raw = c.title; ", ()),
        ("", "first := c.title; raw := first; ", ()),
        ("", "raw := clone(c.title); ", ()),
    ],
)
def test_an_independent_call_uses_a_parameter_and_not_a_stored_value(parameter, prefix, expected):
    caller = _LEFT.replace("SaveText(text []string)", f"SaveText({parameter})")
    caller = caller.replace(
        "if err :=", prefix + "text := append([]string(nil), raw...); if err :="
    )
    _active(_ACTIVE, expected, caller=caller)

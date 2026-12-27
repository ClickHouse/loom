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

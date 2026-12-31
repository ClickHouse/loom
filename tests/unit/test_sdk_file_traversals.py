"""Identify a recursive walk through its path state and a typed child."""

from __future__ import annotations

import pytest
from loom.file_catalog import from_files

_REV = "8" * 40
_QUERY = "Find the depth-first traversal that tracks parent folders when a nested tree is used as a target."
_METHOD = """func (t *Tree) descend(fn Visitor, parents []*Folder) error {
    for _, f := range t.entries {
        if branch, ok := f.target.(*Tree); ok {
            parents = append(parents, f)
            err := branch.descend(fn, parents)
            if err != nil {
                return err
            }
            parents = parents[:len(parents)-1]
        }
    }
    return nil
}"""


def _source(
    method=_METHOD, *, rival="", rival_type="Tree", rival_method="descend", folder=False, **override
):
    items = []
    sources = {}
    for path, owner, body in [("chain.go", "Tree", method), ("other.go", rival_type, rival)]:
        text = (
            "package model\n\ntype " + owner + " struct { entries []*Folder }\n\n" + body + "\n"
            if body
            else "package model\n"
        )
        same_receiver = path == "other.go" and rival_method != "descend"
        if same_receiver:
            text = text.replace("type Tree struct { entries []*Folder }", "")
        sources[path] = text
        rows = []
        if body:
            rows.append(
                dict(
                    kind="struct",
                    name=owner,
                    qualified_name="/.model::" + owner,
                    tier="treesitter",
                    start_line=3,
                    end_line=3,
                )
            )
            info = dict(
                kind="function",
                name="descend",
                qualified_name=f"/.model::{owner}::descend",
                tier="treesitter",
                start_line=5,
                end_line=5 + body.count("\n"),
            )
            if same_receiver:
                rows.clear()
                info.update(name=rival_method, qualified_name=f"/.model::{owner}::{rival_method}")
            if path == "chain.go":
                info.update(override)
            rows.append(info)
        items.append(
            dict(
                path=path,
                loc=text.count("\n") + 1,
                size_bytes=len(text.encode()),
                declarations=rows,
                indexed_commit=_REV,
            )
        )
    if folder:
        text = "package model\n\ntype Folder struct { target any }\n"
        sources["folder.go"] = text
        items.append(
            dict(
                path="folder.go",
                loc=4,
                size_bytes=len(text),
                indexed_commit=_REV,
                declarations=[
                    dict(
                        kind="struct",
                        name="Folder",
                        qualified_name="/.model::Folder",
                        tier="treesitter",
                        start_line=3,
                        end_line=3,
                    )
                ],
            )
        )
    catalog = from_files(
        "demo",
        "code-sample",
        dict(
            files=items, total=len(items), truncated=False, as_of=dict(commit=_REV, status="fresh")
        ),
    )
    assert catalog
    local = catalog.with_sources(sources, expected_commit=_REV)
    assert local
    return local, sources


@pytest.mark.parametrize(
    "question",
    [
        _QUERY,
        "Locate the recursive search that keeps track of parent folders.",
        "Which depth first walk carries the parent folders?",
        "Where is the recursive traversal that passes parent folders to a tree used as a target?",
    ],
)
def test_follow_the_stack_into_the_same_method_and_back(question):
    index, sources = _source()
    assert not index.catalog.shortlist(question, expected_commit=_REV)
    assert index.shortlist(question, expected_commit=_REV) == ("chain.go",)
    reads = []

    def load(revision, paths):
        reads.append(revision)
        return sources

    lazy = index.catalog.defer_sources(load, expected_commit=_REV)
    assert lazy
    assert not lazy.shortlist(question, expected_commit="c" * 40)
    assert not reads
    assert lazy.shortlist(question, expected_commit=_REV) == ("chain.go",)
    assert reads == [_REV]


@pytest.mark.parametrize(
    "before,after",
    [
        ("depth-first", "breadth-first"),
        ("depth-first", "depth-last"),
        ("tracks", "deletes"),
        ("tracks", "fails to preserve"),
        ("parent", "deleted"),
        ("folders", "jobs"),
        ("nested", "mocked"),
        ("tree", "queue"),
        ("target", "source"),
        ("used as", "used by"),
        ("target.", "target, and where is its cache?"),
        ("Find", "Test"),
        ("traversal", "test"),
    ],
)
def test_a_word_match_cannot_replace_an_unsupported_action_or_role(before, after):
    index, _ = _source()
    assert not index.shortlist(_QUERY.replace(before, after), expected_commit=_REV)


@pytest.mark.parametrize(
    "before,after",
    [
        ("append(parents, f)", "append(roots, f)"),
        ("append(parents, f)", "append(parents, g)"),
        ("parents = append", "extra := append"),
        ("branch.descend(fn, parents)", "branch.descend(fn, nil)"),
        ("branch.descend(fn, parents)", "branch.visit(fn, parents)"),
        ("branch.descend", "t.descend"),
        ("-1]", "-2]"),
        ("parents = parents[:", "other = parents[:"),
        ("f.target", "other.target"),
        ("target.(*Tree)", "target.(*Root)"),
        ("; ok {", "; !ok {"),
        ("err := branch", "return nil\n            err := branch"),
        ("err := branch", "parents = nil\n            err := branch"),
        ("return err", "return nil"),
        ("parents = append", "/* parents = append"),
        ("for _, f", "return nil\n    for _, f"),
    ],
)
def test_matching_push_recursion_and_pop_are_required(before, after):
    index, _ = _source(_METHOD.replace(before, after))
    assert not index.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "changes",
    [
        dict(qualified_name="/.model::Other::descend"),
        dict(tier="scip"),
        dict(start_line=4),
        dict(end_line=6),
        dict(rival=_METHOD),
    ],
)
def test_a_competing_or_incomplete_walk_suppresses_the_suggestion(changes):
    index, _ = _source(**changes)
    assert not index.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "prior",
    [
        "if _, ok := f.target.(*Tree); ok { continue }",
        "parents = nil",
        "switch f.target.(type) { case *Tree: continue }",
        "f = nil",
        "if halted { return nil }",
    ],
)
def test_a_prior_statement_can_change_or_skip_the_descent(prior):
    index, _ = _source(_METHOD.replace("if branch", prior + "\n        if branch"))
    assert not index.shortlist(_QUERY, expected_commit=_REV)


def test_a_checked_visitor_and_sibling_walk_restore_the_stack_before_the_child():
    before = """err := fn(f, t, parents)
        if err == SkipBranch { continue }
        if err != nil { return err }
        for _, entry := range f.items {
            if nested, ok := entry.(*Tree); ok {
                parents = append(parents, f)
                err := nested.descend(fn, parents)
                if err != nil { return err }
                parents = parents[:len(parents)-1]
            }
        }
        """
    method = _METHOD.replace("if branch", before + "if branch")
    index, _ = _source(method)
    assert index.shortlist(_QUERY, expected_commit=_REV) == ("chain.go",)
    for bad in ("err == nil", "err == err"):
        index, _ = _source(method.replace("err == SkipBranch", bad))
        assert not index.shortlist(_QUERY, expected_commit=_REV)
    index, _ = _source(method.replace("parents[:len(parents)-1]", "nil", 1))
    assert not index.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "rival",
    [
        _METHOD.replace("parents []*Folder", "parents  [] *Folder").replace("[:len(", "[:len ("),
        _METHOD.replace(
            "err := branch.descend(fn, parents)\n            if err",
            "if err := branch.descend(fn, parents); err",
        ),
    ],
)
def test_the_named_receiver_has_another_traversal_in_a_different_file(rival):
    index, _ = _source(rival=rival.replace("descend", "explore"), rival_method="explore")
    assert not index.shortlist(_QUERY, expected_commit=_REV)
    assert not index.shortlist(
        "Find the recursive traversal that tracks parent folders.", expected_commit=_REV
    )


@pytest.mark.parametrize(
    "rival",
    [
        _METHOD.replace("parents []*Folder", "parents  [] *Folder").replace("[:len(", "[:len ("),
        _METHOD.replace(
            "err := branch.descend(fn, parents)\n            if err",
            "if err := branch.descend(fn, parents); err",
        ),
    ],
)
def test_another_receiver_can_traverse_the_same_stack_with_different_syntax(rival):
    index, _ = _source(rival=rival.replace("*Tree", "*Graph"), rival_type="Graph")
    assert not index.shortlist(
        "Find the recursive traversal that tracks parent folders.", expected_commit=_REV
    )
    assert index.shortlist(_QUERY, expected_commit=_REV) == ("chain.go",)


def test_a_matching_comment_cannot_disambiguate_two_walks():
    index, _ = _source(
        _METHOD + "\n// Recursive traversal tracks parent folders.",
        end_line=5 + _METHOD.count("\n"),
        rival=_METHOD.replace("*Tree", "*Graph"),
        rival_type="Graph",
    )
    question = "Find the recursive traversal that tracks parent folders."
    assert not index.shortlist(question, expected_commit=_REV)


@pytest.mark.parametrize(
    "question",
    [
        "Which depth first walk carries the parent folders?",
        "Which recursive traversal carries parent folders to a nested tree used as a target?",
    ],
)
def test_the_item_file_cannot_answer_a_question_about_the_walk(question):
    index, _ = _source(folder=True)
    assert index.catalog.shortlist("Folder", expected_commit=_REV) == ("folder.go",)
    assert not index.catalog.shortlist(question, expected_commit=_REV)
    assert index.shortlist(question, expected_commit=_REV) == ("chain.go",)


@pytest.mark.parametrize("error", [TypeError, ValueError])
def test_an_incompatible_optional_grammar_supplies_no_hint(monkeypatch, error):
    import tree_sitter_go

    def unsupported():
        raise error("unsupported grammar")

    monkeypatch.setattr(tree_sitter_go, "language", unsupported)
    index, _ = _source()
    assert not index.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("opening", ["Can you", "Would you please", "I’m trying to"])
def test_request_openings_preserve_the_recursive_walk_and_its_modifiers(opening: str) -> None:
    index, sources = _source()
    lazy = index.catalog.defer_sources(lambda *_: sources, expected_commit=_REV)
    assert lazy
    query = f"{opening} {_QUERY[0].lower() + _QUERY[1:]}"
    assert index.catalog.source_paths_for(query, expected_commit=_REV) == tuple(sources)
    for local in (index, lazy):
        assert local.shortlist(query, expected_commit=_REV) == ("chain.go",)
        for other in (
            query.replace("depth-first", "breadth-first"),
            query.replace("tracks", "never tracks"),
        ):
            assert not local.shortlist(other, expected_commit=_REV)

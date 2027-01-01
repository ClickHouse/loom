"""Go behavior questions can depend on helpers far below the type in search."""

from __future__ import annotations

import pytest

from server.code.app.search.go_evidence import select_go
from server.code.domain.units import CodeUnit


def _unit(name: str, line: int, body: str, kind: str = "function") -> CodeUnit:
    return CodeUnit(
        path="tree.go",
        symbol=f"/.forest::{name}" if name else "",
        start_line=line,
        end_line=line + len(body.splitlines()) - 1,
        body=body,
        kind=kind,
    )


_TREE = _unit("Tree", 1, "type Tree struct { enabled bool }", "class_skeleton")
_COUNT = _unit("Tree::Count", 21, "func (t *Tree) Count() int { return t.size() }")
_SIZE = _unit("Tree::size", 23, "func (t Tree) size() int { return 4 }")
_FILLER = _unit("", 25, "const maxDepth = 5", "other")
_ASK = "What does oak.Count() return?"


def test_a_method_named_by_an_instance_and_its_callback_follow_a_type() -> None:
    run = _unit("Tree::Run", 5, "func (t *Tree) Run() error { t.callback()(); return nil }")
    callback = _unit("Tree::callback", 12, "func (t Tree) callback() func() { return t.visit }")
    ranked = [_TREE, callback, _FILLER, run]
    assert select_go(ranked, "When I call oak.Run(), what error does the call return?") == (3, 1)
    assert ranked == [_TREE, callback, _FILLER, run]


def test_a_local_function_can_use_both_a_package_function_and_a_method() -> None:
    run = _unit(
        "Tree::Grow",
        5,
        """func (t *Tree) Grow(n int) int {
        round := func(t *Tree) int { return floor(t.size()) }
        return round(t) + floor(n)
    }""",
    )
    first = _unit("floor", 12, "func floor(n int) int { return n }")
    ranked = [_TREE, _SIZE, run, _FILLER, first]
    assert select_go(ranked, "I call oak.Grow with 3. What happens to the size?") == (2, 4, 1)


def test_a_loop_variable_needs_the_slice_element_type() -> None:
    root = _unit(
        "Tree::Full",
        8,
        """func (t Tree) Full() bool {
        for _, branch := range t.shoots {
            if branch.size() == 0 { return false }
        }
        return true
    }""",
    )
    struct = _unit("Tree", 1, "type Tree struct {\n    enabled bool", "class_skeleton")
    fields = _unit("", 2, "    enabled bool\n    shoots []*Tree\n}", "other")
    query = "What does oak.Full() return? What if I use AddLeaf afterward?"
    assert select_go([root, struct, fields, _SIZE], query) == (0, 3)
    tail = _unit(
        "Tree",
        3,
        "// … continued from type Tree struct {\n    shoots []*Tree\n}",
        "class_skeleton",
    )
    assert select_go([root, tail, _SIZE], query, [struct]) == (0, 2)
    assert select_go([root, tail, _SIZE], query) == ()
    assert select_go([root, tail, _SIZE], query, [struct, struct]) == ()
    for line in ("shoots []Other", "// shoots []*Tree", "shoots Tree"):
        other = _unit("", 2, f"    enabled bool\n    {line}\n}}", "other")
        assert select_go([root, struct, other, _SIZE], query) == ()


@pytest.mark.parametrize(
    ("field", "selected"),
    [
        ("shoots []*Shrub", ()),
        ("nested struct {\n    shoots []*Tree\n    }", ()),
        ("shoots []*Tree", (0, 3)),
    ],
)
def test_only_direct_fields_of_the_declared_receiver_bind_a_loop_value(
    field: str, selected: tuple[int, ...]
) -> None:
    root = _unit(
        "Tree::Full",
        30,
        "func (t Tree) Full() bool {\n"
        "    for _, branch := range t.shoots {\n"
        "        if branch.size() == 0 { return false }\n"
        "    }\n    return true\n}",
    )
    orchard = "type Orchard struct {\n    shoots []*Tree\n}\n"
    tree = "type Tree struct {\n    " + field + "\n}"
    shrub = "type Shrub struct {\n    size func() int\n}"
    struct = _unit("Tree", 6, tree, "class_skeleton")
    combined = _unit("", 3, orchard + tree + "\n" + shrub, "other")
    assert select_go([root, struct, combined, _SIZE], "What does oak.Full() return?") == selected


@pytest.mark.parametrize(
    "query",
    [
        "Who calls oak.Count() and what does it return?",
        "Where is oak.Count() defined? What does it return?",
        "What does oak.Count() return compared with elm.Count()?",
        "What does oak.Count() return before Reset()?",
        "What does Graph.Count() return?",
        "What does oak.Count() return compared with Count()?",
        'The output is "oak.Count()". What does that return?',
        "What does oak.Count() return? Show the definition.",
        "What does oak.Count() return? Give usage examples.",
        "What does oak.Count( return?",
        "What does Count() return?",
        "What does the example in ```oak.Count()``` return?",
        "Does oak.Count determine the size?",
    ],
)
def test_ambiguous_calls_leave_the_order_alone(query: str) -> None:
    assert select_go([_TREE, _FILLER, _COUNT, _SIZE], query) == ()


@pytest.mark.parametrize(
    "body",
    [
        'println("t.size()")',
        "/* t.size() */",
        "// t.size()\n",
        "println(`\nt.size()\n`)",
        "t.size",
        "other.size()",
        "nested.t.size()",
        "t := other; t.size()",
        "t, ok := other(); t.size()",
        "obj. t.size()",
        "func(t *Other) { t.size() }(other)",
        "func(t, v *Other) { t.size() }(other, other)",
        "func(t, v, w []Other) { t.size() }(a, b, c)",
        "func(t, v *pkg.Tree) { t.size() }(other, other)",
        "if ok { var t, v Other; t.size() }",
        "if t == nil { var t = new(Shrub); return t.size() }",
        "if ok { var t, v = next(); return t.size() }",
        "if ok { var (u, t = next()); return t.size() }",
        "if ok { const t = Shrub(0); return t.size() }",
        "if ok { t = new(Tree); return t.size() }",
        "size := func() int { return 1 }; size()",
        "t.size(",
    ],
)
def test_only_a_call_on_the_known_receiver_counts(body: str) -> None:
    root = _unit("Tree::Count", 5, f"func (t Tree) Count() int {{ {body}; return 0 }}")
    root.body = "For example, t.size()\n" + root.body
    local = _unit("size", 17, "func size() int { return 3 }")
    assert select_go([root, _FILLER, _SIZE], _ASK) == ()
    assert select_go([root, _FILLER, local], _ASK) == ()


def test_a_comparison_does_not_replace_the_receiver() -> None:
    root = _unit(
        "Tree::Count",
        5,
        "func (t *Tree) Count() int { if t == nil { return 0 }; return t.size() }",
    )
    assert select_go([root, _FILLER, _SIZE], _ASK) == (0, 2)


def test_an_ambiguous_or_incomplete_declaration_is_no_evidence() -> None:
    other = _unit("Shrub::Count", 50, "func (s Shrub) Count() int { return 1 }")
    assert select_go([_TREE, _FILLER, _COUNT, _SIZE, other], _ASK) == ()
    assert select_go([_TREE, _FILLER, _COUNT, _SIZE, _COUNT], _ASK) == ()
    for changes in (
        {"elided": True},
        {"granularity": "preview"},
        {"path": "examples/tree.go"},
        {"symbol": "/.forest::Tree::size#2"},
        {"body": "func (s Shrub) size() int { return 3 }"},
        {"end_line": _SIZE.end_line + 1},
        {"body": "func (s Tree) size() int { return 3"},
    ):
        assert select_go([_COUNT, _FILLER, _SIZE.model_copy(update=changes)], _ASK) == ()


@pytest.mark.parametrize("kind", ["func() int", "Measure"])
def test_a_function_parameter_can_shadow_a_package_function(kind: str) -> None:
    root = _unit("Tree::Count", 6, f"func (t *Tree) Count(size {kind}) int {{ return size() }}")
    local = _unit("size", 17, "func size() int { return 3 }")
    assert select_go([root, _FILLER, local], "What does oak.Count(fn) return?") == ()


def test_ignore_a_second_declaration_after_the_method() -> None:
    text = "func (t *Tree) Count() int { return 0 }\nfunc (t *Tree) Next() int { return t.size() }"
    assert select_go([_unit("Tree::Count", 5, text), _FILLER, _SIZE], _ASK) == ()


def test_keep_at_most_three_distinct_helpers_in_source_order() -> None:
    root = _unit("Tree::Count", 6, "func (t *Tree) Count() { t.a(); t.b(); t.a(); t.c(); t.d() }")
    helpers = [_unit(f"Tree::{n}", i, f"func (t Tree) {n}() {{}}") for i, n in enumerate("dcba", 8)]
    assert select_go([root, *helpers], "What does oak.Count() do?") == (0, 4, 3, 2)


def test_a_method_needs_its_own_type_at_the_head() -> None:
    other = _unit("Shrub", 1, "type Shrub struct {}", "class_skeleton")
    assert select_go([other, _COUNT, _SIZE], _ASK) == ()
    assert select_go([_TREE, _FILLER, _COUNT], _ASK) == (2,)
    assert select_go([_TREE, _FILLER, _COUNT], "What does forest.Count() return?") == ()


@pytest.mark.parametrize("path", ["examples/tree.go", "vendor/tree.go", "tree_test.go"])
def test_examples_cannot_supply_a_call(path: str) -> None:
    ranked = [u.model_copy(update={"path": path}) for u in (_TREE, _COUNT, _SIZE)]
    assert select_go(ranked, _ASK) == ()

"""Preserve named Java hits and budget the methods that answer a behavior question."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_java_members import _REPO, _state, _unit
from tests.unit.test_code_related_methods import _order

_PAIR = 'What happens when I call tree.read("a")? What does tree.keys() return?'
_OPTIONS = "I use Mode.SAFE with setTrim(true) and setCount(1). What happens to empty input?"
_REPEAT = "In a CacheTree I call flush(). How does it write a block?"


def _function(i: int, name: str, code: str, owner: str = "CacheTree") -> CodeUnit:
    unit = _unit(i, owner, name)
    return unit.model_copy(update={"end_line": unit.start_line, "body": code + "\n"})


def _rows() -> list[CodeUnit]:
    return [
        _unit(1, "Forest"),
        _unit(2, "CacheTree"),
        _unit(3, "CacheNode"),
        _unit(4, "Mode"),
        _unit(5, "Root"),
        _function(6, "read", "public int read(final String key) { return data.get(key); }"),
        _function(7, "keys", "public int keys() { return data.size(); }"),
    ]


def _options() -> list[CodeUnit]:
    return [
        _unit(1, "Mode"),
        _function(2, "setTrim", "public void setTrim(boolean b) { trim = b; }", "Settings"),
        *_rows()[2:3],
        _unit(4, "Settings"),
        _unit(5, "Root"),
        _function(6, "clean", "int clean() { return cfg.getTrim() && safe() ? 0 : 1; }"),
        _function(7, "next", "int next() { return cfg.getCount() + clean(); }"),
        _function(8, "safe", "boolean safe() { return cfg.mode() == Mode.SAFE; }"),
    ]


def _repeat() -> list[CodeUnit]:
    return [
        _unit(1, "CacheTree"),
        _unit(2, "CacheTree", "CacheTree"),
        *_rows()[2:5],
        _function(6, "flush", "public void flush() { emit(); write(); this.emit(); }"),
        _function(7, "emit", "private void emit() { out.append('!'); }"),
    ]


@pytest.mark.parametrize("indices", [(), (1, 2, 3)])
async def test_helper_keeps_both_named_implementations(indices: tuple[int, ...]) -> None:
    from tests.unit.test_code_java_members import _QUERY
    from tests.unit.test_code_java_members import _rows as comparison_rows

    rows = comparison_rows()
    rows[4] = _function(
        5, "weight", "public int weight() { return leaf() + leaf(); }", "TreeBranch"
    )
    rows.append(_function(9, "leaf", "private int leaf() { return 1; }", "TreeBranch"))
    st = _state(*indices)
    ordered = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in ordered[:5]] == ["1", "2", "3", "5", "7"]
    assert st.body_group == ("5", "7")


@pytest.mark.parametrize("decay", [0.0, 0.3])
@pytest.mark.parametrize("visible", [True, False])
async def test_both_receiver_methods_survive_file_decay_and_fit_beside_the_cards(
    decay: float, visible: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows = _rows()
    if visible:
        rows = rows[:3] + rows[5:] + rows[3:5]
    st = _state()
    ordered = await _order(st, rows, _PAIR)
    assert [u.unit_id for u in ordered[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")
    assert [u.score for u in ordered] == [u.score for u in rows]
    for k in (1, 2, 4, 7):
        assert await _order(_state(), rows, _PAIR, k=k) == ordered
    assert st.result.pool == ordered
    cards, _ = budget_units(ordered[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [cards[0], *ordered[1:3], *cards[3:]]))
    await _serve_page(
        _REPO,
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_PAIR,
    )
    assert st.result.tokens_returned <= cap
    assert [u.body for u in st.result.units if u.body] == [u.body for u in ordered[1:3]]


async def test_configuration_readers_share_a_call_path_and_keep_the_resolved_setter() -> None:
    rows = _options()
    st = _state(2)
    ordered = await _order(st, rows, _OPTIONS)
    assert [u.unit_id for u in ordered[:5]] == ["1", "2", "6", "7", "8"]
    assert st.body_group == ("6", "7", "8")
    assert await _order(_state(2), rows, _OPTIONS, k=1) == ordered


async def test_a_named_constant_can_require_another_method_on_the_receiver() -> None:
    query = "In Mode.SAFE what happens when I call tree.read(key)? What does tree.keys() return?"
    rows = _rows() + [_function(8, "keep", "boolean keep() { return mode == Mode.SAFE; }")]
    st = _state()
    ordered = await _order(st, rows, query)
    assert [u.unit_id for u in ordered[:5]] == ["1", "6", "7", "4", "8"]
    assert await _order(_state(), rows, query, k=2) == ordered


async def test_a_direct_private_helper_can_follow_the_resolved_constructor() -> None:
    rows = _repeat()
    st = _state(1, 2)
    ordered = await _order(st, rows, _REPEAT)
    assert [u.unit_id for u in ordered[:4]] == ["1", "2", "6", "7"]


async def test_a_continuation_can_represent_the_resolved_leading_class() -> None:
    rows = _repeat()
    first = rows[0]
    rows[0] = first.model_copy(
        update={
            "unit_id": "9",
            "start_line": first.end_line + 1,
            "end_line": first.end_line + 2,
            "body": continuation_prefix("//") + "class CacheTree\n}\n",
        }
    )
    rows.extend(_unit(i, f"Peer{i}") for i in range(10, _POOL_KEEP + 10))
    rows.append(first)
    st = _state(1, 2)
    ordered = await _order(st, rows, _REPEAT)
    assert st.body_group == ("6", "7")
    assert [u.unit_id for u in ordered[:4]] == ["9", "2", "6", "7"]
    assert st.result.pool == ordered[:_POOL_KEEP]
    assert await _order(_state(1, 2), rows, _REPEAT, k=_POOL_KEEP) == ordered
    rows[0] = rows[0].model_copy(update={"start_line": first.end_line + 2})
    st = _state(1, 2)
    await _order(st, rows, _REPEAT)
    assert not st.body_group


@pytest.mark.parametrize(
    ("query", "alternate", "select"),
    [
        (_PAIR, "int", True),
        (_PAIR, "String", False),
        (_PAIR, "CharSequence", False),
        (_PAIR.replace('"a"', "arg"), "long", False),
        (_PAIR.replace('"a"', "1"), "int", False),
        (_PAIR.replace("tree.keys()", "tree.read(1) and tree.keys()"), "int", False),
    ],
)
def test_only_a_distinct_primitive_overload_can_be_excluded(
    query: str, alternate: str, select: bool
) -> None:
    rows = _rows()
    competing = _function(8, "read", f"int read({alternate} key) {{ return 1; }}")
    ordered = place_java_context(_state(), rows, query, [competing])
    assert (ordered is not rows) is select


@pytest.mark.parametrize("prefix", ["", "I have a CacheTree tree. "])
async def test_two_methods_on_one_variable_cannot_come_from_different_types(prefix: str) -> None:
    rows = _rows()
    rows[2] = _unit(3, "FileTree")
    rows[-1] = _function(7, "keys", "int keys() { return 4; }", "FileTree")
    st = _state()
    await _order(st, rows, prefix + _PAIR)
    assert not st.body_group


@pytest.mark.parametrize("kind", ["FileTree", "FileTree<Key>", "Forest"])
def test_a_declared_receiver_rules_out_a_different_owner(kind: str) -> None:
    rows = _rows()
    assert place_java_context(_state(), rows, f"I have a {kind} tree. " + _PAIR, []) is rows


def test_a_format_in_a_sentence_need_not_declare_a_variable() -> None:
    rows = _rows()
    question = "My XML tree has leaves. " + _PAIR
    assert place_java_context(_state(), rows, question, []) is not rows


@pytest.mark.parametrize(
    "setup",
    [
        "I have a FileTree tree with two keys. ",
        "I read a FileTree from a stream. ",
        "I inspect the tree from FileTree. ",
        "I have an Other tree containing two keys. ",
    ],
)
async def test_an_explicit_competing_type_prevents_a_suffix_match(setup: str) -> None:
    rows = _rows()
    rows[0] = _unit(1, "FileTree")
    st = _state(1)
    await _order(st, rows, setup + _PAIR)
    assert not st.body_group


@pytest.mark.parametrize(
    "declaration",
    [
        "I have a `FileTree tree`.",
        "I have a `BST tree` with two keys.",
        "I have a `FileTree<?> tree`.",
        "FileTree<String, List<Value>> tree = other.",
        "Here tree is a FileTree.",
        "I have FileTree tree = other.",
        "The tree has type FileTree.",
        "I use FileTree as my tree.",
    ],
)
def test_inline_and_described_types_rule_out_the_wrong_receiver(declaration: str) -> None:
    rows = _rows()
    assert place_java_context(_state(), rows, declaration + " " + _PAIR, []) is rows


@pytest.mark.parametrize(
    ("kind", "literal", "eligible"),
    [
        ("boolean", "true", True),
        ("boolean", "1", False),
        ("int", "false", False),
        ("Integer", "true", False),
        ("String", "1", False),
        ("int", "null", False),
        ("int", "22", True),
        ("long", "-3", True),
        ("String", "null", True),
    ],
)
def test_explicit_literals_must_match_the_method(kind: str, literal: str, eligible: bool) -> None:
    rows = _rows()
    rows[5] = _function(6, "read", f"int read({kind} key) {{ return 9; }}")
    result = place_java_context(_state(), rows, _PAIR.replace('"a"', literal), [])
    assert (result is not rows) is eligible


@pytest.mark.parametrize("expression", ["clean(false)", "clean(5)", "this.clean(1,2)"])
def test_a_local_call_cannot_connect_to_a_different_overload(expression: str) -> None:
    rows = _options()
    rows[6] = _function(7, "next", f"int next() {{ return cfg.getCount() + {expression}; }}")
    assert place_java_context(_state(2), rows, _OPTIONS, []) is rows


@pytest.mark.parametrize("parameter", ["", "final int n", "int[] ids", "String a, String b"])
async def test_an_incompatible_overload_cannot_win_by_default(parameter: str) -> None:
    rows = _rows()
    rows[5] = _function(6, "read", f"int read({parameter}) {{ return 9; }}")
    st = _state()
    await _order(st, rows, _PAIR)
    assert not st.body_group


@pytest.mark.parametrize(
    "query",
    [
        _PAIR.replace("tree.keys", "cache.keys"),
        _PAIR.replace("tree.keys", "Other.keys"),
        _PAIR.replace("tree.keys()", "report() after tree.keys()"),
        _PAIR.replace("tree.read", "tree.find"),
        _PAIR + " Where is the constructor defined?",
        _PAIR + " Which function calls tree.keys()?",
        _PAIR + " What other method invokes tree.read()?",
        _PAIR + " How does a wrapper use it?",
        _PAIR + " What tests cover these results?",
        _PAIR + " How does new Tree() behave?",
        'What happens with the string "tree.read() and tree.keys()"?',
        "Show the files for tree.read() and tree.keys().",
    ],
)
def test_unrelated_or_missing_subject_keeps_the_ranking(query: str) -> None:
    rows = _rows()
    assert place_java_context(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "pick",
        "symbol",
        "reranked",
        "missing",
        "ambiguous",
        "competing",
        "duplicate",
        "elided",
        "truncated",
        "weak",
        "wrong_path",
        "test",
        "namespace",
        "many",
    ],
)
def test_weak_or_ambiguous_hits_are_not_evidence(case: str) -> None:
    rows = _rows()
    st = _state()
    if case == "partial":
        st.result.legs_timed_out = ["vector"]
    elif case == "pick":
        st.result.pick_confidence = "high"
    elif case == "symbol":
        st.shape = "symbol"
    elif case == "reranked":
        st.reranked = frozenset({rows[0].unit_id})
    elif case == "missing":
        st = _state(9)
    elif case == "ambiguous":
        st = _state(1)
        st.definition_rows[0]["symbol_ids"] = ["1", "2"]
    elif case == "competing":
        rows.append(_function(9, "read", "int read(String key) { return 3; }", "OtherTree"))
    elif case == "duplicate":
        rows.append(_unit(9, "CacheTree").model_copy(update={"path": "other/CacheTree.java"}))
    elif case == "many":
        rows[3:5] = [_unit(9, "Root", "grow"), _unit(10, "Root", "size")]
    else:
        changes = {
            "elided": {"elided": True},
            "truncated": {"body": "int keys() { if (valid) { return 1; }"},
            "weak": {"via": "vector"},
            "wrong_path": {"path": "pkg/Peer.java"},
            "test": {"path": "test/CacheTree.java"},
            "namespace": {"namespace": "other"},
        }
        rows[-1] = rows[-1].model_copy(update=changes[case])
    assert place_java_context(st, rows, _PAIR, []) is rows


@pytest.mark.parametrize(
    "expression",
    ["other.clean()", "other . clean()", "0 /* clean() */", 'size("clean()")', "cleaner()", "0"],
)
def test_configuration_readers_cannot_be_connected_by_text_alone(expression: str) -> None:
    rows = _options()
    rows[6] = _function(7, "next", f"int next() {{ return cfg.getCount() + {expression}; }}")
    assert place_java_context(_state(2), rows, _OPTIONS, []) is rows


@pytest.mark.parametrize(
    "code",
    [
        "emit();",
        "other.emit(); emit();",
        "other . emit(); emit();",
        "class Worker { void emit() {} void run() { emit(); emit(); } } new Worker().run();",
        "new Task() { void run() { emit(); emit(); } }.run();",
        "emit(1); emit(2);",
        'print("emit(); emit();");',
    ],
)
def test_repeated_helper_must_be_called_locally(code: str) -> None:
    rows = _repeat()
    rows[5] = _function(6, "flush", f"public void flush() {{ {code} }}")
    assert place_java_context(_state(1, 2), rows, _REPEAT, []) is rows

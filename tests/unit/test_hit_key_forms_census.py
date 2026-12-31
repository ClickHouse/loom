"""Every key form a `memory.ask` hit is built under is held to what a `user_id` erasure
reads it by: an entry of `USER_HIT_KEYS` for a row one of its steps deletes, the listed
keys for a current-state observation, or the ground on which the form takes no entry.

A defect this fails on: a retrieval leg that builds its hits under a key head the list
does not hold (a new form, or a form whose head changed), a constructor of the two hit
classes whose key the scan does not read, and an entry whose key no leg builds. The scan
reads a key where a constructor of those classes takes it inside a function and where a
statement of the memory plane aliases `concat('<word>:' ...` to `memory_key`. A key set
on a hit afterwards (`replace`, `model_copy`), built by a call around a stored key, by a
name beside a literal in an `or`, through `model_validate`, by another class or by
another statement shape adds no head.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator

from server.core.paths import REPO_ROOT
from server.erasure.app.saga_steps import USER_STEPS
from server.erasure.store.predicates import (
    USER_HIT_KEYS,
    USER_LISTED_KEY_LIST,
    USER_QUOTED_KEY_LIST,
)
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.ask.synthesis import _TURN_HIT_SOURCES
from server.memory.domain.search_types import SearchHit

# The two classes a hit is built with.
HITS = frozenset({SearchHit.__name__, _MemorySearchHit.__name__})
# A key a statement of the memory plane builds for the rows it reads.
_STATEMENT_KEY = re.compile(r"concat\('(\w+:)'[^;]{0,120}?\bAS memory_key\b")
_ENTRY_KEY = re.compile(r"concat\('(\w+:)'")

# The current-state form the two answer steps bind beside each key (`USER_LISTED_KEY_LIST`).
LISTED = "the listed keys"
# The grounds on which a key form takes no entry.
RAW_TURN = "a raw session turn: a model call that prints one runs outside the response cache"
CODE_PLANE = "a hit of the code plane, built from the code index or from pool memories' code links"
FIXED = "one fixed key of a computed row, which names no stored row"

# The head of each key form a hit is built under (the key up to its first colon, the whole
# key where it has none) -> the step whose entry of `USER_HIT_KEYS` reads it, LISTED, or
# the ground on which it takes none. A hit keyed by its stored row's own `memory_key` (a
# memory, a summary built from memories, a namespace-wide copy) builds no key: the listed
# keys and `steps_memory.user_copy_keys` read those. No step of a `user_id` erasure
# deletes a row of the code index; `code:` is also the head of the note on the pool's
# memories whose code moved (`code:staleness`), which names each by its key and carries
# those keys (`derived_from`): a window lists the note under them, and the listed keys
# read them.
KEY_FORMS: dict[str, str] = {
    "chunk:": "memory_chunks.tombstone",
    "summary:": "summaries.tombstone",
    "entity_summary:": "summaries.tombstone",
    "record:": "records.tombstone",
    "observation:": LISTED,
    "pending:": RAW_TURN,
    "turn:": RAW_TURN,
    "code:": CODE_PLANE,
    "gh_item:": CODE_PLANE,
    "code_pr:": CODE_PLANE,
    "derived_aggregate": FIXED,
    "temporal_diff": FIXED,
}
_NO_ENTRY = frozenset({RAW_TURN, CODE_PLANE, FIXED})


def _literals(node: ast.AST) -> Iterator[ast.JoinedStr | ast.Constant]:
    """The literals an expression can start a key with: itself, each operand of an
    `or`, each arm of a conditional, the left side of a `+`."""
    if isinstance(node, ast.JoinedStr | ast.Constant):
        yield node
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _literals(value)
    elif isinstance(node, ast.IfExp):
        yield from _literals(node.body)
        yield from _literals(node.orelse)
    elif isinstance(node, ast.BinOp):
        yield from _literals(node.left)


def _head(literal: ast.JoinedStr | ast.Constant) -> str:
    first = literal.values[0] if isinstance(literal, ast.JoinedStr) and literal.values else literal
    text = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
    return text[: text.index(":") + 1] if ":" in text else text


def _planes(call: ast.Call) -> frozenset[str]:
    """The `source` values a hit constructor names."""
    for kw in call.keywords:
        if kw.arg == "source":
            return frozenset(n.value for n in _literals(kw.value) if isinstance(n, ast.Constant))
    return frozenset()


def _key_values(call: ast.Call, assigned: dict[str, list[ast.expr]]) -> list[ast.expr]:
    """The expressions the `memory_key` of a hit constructor can hold: the one written
    there, or each one its function assigns to the name it passes."""
    for kw in call.keywords:
        if kw.arg == "memory_key":
            value = kw.value
            return assigned.get(value.id, []) if isinstance(value, ast.Name) else [value]
    return []


def _reads(value: ast.expr) -> bool:
    """Whether the scan reads a key expression: each literal it can start with has a
    head, or it starts with none and names the stored key of a row (`memory_key`)."""
    heads = [_head(literal) for literal in _literals(value)]
    return all(heads) if heads else "memory_key" in ast.unparse(value)


@functools.cache
def _built() -> dict[str, frozenset[tuple[frozenset[str], bool]]]:
    """Each key head built under server/, with (the planes its hit names, whether the key
    is one constant) for each place: the `memory_key` of a hit constructor, written there
    or assigned to the name it passes in the same function, and the key a statement of
    the memory plane builds (no plane). A constructor whose key the scan does not read
    stands under its own place (`file:line`), which the list never holds."""
    found: dict[str, set[tuple[frozenset[str], bool]]] = {}
    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if path.relative_to(REPO_ROOT).parts[1] == "memory":
            for head in _STATEMENT_KEY.findall(text):
                found.setdefault(head, set()).add((frozenset(), False))
        if not any(f"{name}(" in text for name in HITS):
            continue
        for fn in ast.walk(ast.parse(text)):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            assigned: dict[str, list[ast.expr]] = {}
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            assigned.setdefault(target.id, []).append(node.value)
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call):
                    continue
                if getattr(call.func, "id", getattr(call.func, "attr", "")) not in HITS:
                    continue
                values = _key_values(call, assigned)
                heads = [
                    (head, isinstance(literal, ast.Constant))
                    for value in values
                    for literal in _literals(value)
                    if (head := _head(literal))
                ]
                if not (values and all(map(_reads, values))):
                    heads.append((f"{path.relative_to(REPO_ROOT)}:{call.lineno}", False))
                for head, constant in heads:
                    found.setdefault(head, set()).add((_planes(call), constant))
    return {head: frozenset(places) for head, places in found.items()}


def test_the_list_holds_every_key_form_a_hit_is_built_under() -> None:
    # a `file:line` among the heads is a hit constructor whose key the scan does not read
    assert set(_built()) == set(KEY_FORMS), "list each key form with what reads it"


def test_each_key_form_of_a_row_a_user_step_deletes_is_built_by_an_entry_of_that_step() -> None:
    read = {head for head, reader in KEY_FORMS.items() if reader not in _NO_ENTRY}
    added = USER_LISTED_KEY_LIST.replace(USER_QUOTED_KEY_LIST, "")
    for head in sorted(read):
        reader = KEY_FORMS[head]
        entry = USER_HIT_KEYS.get(reader, ())
        keys = [added] if reader == LISTED else [key for _, key, _ in entry]
        assert reader == LISTED or reader in dict(USER_STEPS), head
        assert any(f"concat('{head}'" in key for key in keys), head
    entries = {
        head
        for step in USER_HIT_KEYS.values()
        for _, key, _ in step
        for head in _ENTRY_KEY.findall(key)
    }
    assert entries | set(_ENTRY_KEY.findall(added)) == read


def test_a_key_form_with_no_entry_is_of_a_raw_turn_of_the_code_plane_or_one_fixed_key() -> None:
    assert not any(name.startswith("code_index.") for name, _ in USER_STEPS)
    for head, ground in KEY_FORMS.items():
        for planes, constant in _built().get(head, frozenset()):
            if ground == RAW_TURN:
                assert planes and planes <= _TURN_HIT_SOURCES, head
            elif ground == CODE_PLANE:
                assert planes == {"code_index"}, head
            elif ground == FIXED:
                assert ":" not in head and constant, head

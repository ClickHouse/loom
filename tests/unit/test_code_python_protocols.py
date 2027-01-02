"""Python protocols supply one of the two bodies a behavior question needs."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search.python_protocols import place_python_protocols
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.search_scope import SearchScope
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_python_operations import _other, _type
from tests.unit.test_code_related_methods import _order, _state

_MEMBER = (
    "I set bag = Bag(['lime']). Is 'lime' in bag? What index would bag.position('lime') return?"
)
_BINARY = "I set bag = Bag([3, 4]). I save left = bag | [2] and right = bag.position(4). What are the values of left and right?"


def _named() -> _SearchState:
    st = _state()
    st.definition_rows = [
        {
            "chunk_id": "Bag",
            "kind": "class_skeleton",
            "path": "src/queue.py",
            "symbol": "src.queue::Bag",
            "symbol_ids": ["Bag"],
        }
    ]
    st.work["named_definitions"] = 1
    return st


def _rows(alias: bool = False) -> list[CodeUnit]:
    cls, start, init, peer, target = _type(
        "Bag",
        4,
        ("__new__", "(cls, data): return object.__new__(cls)"),
        ("__init__", "(self, data): self.data = data"),
        ("position", "(self, key): return self.data.index(key)"),
        ("combine", "(self, other): return self.data + other")
        if alias
        else ("__contains__", "(self, key): return key in self.data"),
    )
    if alias:
        cls.body += "    __or__ = combine\n"
        cls.end_line += 1
    rows = [peer, cls, *_other(), target, start, init]
    if alias:
        rows[0], rows[1] = rows[1], rows[0]
    for rank, u in enumerate(rows, 1):
        u.vector_rank = rank
        u.score = 1 / rank
    return rows


@pytest.mark.parametrize(
    ("query", "target"),
    [
        (_MEMBER, "__contains__"),
        (_MEMBER.replace(" in bag", " not in bag"), "__contains__"),
        (
            _MEMBER.replace("bag = Bag(['lime'])", "\x60bag = Bag(['lime'])\x60").replace(
                "'lime' in bag", "\x60'lime' in bag\x60"
            ),
            "__contains__",
        ),
        (_BINARY, "combine"),
        (_BINARY.replace("bag | [2]", "\x60bag | {2}\x60"), "combine"),
    ],
)
async def test_both_results_keep_source_and_cursor_order(query: str, target: str) -> None:
    rows = _rows(target == "combine")
    original = [u.model_copy() for u in rows]
    order: list[str] = []
    for k in (2, 5, 10):
        st = _named()
        ranked = await _order(st, rows, query, k=k)
        assert set(st.body_group) == {"Bag", "Bag.position", f"Bag.{target}"}
        ids = [u.unit_id for u in ranked]
        assert ids[0] == rows[0].unit_id
        assert st.direct_sources is not None
        before = [u.unit_id for u in st.direct_sources[0]]
        fixed = max(before.index("Bag"), before.index("Bag.position")) + 1
        assert ids[:fixed] == before[:fixed]
        assert ids[fixed] == f"Bag.{target}"
        assert fixed < 4
        assert sorted(ids) == sorted(u.unit_id for u in rows)
        assert not order or order == ids
        order = ids
        assert [u.score for u in ranked] == sorted((u.score for u in ranked), reverse=True)
        assert st.result.pool == ranked
    assert rows == original

    _, cap = budget_units(ranked[:5], 0)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.tokens_returned <= cap
    assert all(u.body and not u.elided for u in st.result.units[:4])
    assert [u.unit_id for u in st.result.units[:4]] == order[:4]


@pytest.mark.parametrize(
    ("symbol", "name"), [("+", "add"), ("-", "sub"), ("&", "and"), ("|", "or"), ("^", "xor")]
)
async def test_class_alias_in_a_contiguous_outline(symbol: str, name: str) -> None:
    rows = _rows(True)
    decl = rows[0]
    text = decl.body.replace("__or__", f"__{name}__")
    header, _, tail = text.partition("    def position")
    rows[0] = decl.model_copy(
        update={
            "unit_id": "tail",
            "start_line": 7,
            "body": "# … continued from class Bag:\n    def position" + tail,
        }
    )
    decl.end_line = 6
    decl.body = header
    query = _BINARY.replace("|", symbol)
    st = _named()
    ranked = await place_python_protocols(
        cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, query, [decl]
    )
    assert ranked[2].unit_id == "Bag.combine"
    assert st.body_group == ("tail", "Bag.position", "Bag.combine")
    decl.end_line -= 1
    assert (
        await place_python_protocols(
            cast(Any, Mock(spec_set=[])), "o", "ns", _named(), rows, query, [decl]
        )
        is rows
    )


@pytest.mark.parametrize(
    "query",
    [
        _MEMBER.replace("bag.position", "other.position"),
        _MEMBER.replace("Is", "bag = other. Is"),
        _MEMBER.replace("Is", "bag.position = fake. Is"),
        _MEMBER.replace(" in bag", " in bag.contents"),
        _MEMBER.replace("Is 'lime' in bag?", "I wrote the text \x22'lime' in bag\x22."),
        _MEMBER.replace("bag =", "other.bag ="),
        _MEMBER.replace("bag =", "bag = other or"),
        _MEMBER.replace("bag = Bag(['lime'])", "first, bag = Bag([['pear'], ['lime']])"),
        _MEMBER.replace("bag =", "*bag ="),
        _MEMBER.replace("What index", "What does bag.index(3) return? What index"),
        _BINARY.replace("bag | [2]", "other | bag"),
        _BINARY.replace("bag | [2]", "bag | other"),
        _BINARY.replace("bag | [2]", "bag | [2] | [4]"),
        _BINARY.replace("bag | [2]", "bag | [2].copy()"),
        _BINARY.replace("left and right?", "labels?"),
        _BINARY.replace("What", "left = 0. What"),
        _BINARY.replace("Bag([3, 4])", "Bag([3, 4]) or other"),
        _MEMBER.replace("]).", "]) and other."),
        _MEMBER.replace("]).", "]), other."),
        _BINARY.replace("bag | [2]", "other + bag | [2]"),
        _BINARY.replace("bag | [2]", "\x60other + bag | [2]\x60"),
        _BINARY.replace("bag | [2]", "\x60unused = left = bag | [2]\x60"),
        _MEMBER.replace("Is 'lime'", "Is 1 < 'lime'"),
    ],
)
async def test_the_operations_must_identify_one_receiver_and_two_results(query: str) -> None:
    rows = _rows("left" in query)
    st = _named()
    assert (
        await place_python_protocols(cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, query, [])
        is rows
    )
    assert not st.body_group and not st.group_question


@pytest.mark.parametrize(
    ("invocation", "source", "allowed"),
    [
        ("self.prepare()", "self.items = []", True),
        ("self.prepare()", "", False),
        ("self.prepare()", "self.position = noop", False),
        ("type(self).prepare(self)", "self.position = noop", False),
        ("Bag.prepare(self)", "self.position = noop", False),
        ("self.build()", "self.items = list(x for x in ())", True),
        ("self.build()", "", False),
        ("self.build()", "self.position = noop", False),
        ("self[0] = data", "self.position = noop", False),
        ("self.prepare()", "alias = self; alias.reset()", False),
        ("self.prepare()", "run(self)", False),
    ],
)
async def test_a_constructor_needs_the_source_of_its_local_helper(
    invocation: str, source: str, allowed: bool
) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = f"    def __init__(self, data): {invocation}\n"
    _, helper = _type("Bag", cls.end_line, ("prepare", f"(self): {source}"))
    cls.body += "    def prepare(self):\n    build = prepare\n"
    cls.end_line += 2
    if invocation.startswith("self["):
        cls.body = cls.body.replace("prepare(self)", "__setitem__(self, key, value)")
        helper.symbol = cls.symbol + "::__setitem__"
        helper.body = helper.body.replace("prepare(self)", "__setitem__(self, key, value)")
    if source:
        rows.append(helper)
    st = _named()
    await place_python_protocols(cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _MEMBER, [])
    assert bool(st.body_group) == allowed


@pytest.mark.parametrize("write", ["self.position = noop", "self.data = []", ""])
async def test_follow_local_helpers_across_multiple_calls(write: str) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = "    def __init__(self, data): self.setup()\n"
    _, setup, reset = _type(
        "Bag", cls.end_line, ("setup", "(self): self.reset()"), ("reset", f"(self): {write}")
    )
    cls.body += "    def setup(self):\n    def reset(self):\n"
    cls.end_line += 2
    rows.append(setup)
    if write:
        rows.append(reset)
    st = _named()
    await place_python_protocols(cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _MEMBER, [])
    assert bool(st.body_group) == (write == "self.data = []")


@pytest.mark.parametrize("replacement", ["super", "method", "alias", "earlier method"])
async def test_other_methods_can_replace_a_constructor_helper(replacement: str) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = "    def __init__(self, data): self.build(data)\n"
    _, setup = _type("Bag", cls.end_line, ("setup", "(self, data): self.data = data"))
    cls.body += "    def setup(self, data):\n    build = setup\n"
    cls.end_line += 2
    rows.append(setup)
    if replacement == "super":
        cls.body = cls.body.replace("class Bag:", "class Bag(Parent):")
        rows.extend(_type("Parent", 1, ("__init__", "(self, data): self.position = data.index")))
        init.body = "    def __init__(self,data): super().__init__(data)\n"
    elif replacement == "earlier method":
        init.body = "    def __init__(self,data): self.build = other; self.build(data)\n"
    else:
        target = "setup" if replacement == "method" else "build"
        rows.append(
            CodeUnit(
                unit_id="patch",
                path=cls.path,
                kind="other",
                symbol="",
                start_line=32,
                end_line=32,
                body=f"Bag.{target} = other\n",
            )
        )
    st = _named()
    assert (
        await place_python_protocols(cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _MEMBER, [])
        is rows
    )
    assert not st.body_group


@pytest.mark.parametrize("source", ["safe", "replaces", "absent", "external", "descriptor"])
async def test_check_helpers_outside_the_receiver(source: str) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = "    def __init__(self, data): self.data = data; self.setup()\n"
    if source in {"external", "descriptor"}:
        value = "outside" if source == "external" else "make_descriptor()"
        cls.body += f"    setup = {value}\n"
        cls.end_line += 1
    else:
        cls.body = cls.body.replace("class Bag:", "class Bag(Parent):")
        body = "self.position = self.data.count" if source == "replaces" else "self.items = []"
        base, helper = _type("Parent", 1, ("setup", f"(self): {body}"))
        rows.append(base)
        if source != "absent":
            rows.append(helper)
    st = _named()
    await _order(st, rows, _MEMBER)
    assert bool(st.body_group) == (source == "safe")


@pytest.mark.parametrize(
    "access", ["self.items = data", "del self.items", "hasattr(self, 'items')"]
)
@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize(
    "declaration",
    [
        "    items = property(fset=replace)\n",
        "    @property\n    def items(self):\n    @items.setter\n    def items(self, data):\n",
    ],
)
async def test_descriptor_access_can_replace_the_named_method(
    access: str, inherited: bool, declaration: str
) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = f"    def __init__(self, data): self.data = data; {access}\n"
    if inherited:
        cls.body = cls.body.replace("class Bag:", "class Bag(Parent):")
        cls.start_line = 10
        for unit in [cls, rows[0], *rows[-3:]]:
            if unit is not cls:
                unit.start_line += 6
            unit.end_line += 6
        cls = _type("Parent", 1, ("replace", "(self, data): self.position = data.count"))[0]
        rows.append(cls)
    cls.body += declaration
    cls.end_line += declaration.count("\n")
    st = _named()
    await _order(st, rows, _MEMBER)
    assert not st.body_group


async def test_numeric_index_does_not_reserve_an_unrelated_method() -> None:
    st = _named()
    rows = _rows()
    extra = rows[2]
    extra.symbol = "util2::index"
    ranked = await place_python_protocols(
        cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _MEMBER, []
    )
    assert ranked[2].unit_id == "Bag.__contains__"
    assert st.direct_sources and extra.unit_id not in st.direct_sources[1]
    st = _named()
    rows = _rows()
    rows[1].body = rows[1].body.replace("def position(", "def index(")
    rows[0].body = rows[0].body.replace("def position(", "def index(")
    rows[0].symbol = "src.queue::Bag::index"
    await place_python_protocols(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        rows,
        _MEMBER.replace("bag.position", "bag.index"),
        [],
    )
    assert st.direct_sources and rows[0].unit_id in st.direct_sources[1]


@pytest.mark.parametrize(
    ("question", "named", "cap"),
    [
        (_BINARY, "position", 354),
        (_BINARY + " Does combine accept lists?", "combine", 351),
    ],
)
async def test_a_larger_card_cannot_displace_the_named_call(
    question: str, named: str, cap: int
) -> None:
    rows = _rows(True)
    if named == "position":
        rows.insert(4, rows.pop(1))
    else:
        rows[1], rows[6] = rows[6], rows[1]
        rows[2], rows[8] = rows[8], rows[2]
    for i, u in enumerate(rows, 1):
        u.vector_rank = i
        u.score = (1.0 if i <= 5 or named == "combine" else 0.1) / i
    st = _named()
    ranked = await _order(st, rows, question)
    if named == "position":
        assert [u.unit_id for u in ranked[:5]] == [u.unit_id for u in rows[:5]]
    assert ranked[4].unit_id == f"Bag.{named}"
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=question,
    )
    assert st.result.tokens_returned <= cap
    assert st.result.units[4].unit_id == f"Bag.{named}"
    assert st.result.units[4].body == ranked[4].body


async def test_a_keyword_argument_does_not_pin_an_unrelated_function() -> None:
    rows = _rows(True)
    rows[4].symbol = "util::key"
    st = _named()
    question = _BINARY.replace("Bag([3, 4])", "Bag([3, 4], key=identity)")
    ranked = await place_python_protocols(
        cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, question, []
    )
    assert ranked[2].unit_id == "Bag.combine"
    assert st.direct_sources and rows[4].unit_id not in st.direct_sources[1]


@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "override",
        "incomplete",
        "another path",
        "outside",
        "duplicate",
        "cut",
        "stale",
        "moved",
        "retry",
        "constrained",
        "other call",
    ],
)
async def test_one_missing_helper_can_verify_the_existing_ranking(case: str) -> None:
    rows = _rows()
    cls, init = rows[1], rows[-1]
    init.body = "    def __init__(self, data): self.setup()\n"
    _, setup = _type("Bag", cls.end_line, ("setup", "(self): self.data = []"))
    cls.body += "    def setup(self):\n"
    cls.end_line += 1
    st = _named()
    st.scope = SearchScope()
    anchors = [rows[0], *rows[-3:]]
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in anchors}
    chunks = [
        dict(
            chunk_id=u.unit_id,
            path=u.path,
            start_line=u.start_line,
            end_line=u.end_line,
            scope=u.symbol,
            content=u.body,
            symbol_ids=[u.symbol],
            kind=u.kind,
        )
        for u in [*anchors, setup]
    ]
    head = {"git_head": {"value": "a" * 40, "version": 1}}
    after = head
    match case:
        case "override":
            chunks[-1]["content"] = "    def setup(self): self.position = noop\n"
        case "incomplete":
            chunks.pop()
        case "another path":
            chunks[-1]["path"] = "other.py"
        case "outside":
            chunks[-1].update(start_line=40, end_line=40)
        case "duplicate":
            chunks.append(chunks[-1])
        case "cut":
            chunks.extend([chunks[-1]] * 12)
        case "stale":
            chunks[-2]["content"] = "    def __init__(self, data): pass\n"
        case "moved":
            after = {"git_head": {"value": "a" * 40, "version": 2}}
        case "retry":
            st.work["called_helpers_ms"] = 1
        case "constrained":
            st.scope = SearchScope(exact_path=cls.path)
        case "other call":
            chunks[-1]["content"] = "    def setup(self): self.clear()\n"
            cls.body += "    def clear(self):\n"
            cls.end_line += 1
    repo = Mock(spec_set=["state_with_clock", "function_chunks_in_files"])
    repo.state_with_clock = AsyncMock(side_effect=[({"ns": head}, 1), ({"ns": after}, 2)])
    repo.function_chunks_in_files = AsyncMock(return_value=chunks)
    placed = await place_python_protocols(repo, "o", "ns", st, rows, _MEMBER, [])
    assert bool(st.body_group) == (case == "clean")
    assert sorted(u.unit_id for u in placed) == sorted(u.unit_id for u in rows)
    if case in {"retry", "constrained"}:
        repo.function_chunks_in_files.assert_not_called()
    else:
        repo.function_chunks_in_files.assert_awaited_once()
        args, kw = repo.function_chunks_in_files.await_args
        assert args[:4] == ("o", "ns", "m", [cls.path])
        assert set(args[4]) == {"__new__", "__init__", "position", "__contains__", "setup"}
        assert kw == dict(limit=17, scope=st.scope)


@pytest.mark.parametrize(
    "fault",
    [
        "other owner",
        "alias after reassignment",
        "alias before function",
        "decorator",
        "hook",
        "class write",
        "local replacement",
        "new",
        "wrong positional",
        "unknown base",
        "module write",
        "hidden class write",
        "factory writes",
        "init helper writes",
        "init",
    ],
)
async def test_the_declaration_and_the_selected_methods_must_agree(fault: str) -> None:
    rows = _rows(True)
    st = _named()
    decl = rows[0]
    method, alloc, init = rows[-3:]
    hidden = []
    match fault:
        case "other owner":
            rows.append(
                decl.model_copy(
                    update={"unit_id": "other", "symbol": "src.other::Bag", "path": "src/other.py"}
                )
            )
        case "alias after reassignment":
            decl.body += "    combine = custom\n"
        case "alias before function":
            decl.body = (
                decl.body.partition("    def combine")[0]
                + "    __or__ = combine\n    def combine(self, other):\n"
            )
        case "decorator":
            decl.body = decl.body.replace("    def position", "    @property\n    def position")
        case "hook":
            decl.body += "    def __getattribute__(self, key):\n"
        case "class write":
            decl.body += "    __or__ = custom\n"
        case "local replacement":
            method.body = "    def combine(self, other): self.position = noop\n"
        case "new":
            alloc.body = "    def __new__(cls, data): return Other(data)\n"
        case "wrong positional":
            alloc.body = "    def __new__(cls, /, kind): return object.__new__(kind)\n"
        case "unknown base":
            decl.body = decl.body.replace("class Bag:", "class Bag(Parent):")
        case "module write" | "hidden class write":
            target = rows if fault == "module write" else hidden
            target.append(
                CodeUnit(
                    unit_id="patch",
                    path=decl.path,
                    symbol="",
                    kind="other",
                    start_line=40,
                    end_line=40,
                    body="Bag.__or__ = other\n" if target is rows else "Bag = other\n",
                )
            )
        case "factory writes" | "init helper writes":
            init.body = "    def __init__(self, data): self.reset()\n"
            factory = fault == "factory writes"
            reset = (
                "    @classmethod\n    def reset(cls): cls.position = custom\n"
                if factory
                else "    def reset(self): self.position = custom\n"
            )
            rows.append(
                init.model_copy(
                    update={
                        "symbol": decl.symbol + "::reset",
                        "unit_id": "reset",
                        "start_line": decl.end_line + 1,
                        "end_line": decl.end_line + 1 + factory,
                        "body": reset,
                    }
                )
            )
            decl.body += reset
            decl.end_line += 1 + factory
        case "init":
            init.body = "    def __init__(self, data): self.position = noop\n"
    assert (
        await place_python_protocols(
            cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _BINARY, hidden
        )
        is rows
    )
    assert not st.body_group and not st.group_question


@pytest.mark.parametrize(
    "fault",
    [
        "hidden",
        "gap",
        "range",
        "unverified",
        "namespace",
        "elided",
        "method hidden",
        "declared twice",
        "no definition",
        "ambiguous",
        "prefix",
        "reranked",
        "partial",
        "other pin",
        "low recall",
    ],
)
async def test_incomplete_or_pinned_results_preserve_order(fault: str) -> None:
    rows = _rows(True)
    st = _named()
    decl, peer = rows[:2]
    method, _, init = rows[-3:]
    hidden = []
    match fault:
        case "hidden":
            hidden = [decl.model_copy(update={"unit_id": "copy"})]
        case "gap":
            decl.end_line = decl.start_line + 1
        case "range":
            peer.start_line = peer.end_line = 40
        case "unverified":
            method.via = "vector"
        case "namespace":
            hidden = [init.model_copy(update={"namespace": "other"})]
        case "elided":
            peer.elided = True
        case "method hidden":
            hidden = [method.model_copy(update={"unit_id": "copy"})]
        case "declared twice":
            rows.append(init.model_copy(update={"unit_id": "copy"}))
        case "no definition":
            st.definition_rows = []
        case "ambiguous":
            st.definition_rows[0]["symbol_ids"] = ["Bag", "other"]
        case "prefix":
            st.result.path_prefix = "src/"
        case "reranked":
            st.reranked = True
        case "partial":
            st.result.legs_timed_out.append("lexical")
        case "other pin":
            st.definition_rows[0]["chunk_id"] = peer.unit_id
        case "low recall":
            st.result.retrieval_risk = "high"
    assert (
        await place_python_protocols(
            cast(Any, Mock(spec_set=[])), "o", "ns", st, rows, _BINARY, hidden
        )
        is rows
    )
    assert not st.body_group and not st.group_question

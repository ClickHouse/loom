"""Find a test for the same input syntax as a named Python call."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.api.models_search import CodeSearchInput
from server.code.app import search_cursor, search_memo
from server.code.app.search.related_methods import place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_python import module_scope, parse_python
from server.code.domain.units import CodeUnit

_QUERY = """I use tools.decode to read this input.
```text
item: option => [up, down]
```
What value do I get for item?"""
_EXAMPLE = """def test_choice_order():
    assert tools.decode('a: option =>[red, blue]') == dict(a='red')
"""
_IMPL = """    def expand(self, item):
        if item.tag == 'rule:choice':
            return item.values[0]
        return item
"""


def _unit(name: str, text: str, line: int, path: str, kind: str = "function") -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        path=path,
        symbol=f"{module_scope(path)}::{name}",
        kind=kind,
        start_line=line,
        end_line=line + (30 if kind == "class_skeleton" else text.count("\n") - 1),
        body=text,
        via="both",
    )


def _rows(example: str = _EXAMPLE) -> tuple[list[CodeUnit], _SearchState]:
    public = "src/tools/__init__.py"
    impl = "src/tools/reader.py"
    examples = "tests/test_choice.py"
    rows = [
        _unit("decode", "def decode(data): return read(data, Reader)\n", 10, public),
        _unit(
            "Reader", "class Reader:\n    def expand(self, item): ...\n", 5, impl, "class_skeleton"
        ),
        *(_unit(f"other{i}", f"def other{i}(): pass\n", i + 20, public) for i in range(4)),
        _unit("Reader::expand", _IMPL, 10, impl),
        _unit(
            "test_direct",
            "def test_direct():\n    reader = tools.Reader()\n    assert reader.expand(first) == 3\n",
            8,
            examples,
        ),
        _unit("test_choice_order", example, 20, examples),
    ]
    for i, unit in enumerate(rows, 1):
        unit.score = 1 / i
        unit.lexical_rank = i
    state = _SearchState(
        result=CodeSearchResult(),
        work={},
        model="m",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )
    return rows, state


@pytest.mark.parametrize("syntax", ["=> [", "|= {"])
async def test_the_input_assertion_and_its_rule_keep_their_retrieval_ranks(syntax: str) -> None:
    close = "}" if "{" in syntax else "]"
    query = _QUERY.replace("=> [", syntax).replace("]", close)
    rows, st = _rows(_EXAMPLE.replace("=>[", syntax.replace(" ", "")).replace("]", close))
    original = [u.model_copy() for u in rows]
    placed = await place_related(_rows()[1], rows, query, [])
    assert [u.score for u in placed] == [u.score for u in original]
    result = await _order_window(
        cast(Any, Mock()),
        "org",
        "ns",
        st,
        rows,
        query=query,
        top_k=5,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert st.body_group == ("decode", "test_choice_order")
    assert st.supporting_ids == ("Reader::expand",)
    assert tuple(u.unit_id for u in result[:3]) == st.body_group + st.supporting_ids
    assert st.result.pool == result
    assert all(
        u == original[u.lexical_rank - 1].model_copy(update={"score": u.score}) for u in result
    )
    assert rows == original


@pytest.mark.parametrize(
    "example",
    [
        _EXAMPLE.replace("tools.decode", "other.decode"),
        _EXAMPLE.replace("tools.decode", "tools.read"),
        _EXAMPLE.replace("tools.decode", "decode"),
        _EXAMPLE.replace("=>[", "=> {"),
        _EXAMPLE.replace("=>[", "[") + "    # =>[\n",
        _EXAMPLE.replace("a: option =>[red, blue]", "other").replace("'red'", "'=>[red, blue]'"),
        _EXAMPLE.replace("assert", "if False: assert"),
        _EXAMPLE.replace("assert", "tools = local\n    assert"),
        _EXAMPLE.replace("order()", "order(tools)"),
        _EXAMPLE.replace("dict(a='red')", "another_call()"),
        _EXAMPLE.replace(" == ", " != "),
        _EXAMPLE.replace("') == ", "', mode='extra') == "),
    ],
)
async def test_only_a_direct_assertion_of_the_same_qualified_call_counts(example: str) -> None:
    rows, st = _rows(example)
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("tools.", "other."),
        _QUERY.replace("tools.", "top.tools."),
        _QUERY.replace("tools.", ""),
        _QUERY.replace("this input", "the output from other.read"),
        _QUERY.replace("this input", "the input from src/example.py"),
        _QUERY.replace("What value do I get for item?", "What value do I get for other0?"),
        _QUERY.replace("this input", "the output from convert()"),
        _QUERY.replace("tools.decode", "tools.decode(other)"),
        _QUERY.replace("tools.decode", "tools.decode = local"),
        _QUERY.replace("=>", ":"),
        _QUERY.replace("option", "extra ++ [one] option"),
        _QUERY.replace("What value do I get for item?", "Where is the implementation?"),
        _QUERY + " Show me tests?",
    ],
)
async def test_mixed_targets_and_common_delimiters_keep_the_ranking(query: str) -> None:
    rows, st = _rows()
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("index", [0, -1])
async def test_a_hidden_definition_or_second_example_leaves_the_ranking_alone(index: int) -> None:
    rows, st = _rows()
    copy = rows[index].model_copy(update={"unit_id": "second"})
    assert await place_related(st, rows, _QUERY, [copy]) is rows
    copy.symbol += "#2"
    assert await place_related(st, rows, _QUERY, [copy]) is rows
    copy = _unit("test_also", _EXAMPLE.replace("test_choice_order", "test_also"), 60, rows[-1].path)
    rows.append(copy)
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


def _module(row: CodeUnit, source: str) -> CodeUnit:
    return row.model_copy(
        update={
            "unit_id": "import",
            "symbol": "",
            "kind": "other",
            "body": source + "\n",
            "start_line": 1,
            "end_line": 1,
        }
    )


@pytest.mark.parametrize(
    "source",
    [
        "import local as tools",
        "from local import tools",
        "from local import *",
        "tools = substitute",
        "tools.decode = replacement",
        "dict = make_result",
    ],
)
async def test_visible_rebindings_cannot_supply_an_example(source: str) -> None:
    rows, st = _rows()
    rows.append(_module(rows[-1], source))
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "path", ["another/tools.py", "pkg/tools/__init__.py", "tests/tools.py", "src/tools/decode.py"]
)
async def test_another_source_for_the_package_or_member_blocks_promotion(path: str) -> None:
    rows, st = _rows()
    rows.append(
        _unit("decode", "def decode(data): return data\n", 2, path).model_copy(
            update={"unit_id": "another"}
        )
    )
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "change",
    [
        "no_topic",
        "no_method",
        "no_outline",
        "wrong_class",
        "hidden",
        "no_constructor",
        "other_package",
        "wrong_scope",
        "elided",
    ],
)
async def test_a_matching_assertion_cannot_imply_an_unverified_method(change: str) -> None:
    rows, st = _rows()
    hidden: list[CodeUnit] = []
    if change == "no_topic":
        rows[-3].body = (
            rows[-3].body.replace("rule:choice", "rule:extra") + "        # rule:choice\n"
        )
        rows[-3].end_line += 1
    elif change == "no_method":
        rows[-2].body = rows[-2].body.replace("reader.expand", "reader.select")
    elif change == "no_outline":
        rows.pop(1)
    elif change == "wrong_class":
        rows[-3].symbol = rows[-3].symbol.replace("Reader", "Writer")
        rows[1].symbol = rows[1].symbol.replace("Reader", "Writer")
        rows[1].body = rows[1].body.replace("Reader", "Writer")
    elif change == "hidden":
        hidden.append(
            rows[-3].model_copy(update={"unit_id": "duplicate", "symbol": rows[-3].symbol + "#2"})
        )
    elif change == "no_constructor":
        rows[0].body = rows[0].body.replace("Reader", "Writer")
    elif change == "other_package":
        rows[-2].body = rows[-2].body.replace("tools.Reader", "other.Reader")
    elif change == "wrong_scope":
        rows[-2].body = rows[-2].body.replace(
            "    assert reader", "    def unrelated(reader): assert reader"
        )
    elif change == "elided":
        rows[-3].elided = True
    rows.append(_module(rows[-1], "import tools"))
    rows.append(
        _unit("decode", "def decode(value): return 0\n", 1, "examples/tools.py").model_copy(
            update={"unit_id": "demo"}
        )
    )
    result = await place_related(st, rows, _QUERY, hidden)
    assert st.body_group == ("decode", "test_choice_order")
    assert not st.supporting_ids
    assert [u.unit_id for u in result[:3]] == ["decode", "test_choice_order", rows[1].unit_id]


async def test_eligible_complete_search_only() -> None:
    rows, st = _rows()
    assert await place_related(st, rows, _QUERY, [], allow_callback=False) is rows
    st.constrained = True
    assert await place_related(st, rows, _QUERY, []) is rows
    st.constrained = False
    st.result.legs_timed_out = ["lexical"]
    assert await place_related(st, rows, _QUERY, []) is rows
    st.result.legs_timed_out = []
    st.definition_rows = [dict(chunk_id=rows[0].unit_id, symbol_ids=[rows[0].symbol])]
    st.work["named_definitions"] = 1
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


def _inherited_rows(method: str = "expand") -> tuple[list[CodeUnit], _SearchState]:
    rows, st = _rows()
    rows[-3].symbol = rows[-3].symbol.replace("Reader", "Engine")
    rows[1].symbol = rows[1].symbol.replace("Reader", "Engine")
    rows[1].body = rows[1].body.replace("Reader", "Engine")
    rows.append(
        _unit(
            "test_custom",
            f"""def test_custom():
    class Custom(tools.reader.Engine):
        def apply(self, item):
            return self.{method}(item)
    assert Custom().apply(first) == 3
""",
            40,
            rows[-1].path,
        )
    )
    rows[-4].unit_id = "Engine::expand"
    return rows, st


@pytest.mark.parametrize("method", ["expand", "other"])
async def test_without_a_receiver_outline_only_a_tested_method_can_support_the_assertion(
    method: str,
) -> None:
    rows, st = _inherited_rows(method)
    await place_related(st, rows, _QUERY, [])
    assert st.body_group == ("decode", "test_choice_order")
    assert st.supporting_ids == (("Engine::expand",) if method == "expand" else ())


async def _two_results(
    rows: list[CodeUnit], st: _SearchState, query: str = _QUERY
) -> list[CodeUnit]:
    return await _order_window(
        cast(Any, Mock()),
        "org",
        "ns",
        st,
        rows,
        query=query,
        top_k=2,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )


def _alternate_reader() -> CodeUnit:
    alternate = _unit(
        "Reader", "class Reader: pass\n", 1, "src/tools/alternate.py", "class_skeleton"
    )
    return alternate.model_copy(update={"unit_id": "alternate"})


@pytest.mark.parametrize(
    ("scope", "source"),
    [
        ("alternate", "from .alternate import Reader"),
        ("alternate", "from .alternate import OtherReader"),
        ("public", "from .alternate import Reader"),
        ("public", "from .reader import OtherReader as Reader"),
        ("public", "Reader = OtherReader"),
        ("impl", "Reader = OtherReader"),
        ("impl", "Reader.expand = other"),
        ("test", "tools.Reader = OtherReader"),
        ("test", "tools.Reader.expand = other"),
        ("test", "del tools.Reader"),
        ("sibling", "tools.Reader = OtherReader"),
        ("sibling", "tools.Reader.expand = other"),
    ],
)
async def test_two_results_keep_the_input_assertion_when_the_component_changes(
    scope: str, source: str
) -> None:
    rows, st = _rows()
    if scope == "alternate":
        rows.append(_module(rows[0], source))
        rows.append(_alternate_reader())
    elif scope == "sibling":
        rows[-2].body = rows[-2].body.replace("    reader =", f"    {source}\n    reader =")
        rows[-2].end_line += 1
    else:
        change = _module(rows[{"public": 0, "impl": 1, "test": -1}[scope]], source)
        if scope == "impl":
            change.start_line = change.end_line = 42
        rows.append(change)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.body_group == ("decode", "test_choice_order")
    assert not st.supporting_ids


@pytest.mark.parametrize(
    "source",
    [
        "from .reader import Reader",
        "from tools.reader import Reader",
        "from .alternate import OtherReader",
    ],
)
async def test_a_matching_or_unrelated_import_keeps_the_method(source: str) -> None:
    rows, st = _rows()
    rows.append(_module(rows[0], source))
    if source.endswith("import Reader"):
        rows.append(_alternate_reader())
    await place_related(st, rows, _QUERY, [])
    assert st.body_group == ("decode", "test_choice_order")
    assert st.supporting_ids == ("Reader::expand",)


@pytest.mark.parametrize("fence", ["```", "~~~"])
async def test_memo_and_cursor_whitespace_variants_keep_the_same_pool(fence: str) -> None:
    query = _QUERY.replace("```", fence)
    variants = [
        query,
        query.replace(fence, "  " + fence),
        " ".join(query.split()),
        query.replace("\n", "\r\n\t"),
    ]
    memo = set()
    cursor = set()
    pools = []
    for variant in variants:
        inp = CodeSearchInput(query=variant, top_k=2)
        memo.add(
            search_memo.key_for(
                inp,
                embedding_model="m",
                rerank="",
                token_budget=2400,
                recent_dirs=[],
                thresholds=(0.3, 0.2, 0.6),
            )
        )
        cursor.add(search_cursor.params_hash(inp, embedding_model="m", rerank=""))
        rows, st = _rows()
        await _two_results(rows, st, variant)
        pools.append([u.unit_id for u in st.result.pool])
    assert len(memo) == len(cursor) == 1
    assert pools[0][:3] == ["decode", "test_choice_order", "Reader::expand"]
    assert all(pool == pools[0] for pool in pools)


@pytest.mark.parametrize(
    "source",
    [
        "def decode(data: Reader | str): return read(data, Writer)\n",
        "def decode(data) -> Reader: return read(data, Writer)\n",
        "def decode(data):\n    value: list[Reader] = []\n    return read(data, Writer)\n",
        "def decode(data):\n    type Input = Reader | str\n    return read(data, Writer)\n",
    ],
)
async def test_a_type_annotation_does_not_link_the_component(source: str) -> None:
    rows, st = _rows()
    rows[0].body = source
    rows[0].end_line = rows[0].start_line + source.count("\n") - 1
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.body_group == ("decode", "test_choice_order")
    assert not st.supporting_ids


@pytest.mark.parametrize(
    ("declaration", "inherited"),
    [
        ("class Reader:\n    def expand(self, item): ...\n", False),
        ("class Reader(Engine):\n    def expand(self, item): ...\n", False),
        ("class Reader(Engine):\n    expand = replacement\n", False),
        ("class Reader: pass\n", False),
        ("class Reader(Unrelated): pass\n", False),
        ("class Reader(Engine): pass\n", True),
    ],
)
async def test_a_visible_receiver_must_inherit_the_method(
    declaration: str, inherited: bool
) -> None:
    rows, st = _inherited_rows()
    rows.append(_module(rows[0], "from .reader import Reader, Engine"))
    rows.append(
        _unit(
            "Reader",
            declaration,
            50,
            rows[1].path,
            "class_skeleton",
        ).model_copy(update={"unit_id": "concrete"})
    )
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.body_group == ("decode", "test_choice_order")
    assert st.supporting_ids == (("Engine::expand",) if inherited else ())


def _extracted_module(rows: list[CodeUnit], root: CodeUnit, source: str) -> None:
    index = rows.index(root)
    for i, chunk in enumerate(chunk_file(parse_python(root.path, source.encode()))):
        target = chunk.scope == root.symbol
        row = root.model_copy(
            update={
                "unit_id": root.unit_id if target else f"chunk{i}",
                "symbol": chunk.scope,
                "kind": chunk.kind,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "body": chunk.content,
            }
        )
        if target:
            rows[index] = row
        else:
            rows.append(row)
    assert rows[index] is not root


@pytest.mark.parametrize(
    ("header", "inherited"),
    [
        ("from .reader import Engine, OtherReader as Reader, read", False),
        ("from .reader import Engine, read\nfrom .other import Reader", False),
        (
            "from .reader import Engine, read\nReader = OtherReader\nreaders = [Reader, OtherReader]",
            False,
        ),
        ("from .reader import OtherEngine as Engine, Reader, read", False),
        ("from .reader import Engine, Reader, read", True),
        ("from .reader import Reader, read", True),
    ],
)
async def test_an_inherited_method_requires_consistent_receiver_imports(
    header: str, inherited: bool
) -> None:
    rows, st = _inherited_rows()
    _extracted_module(
        rows, rows[0], f"{header}\n\ndef decode(data):\n    return read(data, Reader)\n"
    )
    result = await _two_results(rows, st)
    assert st.supporting_ids == (("Engine::expand",) if inherited else ())
    assert st.body_group == ("decode", "test_choice_order")
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize(
    ("expression", "forwarded"),
    [
        ("cast(Reader, read(data, Writer))", False),
        ("typing.cast(Reader, read(data, Writer))", False),
        ("cast(Reader, data)", False),
        ("read('elsewhere', Reader)", False),
        ("read(data, Reader, Writer)", False),
        ("read(data, reader=Reader)", True),
    ],
)
async def test_only_a_component_forwarded_with_the_input_can_supply_a_method(
    expression: str, forwarded: bool
) -> None:
    rows, st = _rows()
    _extracted_module(
        rows, rows[0], f'def decode(data):\n    """Read the input."""\n    return {expression}\n'
    )
    result = await _two_results(rows, st)
    assert st.supporting_ids == (("Reader::expand",) if forwarded else ())
    assert st.body_group == ("decode", "test_choice_order")
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


async def test_the_direct_assertion_gets_the_last_free_slot() -> None:
    rows, st = _rows()
    query = _QUERY.replace("this input", "this input using other0 other1 other2")
    result = await place_related(st, rows, query, [])
    assert [u.unit_id for u in result[:5]] == [
        "decode",
        "test_choice_order",
        "other0",
        "other1",
        "other2",
    ]
    assert st.body_group == ("decode", "test_choice_order")
    assert not st.supporting_ids


async def test_an_import_cannot_hide_a_receiver_assignment_in_the_same_chunk() -> None:
    rows, st = _inherited_rows()
    header = _module(rows[0], "from .reader import Engine, read\nReader = OtherReader")
    header.end_line = 2
    rows.append(header)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.body_group == ("decode", "test_choice_order")
    assert not st.supporting_ids


@pytest.mark.parametrize(
    "setup",
    [
        "def setup_module():\n    tools.decode = alternative.decode",
        "def setup_function():\n    global tools\n    tools = alternative",
        "def setup_module():\n    global dict\n    dict = alternative.dict",
        "def setup_module():\n    del tools.decode",
        "def setup_module():\n    setattr(tools, 'decode', alternative.decode)",
        "def setup_module():\n    globals()['tools'] = alternative",
        "def setup_module():\n    tools.__dict__['decode'] = alternative.decode",
        "def setup_module():\n    patch('tools.decode', alternative.decode).start()",
        "def setup_module():\n    patch.object(tools, 'decode', alternative.decode).start()",
        "def setup_module():\n    patch.multiple(tools, decode=alternative.decode).start()",
        "class Setup:\n    tools.decode = alternative.decode",
        "class Setup:\n    def install(self):\n        tools.decode = alternative.decode",
    ],
)
async def test_extracted_setup_writes_can_replace_the_call(setup: str) -> None:
    rows, st = _rows()
    imports = "import tools\nimport alternative\nfrom unittest.mock import patch"
    source = f"{imports}\n\n{setup}\n\n{_EXAMPLE}"
    _extracted_module(rows, rows[-1], source)
    # A search can return the outline or method without its file-level copy.
    rows = [u for u in rows if u.kind != "other"]
    assert any(setup.splitlines()[-1].strip() in u.body and u.symbol for u in rows)
    result = await _two_results(rows, st)
    assert "test_choice_order" not in [u.unit_id for u in result[:2]]
    assert not st.body_group


async def test_a_local_binding_in_a_sibling_function_leaves_the_call_intact() -> None:
    rows, st = _rows()
    source = f"import tools\n\ndef helper():\n    tools = local\n    return tools.decode('test')\n\n{_EXAMPLE}"
    _extracted_module(rows, rows[-1], source)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize(
    "reference",
    [
        "other.tools.decode",
        "other.tools.decode.more",
        "other. tools.decode",
        "other . tools . decode",
        "other . decode",
        "other::tools.decode",
    ],
)
@pytest.mark.parametrize("location", ["setup", "request"])
async def test_another_qualified_reference_blocks_the_example(
    reference: str, location: str
) -> None:
    rows, st = _rows()
    if location == "setup":
        query = _QUERY.replace("this input", f"this input alongside {reference}")
    else:
        query = _QUERY.replace("do I get for item?", f"does {reference} return?")
    result = await _two_results(rows, st, query)
    assert "test_choice_order" not in [u.unit_id for u in result[:2]]
    assert not st.body_group


@pytest.mark.parametrize(
    "reference",
    ["other. tools.decode", "other . tools.decode", "tools.decode . other", "other::tools.decode"],
)
async def test_the_entire_qualified_name_must_match(reference: str) -> None:
    rows, st = _rows()
    assert await place_related(st, rows, _QUERY.replace("tools.decode", reference), []) is rows
    assert not st.body_group


@pytest.mark.parametrize("reference", ["tools . decode", "tools. decode", "tools .decode"])
async def test_spaces_within_the_single_target_are_unambiguous(reference: str) -> None:
    rows, st = _rows()
    result = await _two_results(rows, st, _QUERY.replace("tools.decode", reference))
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize(
    "query",
    [
        "I have a document. " + _QUERY,
        _QUERY.replace("tools.decode to read", "tools.decode. I read"),
        _QUERY.replace("What value", "I need the result. What value"),
        _QUERY.replace("I use", "I have new data. I use").replace("tools.decode", "`tools.decode`"),
    ],
)
async def test_sentence_boundaries_do_not_create_qualified_names(query: str) -> None:
    rows, st = _rows()
    result = await _two_results(rows, st, query)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize(
    "write",
    [
        "tools.Reader = alternative.Reader",
        "tools.Reader.expand = alternative.expand",
        "setattr(tools, 'Reader', alternative.Reader)",
    ],
)
async def test_a_setup_change_to_the_reader_only_drops_the_supporting_method(write: str) -> None:
    rows, st = _rows()
    source = f"import tools\nimport alternative\n\ndef setup_module():\n    {write}\n\n{_EXAMPLE}"
    _extracted_module(rows, rows[-1], source)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert not st.supporting_ids


@pytest.mark.parametrize("alias", ["patch", "mock_patch"])
@pytest.mark.parametrize("target", ["decode", "Reader", "Unrelated"])
@pytest.mark.parametrize(
    "setup",
    [
        "{call}.start()",
        "def setup_module():\n    {call}.start()",
        "@pytest.fixture(autouse=True)\ndef substitute():\n    {call}.start()",
        "@{call}\ndef setup_module():\n    pass",
    ],
)
async def test_patches_in_any_test_chunk_only_disqualify_their_target(
    alias: str, target: str, setup: str
) -> None:
    rows, st = _rows()
    imported = "patch" if alias == "patch" else f"patch as {alias}"
    imports = (
        f"import tools\nimport alternative\nimport pytest\nfrom unittest.mock import {imported}"
    )
    call = f"{alias}('tools.{target}', alternative.{target})"
    _extracted_module(rows, rows[-1], f"{imports}\n\n{setup.format(call=call)}\n\n{_EXAMPLE}")
    assert any(call in u.body for u in rows)
    result = await _two_results(rows, st)
    if target == "decode":
        assert "test_choice_order" not in [u.unit_id for u in result[:2]]
        assert not st.body_group
    else:
        assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.supporting_ids == (("Reader::expand",) if target == "Unrelated" else ())


@pytest.mark.parametrize(
    "label",
    ["path", "other0 other1 other2", "assertion", "file", "which functions use", "src/example.py"],
)
async def test_input_text_cannot_name_another_result_or_ask_for_a_lookup(label: str) -> None:
    rows, st = _rows()
    query = _QUERY.replace("item: option", f"item: {label} option")
    result = await place_related(st, rows, query, [])
    assert [u.unit_id for u in result[:3]] == ["decode", "test_choice_order", "Reader::expand"]
    assert (
        st.group_question == "I use tools.decode to read this input. What value do I get for item?"
    )


@pytest.mark.parametrize("expectation", ["-5", "dict(a=-0.25)", "[-1, {'b': -2}]"])
async def test_negative_numeric_literals_can_describe_the_expected_output(expectation: str) -> None:
    rows, st = _rows(_EXAMPLE.replace("dict(a='red')", expectation))
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize("expectation", ["-value", "-True", "-(1 + 2)", "--2"])
async def test_negation_does_not_make_a_computed_expectation_literal(expectation: str) -> None:
    rows, st = _rows(_EXAMPLE.replace("dict(a='red')", expectation))
    assert await place_related(st, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    ("params", "args", "uses_reader"),
    [
        ("data, cls=Reader", "data, cls", True),
        ("data, /, *, cls=Reader", "data, reader=cls", True),
        ("data, cls=Reader", "data, Writer", False),
        ("data, cls=Reader()", "data, cls", False),
        ("data=Reader", "data, data", False),
        ("data, cls=Reader, other=Writer", "data, other", False),
    ],
)
async def test_only_a_forwarded_omitted_default_can_supply_the_component(
    params: str, args: str, uses_reader: bool
) -> None:
    rows, st = _rows()
    _extracted_module(rows, rows[0], f"def decode({params}):\n    return read({args})\n")
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.supporting_ids == (("Reader::expand",) if uses_reader else ())


@pytest.mark.parametrize("attribute", ["__defaults__", "__kwdefaults__"])
async def test_changed_defaults_cannot_supply_a_method(attribute: str) -> None:
    rows, st = _rows()
    _extracted_module(rows, rows[0], "def decode(data, cls=Reader):\n    return read(data, cls)\n")
    rows.append(_module(rows[-1], f"tools.decode.{attribute} = replacement"))
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert not st.supporting_ids


@pytest.mark.parametrize(
    ("call", "reader_only"),
    [
        ("replace('tools.decode', alternative.decode)", False),
        ("replace(target, alternative.decode)", False),
        ("patch(target, alternative.decode)", False),
        ("replace('tools.Reader', alternative.Reader)", True),
        ("patch('tools.Reader', 'decode')", True),
        ("patch(target='tools.Reader', new='decode')", True),
        ("patch.object(tools, 'Reader', 'decode')", True),
        ("patch.multiple(tools, **{'decode': alternative.decode})", False),
        ("replace.multiple(tools, **{'Reader': alternative.Reader})", True),
        ("patch.multiple(tools, **replacements)", False),
        ("patch.multiple(tools, **{key: alternative.decode})", False),
        ("patch.multiple(tools, **{**replacements})", False),
        ("patch(**replacements)", False),
        ("patch.object(tools, **replacements)", False),
        ("patch.object(*args, 'Reader')", False),
    ],
)
async def test_only_the_patch_target_identifies_the_replaced_name(
    call: str, reader_only: bool
) -> None:
    rows, st = _rows()
    source = f"""import tools
import alternative
from unittest.mock import patch

def setup_module():
    replace = patch
    target = 'tools.decode'
    key = 'decode'
    args = (tools, key)
    replacements = {{key: alternative.decode}}
    {call}.start()

{_EXAMPLE}"""
    _extracted_module(rows, rows[-1], source)
    result = await _two_results(rows, st)
    assert (result[1].unit_id == "test_choice_order") == reader_only
    assert not st.supporting_ids


@pytest.mark.parametrize("syntax", [r"=>\n[", "=' '>[", r"\x3d\x3e\x5b"])
async def test_the_matching_input_can_use_escapes_or_adjacent_literals(syntax: str) -> None:
    source = _EXAMPLE.replace("=>[", syntax)
    rows, st = _rows(source)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize("syntax", [r"=>\n[", "=' '>[", r"\x3d\x3e\x5b"])
@pytest.mark.parametrize("hidden", [False, True])
async def test_an_equivalent_literal_in_another_test_blocks_selection(
    syntax: str, hidden: bool
) -> None:
    rows, st = _rows()
    source = _EXAMPLE.replace("test_choice_order", "test_also").replace("=>[", syntax)
    other = _unit("test_also", source, 60, rows[-1].path)
    if not hidden:
        rows.append(other)
    assert await place_related(st, rows, _QUERY, [other] if hidden else []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("@pytest.mark.xfail(reason='known bug', strict=True)", ""),
        ("@pytest.mark.skip(reason='the feature is not available')\n", ""),
        ("@expectedFailure  # This assertion is known to fail", ""),
        ("pytestmark = pytest.mark.xfail(reason='known bug')\n", ""),
        ("pytestmark = [pytest.mark.xfail(reason='known bug')]\n", ""),
        ("", "test_choice_order.pytestmark = [pytest.mark.xfail(reason='known bug')]"),
        ("", "test_choice_order = pytest.mark.xfail(reason='known bug')(test_choice_order)"),
        ("", "pytest.mark.xfail(reason='known bug')(test_choice_order)"),
    ],
)
async def test_a_visible_mark_or_wrapper_disqualifies_the_assertion(
    before: str, after: str
) -> None:
    rows, st = _rows()
    source = f"import tools\nimport pytest\nfrom unittest import expectedFailure\n\n{before}\n{_EXAMPLE}\n{after}\n"
    _extracted_module(rows, rows[-1], source)
    assert any((before or after).strip() in u.body and u.kind == "other" for u in rows)
    result = await _two_results(rows, st)
    assert "test_choice_order" not in [u.unit_id for u in result[:2]]
    assert not st.body_group


async def test_a_mark_on_a_different_test_leaves_the_example_eligible() -> None:
    rows, st = _rows()
    source = f"""import tools
import pytest

@pytest.mark.xfail(reason='known bug', strict=True)
def test_another():
    assert other()

{_EXAMPLE}"""
    _extracted_module(rows, rows[-1], source)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]


@pytest.mark.parametrize(
    "call",
    [
        "patch.dict('tools.__dict__', decode=alternative.decode)",
        "patch.dict('tools.__dict__', {'decode': alternative.decode})",
        "patch.dict(in_dict='tools.__dict__', values={'decode': alternative.decode})",
        "patch.dict('tools.__dict__', clear=True)",
        "patch.dict('sys.modules', tools=alternative)",
        "replace = patch.dict\n    replace('tools.__dict__', decode=alternative.decode)",
        "patch.dict(tools.__dict__, {'decode': alternative.decode})",
    ],
)
async def test_a_namespace_patch_can_replace_the_public_function(call: str) -> None:
    rows, st = _rows()
    source = f"""import tools
import alternative
from unittest.mock import patch

def setup_module():
    {call}.start()

{_EXAMPLE}"""
    _extracted_module(rows, rows[-1], source)
    assert any(call in u.body and u.symbol.endswith("::setup_module") for u in rows)
    result = await _two_results(rows, st)
    assert "test_choice_order" not in [u.unit_id for u in result[:2]]
    assert not st.body_group


@pytest.mark.parametrize(
    ("operation", "target"),
    [
        ("patch('tools.read', replacement).start()", "read"),
        ("with patch('tools.read', return_value={'a': 'red'}): yield", "read"),
        ("patch.object(tools, 'read', replacement).start()", "read"),
        ("monkeypatch.setattr(tools, 'read', replacement)", "read"),
        ("monkeypatch.setattr('tools.read', replacement)", "read"),
        ("monkeypatch.setattr('tools.decode', 'new')", "decode"),
        ("monkeypatch.setattr('tools.other', replacement)", "other"),
        ("monkeypatch.delattr('tools.read', raising=False)", "read"),
        ("monkeypatch.delattr('tools.module', 'read')", "read"),
        ("monkeypatch.delattr('tools.read', 'other')", "other"),
        ("monkeypatch.delattr('tools.module', 'decode')", "decode"),
        ("monkeypatch.delattr('tools.module', name='decode')", "decode"),
        ("monkeypatch.delattr('tools.module', name='read')", "read"),
        ("monkeypatch.delattr('tools.read', name='other')", "other"),
        ("monkeypatch.delattr(target='tools.read', raising=False)", "read"),
        ("monkeypatch.setattr('tools.read', name='new')", "read"),
        ("monkeypatch.setattr('tools.module', 'read', value='new')", "read"),
        ("monkeypatch.delattr(tools, 'decode')", "decode"),
    ],
)
async def test_an_autouse_fixture_can_replace_the_forwarded_call(
    operation: str, target: str
) -> None:
    rows, st = _rows()
    source = f"""import tools
import pytest
from unittest.mock import patch

def replacement(*args):
    return {{'a': 'red'}}

@pytest.fixture(autouse=True)
def substitute(monkeypatch):
    {operation}

{_EXAMPLE}"""
    _extracted_module(rows, rows[-1], source)
    assert any("@pytest.fixture" in u.body and operation in u.body for u in rows)
    result = await _two_results(rows, st)
    if target == "decode":
        assert not st.body_group
    else:
        assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
        assert st.body_group == ("decode", "test_choice_order")
    assert st.supporting_ids == (("Reader::expand",) if target == "other" else ())


@pytest.mark.parametrize(
    "sibling",
    [
        "from tools import decode",
        "from alternative import decode",
        "def decode(data):\n    return data",
        "def test_other():\n    pass\n\n"
        "test_other.pytestmark = [pytest.mark.xfail(reason='known bug')]",
        "def test_other():\n    assert patch.sentinel",
        "def test_other():\n    patch.stopall()",
        "@patch.dict('os.environ', {'TEST_MODE': 'alternate'})\ndef test_other():\n    pass",
    ],
)
async def test_separate_test_bindings_and_metadata_leave_the_qualified_call_intact(
    sibling: str,
) -> None:
    rows, st = _rows()
    source = (
        f"import tools\nimport pytest\nfrom unittest.mock import patch\n\n{sibling}\n\n{_EXAMPLE}"
    )
    _extracted_module(rows, rows[-1], source)
    assert all(any(line in u.body for u in rows) for line in sibling.splitlines() if line)
    result = await _two_results(rows, st)
    assert [u.unit_id for u in result[:2]] == ["decode", "test_choice_order"]
    assert st.supporting_ids == ("Reader::expand",)


@pytest.mark.parametrize(
    "sibling",
    [
        "from tools import decode\ntools.decode = replacement  # replace the exported name",
        "from tools import decode\ndecode.__code__ = alternative.decode.__code__",
        "def test_other():\n    pass\n\n"
        "test_other = unknown\ntest_other.pytestmark = [pytest.mark.skip]",
        "unknown.pytestmark = [pytest.mark.xfail(reason='known bug')]",
        "@patch.dict('tools.__dict__', decode=alternative.decode)\n"
        "def test_other():\n    pass\n\ndef setup_module():\n    test_other()",
        "@patch.dict('tools.__dict__', decode=alternative.decode)\n"
        "def test_other():\n    pass\n\ndef setup_module():\n    module.test_other()",
        "def test_other():\n    tools.decode = alternative.decode",
        "def setup_module():\n    patch.stopall()",
        "patch.dict('tools.__dict__', decode=alternative.decode).start()",
    ],
)
async def test_unknown_or_indirect_changes_still_disqualify_the_call(sibling: str) -> None:
    rows, st = _rows()
    source = (
        f"import tools\nimport pytest\nfrom unittest.mock import patch\n\n{sibling}\n\n{_EXAMPLE}"
    )
    _extracted_module(rows, rows[-1], source)
    assert all(any(line in u.body for u in rows) for line in sibling.splitlines() if line)
    await _two_results(rows, st)
    assert not st.body_group


@pytest.mark.parametrize("case", ["unique", "second_match", "over_budget"])
async def test_many_short_assertions_must_still_have_one_match(case: str) -> None:
    rows, st = _rows()
    for i in range(12):
        syntax = r"\x3d\x3e\x5b" if case == "second_match" and i == 11 else "a["
        example = _EXAMPLE.replace("choice_order", f"case_{i}").replace("=>[", syntax)
        if case == "over_budget":
            example = example.replace("red", "x" * 1400)
        rows.append(_unit(f"test_case_{i}", example, 30 + 3 * i, "tests/test_values.py"))
    result = await _two_results(rows, st)
    assert (result[1].unit_id == "test_choice_order") == (case == "unique")


@pytest.mark.parametrize(
    ("path", "target", "example", "method"),
    [
        ("tests/conftest.py", "decode", False, False),
        ("conftest.py", "decode", False, False),
        ("tests/conftest.py", "read", True, False),
        ("tests/conftest.py", "unrelated", True, True),
        ("tests/other/conftest.py", "decode", True, True),
        ("examples/conftest.py", "decode", True, True),
    ],
)
async def test_only_fixtures_in_the_test_directory_or_its_parents_can_change_the_call(
    path: str, target: str, example: bool, method: bool
) -> None:
    rows, st = _rows()
    rows.append(_unit("replacement", "", 1, path))
    source = f"""import pytest
from unittest.mock import patch as mock_patch

def replacement(*args):
    return {{'a': 'red'}}

@pytest.fixture(autouse=True)
def substitute():
    with mock_patch('tools.{target}', replacement):
        yield
"""
    _extracted_module(rows, rows[-1], source)
    assert any(u.path == path and "@pytest.fixture" in u.body for u in rows)
    result = await _two_results(rows, st)
    assert (result[1].unit_id == "test_choice_order") == example
    assert bool(st.body_group) == example
    assert bool(st.supporting_ids) == method


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("same_syntax", [True, False])
@pytest.mark.parametrize("params", ["", "fixture"])
async def test_another_direct_assertion_can_compete_inside_a_longer_test(
    first: bool, same_syntax: bool, params: str
) -> None:
    rows, st = _rows()
    syntax = "=>[" if same_syntax else "|=["
    statements = [
        f"assert tools.decode('a: option {syntax}red, blue]') == dict(a='blue')",
        "assert True",
    ]
    if not first:
        statements.reverse()
    source = f"""import tools

def test_another({params}):
    {statements[0]}
    {statements[1]}

{_EXAMPLE}"""
    _extracted_module(rows, rows[-1], source)
    assert any(u.symbol.endswith("::test_another") and u.body.count("assert") == 2 for u in rows)
    result = await _two_results(rows, st)
    assert (result[1].unit_id == "test_choice_order") != same_syntax
    assert bool(st.body_group) != same_syntax

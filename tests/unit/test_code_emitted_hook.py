"""A generated method can show how a named hook changes the result."""

from __future__ import annotations

import pytest

from server.code.app.search.emitted_hook import select_emitted_hook
from server.code.app.search.related_methods import place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.units import CodeUnit, budget_units

_QUERY = (
    "I use orbit.record() with a default name. In __orbit_after_load__ I change the name. "
    "What does the next read return?"
)
_PATH = "src/orbit/build.py"
_PUBLIC = 'def record():\n    """Calls __orbit_after_load__ after loading."""\n'
_HEAD = "def render(enabled):\n    parts = []\n"
_CALL = '    if enabled:\n        parts.append("self.__orbit_after_load__()")\n'
_RETURN = (
    '    sep = "\\n    "\n'
    "    return f\"def load(self):\\n    {sep.join(parts) if parts else 'pass'}\", {}\n"
)
_SOURCE = _HEAD + _CALL + _RETURN


def _unit(name: str, body: str, start: int, path: str = _PATH) -> CodeUnit:
    return CodeUnit(
        unit_id=f"{path}:{start}",
        kind="function",
        path=path,
        symbol=f"{module_scope(path)}::{name}",
        body=body,
        start_line=start,
        end_line=start + body.count("\n") - 1,
        via="both",
        lexical_rank=3,
        vector_rank=7,
    )


def _part(body: str, start: int) -> CodeUnit:
    unit = _unit("render", body, start)
    unit.body = continuation_prefix("#") + _HEAD.splitlines()[0] + "\n" + body
    return unit


def test_the_selected_chunk_contains_the_literal_call() -> None:
    public = _unit("record", _PUBLIC, 1)
    head = _unit("render", _HEAD, 20)
    call = _part(_CALL, 22)
    tail = _part(_RETURN, 24)
    ranked, duplicates = [public, call], [tail, head]
    before = [u.model_copy(deep=True) for u in ranked + duplicates]
    assert select_emitted_hook(ranked, _QUERY, duplicates) == (1, 0)
    assert ranked + duplicates == before
    assert select_emitted_hook([public, head], _QUERY, [tail, call]) is None
    assert select_emitted_hook([public, tail], _QUERY, [call, head]) is None
    assert select_emitted_hook(ranked, _QUERY, [tail]) is None


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("orbit.record", "other.record"),
        _QUERY.replace("orbit.record", "orbit.read"),
        _QUERY.replace("In __orbit_after_load__", "In my hook"),
        _QUERY + " What does __orbit_before_load__ do?",
        _QUERY + " Which files define it?",
        _QUERY + " Who calls __orbit_after_load__?",
        _QUERY + " When is orbit.record() called?",
        _QUERY + " When is orbit.record(name=other()) called?",
        _QUERY + " How is `orbit.record(name=other(read()))` used?",
        _QUERY + " When is it called?",
        _QUERY + " When is the hook invoked?",
        _QUERY + " Show me an example.",
        _QUERY + " What tests cover this?",
    ],
)
def test_only_a_behavior_question_about_one_named_hook_can_select(query: str) -> None:
    assert (
        select_emitted_hook([_unit("record", _PUBLIC, 1), _unit("render", _SOURCE, 20)], query, [])
        is None
    )


@pytest.mark.parametrize(
    "source",
    [
        _SOURCE.replace("parts.append", "pass  # parts.append"),
        _SOURCE.replace("self.", "# self."),
        _SOURCE.replace("parts.append", "messages.append"),
        _HEAD + _CALL * 2 + _RETURN,
        _SOURCE.replace("if enabled:", "if False:"),
        _HEAD + "    enabled = False\n" + _CALL + _RETURN,
        _HEAD + "    return 'def load(self): pass', {}\n" + _CALL + _RETURN,
        _HEAD + _CALL + "        return 'def load(self): pass', {}\n" + _RETURN,
        _HEAD + _CALL + "    parts.clear()\n" + _RETURN,
        _HEAD + _CALL + "    del parts[:]\n" + _RETURN,
        _HEAD + _CALL + "        parts.pop()\n" + _RETURN,
        _HEAD + _CALL + "        parts[0] = 'pass'\n" + _RETURN,
        _HEAD + _CALL + "    alias = parts\n    alias.clear()\n" + _RETURN,
        _SOURCE.replace("parts = []", "scratch = parts = []").replace(
            "    sep =", "    scratch.clear()\n    sep ="
        ),
        _SOURCE.replace("parts = []", "scratch = []\n    parts = scratch").replace(
            "    sep =", "    scratch.clear()\n    sep ="
        ),
        _SOURCE.replace(
            "parts = []", "scratch = []\n    parts = scratch if enabled else []"
        ).replace("    sep =", "    scratch.clear()\n    sep ="),
        _HEAD + _CALL + "    def reset():\n        parts.clear()\n    reset()\n" + _RETURN,
        _HEAD + _CALL + "    reset = lambda: parts.clear()\n    reset()\n" + _RETURN,
        _SOURCE.replace("if parts else", "if False else"),
        _SOURCE.replace("else 'pass'}", "else 'pass'!r}"),
        _SOURCE.replace("else 'pass'}", "else 'pass':.0}"),
        _SOURCE.replace(r"load(self):\n    ", "load(self): pass  # example():"),
        _SOURCE.replace(r"load(self):\n    ", "load(self): return 'example():").replace(
            "else 'pass'}", "else 'pass'}'"
        ),
        _SOURCE.replace("self.", 'self." "').replace('()")', '()")  # self.__orbit_after_load__()'),
        _SOURCE.replace("def load(self):", "Example"),
        _SOURCE.replace(r"load(self):\n    ", "load(self): "),
        _SOURCE.replace("parts = []", "parts = ['self.prepare()']").replace(
            r'sep = "\n    "', r'sep = "\n  "'
        ),
        _SOURCE.replace("sep.join(parts)", "sep.join(messages)"),
        _SOURCE.replace("sep.join(parts)", "formatter.join(parts)"),
        _SOURCE.replace(r'sep = "\n    "', "sep = factory()"),
        _SOURCE.replace("parts = []", "parts = ['self.prepare()']").replace(
            r'sep = "\n    "', r'sep = "\n    # "'
        ),
        _SOURCE.replace("    return f", "    sep = '  # '\n    return f"),
        _SOURCE.replace("    sep =", "    parts = []\n    sep ="),
        _SOURCE.replace("if enabled:", "def nested():"),
    ],
)
def test_the_generator_must_return_the_code_it_assembles(source: str) -> None:
    assert (
        select_emitted_hook([_unit("record", _PUBLIC, 1), _unit("render", source, 20)], _QUERY, [])
        is None
    )


@pytest.mark.parametrize("separator", [r"'\n    '", r"'\r\n    '"])
def test_a_literal_separator_can_assemble_the_method_body(separator: str) -> None:
    source = _SOURCE.replace("sep.join(parts)", f"{separator}.join(parts)")
    public = _unit("record", _PUBLIC, 1)
    assert select_emitted_hook([public, _unit("render", source, 20)], _QUERY, []) == (1, 0)


def test_a_trailing_comment_can_hide_the_hook_on_the_same_line() -> None:
    public = _unit("record", _PUBLIC, 1)
    source = _SOURCE.replace("parts = []", "parts = ['self.prepare()  # setup']")
    assert select_emitted_hook([public, _unit("render", source, 20)], _QUERY, []) == (1, 0)
    same_line = source.replace("sep.join(parts)", "'; '.join(parts)")
    assert select_emitted_hook([public, _unit("render", same_line, 20)], _QUERY, []) is None


def test_another_generator_in_the_package_makes_the_call_ambiguous() -> None:
    public = _unit("record", _PUBLIC, 1)
    generator = _unit("render", _SOURCE, 20)
    other = _unit("render", _SOURCE, 50, "src/orbit/other.py")
    assert select_emitted_hook([public, generator], _QUERY, []) == (1, 0)
    assert select_emitted_hook([public, generator, other], _QUERY, []) is None
    assert select_emitted_hook([public, generator], _QUERY, [other]) is None
    assert select_emitted_hook([public, generator], _QUERY, [generator]) is None


def test_a_builder_can_fill_in_an_earlier_line_and_append_more_code() -> None:
    head = "def render(enabled, setup, name, args):\n    parts = ['pass'] if setup else []\n"
    tail = (
        "    parts.append('return self')\n"
        "    if setup and args:\n"
        "        parts[0] = 'self.prepare()'\n"
    )
    source = head + _CALL + tail + _RETURN.replace("load(self)", "{name}(self, {args})")
    public = _unit("record", _PUBLIC, 1)
    assert select_emitted_hook([public, _unit("render", source, 20)], _QUERY, []) == (1, 0)


@pytest.mark.parametrize(
    "path",
    [
        "tests/orbit/build.py",
        "examples/orbit/build.py",
        "src/orbit/test_build.py",
        "src/orbit/examples.py",
    ],
)
def test_test_and_example_files_cannot_supply_evidence(path: str) -> None:
    assert (
        select_emitted_hook(
            [_unit("record", _PUBLIC, 1, path), _unit("render", _SOURCE, 20, path)], _QUERY, []
        )
        is None
    )


def test_the_front_page_connects_the_hook_to_the_generator_file() -> None:
    entry = _unit("record", "def record():\n    return factory()\n", 1, "src/orbit/api.py")
    public = _unit("orbit", _PUBLIC.replace("record", "orbit"), 1)
    generator = _unit("render", _SOURCE, 20)
    assert select_emitted_hook([entry, public, generator], _QUERY, []) == (2, 1)
    assert select_emitted_hook([entry, generator], _QUERY, []) is None
    assert select_emitted_hook(
        [entry, public, generator],
        _QUERY.replace("orbit.record()", "orbit.define() and orbit.record()"),
        [],
    ) == (2, 1)
    unrelated = _unit("unrelated", _PUBLIC.replace("record", "unrelated"), 1)
    assert select_emitted_hook([entry, unrelated, generator], _QUERY, []) is None
    comment = _unit("orbit", "def orbit():\n    pass  # __orbit_after_load__\n", 1)
    assert select_emitted_hook([entry, comment, generator], _QUERY, []) is None


@pytest.mark.parametrize("pinned", [False, True])
async def test_the_generator_cannot_push_its_documentation_off_the_page(pinned: bool) -> None:
    entry = _unit("record", "def record():\n    return factory()\n", 1, "src/orbit/api.py")
    public = _unit("orbit", _PUBLIC.replace("record", "orbit"), 1)
    generator = _unit("render", _SOURCE, 20)
    others = [_unit(f"read{i}", f"def read{i}():\n    pass\n", 50 + i * 3) for i in range(3)]
    hook = _unit("__orbit_after_load__", "def __orbit_after_load__():\n    pass\n", 80)
    ranked = [entry, *others, public, generator]
    expected = [entry, public, generator, *others]
    if pinned:
        ranked = [entry, *others[:2], public, hook, generator]
        expected = [entry, public, generator, others[0], hook, others[1]]
    state = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    assert await place_related(state, ranked, _QUERY, []) == expected
    assert state.body_group == (generator.unit_id,)
    assert state.supporting_ids == (public.unit_id,)


async def test_a_long_generator_card_cannot_hide_the_public_description() -> None:
    entry = _unit("record", "def record():\n    return factory()\n", 1, "src/orbit/api.py")
    public = _unit("orbit", _PUBLIC.replace("record", "orbit"), 1)
    generator = _unit("render", _SOURCE, 20)
    generator.description = "How to generate an entire class. " * 20
    others = [_unit(f"read{i}", f"def read{i}():\n    pass\n", 50 + i * 3) for i in range(3)]
    state = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    retained = [entry, *others[:2], public, others[2], generator]
    assert select_emitted_hook(retained, _QUERY, []) == (5, 3)
    assert select_emitted_hook([entry, *others[:2], generator, public], _QUERY, []) == (3, 4)
    _, cap = budget_units(retained[:4], 0, bodies="none")
    order = await place_related(state, retained, _QUERY, [])
    assert public.unit_id in {u.unit_id for u in budget_units(order[:5], cap)[0]}
    assert state.body_group == (generator.unit_id,)


def test_a_topical_match_cannot_replace_source_or_ranking_evidence() -> None:
    public = _unit("record", _PUBLIC, 1)
    generator = _unit("render", _SOURCE, 20)
    for change in (
        {"elided": True},
        {"namespace": "elsewhere"},
        {"vector_rank": 0},
        {"via": "vector"},
    ):
        assert (
            select_emitted_hook([public, generator.model_copy(update=change)], _QUERY, []) is None
        )
    moved = _unit("render", _SOURCE, 20, "src/elsewhere/build.py")
    assert select_emitted_hook([public, moved], _QUERY, []) is None


def test_a_generated_api_can_identify_a_handwritten_builder() -> None:
    entry = _unit("record", "def record():\n    return factory()\n", 1, "src/orbit/api_gen.py")
    public = _unit("orbit", _PUBLIC.replace("record", "orbit"), 1)
    builder = _unit("render", _SOURCE, 20)
    assert select_emitted_hook([entry, public, builder], _QUERY, []) == (2, 1)
    generated = [_unit("record", _PUBLIC, 1, entry.path), _unit("render", _SOURCE, 20, entry.path)]
    assert select_emitted_hook(generated, _QUERY, []) is None


async def test_the_emitted_call_can_follow_a_decorated_setup_on_the_same_page() -> None:
    from server.code.app.search.function_question import group_subject

    lead = _unit("record", _PUBLIC, 1)
    other = _unit("other", "def other():\n    pass\n", 14)
    head = _unit("render", _HEAD, 20)
    call = _part(_CALL, 22)
    tail = _part(_RETURN, 24)
    state = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    query = _QUERY.replace("orbit.record()", "@orbit.define() and orbit.record()")
    result = await place_related(state, [lead, other, call], query, [head, tail])
    assert result == [lead, call, other]
    assert state.body_group == (call.unit_id,)
    assert state.supporting_ids == (lead.unit_id,)
    ids = state.body_group + state.supporting_ids
    assert group_subject(query, result, ids)
    assert not group_subject(query + " Where is the call?", result, ids)

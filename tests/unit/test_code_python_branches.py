"""Keep a named Python call with the branch that decides its result."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

_OPTION = "I call Packet.encode(options={'format': 'text'}). What result do I get?"
_HOOK = "I registered a @before_write hook. When I call Packet.verify, will the hook run?"
_ERROR = "With codecs.Packet and PacketError('bad'), what are notes and partial on the outer PacketError?"


def _unit(
    name: str, source: str, start: int, *, module: str = "codecs", outline: bool = False
) -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        path=f"src/lib/{module}.py",
        symbol=f"src.lib.{module}::{name}",
        kind="class_skeleton" if outline else "function",
        start_line=start,
        end_line=start + (30 if outline else source.count("\n") - 1),
        body=source,
        via="both",
    )


def _state(*definitions: CodeUnit) -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={"named_definitions": len(definitions)},
        model="m",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
        definition_rows=[
            dict(chunk_id=u.unit_id, symbol_ids=[u.symbol], kind=u.kind) for u in definitions
        ],
    )


def _rows(query: str) -> tuple[list[CodeUnit], _SearchState]:
    if query == _OPTION:
        caller = _unit(
            "Packet::encode",
            "    def encode(self, options):\n        return _render(self.parts, options)\n",
            10,
        )
        lead = _unit("test_encoding", "def test_encoding(): pass\n", 1, module="test_packets")
        dispatch = _unit(
            "_render",
            "def _render(parts, options):\n    for key, value in options.items():\n"
            '        if key == "format":\n            return _format(parts, value)\n'
            "    return _raw(parts)\n",
            30,
        )
        branch = _unit("_format", "def _format(parts, value):\n    return value.join(parts)\n", 50)
        rows, state = [lead, caller, dispatch], _state(caller)
    elif query == _HOOK:
        hook = _unit(
            "before_write",
            "def before_write(fn):\n    return register(fn, BEFORE_WRITE)\n",
            1,
            module="events",
        )
        caller = _unit(
            "Packet::verify",
            "    def verify(self):\n        self._check(write=False)\n        return True\n",
            10,
        )
        branch = _unit(
            "Packet::_check",
            "    def _check(self, *, write=True):\n"
            "        if write and self.events[BEFORE_WRITE]:\n            self.commit()\n",
            20,
        )
        rows, state = [hook, caller], _state(caller, hook)
    else:
        caller = _unit(
            "Packet::encode",
            "    def encode(self):\n        try:\n            return self.inner.encode()\n"
            "        except PacketError as err:\n"
            "            raise PacketError(err.notes, partial=err.partial)\n",
            10,
        )
        owner = _unit("Packet", "class Packet: ...\n", 1, outline=True)
        error = _unit(
            "PacketError", "class PacketError(Exception): ...\n", 1, module="errors", outline=True
        )
        branch = _unit(
            "PacketError::__init__",
            "    def __init__(self, text, partial=None):\n"
            "        self.notes = [text] if isinstance(text, str) else text\n"
            "        self.partial = partial\n",
            3,
            module="errors",
        )
        rows, state = [caller, error, owner], _state(owner, error)
    rows.extend(_unit(f"side{i}", f"def side{i}(): pass\n", 100 + i) for i in range(4))
    rows.append(branch)
    for i, row in enumerate(rows):
        row.score = 1 / (i + 1)
        row.vector_rank = i + 1
    return rows, state


@pytest.mark.parametrize(
    "query,group",
    [
        (_OPTION, ("Packet::encode", "_render", "_format")),
        (_HOOK, ("Packet::verify", "Packet::_check")),
        (_ERROR, ("Packet::encode", "PacketError::__init__")),
    ],
)
async def test_only_the_helper_moves_and_its_source_keeps_its_ranks(
    query: str, group: tuple[str, ...]
) -> None:
    rows, st = _rows(query)
    original = [u.model_copy() for u in rows]
    result = await place_related(st, rows, query, [])
    fixed = 2 if query == _HOOK else 3
    assert [u.unit_id for u in result] == [
        u.unit_id for u in [*rows[:fixed], rows[-1], *rows[fixed:-1]]
    ]
    assert st.body_group == group
    assert [u.score for u in result] == [u.score for u in original]
    assert all(
        u == original[u.vector_rank - 1].model_copy(update={"score": u.score}) for u in result
    )
    assert rows == original


@pytest.mark.parametrize("query", [_OPTION, _HOOK, _ERROR])
async def test_duplicate_helpers_and_ambiguous_names_keep_the_order(query: str) -> None:
    rows, st = _rows(query)
    other = rows[-1].model_copy(update={"unit_id": "another"})
    assert await place_related(st, rows, query, [other]) is rows
    other.symbol += "#2"
    assert await place_related(st, rows, query, [other]) is rows
    st.definition_rows[0]["symbol_ids"].append("ambiguous")
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("query", "index", "before", "after"),
    [
        (_OPTION, 2, '"format"', '"size"'),
        (_OPTION, 2, "if key ==", "if value =="),
        (_OPTION, 2, "options.items()", "defaults.items()"),
        (_OPTION, 2, "in options.items():", "in options.items():\n        key = value"),
        (_OPTION, 1, "_render(self.parts, options)", "_render(self.parts, {})"),
        (_OPTION, 1, "_render(self.parts, options)", "_render(options, self.parts)"),
        (_OPTION, 2, "_format(parts, value)", "_format(parts, _extra(value))"),
        (_OPTION, 2, "parts, options", "parts, options, _format=None"),
        (_OPTION, 1, "_render", "self._render"),
        (_HOOK, -1, "BEFORE_WRITE", "AFTER_WRITE"),
        (_HOOK, -1, "if write", "if enabled"),
        (_HOOK, 1, "write=False", "write=self.write"),
        (_HOOK, 1, "self._check(", "other._check("),
        (_ERROR, 0, "raise PacketError", "raise OtherError"),
        (_ERROR, 0, "except PacketError", "except OtherError"),
        (_ERROR, 0, "self):", "self, PacketError):"),
        (_ERROR, 0, "err.notes", "(err := self).notes"),
        (_ERROR, -1, "self.", "other."),
    ],
)
async def test_the_selected_branch_must_connect_the_named_sources(
    query: str, index: int, before: str, after: str
) -> None:
    rows, st = _rows(query)
    assert before in rows[index].body
    rows[index].body = rows[index].body.replace(before, after)
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("query", [_HOOK, _ERROR])
async def test_either_named_definition_can_come_first(query: str) -> None:
    rows, st = _rows(query)
    i = 0 if query == _HOOK else 1
    rows[i], rows[i + 1] = rows[i + 1], rows[i]
    result = await place_related(st, rows, query, [])
    assert result[: i + 2] == rows[: i + 2]
    assert result[i + 2].unit_id == rows[-1].unit_id


@pytest.mark.parametrize("query", [_OPTION, _HOOK, _ERROR])
async def test_a_different_subject_or_incomplete_helper_keeps_the_ranking(query: str) -> None:
    rows, st = _rows(query)
    for other in (query.replace("Packet", "Parcel"), "Where is " + query):
        assert await place_related(st, rows, other, []) is rows
    hidden_decorator = rows[-1].model_copy(update={"body": "@replace\n" + rows[-1].body})
    decorated = [*rows[:-1], hidden_decorator]
    assert await place_related(st, decorated, query, []) is decorated
    rows[-1].elided = True
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "query",
    [
        _OPTION.replace("'format': 'text'", "'other': 'format'"),
        _OPTION.replace("'format': 'text'", "'other': {'format': 'text'}"),
        _OPTION.replace("'format': 'text'", "**options, 'format': 'text'"),
        _OPTION.replace("'format'", "'style'").replace("What result", "For 'format', what result"),
        _OPTION.replace("options=", "unknown="),
    ],
)
async def test_only_an_input_key_can_select_a_mapping_branch(query: str) -> None:
    rows, state = _rows(_OPTION)
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("change", ["value", "other", "modified", "replaced", "removed"])
async def test_the_default_handler_stays_on_page_one_without_a_key_binding(change: str) -> None:
    rows, st = _rows(_OPTION)
    rows[4] = _unit("_raw", "def _raw(parts): return parts\n", 48)
    if change == "value":
        rows[2].body = rows[2].body.replace("if key", "if value")
    elif change == "other":
        rows[1].body = rows[1].body.replace("self.parts, options", "self.parts, {}")
    elif change == "modified":
        rows[2].body = rows[2].body.replace("for key", "options.clear()\n    for key")
        rows[2].end_line += 1
    else:
        write = "options = {}" if change == "replaced" else 'del options["format"]'
        rows[1].body = rows[1].body.replace("return", f"{write}\n        return")
        rows[1].end_line += 1
    assert (await place_related(st, rows, _OPTION, []))[4] is rows[4]
    assert not st.body_group


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "unrelated",
        "reset",
        "value",
        "rebound",
        "hidden",
        "transform",
        "decorated",
        "duplicate",
        "early",
        "converted",
        "different_key",
        "fallback",
        "_clean(config)",
        "config.clear()",
        "del config['format']",
        "config.pop('format')",
        "alias = config\n        alias.clear()",
    ],
)
async def test_a_merged_input_needs_a_visible_lookup_using_the_same_key(change: str) -> None:
    rows, st = _rows(_OPTION)
    source = (
        "    def encode(self, options):\n"
        "        config = {}\n"
        "        config |= options\n"
        "        if 'format' in config:\n"
        "            config['format'] = config['format'].strip()\n"
        "        return _render(self.parts, _normalize(config))\n"
    )
    dispatcher = (
        "def _render(parts, options):\n"
        "    name = parts.key\n"
        "    value = _lookup(options, name)\n"
        "    if name == 'format':\n"
        "        return _format(parts, value)\n"
        "    return _raw(parts)\n"
    )
    lookup = "def _lookup(data, key):\n    return data[key]\n"
    query = _OPTION
    if change == "unrelated":
        source = source.replace("_normalize(config)", "_normalize({})")
    elif change == "early":
        dispatcher = dispatcher.replace(
            "name = parts.key",
            "if options.get('format') == 'text':\n        return parts.as_text()\n    name = parts.key",
        )
    elif change == "converted":
        source = source.replace("config['format'].strip()", "sorted(config['format'])")
        dispatcher = dispatcher.replace("== 'format':", "== 'format' and isinstance(value, set):")
        rows[5] = _unit("_normalize", "def _normalize(cfg): return cfg\n", 60)
        query = query.replace("'text'", "{'a', 'b'}")
    elif change == "different_key":
        source = source.replace("config = {}", "config = {'size': 'large'}")
        dispatcher = dispatcher.replace("name = parts.key", "name = 'size'")
    elif change == "reset":
        source = source.replace("return", "config = {}\n        return")
    elif change == "value":
        lookup = lookup.replace("data[key]", "data['other']")
    elif change == "rebound":
        dispatcher = dispatcher.replace("if name", "name = value\n    if name")
    elif change not in {"none", "hidden", "fallback", "transform", "decorated", "duplicate"}:
        source = source.replace("return", f"{change}\n        return")
    rows[1] = _unit("Packet::encode", source, 10)
    rows[2] = _unit("_render", dispatcher, 30)
    rows[6] = _unit("_lookup", lookup, 40)
    if change == "fallback":
        rows[4] = _unit("_raw", "def _raw(parts): return parts\n", 48)
    if change == "transform":
        rows[5] = _unit(
            "_normalize", "def _normalize(cfg):\n    cfg.pop('format', None)\n    return cfg\n", 60
        )
    elif change == "decorated":
        rows[4] = _unit(
            "_normalize",
            "@log\ndef _normalize(cfg):\n    cfg.pop('format', None)\n    return cfg\n",
            60,
        )
    elif change == "duplicate":
        rows[4] = _unit("_normalize", "def _normalize(cfg): return cfg\n", 60)
        rows[5] = _unit("_normalize#2", "def _normalize(cfg): return {}\n", 62)
    hidden = [rows[6].model_copy(update={"unit_id": "dup"})] if change == "hidden" else []
    if change in {"early", "converted"}:
        # The guarded branch can be unreachable even if no alternative was retrieved.
        assert await place_related(st, rows, query, []) is rows
        if change == "early":
            rows[4] = _unit("Parts::as_text", "def as_text(self): return str(self)\n", 50)
        else:
            rows[3] = _unit("_raw", "def _raw(parts): return parts\n", 48)
            rows[2], rows[4], rows[-1] = rows[-1], rows[2], rows[4]
    result = await place_related(st, rows, query, hidden)
    if change == "none":
        assert result[3].unit_id == "_format"
        # When the lookup is already visible, keep its higher rank.
        rows[3], rows[6] = rows[6], rows[3]
        assert await place_related(_rows(_OPTION)[1], rows, _OPTION, []) is rows
    else:
        assert result is rows
        if change == "fallback":
            assert result[4].unit_id == "_raw"
        assert not st.body_group


@pytest.mark.parametrize("rank", [4, 5, 6])
async def test_an_earlier_condition_can_consume_the_key_before_any_fallback(rank: int) -> None:
    rows, state = _rows(_OPTION)
    rows[rank - 1] = _unit("_text", "def _text(parts): return parts\n", 46)
    rows[2].body = rows[2].body.replace(
        "        if key",
        '        if key == "format" and value == "text":\n'
        "            encoded = _text(parts)\n            return encoded.decode()\n        if key",
    )
    rows[2].end_line += 3
    assert await place_related(state, rows, _OPTION, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("index", [1, 2])
async def test_a_helper_can_consume_a_key_before_a_direct_dispatch(index: int) -> None:
    rows, state = _rows(_OPTION)
    indent = "        " if index == 1 else "    "
    rows[index].body = rows[index].body.replace("\n", f"\n{indent}_clean(options)\n", 1)
    rows[index].end_line += 1
    rows[5] = _unit("_clean", "def _clean(options): options.pop('format', None)\n", 60)
    assert await place_related(state, rows, _OPTION, []) is rows


@pytest.mark.parametrize("k", [4, 5])
@pytest.mark.parametrize("nested", [True, False])
async def test_a_nested_value_test_cannot_displace_the_reachable_return(
    k: int, nested: bool
) -> None:
    rows, state = _rows(_OPTION)
    rows[k - 1] = _unit("_raw", "def _raw(parts): return parts\n", 48)
    if nested:
        rows[2].body = rows[2].body.replace(
            "return _format", 'if value == "binary":\n                return _format'
        )
        rows[2].end_line += 1
    else:
        rows[2].body = rows[2].body.replace("return _raw(parts)", "return _raw(parts).decode()")
    if k == 4:
        rows[4], rows[-1] = rows[-1], rows[4]
    for i, row in enumerate(rows):
        row.score = 1 / (i + 1)
        row.vector_rank = i + 1
    order = await _order_window(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        rows,
        query=_OPTION,
        top_k=k,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert "_raw" in [u.unit_id for u in order[:k]]
    assert not state.body_group


@pytest.mark.parametrize("item,match", [("'text'", False), ("{'a', 'b'}", True)])
async def test_a_literal_value_can_resolve_a_type_guard(item: str, match: bool) -> None:
    rows, state = _rows(_OPTION)
    rows[2].body = rows[2].body.replace('"format":', '"format" and isinstance(value, set):')
    await place_related(state, rows, _OPTION.replace("'text'", item), [])
    assert bool(state.body_group) == match


async def test_an_explicit_name_keeps_its_slot_before_the_helper() -> None:
    rows, st = _rows(_ERROR)
    query = "I also use side0. " + _ERROR
    result = await place_related(st, rows, query, [])
    assert result[:4] == rows[:4]
    assert result[4].unit_id == rows[-1].unit_id


@pytest.mark.parametrize("nested", [False, True])
async def test_a_visible_validator_can_reject_the_key_before_dispatch(nested: bool) -> None:
    rows, state = _rows(_OPTION)
    if nested:
        rows[1].body = rows[1].body.replace(
            "self.parts", "_validate(self.parts, options['format'])"
        )
    else:
        rows[1].body = rows[1].body.replace(
            "return", "_validate(self.parts, options['format'])\n        return"
        )
        rows[1].end_line += 1
    rows[4] = _unit(
        "_validate",
        "def _validate(parts, name):\n    if name == 'text': raise ValueError\n    return parts\n",
        45,
    )
    assert await place_related(state, rows, _OPTION, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("rank", [3, 4, 5, 6])
@pytest.mark.parametrize(
    "call", ["self._save()", "_save(self)", "super()._save()", "typing.cast(bool, _save(self))"]
)
async def test_another_call_can_emit_the_hook_despite_a_disabled_flag(rank: int, call: str) -> None:
    rows, state = _rows(_HOOK)
    rows[1].body = rows[1].body.replace("return True", f"return {call}")
    rows[rank - 1] = _unit(
        "Packet::_save"
        if call.startswith("self.")
        else "Base::_save"
        if call.startswith("super")
        else "_save",
        "    def _save(self):\n        self.events[BEFORE_WRITE].send(self)\n",
        45,
    )
    assert await place_related(state, rows, _HOOK, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("case", ["emitter", "raised", "stored", "alias", "callback"])
async def test_a_visible_callee_of_any_step_keeps_its_slot(case: str) -> None:
    query = _HOOK if case == "emitter" else _ERROR
    rows, state = _rows(query)
    if case == "emitter":
        rows[-1].body += "        self._save()\n"
        rows[-1].end_line += 1
        rows[4] = _unit(
            "Packet::_save", "    def _save(self): self.events[BEFORE_WRITE].send(self)\n", 43
        )
    else:
        if case == "stored":
            rows[-1].body = rows[-1].body.replace("= [text]", "= _redact([text])")
        else:
            name = "_redact(err.notes)"
            if case == "alias":
                rows[0].body = rows[0].body.replace("raise ", "clean = _redact\n            raise ")
                rows[0].end_line += 1
                name = "clean(err.notes)"
            elif case == "callback":
                name = "list(map(_redact, err.notes))"
            rows[0].body = rows[0].body.replace("err.notes", name)
        rows[4] = _unit("_redact", "def _redact(notes): return ['redacted']\n", 43)
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


async def test_hook_flag_and_caller_fit_before_a_long_registration_body() -> None:
    rows, st = _rows(_HOOK)
    rows[0].body = rows[0].body.replace("fn):", "fn):\n    #" + " registration" * 25)
    rows[0].end_line += 1
    rows[-1].body = rows[-1].body.replace("True):", "True):\n        #" + " side effect" * 60)
    rows[-1].end_line += 1
    repo = cast(Any, Mock(spec_set=[]))

    async def order(state: _SearchState, k: int) -> list[CodeUnit]:
        return await _order_window(
            repo,
            "o",
            "ns",
            state,
            rows,
            query=_HOOK,
            top_k=k,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=True,
        )

    ranked = await order(st, 5)
    assert ranked == st.result.pool
    assert st.supporting_ids == ("before_write",)
    retry = _rows(_HOOK)[1]
    retry.result.page_offset = 1
    assert await order(retry, len(rows)) == ranked
    page = ranked[:5]
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [cards[0], *page[1:3], *cards[3:]]))
    assert budget_units(page, cap)[0][2].elided
    await _serve_page(
        repo,
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_HOOK,
    )
    assert st.result.units[1:3] == page[1:3]
    assert st.result.tokens_returned <= cap
    await _serve_page(
        repo,
        "o",
        "ns",
        st,
        ranked,
        top_k=2,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_HOOK,
    )
    assert st.result.units == budget_units(page[:2], cap)[0]

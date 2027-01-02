"""Resolve a literal input against the handlers passed to a Python factory."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search.public_import import RankedSources
from server.code.app.search.python_factory_handlers import place_factory_handlers
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "In Python cart, I use `job = Plan({'bundle': [{'round': 3}, {'round': 8}]})`. "
    "I call `cart.summary.finish_order(job.apply_rules([]))`. What result does it return?"
)
_CALLBACK = (
    "I use a `Meter` called `meter`. I use `job = Plan({'bundle': {'round': 2}}, meter=meter)`. "
    "When I call `job.apply_rules([])`, what values does it return?"
)
_REGISTRATION = "Plan = build(handlers={'bundle': ops.bundle, 'round': ops.round_off})"


def _unit(module: str, name: str, body: str, line: int, kind: str = "function") -> CodeUnit:
    return CodeUnit(
        unit_id=name or f"{module}:{line}",
        path=f"cart/{module}.py",
        symbol=f"cart.{module}::{name}" if name else "",
        start_line=line,
        end_line=line + len(body.splitlines()) - 1,
        kind=kind,
        body=body + "\n",
        via="vector",
    )


def _case(*, callback: bool = False) -> tuple[_SearchState, list[CodeUnit]]:
    action = _unit("api", "Job::apply_rules", "    def apply_rules(self, data): ...", 10)
    bundle = _unit("ops", "bundle", "def bundle(job, parts): return _fold(parts)", 6)
    rows = [
        _unit("summary", "finish_order", "def finish_order(results): return list(results)", 1),
        bundle,
        action,
        _unit("plans", "build", "def build(handlers): return Runner(handlers)", 5),
        _unit("plans", "guess", "def guess(): return None", 8),
        _unit("ops", "round_off", "def round_off(job, value): return int(value)", 9),
        _unit("plans", "", _REGISTRATION, 11, "other"),
        _unit("ops", "_fold", "def _fold(parts): return sum(parts)", 3),
        _unit("plans", "", "from cart import ops", 1, "other"),
    ]
    if callback:
        bundle.body = "def bundle(job, parts): return job.process(parts)\n"
        rows[5].body = "def round_off(job, value): return job.meter.add_fee(value)\n"
        rows[0] = action
        rows[1] = _unit(
            "fees",
            "Meter",
            "class Meter:\n    def add_fee(self, n):\n    # … body elided …",
            1,
            "class_skeleton",
        )
        rows[2] = _unit("fees", "record", "def record(): pass", 12)
        rows[3] = _unit(
            "plans",
            "build",
            "def build(handlers):\n"
            "    def plan(data, meter): return Job(data, meter, handlers=handlers)\n"
            "    return plan",
            5,
        )
        rows[7] = _unit("fees", "Meter::add_fee", "    def add_fee(self, n): return n + 1", 2)
        rows.append(bundle)
    for i, row in enumerate(rows, 1):
        row.score = 1 / i
        row.vector_rank = i
        if i <= 3 or row is bundle or row.unit_id == "plans:11":
            row.via = "both"
    state = _state()
    state.definition_rows = [
        {
            "chunk_id": row.unit_id,
            "symbol_ids": [row.symbol],
            "kind": row.kind,
            "scope": row.symbol,
            "path": row.path,
        }
        for row in rows[int(callback) : 2]
    ]
    state.work["named_definitions"] = len(state.definition_rows)
    return state, rows


@pytest.mark.parametrize("callback", [True, False])
async def test_resolved_calls_stay_ahead_of_registered_handlers_and_their_helpers(
    callback: bool,
) -> None:
    state, rows = _case(callback=callback)
    saved = [u.model_copy() for u in rows]
    query = _CALLBACK if callback else _QUERY
    expected = (
        ["Job::apply_rules", "Meter", "bundle", "round_off", "Meter::add_fee"]
        if callback
        else ["finish_order", "bundle", "Job::apply_rules", "round_off", "_fold"]
    )
    order = await _order(state, rows, query)
    assert [u.unit_id for u in order[:5]] == expected
    assert rows == saved
    assert [u.score for u in order] == [u.score for u in rows]
    assert state.result.pool == order
    assert state.body_group == tuple(expected)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        order,
        top_k=5,
        token_budget=2400,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    assert [u.unit_id for u in state.result.units if u.body and not u.elided] == expected
    small, short_rows = _case(callback=callback)
    assert await _order(small, short_rows, query, k=2) == order


@pytest.mark.parametrize("callback", [True, False])
async def test_a_cursor_retry_rebuilds_the_same_order_after_whitespace_changes(
    callback: bool,
) -> None:
    query = _CALLBACK if callback else _QUERY
    state, rows = _case(callback=callback)
    original = await _order(state, rows, query)
    retry, other = _case(callback=callback)
    rebuilt = await _order(retry, other, "\t" + query.replace(" ", "  ") + "\n")
    assert state.body_group and retry.body_group == state.body_group
    assert retry.result.pool == state.result.pool
    assert original[:5] + rebuilt[5:] == original


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("cart.summary", "other.summary"),
        _QUERY.replace("cart.summary.finish_order(job.apply_rules([]))", "job.apply_rules([])"),
        _QUERY.replace("job.apply_rules", "another.apply_rules"),
        _QUERY.replace("I call", "I set `job = Other()`. I call"),
        _QUERY.replace("3}", "3, **options}"),
        _QUERY.replace("3}", "3, 'round': 2}"),
        _QUERY.replace("3}", "limit}"),
        _QUERY.replace("'bundle'", "'metadata'"),
        _QUERY.replace("What result does it return?", "Which tests call it?"),
        _QUERY.replace("What result does it return?", "Where is the function defined?"),
        _QUERY.replace("What result does it return?", "What does `guess()` return?"),
    ],
)
async def test_the_question_must_apply_the_literal_input_to_the_named_call(query: str) -> None:
    state, rows = _case()
    assert await place_factory_handlers(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "other",
    [
        _unit("plans", "", _REGISTRATION, 13, "other"),
        _unit("plans", "", "ops = other", 2, "other"),
        _unit("plans", "ops", "def ops(): return None", 2),
        _unit("plans", "ops", "class ops: pass", 2, "class_skeleton"),
        _unit("__init__", "", "from . import alternate as ops", 1, "other"),
        _unit("__init__", "imports", "from . import alternate as ops", 1, "file_header"),
        _unit("__init__", "", "ops = replacement", 1, "other"),
        _unit("__init__", "ops", "def ops(): return None", 2),
        _unit("__init__", "ops", "class ops: pass", 2, "class_skeleton"),
        _unit("__init__", "", "from . import ops\nops.round_off = custom_round", 1, "other"),
        _unit("__init__", "", "actions.round_off = custom_round", 3, "other"),
        _unit("plans", "", "actions.round_off = custom_round", 3, "other"),
        _unit("ops/__init__", "", "from .alternate import bundle", 1, "other"),
        _unit("plans", "", "from other import Plan", 13, "other"),
        _unit("plans", "", "from other import *", 2, "other"),
        _unit("plans", "", "ops.round_off = replacement", 2, "other"),
        _unit("ops", "", "round_off = replacement", 20, "other"),
        _unit("ops", "round_off#2", "def round_off(job, x): return 0", 20),
        _unit("other", "Plan", "class Plan: pass", 1, "class_skeleton"),
    ],
)
async def test_conflicting_definitions_including_hidden_hits_block_placement(
    other: CodeUnit,
) -> None:
    state, rows = _case()
    assert await place_factory_handlers(state, rows, _QUERY, [other]) is rows
    assert not state.body_group
    rows.append(other)
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    ("index", "source"),
    [
        (8, "from other import ops"),
        (8, "if ok: from cart import ops"),
        (8, "from cart import ops as old"),
        (6, _REGISTRATION.replace("ops.round_off", "lookup()")),
        (6, _REGISTRATION.replace("handlers=", "defaults=")),
        (6, _REGISTRATION.replace("handlers=", "metadata=")),
        (6, _REGISTRATION.replace("handlers=", "version=2, metadata=")),
        (
            6,
            _REGISTRATION.replace(
                "handlers=", "{'round': alt.round_off, 'bundle': alt.bundle}, defaults="
            ),
        ),
        (6, _REGISTRATION.replace("handlers=", "*options, defaults=")),
        (6, _REGISTRATION.replace("handlers=", "handlers=other, defaults=")),
        (6, _REGISTRATION.replace("handlers=", "handlers=config.rules, defaults=")),
        (6, _REGISTRATION.replace("handlers=", "handlers=dict(round=other), defaults=")),
        (6, _REGISTRATION.replace("handlers=", "handlers=other(), defaults=")),
        (6, _REGISTRATION.replace("handlers=", "handlers={k: v for k, v in options}, defaults=")),
        (6, _REGISTRATION.replace("ops.round_off", "ops.round_off, **other")),
        (6, _REGISTRATION.replace("ops.round_off", "ops.round_off, 'round': ops.bundle")),
        (6, _REGISTRATION.replace("ops.round_off", "ops.missing")),
        (6, _REGISTRATION.replace("Plan =", "Other =")),
        (6, _REGISTRATION[:-1]),
        (5, "def another(job, value): return value"),
    ],
)
async def test_a_plain_import_and_one_complete_handler_map_are_required(
    index: int, source: str
) -> None:
    state, rows = _case()
    rows[index].body = source + "\n"
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize("export", ["", "from . import ops", "from cart import ops as ops"])
async def test_package_aliases_and_relative_imports_bind_the_same_handlers(export: str) -> None:
    state, rows = _case()
    if export:
        rows.append(_unit("__init__", "", export, 1, "other"))
    rows[6].body = _REGISTRATION.replace("ops.", "actions.") + "\n"
    rows[8].body = "from . import ops as actions\n"
    for row in rows:
        row.path = "src/" + row.path
        if row.symbol:
            row.symbol = "src." + row.symbol
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]


async def test_only_a_direct_call_on_the_supplied_option_adds_a_method() -> None:
    state, rows = _case(callback=True)
    rows[5].body = "def round_off(job, value): job.meter = other; return job.meter.add_fee(value)\n"
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


async def test_a_closure_or_shadowed_binding_is_not_a_direct_helper() -> None:
    state, rows = _case()
    rows[1].body = "def bundle(job, parts): return lambda: _fold(parts)\n"
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert order[3].unit_id == "round_off"
    assert "_fold" not in state.body_group


async def test_a_short_deadline_or_partial_search_keeps_the_order() -> None:
    state, rows = _case()
    state.result.budget = Budget(ms=0)
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows
    state.result.budget = None
    state.result.legs_timed_out = ["vector"]
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows
    state.result.legs_timed_out = []
    rows[5].namespace = "another"
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("handlers", "{'bundle': custom_bundle, 'round': custom_round}"),
        ("item_callbacks", "custom"),
        ("validators", "None"),
    ],
)
async def test_a_constructor_can_override_the_registered_map(key: str, value: str) -> None:
    state, rows = _case()
    rows[3].body = f"def build({key}): return partial(Job, {key}={key})\n"
    rows[6].body = rows[6].body.replace("handlers=", key + "=")
    query = _QUERY.replace("]})", f"]}}, {key}={value})")
    assert await _order(state, rows, query) == await _order(_case()[0], rows, query, plain=False)
    assert not state.body_group


async def test_an_inherited_constructor_can_replace_the_callback() -> None:
    state, rows = _case(callback=True)
    rows[1].body = rows[1].body.replace("class Meter:", "class Meter(Base):")
    rows.append(_unit("fees", "Base::__init__", "    def __init__(self): self.add_fee = abs", 19))
    order = await _order(state, rows, _CALLBACK)
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize("replaces", [False, True])
async def test_a_comment_above_the_initializer_keeps_its_method_writes_visible(
    replaces: bool,
) -> None:
    state, rows = _case(callback=True)
    rows[1].body = (
        "class Meter:\n    def __init__(self):\n    # … body elided …\n"
        "    def add_fee(self, n):\n    # … body elided …\n"
    )
    rows[1].end_line = 5
    rows[7].start_line = rows[7].end_line = 5
    write = "self.add_fee = other" if replaces else "self.total = 0"
    init = _unit("fees", "Meter::__init__", f"    def __init__(self): {write}", 2)
    init.body = "# extra field\n" + init.body
    rows.append(init)
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is not replaces
    assert init.body.startswith("# extra field")


@pytest.mark.parametrize(
    ("requested", "registered"),
    [
        ("round fee", "round fee"),
        ("round  fee", "round fee"),
        ("round fee", "round  fee"),
        ("round\tfee", "round\tfee"),
    ],
)
async def test_whitespace_in_input_or_registration_keys_keeps_the_cursor_order(
    requested: str,
    registered: str,
) -> None:
    state, rows = _case()
    query = _QUERY.replace("'round'", repr(requested))
    rows[6].body = _REGISTRATION.replace("'round'", repr(registered)) + "\n"
    assert await place_factory_handlers(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("budget", [295, 296])
async def test_a_costlier_handler_cannot_hide_a_later_direct_source(budget: int) -> None:
    state, rows = _case()
    rows[2], rows[3] = rows[3], rows[2]
    for rank, row in enumerate(rows, 1):
        row.score = 1 / rank
        row.vector_rank = rank
    baseline, _ = _case()
    order = await place_factory_handlers(state, rows, _QUERY, [])
    for search, page in ((baseline, rows), (state, order)):
        await _serve_page(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            search,
            page,
            top_k=4,
            token_budget=budget,
            bodies="auto",
            track_path="",
            embedder=None,
            question=_QUERY,
        )
    before = [u.unit_id for u in baseline.result.units if u.body and not u.elided]
    after = [u.unit_id for u in state.result.units if u.body and not u.elided]
    assert after == before
    if budget == 296:
        assert "Job::apply_rules" in before


@pytest.mark.parametrize(
    ("target", "write"),
    [
        ("bundle", "job.meter = replacement"),
        ("bundle", "job.meter.add_fee = other"),
        ("bundle", "setattr(job, 'meter', replacement)"),
        ("bundle", "job.__dict__['meter'] = replacement"),
        ("bundle", "vars(job)['meter'] = replacement"),
        ("Job::apply_rules", "self.meter = replacement"),
        ("Job::apply_rules", "self.meter.__setattr__('add_fee', other)"),
        ("Job::apply_rules", "del self.meter.add_fee"),
    ],
)
async def test_a_write_before_the_callback_keeps_only_the_registered_handlers(
    target: str, write: str
) -> None:
    state, rows = _case(callback=True)
    unit = next(row for row in rows if row.unit_id == target)
    if target == "Job::apply_rules":
        unit.body = "    def apply_rules(self, data): return self.handlers['bundle'](self, data)\n"
        rows[9].body = "def bundle(job, parts): return round_off(job, parts['round'])\n"
    unit.body = unit.body.replace(": ", f": {write}; ")
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group
    assert order[4].unit_id != "Meter::add_fee"


async def test_the_callback_check_includes_handlers_listed_later() -> None:
    state, rows = _case(callback=True)
    rows[9].body = "def bundle(job, parts): job.meter = replacement; return job.process(parts)\n"
    query = _CALLBACK.replace("'bundle': {'round': 2}", "'round': 2, 'bundle': 3")
    order = await place_factory_handlers(state, rows, query, [])
    assert [u.unit_id for u in order[2:4]] == ["round_off", "bundle"]
    assert "Meter::add_fee" not in state.body_group


async def test_a_handler_can_delegate_a_write_to_a_local_helper() -> None:
    state, rows = _case(callback=True)
    rows[9].body = "def bundle(job, parts): _reset(job); return job.process(parts)\n"
    rows.append(_unit("ops", "_reset", "def _reset(job): job.meter = replacement", 12))
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "_reset"]


@pytest.mark.parametrize("changes", [True, False])
async def test_the_wrapped_method_must_preserve_the_supplied_callback(changes: bool) -> None:
    state, rows = _case(callback=True)
    rows[2] = rows[0]
    rows[0] = _unit("summary", "finish_order", "def finish_order(items): return list(items)", 1)
    rows[0].via = "both"
    field = "meter" if changes else "unrelated"
    rows[2].body = f"    def apply_rules(self, data): self.{field} = other; return self.run(data)\n"
    rows.append(
        _unit(
            "api",
            "Job::run",
            "    def run(self, data): return self.handlers['round'](self, data)",
            14,
        )
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}").replace(
        "job.apply_rules([])", "cart.summary.finish_order(job.apply_rules([]))"
    )
    order = await place_factory_handlers(state, rows, query, [])
    assert order[3].unit_id == "round_off"
    assert ("Meter::add_fee" in state.body_group) is not changes


@pytest.mark.parametrize("query", [_QUERY, "I use from cart import Plan. " + _QUERY])
@pytest.mark.parametrize(
    "export",
    ["from .legacy import Plan", "from cart.plans import Other as Plan", "plans.Plan = alternate"],
)
async def test_a_package_cannot_export_an_unrelated_plan(query: str, export: str) -> None:
    state, rows = _case()
    conflict = _unit("__init__", "", export, 1, "other")
    assert await place_factory_handlers(state, rows, query, [conflict]) is rows
    rows.append(conflict)
    assert await place_factory_handlers(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "export", ["from .plans import Plan", "from cart.plans import Plan as Plan"]
)
@pytest.mark.parametrize("src", [True, False])
async def test_a_package_can_reexport_the_registered_plan(export: str, src: bool) -> None:
    state, rows = _case()
    rows.append(_unit("__init__", "", export, 1, "other"))
    if src:
        for row in rows:
            row.path = "src/" + row.path
            if row.symbol:
                row.symbol = "src." + row.symbol
    query = "I use from cart import Plan. " + _QUERY
    order = await place_factory_handlers(state, rows, query, [])
    assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("field", ["meter", "meter.add_fee", "unrelated"])
async def test_visible_writes_count_even_when_the_helper_is_not_promoted(
    method: bool, hidden: bool, field: str
) -> None:
    state, rows = _case(callback=True)
    if method:
        rows[0].body = "    def apply_rules(self, data): self.prepare(); return self.run(data)\n"
        rows[9].body = "def bundle(job, parts): return round_off(job, parts['round'])\n"
        helper = _unit("api", "Job::prepare", f"    def prepare(self): self.{field} = other", 14)
        rows.append(
            _unit(
                "api",
                "Job::run",
                "    def run(self, data): return self.handlers['bundle'](self, data)",
                16,
            )
        )
    else:
        rows[
            5
        ].body = "def round_off(job, value): set_meter(job); return job.meter.add_fee(value)\n"
        helper = _unit("ops", "set_meter", f"def set_meter(job): job.{field} = other", 12)
    if not hidden:
        rows.append(helper)
    order = await place_factory_handlers(state, rows, _CALLBACK, [helper] if hidden else [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (field == "unrelated")
    assert helper.unit_id not in state.body_group


@pytest.mark.parametrize(
    ("source", "correct"),
    [
        ("from .legacy import Meter", False),
        ("from .fees import Other as Meter", False),
        ("from .fees import Meter\nMeter.add_fee = other", False),
        ("from .fees import Meter", True),
        ("from cart.fees import Meter as Meter", True),
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
async def test_package_exports_must_match_the_supplied_owner(
    source: str, correct: bool, hidden: bool
) -> None:
    state, rows = _case(callback=True)
    package = _unit("__init__", "", source, 1, "other")
    query = "I use from cart import Meter. " + _CALLBACK
    if not hidden:
        rows.append(package)
    order = await place_factory_handlers(state, rows, query, [package] if hidden else [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is correct


@pytest.mark.parametrize("one_handler", [True, False])
async def test_a_test_outline_before_the_named_owner_does_not_hide_it(one_handler: bool) -> None:
    state, rows = _case(callback=True)
    rows.insert(
        1,
        rows[1].model_copy(
            update={
                "path": "tests/test_fees.py",
                "symbol": "tests.test_fees::Meter",
                "unit_id": "example",
            }
        ),
    )
    query = (
        _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}") if one_handler else _CALLBACK
    )
    order = await place_factory_handlers(state, rows, query, [])
    assert order[:3] == rows[:3]
    expected = ["round_off", "Meter::add_fee"] if one_handler else ["bundle", "round_off"]
    assert [u.unit_id for u in order[3:5]] == expected


async def test_a_second_entry_definition_leaves_the_callback_unresolved() -> None:
    state, rows = _case(callback=True)
    other = _unit("api", "Job::apply_rules", "    def apply_rules(self, data): return None", 19)
    order = await place_factory_handlers(state, rows, _CALLBACK, [other])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize(
    "change",
    [
        "handlers['round'] = fixed_round",
        "handlers.update(round=fixed_round)",
        "handlers |= {'round': fixed_round}",
        "del handlers['round']",
        "alias = handlers; alias['round'] = fixed_round",
        "alias = handlers; alias.clear()",
        "alias = dict(handlers); alias |= {'round': fixed_round}",
        "handlers = {'round': fixed_round}",
        "ops.round_off = fixed_round",
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
async def test_a_factory_can_replace_a_registered_handler(change: str, hidden: bool) -> None:
    state, rows = _case(callback=True)
    factory = _unit(
        "plans",
        "build",
        f"def build(handlers):\n    {change}\n    return partial(Job, handlers=handlers)",
        5,
    )
    if hidden:
        rows.pop(3)
    else:
        rows[3] = factory
    order = await place_factory_handlers(state, rows, _CALLBACK, [factory] if hidden else [])
    assert order is rows
    assert not state.body_group


@pytest.mark.parametrize("field", ["meter", "meter.add_fee", "unrelated"])
async def test_a_factory_closure_can_change_the_callback_without_changing_handlers(
    field: str,
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    def plan(data, meter):\n"
        "        job = Job(data, handlers=handlers, meter=meter)\n"
        f"        job.{field} = replacement\n"
        "        return job\n"
        "    return plan",
        5,
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (field == "unrelated")


async def test_a_larger_page_keeps_the_other_named_method_body() -> None:
    state, rows = _case()
    rows[5] = _unit(
        "ops",
        "round_off",
        "def round_off(job, value):\n"
        "    amount = int(value)\n"
        "    fee = 4  # The fee is added once for each part of the order that needs rounding.\n"
        "    return amount + fee",
        9,
    )
    rows.insert(
        5,
        _unit(
            "api",
            "ActiveJob::apply_rules",
            "    def apply_rules(self, data): return data  # Active jobs retain their original data.",
            15,
        ),
    )
    for rank, row in enumerate(rows, 1):
        row.score = 1 / rank
        row.vector_rank = rank
    baseline, _ = _case()
    order = await place_factory_handlers(state, rows, _QUERY, [])
    for search, page in ((baseline, rows), (state, order)):
        await _serve_page(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            search,
            page,
            top_k=6,
            token_budget=451,
            bodies="auto",
            track_path="",
            embedder=None,
            question=_QUERY,
        )
        visible = {u.unit_id for u in search.result.units if u.body and not u.elided}
        assert {"Job::apply_rules", "ActiveJob::apply_rules"} <= visible


@pytest.mark.parametrize(
    "change",
    [
        "copy['round'] = changed",
        "copy.update(round=changed)",
        "copy |= other",
        "alias = copy; alias.clear()",
    ],
)
async def test_a_factory_can_replace_a_handler_in_a_copy(change: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers): copy = dict(handlers); {change}; return Job(copy)",
        5,
    )
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


async def test_a_factory_can_write_to_an_unrelated_mapping() -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans", "build", "def build(handlers): options['enabled'] = True; return Job(handlers)", 5
    )
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]


async def test_a_rebound_builder_cannot_prove_the_handler_map() -> None:
    state, rows = _case()
    rows.append(_unit("plans", "", "build = other_builder", 9, "other"))
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


async def test_the_factory_may_supply_a_different_callback() -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans", "build", "def build(handlers): return Job(handlers=handlers, meter=Fixed())", 5
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize("marker", ["def build(handlers):", "def other(handlers):"])
async def test_a_factory_class_must_continue_the_same_definition(marker: str) -> None:
    state, rows = _case()
    rows[3] = _unit("plans", "build", "def build(handlers):", 5)
    part = _unit(
        "plans",
        "build",
        "    class Runner:\n        RULES = dict(handlers)\n    return Runner",
        6,
    )
    part.body = f"# … continued from {marker}\n" + part.body
    part.unit_id = "build:6"
    order = await place_factory_handlers(state, rows, _QUERY, [part])
    assert (order is not rows) is (marker == "def build(handlers):")


@pytest.mark.parametrize(
    "argument",
    [
        "table | {'round': fixed_round}",
        "{**table, 'round': fixed_round}",
        "dict(table, round=fixed_round)",
        "dict(**{**table, 'round': fixed_round})",
        "JobRules(table | {'round': fixed_round})",
    ],
)
async def test_a_merge_on_the_way_to_the_job_replaces_the_copied_handler(argument: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers): table = dict(handlers); return partial(Job, {argument})",
        5,
    )
    rows[4] = _unit("plans", "fixed_round", "def fixed_round(job, amount): return 0", 8)
    assert await place_factory_handlers(state, rows, _CALLBACK, []) is rows
    assert not state.body_group


def _class_factory(change: str) -> CodeUnit:
    return _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        def __init__(self, data, meter):\n"
        f"            {change}\n"
        "    return Runner",
        5,
    )


@pytest.mark.parametrize(
    "change",
    [
        "self.RULES['round'] = fixed_round",
        "self.RULES.update(round=fixed_round)",
        "self.RULES.__ior__({'round': fixed_round})",
        "self.RULES = other",
        "rules = self.RULES; rules['round'] = fixed_round",
        "rules = self.RULES; rules |= other",
        "self.RULES |= {'round': fixed_round}",
        "del self.RULES['round']",
    ],
)
async def test_a_returned_class_can_change_the_dispatch_table(change: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory(change)
    assert await place_factory_handlers(state, rows, _CALLBACK, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("write", [False, True])
async def test_a_helper_can_read_the_table_of_a_child_instance(write: bool) -> None:
    state, rows = _case(callback=True)
    action = "table.clear()" if write else "return table[key]"
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        def visit(self, key, child):\n"
        "            if child is None: table = self.RULES\n"
        "            else: table = child.RULES\n"
        f"            {action}\n"
        "    return Runner",
        2,
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert (order is rows) is write


@pytest.mark.parametrize(
    ("change", "retained"),
    [
        ("self.meter = Fixed()", False),
        ("meter = Fixed(); self.meter = meter", False),
        ("self.meter.add_fee = replacement", False),
        ("self.meter = other.meter", False),
        ("setattr(self, 'meter', Fixed())", False),
        ("self.meter = meter", True),
        ("self.meter = meter; other.meter = self.meter", True),
        ("other.meter = self.meter", False),
        ("self.meter = meter; copy(meter=self.meter)", True),
        ("meter = Fixed(); super().__init__(data, meter=meter)", False),
        ("super().__init__(data, meter=meter)", True),
        ("copy(meter=other.meter)", False),
        ("self.meter = meter; self.unrelated = True", True),
        ("self.unrelated = True", False),
        ("super().__init__(data, meter)", True),
        ("super().__init__(data, Fixed())", False),
        ("self.meter = meter; super().__init__(data, Fixed())", False),
    ],
)
async def test_a_returned_class_can_replace_or_forward_the_callback(
    change: str, retained: bool
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory(change)
    rows[4] = _unit("fees", "Fixed::add_fee", "    def add_fee(self, n): return 0", 24)
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is retained


@pytest.mark.parametrize(
    "header", ["@cached\ndef nearby(job):", "async def nearby(job):", "def nearby(job):"]
)
@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("changes", [True, False])
async def test_callback_neighbor_writes_are_independent_of_helper_eligibility(
    header: str,
    split: bool,
    changes: bool,
) -> None:
    state, rows = _case(callback=True)
    body = "    job.meter = replacement" if changes else "    return job.price"
    hidden = []
    if split:
        first = _unit("ops", "nearby", header, 20)
        part = _unit("ops", "nearby", body, first.end_line + 1)
        part.body = f"# … continued from {header.splitlines()[0]}\n" + part.body
        part.unit_id = "second"
        hidden.append(part)
        rows.append(first)
    else:
        rows.append(_unit("ops", "nearby", header + "\n" + body, 20))
    order = await place_factory_handlers(state, rows, _CALLBACK, hidden)
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is not changes


@pytest.mark.parametrize("change", ["", "    if enabled: return Job(table | overrides)\n"])
async def test_a_copied_table_must_reach_the_constructor_intact(change: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers):\n    table = dict(handlers)\n{change}    return partial(Job, table)",
        5,
    )
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert (order is rows) is bool(change)


@pytest.mark.parametrize("write", [True, False])
async def test_a_numbered_property_is_checked_for_callback_writes(write: bool) -> None:
    state, rows = _case(callback=True)
    body = "self.meter = other" if write else "return self.quantity"
    neighbor = _unit(
        "api",
        "Job::total#2",
        f"    @property\n    def total(self): {body}",
        14,
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [neighbor])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is not write


@pytest.mark.parametrize(
    ("params", "change", "retained"),
    [
        ("meter", "meter = Fixed()", False),
        ("meter", "if enabled: meter = Fixed()", False),
        ("meter", "for meter in extras: pass", False),
        ("meter", "meter, _ = choices", False),
        ("meter", "def meter(): pass", False),
        ("**options", "meter = Fixed()", False),
        ("**options", "pass", False),
        ("meter", "extra = Fixed()", True),
        ("*, meter", "pass", True),
    ],
)
@pytest.mark.parametrize("forward", ["meter, handlers=handlers", "handlers=handlers, meter=meter"])
async def test_forwarded_callback_must_be_an_unchanged_parameter(
    params: str,
    change: str,
    retained: bool,
    forward: str,
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    def plan(data, {params}):\n"
        f"        {change}\n"
        f"        return Job(data, {forward})\n"
        "    return plan",
        5,
    )
    rows[4] = _unit("fees", "Fixed::add_fee", "    def add_fee(self, n): return 0", 24)
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is retained


@pytest.mark.parametrize(
    "change",
    [
        "Plan.RULES['round'] = apply_fixed_rounding",
        "Plan.RULES.update(round=apply_fixed_rounding)",
        "Plan.RULES |= {'round': apply_fixed_rounding}",
        "Plan.RULES = {'round': apply_fixed_rounding}",
        "del Plan.RULES['round']",
        "if enabled: Plan.RULES['round'] = apply_fixed_rounding",
        "Plan.apply_rules = apply_fixed_rounding",
        "setattr(Plan, 'apply_rules', apply_fixed_rounding)",
        "Plan.__init__ = prepare",
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
async def test_a_module_can_change_a_published_dispatch_table(change: str, hidden: bool) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory("self.meter = meter")
    rows[4] = _unit(
        "plans", "apply_fixed_rounding", "def apply_fixed_rounding(job, n): return 0", 12
    )
    update = _unit("plans", "", change, 14, "other")
    if not hidden:
        rows.append(update)
    order = await place_factory_handlers(state, rows, _CALLBACK, [update] if hidden else [])
    assert order is rows
    assert not state.body_group


async def test_a_module_can_write_through_a_table_alias_in_another_piece() -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory("self.meter = meter")
    rows.append(_unit("plans", "", "rules = Plan.RULES", 13, "other"))
    update = _unit("plans", "", "rules['round'] = apply_fixed_rounding", 14, "other")
    assert await place_factory_handlers(state, rows, _CALLBACK, [update]) is rows


async def test_a_module_can_read_the_dispatch_table_and_write_an_unrelated_mapping() -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory("self.meter = meter")
    rows.append(_unit("plans", "", "defaults['round'] = Plan.RULES['round']", 14, "other"))
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]


@pytest.mark.parametrize(
    "change",
    [
        "job.handlers['round'] = fixed_round",
        "job.handlers.update(round=fixed_round)",
        "job.handlers |= {'round': fixed_round}",
        "del job.handlers['round']",
        "alias = job.handlers; alias['round'] = fixed_round",
        "rewrite(job.handlers)",
        "job.handlers.__setitem__('round', fixed_round)",
        "job.handlers['round'], cost = replacement",
    ],
)
async def test_the_returned_job_must_keep_its_original_dispatch_table(change: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    def plan(data, meter):\n"
        "        job = Job(data, meter, handlers=handlers)\n"
        f"        {change}\n"
        "        return job\n"
        "    return plan",
        5,
    )
    assert await place_factory_handlers(state, rows, _CALLBACK, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "arguments",
    [
        "data, Fixed(), handlers=handlers",
        "data, replacement, handlers=handlers",
        "data, handlers=handlers",
        "meter, data, handlers=handlers",
        "data, other=meter, handlers=handlers",
        "data, meter=transform(meter), handlers=handlers",
        "data, choose(meter), handlers=handlers",
        "data, None, meter, handlers=handlers",
    ],
)
async def test_only_forwarded_parameters_identify_the_callback(arguments: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    def plan(data, meter):\n"
        "        log(meter)\n"
        f"        return Job({arguments})\n"
        "    return plan",
        5,
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize(
    ("decorator", "declaration", "retained"),
    [
        ("dataclass", "meter: Meter", True),
        ("dataclass(frozen=True)", "meter: Meter = field(default=None)", True),
        ("define", "meter: Meter = field(default=None)", True),
        ("dataclass(init=False)", "meter: Meter", False),
        ("dataclass", "meter: Meter = field(init=False, default=Fixed())", False),
        ("dataclass", "meter: ClassVar[Meter] = Fixed()", False),
        ("define", "meter: Meter = field(converter=replace)", False),
        ("define", "meter: Meter = field(alias='other')", False),
        ("dataclass", "other: Meter", False),
    ],
)
async def test_generated_constructor_fields_must_accept_the_supplied_option(
    decorator: str,
    declaration: str,
    retained: bool,
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    @{decorator}\n"
        "    class Runner:\n"
        "        RULES = dict(handlers)\n"
        f"        {declaration}\n"
        "    return Runner",
        5,
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is retained


async def test_an_opaque_builder_proves_only_the_registered_handlers() -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit("plans", "build", "def build(handlers): return Runner(handlers)", 5)
    order = await place_factory_handlers(state, rows, _CALLBACK, [])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize("factory_class", [True, False])
async def test_a_transform_is_not_a_direct_copy_of_the_handler_table(factory_class: bool) -> None:
    state, rows = _case()
    if factory_class:
        factory = _class_factory("self.meter = meter")
        factory.body = factory.body.replace("dict(handlers)", "replace(handlers)")
    else:
        factory = _unit(
            "plans", "build", "def build(handlers): table = replace(handlers); return Job(table)", 5
        )
    rows[3] = factory
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "self.TABLE['round'] = fixed_round",
        "self.TABLE.update(round=fixed_round)",
        "del self.TABLE['round']",
        "table = self.TABLE; table['round'] = fixed_round",
        "self.TABLE |= {'round': fixed_round}",
        "self.TABLE = replacement",
    ],
)
async def test_the_entry_method_can_change_the_dispatch_table(callback: bool, change: str) -> None:
    state, rows = _case(callback=callback)
    if not callback:
        rows[3] = _class_factory("self.meter = meter")
    field = "handlers" if callback else "RULES"
    operation = rows[0 if callback else 2]
    operation.body = f"    def apply_rules(self, data): {change.replace('TABLE', field)}; return self.run(data)\n"
    assert await place_factory_handlers(state, rows, _CALLBACK if callback else _QUERY, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("closure", [False, True])
@pytest.mark.parametrize("change", ["if strict: return StrictJob", "if strict: yield StrictJob"])
async def test_an_early_factory_result_can_bypass_the_registered_handlers(
    closure: bool, change: str
) -> None:
    state, rows = _case(callback=True)
    body = (
        "    def plan(data, meter): return Job(data, meter, handlers=handlers)\n    return plan"
        if closure
        else "    class Runner(Job):\n        RULES = dict(handlers)\n    return Runner"
    )
    rows[3] = _unit("plans", "build", f"def build(strict, handlers):\n    {change}\n{body}", 5)
    rows[6].body = _REGISTRATION.replace("handlers=", "strict=True, handlers=") + "\n"
    assert await place_factory_handlers(state, rows, _CALLBACK, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "change", ["Runner = StrictJob", "if enabled: Runner = Other", "Runner = wrap(Runner)"]
)
async def test_the_factory_must_return_the_registered_class(change: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers):\n    class Runner:\n        RULES = dict(handlers)\n    {change}\n    return Runner",
        5,
    )
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows
    assert not state.body_group


def _decorated() -> tuple[_SearchState, list[CodeUnit], CodeUnit]:
    state, rows = _case()
    publish = _unit(
        "plans",
        "publish",
        "def publish(key):\n"
        "    def mark(cls):\n"
        "        catalogue[key] = cls\n"
        "        return cls\n"
        "    return mark",
        2,
    )
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner:\n"
        "        RULES = dict(handlers)\n"
        "    Runner = publish('order')(Runner)\n"
        "    return Runner",
        7,
    )
    rows[4] = _unit("summary", "guess", "def guess(): return None", 6)
    rows[6] = _unit("plans", "", _REGISTRATION, 12, "other")
    return state, rows, publish


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("catalogue[key] = cls", True),
        ("cls = Other", False),
        ("if enabled: return Other", False),
        ("cls.RULES['round'] = fixed", False),
        ("cls.RULES.update(round=fixed)", False),
    ],
)
async def test_a_visible_class_decorator_must_preserve_the_class_and_table(
    body: str, accepted: bool
) -> None:
    state, rows, publish = _decorated()
    publish.body = publish.body.replace("catalogue[key] = cls", body)
    rows.append(publish)
    verify = AsyncMock()
    order = await place_factory_handlers(state, rows, _QUERY, [], verify=verify)
    assert (order is not rows) is accepted
    verify.assert_not_awaited()


@pytest.mark.parametrize(
    ("old", "new", "accepted"),
    [
        ("return cls", "return cls", True),
        ("return cls", "return Other", False),
        ("from cart import ops", "from cart import special_ops as ops", False),
        (_REGISTRATION, _REGISTRATION + "\nfrom cart import special_ops as ops", False),
        (_REGISTRATION, _REGISTRATION + "\nops = special_ops", False),
        (_REGISTRATION, _REGISTRATION + "\nops.round_off = other", False),
        ("catalogue[key] = cls", "cls.RULES.clear()", False),
        ("RULES = dict(handlers)", "RULES = other", False),
        ("ops.round_off", "ops.skip", False),
        ("def publish(key):", "def publish(key): bad:", False),
        ("return mark", "return mark\npublish = other", False),
        (_REGISTRATION, _REGISTRATION + "\nPlan = StrictJob", False),
        (_REGISTRATION, _REGISTRATION + "\nPlan.RULES.clear()", False),
    ],
)
async def test_missing_decorator_uses_only_the_matching_registration_module(
    old: str,
    new: str,
    accepted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, rows, publish = _decorated()
    source = "".join(u.body for u in (rows[8], publish, rows[3], rows[6]))
    checked = []

    async def verify(
        repo: Any, org: str, ns: str, st: _SearchState, plan: RankedSources
    ) -> str | None:
        assert not plan.packages and not plan.shadows
        assert plan.modules == {"cart/plans.py"}
        checked.append(st)
        return plan.match({"cart/plans.py": source.replace(old, new)})

    monkeypatch.setattr("server.code.app.search.window._ranked_export", verify)
    order = await _order(state, rows, _QUERY)
    assert checked == [state]
    assert ("round_off" in [u.unit_id for u in order[:5]]) is accepted
    assert bool(state.body_group) is accepted


@pytest.mark.parametrize("reason", ["deadline", "pinned", "entry", "terminal"])
async def test_no_verification_when_the_group_cannot_be_used(reason: str) -> None:
    state, rows, _ = _decorated()
    if reason == "deadline":
        state.result.budget = Budget(ms=80)
    elif reason == "pinned":
        rows[4] = _unit("ops", "round", "def round(): pass", 22)
    elif reason == "entry":
        rows[2].body = "    def apply_rules(self, data): self.RULES.clear()\n"
    else:
        state.result.retrieval_risk = "high"
    verify = AsyncMock()
    assert await place_factory_handlers(state, rows, _QUERY, [], verify=verify) is rows
    assert not state.body_group and not state.result.partial
    assert not state.result.budget or not state.result.budget.cut
    verify.assert_not_awaited()


@pytest.mark.parametrize(
    ("args", "params"),
    [
        ("table, mode, limit", "handlers, mode, limit"),
        ("mode, table, limit", "mode, handlers, limit"),
        ("mode, limit, table", "mode, limit, handlers"),
    ],
)
@pytest.mark.parametrize("partial", [True, False])
async def test_a_copied_table_can_fill_each_handler_slot(
    args: str, params: str, partial: bool
) -> None:
    state, rows = _case()
    invoke = f"partial(Job, {args})" if partial else f"Job({args})"
    rows[3] = _unit(
        "plans", "build", f"def build(handlers): table = dict(handlers); return {invoke}", 5
    )
    rows.append(
        _unit(
            "api", "Job::__init__", f"    def __init__(self, {params}): self.handlers = handlers", 1
        )
    )
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]


@pytest.mark.parametrize(
    "args", ["mode, table", "table, table", "table, *extra", "table, other_handlers"]
)
async def test_a_copied_table_must_fill_the_unique_handler_slot(args: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans", "build", f"def build(handlers): table = dict(handlers); return Job({args})", 5
    )
    rows.append(
        _unit(
            "api",
            "Job::__init__",
            "    def __init__(self, handlers, mode): self.handlers = handlers",
            1,
        )
    )
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize("keyword", ["rules", "handlers"])
@pytest.mark.parametrize("mode", ["", ", mode=None"])
async def test_a_later_argument_does_not_hide_a_direct_table_copy(keyword: str, mode: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans",
        "build",
        f"def build({keyword}{mode}): table = dict({keyword}); return partial(Job, table, mode)",
        5,
    )
    rows[6].body = rows[6].body.replace("handlers=", keyword + "=")
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]


@pytest.mark.parametrize("replacement", [True, False])
async def test_a_decorator_on_the_class_must_return_the_registered_class(replacement: bool) -> None:
    state, rows, publish = _decorated()
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    @publish('order')\n"
        "    class Runner:\n"
        "        RULES = dict(handlers)\n"
        "    return Runner",
        7,
    )
    if replacement:
        publish.body = publish.body.replace("return cls", "return StrictJob")
    rows.append(publish)
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert (order is rows) is replacement


@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.parametrize("handler", ["bundle", "round_off"])
async def test_an_incomplete_neighbor_cannot_hide_a_selected_handler_write(
    handler: str, hidden: bool
) -> None:
    state, rows = _case(callback=True)
    target = next(u for u in rows if u.unit_id == handler)
    target.body = target.body.replace(": ", ": job.handlers['round'] = fixed_round; ")
    incomplete = _unit("ops", "other", "def other(job):", 20)
    if not hidden:
        rows.append(incomplete)
    order = await place_factory_handlers(state, rows, _CALLBACK, [incomplete] if hidden else [])
    assert order is rows
    assert not state.body_group


@pytest.mark.parametrize("decorator", ["unknown", "unknown.define", "publish('order')"])
async def test_an_unverified_decorator_can_replace_the_class(decorator: str) -> None:
    state, rows, _ = _decorated()
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers):\n    @{decorator}\n    class Runner:\n        RULES = dict(handlers)\n    return Runner",
        7,
    )
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    ("decorator", "binding", "accepted"),
    [
        ("define", "from attrs import define", True),
        ("define", "from cart import define", False),
        ("attrs.define", "import attrs", True),
        ("attrs.define", "import special as attrs", False),
        ("dataclass", "from dataclasses import dataclass", True),
        ("dataclass", "dataclass = replace", False),
        ("dataclass", "def dataclass(cls): return StrictJob", False),
    ],
)
async def test_a_known_generator_can_be_shadowed(
    decorator: str, binding: str, accepted: bool
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers):\n    @{decorator}\n    class Runner:\n        RULES = dict(handlers)\n        meter: Meter\n    return Runner",
        5,
    )
    shadow = (
        _unit("plans", "dataclass", binding, 2)
        if binding.startswith("def ")
        else _unit("plans", "", binding, 2, "other")
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [shadow])
    assert (order is not rows) is accepted
    assert ("Meter::add_fee" in state.body_group) is accepted


@pytest.mark.parametrize("module", ["ops", "special_ops"])
async def test_verified_import_uses_the_same_module_under_its_alias(module: str) -> None:
    state, rows, publish = _decorated()
    rows[8].body = "from cart import ops as actions\n"
    rows[6].body = rows[6].body.replace("ops.", "actions.")
    source = "".join(u.body for u in (rows[8], publish, rows[3], rows[6]))

    async def verify(plan: RankedSources) -> str | None:
        return plan.match({"cart/plans.py": source.replace("import ops", f"import {module}")})

    order = await place_factory_handlers(state, rows, _QUERY, [], verify=verify)
    assert (order is not rows) is (module == "ops")


async def test_a_truncated_neighbor_does_not_hide_a_selected_helper_write() -> None:
    state, rows = _case()
    rows[7].body = "def _fold(parts): job.handlers['round'] = fixed; return sum(parts)\n"
    hidden = [_unit("ops", "other", "def other(job):", 20)]
    assert await place_factory_handlers(state, rows, _QUERY, hidden) is rows


@pytest.mark.parametrize("provider", ["attrs", "special"])
async def test_verified_module_must_preserve_the_generated_class(provider: str) -> None:
    state, rows, publish = _decorated()
    rows[3].body = rows[3].body.replace("    class Runner:", "    @define\n    class Runner:")
    rows[3].end_line += 1
    rows[6].start_line += 1
    rows[6].end_line += 1
    source = "".join(u.body for u in (rows[8], publish, rows[3], rows[6]))
    source = source.replace(
        "from cart import ops", f"from cart import ops; from {provider} import define"
    )

    async def verify(plan: RankedSources) -> str | None:
        return plan.match({"cart/plans.py": source})

    order = await place_factory_handlers(state, rows, _QUERY, [], verify=verify)
    assert (order is not rows) is (provider == "attrs")


@pytest.mark.parametrize(
    ("args", "params", "handlers", "callback"),
    [
        ("data, meter, handlers, fixed", "data, meter, defaults, handlers", False, False),
        ("data, meter, fixed, handlers", "data, logger, meter, handlers", True, False),
        ("data, meter, handlers", "data, meter, handlers", True, True),
        ("data, meter, handlers=handlers", "data, meter, *, handlers", True, True),
    ],
)
async def test_the_constructor_slots_determine_which_values_the_job_receives(
    args: str, params: str, handlers: bool, callback: bool
) -> None:
    state, rows = _case(callback=True)
    rows[3].body = rows[3].body.replace("data, meter, handlers=handlers", args)
    rows.append(
        _unit(
            "api",
            "Job::__init__",
            f"    def __init__(self, {params}): self.meter = meter; self.handlers = handlers",
            1,
        )
    )
    order = await _order(state, rows, _CALLBACK)
    visible = [u.unit_id for u in order[:5]]
    assert ("round_off" in visible) is handlers
    assert ("Meter::add_fee" in visible) is callback


@pytest.mark.parametrize("partial", [True, False])
async def test_a_direct_table_must_fill_the_constructor_handler_slot(partial: bool) -> None:
    state, rows = _case()
    invoke = "partial(Job, handlers, fixed)" if partial else "Job(handlers, fixed)"
    rows[3] = _unit("plans", "build", f"def build(handlers): return {invoke}", 5)
    rows.append(
        _unit(
            "api",
            "Job::__init__",
            "    def __init__(self, defaults, handlers): self.handlers = handlers",
            1,
        )
    )
    assert await place_factory_handlers(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize("replace", [True, False])
@pytest.mark.parametrize("constructor_first", [True, False])
async def test_an_incomplete_neighbor_keeps_visible_constructor_writes(
    replace: bool, constructor_first: bool
) -> None:
    state, rows = _case(callback=True)
    table = "dict(handlers, round=fixed)" if replace else "handlers"
    init = _unit(
        "api",
        "Job::__init__",
        f"    def __init__(self, data, meter, handlers): self.handlers = {table}",
        1,
    )
    incomplete = _unit("ops", "other", "def other(job):", 20)
    hidden = [init, incomplete] if constructor_first else [incomplete, init]
    order = await place_factory_handlers(state, rows, _CALLBACK, hidden)
    assert (order is rows) is replace
    assert "Meter::add_fee" not in state.body_group


async def test_the_constructor_is_checked_even_when_neighbors_fill_the_source_budget() -> None:
    state, rows = _case(callback=True)
    hidden = [
        _unit("ops", f"other{i}", f"def other{i}(): return 0  # " + "x" * 5800, i + 20)
        for i in range(4)
    ]
    hidden.append(
        _unit(
            "api",
            "Job::__init__",
            "    def __init__(self, data, meter, handlers):\n"
            "        self.handlers = dict(handlers, round=fixed)  # " + "x" * 1000,
            1,
        )
    )
    assert await place_factory_handlers(state, rows, _CALLBACK, hidden) is rows


async def test_an_incomplete_neighbor_keeps_writes_in_other_receiver_methods() -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): self.prepare(); return self.run(data)\n"
    hidden = [
        _unit("ops", "other", "def other(job):", 20),
        _unit("api", "Job::prepare", "    def prepare(self): self.handlers.update(round=fixed)", 6),
    ]
    assert await place_factory_handlers(state, rows, _CALLBACK, hidden) is rows


@pytest.mark.parametrize("change", ["update(round=fixed)", "clear()", "pop('round')"])
async def test_an_example_can_change_the_table_before_construction(change: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory("self.meter = meter")
    query = f"I call `Plan.RULES.{change}`. " + _CALLBACK
    assert await place_factory_handlers(state, rows, query, []) is rows


@pytest.mark.parametrize("predicate", ["label.endswith('!')", "label.isalpha()"])
async def test_a_string_test_on_a_callback_input_does_not_change_the_table(predicate: str) -> None:
    state, rows = _case(callback=True)
    query = f"The callback checks each `label` with `{predicate}`. " + _CALLBACK
    order = await place_factory_handlers(state, rows, query, [])
    assert "round_off" in [u.unit_id for u in order[:5]]


@pytest.mark.parametrize(
    "mode", ["only test", "duplicate", "production", "overload", "later stub", "broken", "replace"]
)
async def test_a_copied_table_uses_the_production_implementation(mode: str) -> None:
    state, rows = _case()
    rows[3] = _unit(
        "plans", "build", "def build(handlers): table = dict(handlers); return Job(mode, table)", 5
    )
    header = "    def __init__(self, mode, handlers):"
    body = "        self.handlers = handlers"
    hidden = [_unit("test_api", "Job::__init__", f"{header}\n{body}", 8)]
    if mode != "only test":
        name = "Job::__init__#2" if mode == "overload" else "Job::__init__"
        value = "        self.handlers = {}" if mode == "replace" else body
        part = _unit("api", name, value, 9 if mode == "broken" else 8)
        part.body = f"# … continued from {header.strip()}\n" + part.body
        hidden.extend([part, _unit("api", name, header, 7)])
    if mode == "duplicate":
        hidden.append(_unit("api", "Job::__init__", f"{header}\n{body}", 1))
    if mode in {"overload", "later stub"}:
        stub = "    @typing.overload\n    def __init__(self, data: str): ..."
        hidden.append(_unit("api", "Job::__init__", stub, 1 if mode == "overload" else 10))
    order = await place_factory_handlers(state, rows, _QUERY, hidden)
    if mode in {"production", "overload"}:
        assert [u.unit_id for u in order[3:5]] == ["round_off", "_fold"]
    else:
        assert order is rows


@pytest.mark.parametrize(
    "table",
    [
        "dict(handlers, round=fixed_round)",
        "{**handlers, 'round': fixed_round}",
        "{'round': fixed_round}",
    ],
)
async def test_a_constructor_can_dispatch_through_a_replacement_private_table(table: str) -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): return self._handlers['round'](self, data)\n"
    rows[2] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    rows[4] = _unit(
        "api",
        "Job::__init__",
        f"    def __init__(self, data, meter, handlers): self.meter = meter; self._handlers = {table}",
        6,
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "option",
    ["handlers=custom", "handlers={'round': custom}", "custom", "*args", "**opts", "trace=True"],
)
async def test_the_entry_call_can_supply_its_own_handler_table(
    wrapped: bool, nested: bool, option: str
) -> None:
    state, rows = _case(callback=not wrapped)
    rows[2 if wrapped else 0].body = (
        "    def apply_rules(self, data, handlers=None, trace=False): "
        "return (handlers or self.handlers)['round'](self, data)\n"
    )
    query = (_QUERY if wrapped else _CALLBACK).replace(
        "apply_rules([])", f"apply_rules([], {option})"
    )
    if not nested:
        query = query.replace("{'bundle': [{'round': 3}, {'round': 8}]}", "{'round': 3}").replace(
            "{'bundle': {'round': 2}}", "{'round': 2}"
        )
    order = await place_factory_handlers(state, rows, query, [])
    if option == "trace=True" and not nested:
        assert "round_off" in state.body_group
    else:
        assert order is rows


@pytest.mark.parametrize("signature", ["decorated", "duplicate", "variadic", "truncated"])
async def test_an_unbound_positional_argument_can_override_the_table(signature: str) -> None:
    state, rows = _case(callback=True)
    body = (
        "    def apply_rules(self, data, handlers=None): "
        "return (handlers or self.handlers)['round'](self, data)"
    )
    hidden = []
    if signature == "duplicate":
        hidden.append(_unit("api", "Job::apply_rules", body, 15))
    elif signature == "decorated":
        body = "    @adapt\n" + body
    elif signature == "variadic":
        body = "    def apply_rules(self, data, *args): return self.run(data, *args)"
    else:
        body = body.partition(":")[0] + ":"
    rows[0] = _unit("api", "Job::apply_rules", body, 10)
    rows[0].via = "both"
    query = _CALLBACK.replace("apply_rules([])", "apply_rules([], custom_handlers)")
    assert await place_factory_handlers(state, rows, query, hidden) is rows


@pytest.mark.parametrize("owner", ["CronJob", "Outer::Job"])
async def test_an_unrelated_initializer_cannot_hide_the_job_constructor(owner: str) -> None:
    state, rows = _case(callback=True)
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers): "
        "self.handlers = handlers; self.meter = meter",
        6,
    )
    other = _unit("tasks", f"{owner}::__init__", "    def __init__(self): self.handlers = {}", 2)
    order = await place_factory_handlers(state, rows, _CALLBACK, [other])
    assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]


@pytest.mark.parametrize("hidden", [True, False])
async def test_an_inherited_initializer_can_replace_the_registration(hidden: bool) -> None:
    state, rows = _case(callback=True)
    base = _unit(
        "api",
        "Base::__init__",
        "    def __init__(self, data, meter, handlers): "
        "self.handlers = dict(handlers, round=fixed_round); self.meter = meter",
        6,
    )
    rows[2] = _unit(
        "api",
        "Job",
        "class Job(Base):\n    def apply_rules(self, data):\n    # … body elided …",
        9,
        "class_skeleton",
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    rows[0].body = "    def apply_rules(self, data): return self.handlers['round'](self, data)\n"
    if not hidden:
        rows.append(base)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert await place_factory_handlers(state, rows, query, [base] if hidden else []) is rows


@pytest.mark.parametrize("argument", ["Fixed()", "meter", "meter=Fixed()", "meter=meter"])
async def test_a_receiving_constructor_must_forward_the_callback_to_its_base(argument: str) -> None:
    state, rows = _case(callback=True)
    rows[2] = _unit("fees", "Fixed::add_fee", "    def add_fee(self, n): return 0", 24)
    rows[4] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        f"        super().__init__(data, {argument})\n"
        "        self.handlers = handlers",
        6,
    )
    order = await _order(state, rows, _CALLBACK)
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (argument in {"meter", "meter=meter"})


@pytest.mark.parametrize(
    ("setup", "uses_registered"),
    [
        ("table = self.handlers", True),
        ("table = dict(self.handlers)", True),
        ("table = self.handlers.copy()", True),
        ("table = dict(self.handlers, round=fixed_round)", False),
        ("table = self.handlers | {'round': fixed_round}", False),
        ("table = {**self.handlers, 'round': fixed_round}", False),
        ("table = self.handlers.copy(); table.update(round=fixed_round)", False),
        ("table = dict(self.handlers); table['round'] = fixed_round", False),
        ("table = self.handlers; replace(table)", False),
        ("table = rewrite(self.handlers)", False),
        ("table = self.handlers; table = defaults", False),
        ("table = self.handlers; table = fallback.handlers", False),
        ("table = fallback.handlers", False),
        ("table = fallback.handlers or self.handlers", False),
        ("handlers = self.handlers.copy(); handlers = defaults", False),
        ("table = self.handlers or defaults", False),
        ("table = defaults if strict else self.handlers", False),
        ("rules = self.handlers; table = rules.copy(); table.clear()", False),
        (
            "self.active = self.handlers.copy(); self.active.update(round=fixed_round); table = self.active",
            False,
        ),
    ],
)
async def test_dispatch_through_a_local_table_requires_an_unchanged_copy(
    setup: str, uses_registered: bool
) -> None:
    state, rows = _case(callback=True)
    name = "handlers" if setup.startswith("handlers = ") else "table"
    rows[0].body = f"    def apply_rules(self, data): {setup}; return {name}['round'](self, data)\n"
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers): self.handlers = handlers; self.meter = meter",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if uses_registered:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("default", ["None", "DEFAULT_HANDLERS", "{'round': fixed_round}"])
async def test_an_omitted_override_must_leave_the_registered_map_in_use(default: str) -> None:
    state, rows = _case(callback=True)
    rows[0].body = (
        f"    def apply_rules(self, data, handlers={default}): "
        "return (handlers or self.handlers)['round'](self, data)\n"
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [])
    assert (order is not rows) is (default == "None")


@pytest.mark.parametrize(
    ("signature", "dispatch"),
    [
        ("", "return self._handlers['round'](self, data)"),
        ("", "table = self._handlers; return table.get('round')(self, data)"),
        ("", "run = DEFAULTS['round']; return run(self, data)"),
        ("", "run = self._handlers.get('round'); apply = run; return apply(self, data)"),
        (
            "",
            "run = self.handlers['round'] if data else self._handlers['round']; return run(self, data)",
        ),
        ("", "run = self._handlers.get('round') or fixed_round; return run(self, data)"),
        ("", "return self.handlers['bundle'](self, data)"),
        ("", "key = 'bundle'; return self.handlers[key](self, data)"),
        (
            ", handlers={'round': fixed_round}",
            "if handlers is None: handlers = self.handlers\n        return handlers['round'](self, data)",
        ),
        (
            ", table=DEFAULTS",
            "if table is None: table = self.handlers\n        apply = table['round']\n        return apply(self, data)",
        ),
    ],
)
async def test_an_entry_can_dispatch_through_a_different_table_or_key(
    signature: str, dispatch: str
) -> None:
    state, rows = _case(callback=True)
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        f"    def apply_rules(self, data{signature}):\n        {dispatch}",
        10,
    )
    rows[0].via = "both"
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.meter = meter; self.handlers = handlers\n"
        "        self._handlers = {'round': fixed_round}",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("receiver", ["self", "self.child"])
@pytest.mark.parametrize(
    "dispatch",
    [
        "return self.handlers['round'](RECEIVER, data)",
        "job = RECEIVER; table = self.handlers; run = table['round']; return run(job, data)",
        "run = self.handlers.get('round'); apply = run; return apply(RECEIVER, data)",
        "run = self.handlers.__getitem__('round'); return run(RECEIVER, data)",
        "read = self.handlers.get; return read('round')(RECEIVER, data)",
        "other = self.child.handlers['round']; return self.handlers['round'](RECEIVER, data)",
        "return (handlers or self.handlers)['round'](RECEIVER, data)",
    ],
)
async def test_a_registered_handler_can_receive_a_different_job(
    receiver: str, dispatch: str
) -> None:
    state, rows = _case(callback=True)
    rows[0].body = (
        "    def apply_rules(self, data, handlers=None): "
        + dispatch.replace("RECEIVER", receiver)
        + "\n"
    )
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.meter = meter; self.handlers = handlers\n"
        "        self.child = Child()",
        6,
    )
    rows[4] = _unit("api", "Child", "class Child:\n    meter = FlatFee()", 3, "class_skeleton")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[2].unit_id == "round_off"
    assert ("Meter::add_fee" in state.body_group) is (receiver == "self")


@pytest.mark.parametrize(
    ("call", "handler", "callback"),
    [
        ("self.RULES['round'](self, data)", True, True),
        ("self.RULES['round'](self.child, data)", True, False),
        ("self._other['round'](self, data)", False, False),
    ],
)
async def test_the_factory_class_can_implement_the_ranked_protocol(
    call: str, handler: bool, callback: bool
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        def __init__(self, data, meter): self.meter = meter\n"
        f"        def apply_rules(self, data): return {call}\n"
        "    return Runner",
        5,
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    await _order(state, rows, query)
    assert ("round_off" in state.body_group) is handler
    assert ("Meter::add_fee" in state.body_group) is callback


async def test_a_structural_protocol_cannot_override_a_factory_method() -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner:\n"
        "        RULES = dict(handlers)\n"
        "        def __init__(self, data, meter): self.meter = meter\n"
        "        def apply_rules(self, data): return self.RULES['round'](self, data)\n"
        "    return Runner",
        5,
    )
    rows.append(
        _unit(
            "api",
            "Job",
            "class Job(Protocol):\n    def __init__(\n        self, data, meter,\n    ): ...\n    def apply_rules(self, data): ...",
            6,
            "class_skeleton",
        )
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[2].unit_id == "round_off"


def _base_case(
    arguments: str, params: str, body: str
) -> tuple[_SearchState, list[CodeUnit], CodeUnit]:
    state, rows = _case(callback=True)
    rows[2] = _unit(
        "api",
        "Job::__init__",
        f"    def __init__(self, data, meter, handlers): super().__init__({arguments})",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    rows.append(
        _unit(
            "api",
            "Job",
            "class Job(Base):\n    def __init__(self, data, meter, handlers):\n"
            "    # … body elided …\n    def apply_rules(self, data):\n    # … body elided …",
            5,
            "class_skeleton",
        )
    )
    base = _unit("api", "Base::__init__", f"    def __init__(self, {params}): {body}", 2)
    return state, rows, base


@pytest.mark.parametrize(
    ("params", "arguments", "handlers", "callback"),
    [
        ("data, meter, handlers", "data, meter, handlers", True, True),
        ("data, meter, defaults, handlers", "data, meter, handlers, fixed", False, False),
        ("data, logger, meter, handlers", "data, meter, Fixed(), handlers=handlers", True, False),
        ("data, handlers, meter", "data, meter, handlers", False, False),
        ("data, handlers, meter", "data, meter=meter, handlers=handlers", True, True),
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
async def test_super_uses_the_receiving_class_parameter_order(
    params: str, arguments: str, handlers: bool, callback: bool, hidden: bool
) -> None:
    state, rows, base = _base_case(
        arguments, params, "self.handlers = handlers; self.meter = meter"
    )
    if not hidden:
        rows.append(base)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [base] if hidden else [])
    assert ("round_off" in state.body_group) is handlers
    assert ("Meter::add_fee" in state.body_group) is callback
    if not handlers:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize(
    "write",
    [
        "handlers.update(round=fixed_round)",
        "replace(handlers)",
        "self.handlers = dict(handlers, round=fixed_round)",
    ],
)
async def test_a_visible_base_can_replace_the_forwarded_table(write: str) -> None:
    params = "data, meter, handlers"
    state, rows, base = _base_case(params, params, f"self.handlers = handlers; {write}")
    assert await place_factory_handlers(state, rows, _CALLBACK, [base]) is rows


@pytest.mark.parametrize("field", ["meter", "meter.add_fee", "unrelated"])
async def test_the_base_can_replace_a_stored_callback(field: str) -> None:
    params = "data, meter, handlers"
    state, rows, base = _base_case(
        params, params, f"self.handlers = handlers; self.meter = meter; self.{field} = other"
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [base])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (field == "unrelated")


@pytest.mark.parametrize("args", ["data, meter", "data, replacement"])
async def test_a_local_class_must_keep_the_base_callback(args: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory(f"super().__init__({args})")
    base = _unit(
        "api", "Job::__init__", "    def __init__(self, data, meter): self.meter = meter", 2
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [base])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (args == "data, meter")


@pytest.mark.parametrize("argument", ["", ", 'bundle'", ", key='bundle'"])
async def test_an_entry_parameter_can_select_a_different_handler(argument: str) -> None:
    state, rows = _case(callback=True)
    rows[
        0
    ].body = (
        "    def apply_rules(self, data, key='bundle'): return self.handlers[key](self, data)\n"
    )
    rows[6].body = rows[6].body.replace("ops.bundle", "ops.pack")
    rows[9] = _unit("ops", "pack", "def pack(job, data): return 0", 6)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}").replace(
        "apply_rules([])", f"apply_rules([]{argument})"
    )
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize(
    ("call", "handler", "callback"),
    [
        ("self.handlers['round'](self, data)", True, True),
        ("self.handlers['round'](self.child, data)", True, False),
        ("self._handlers['round'](self, data)", False, False),
        ("self.handlers['bundle'](self, data)", False, False),
    ],
)
async def test_a_delegate_can_choose_a_different_table_key_or_receiver(
    local: bool, call: str, handler: bool, callback: bool
) -> None:
    state, rows = _case(callback=True)
    if local:
        rows[3] = _unit(
            "plans",
            "build",
            "def build(rules):\n"
            "    class Runner(Job):\n"
            "        handlers = dict(rules)\n"
            "        def __init__(self, data, meter): self.meter = meter\n"
            "        def apply_rules(self, data): return self.run(data)\n"
            f"        def run(self, data): return {call}\n"
            "    return Runner",
            3,
        )
        rows[6].body = rows[6].body.replace("handlers=", "rules=")
    else:
        rows[0].body = "    def apply_rules(self, data): return self.run(data)\n"
        rows.append(_unit("api", "Job::run", f"    def run(self, data): return {call}", 14))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert ("round_off" in state.body_group) is handler
    assert ("Meter::add_fee" in state.body_group) is callback
    if not handler:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize("owner", ["local", "base", "late base"])
async def test_an_initializer_parameter_can_shadow_the_class_table(owner: str) -> None:
    state, rows = _case(callback=True)
    local = owner == "local"
    init = (
        "def __init__(self, data, meter, rules={'round': fixed_round}): "
        "self.rules = rules; self.meter = meter"
    )
    initializer = f"        {init}\n" if local else ""
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner(Job):\n"
        "        rules = dict(handlers)\n"
        f"{initializer}"
        "    return Runner",
        5,
    )
    if owner == "late base":
        rows.extend(
            _unit("ops", f"other{i}", f"def other{i}(): return 0  # " + "x" * 5900, 20 + i)
            for i in range(4)
        )
        rows.append(_unit("api", "Job::__init__", f"    {init}  # " + "x" * 1000, 6))
    elif not local:
        rows[2] = _unit("api", "Job::__init__", f"    {init}", 6)
    rows[0].body = "    def apply_rules(self, data): return self.rules['round'](self, data)\n"
    rows[4] = _unit(
        "plans" if local else "api", "fixed_round", "def fixed_round(job, n): return 0", 3
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("", False),
        (" return self._handlers['round'](self, data)", False),
        (" return self.apply_rules(data) if data else self.handlers['round'](self, data)", True),
        (" return self.apply_rules(self.handlers['round'](self, data)) if data else 7", False),
        (
            "\n        if data: return self.apply_rules(self.handlers['round'](self, data))\n"
            "        return 7",
            False,
        ),
    ],
)
async def test_a_delegate_can_call_another_visible_method_or_the_entry(
    body: str, accepted: bool
) -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): run = self.run; return run(data)\n"
    rows.append(_unit("api", "Job::run", "    def run(self, data): return self.finish(data)", 14))
    finish = _unit("api", "Job::finish", f"    def finish(self, data):{body}", 17)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [finish])
    assert (order is not rows) is accepted
    assert ("Meter::add_fee" in state.body_group) is accepted


@pytest.mark.parametrize("caller", ["entry", "handler", "helper"])
@pytest.mark.parametrize(
    ("dispatch", "handlers", "callback"),
    [
        ("job.handlers['round'](job, data)", True, True),
        ("job.handlers['round'](job.child, data)", True, False),
        ("job._handlers['round'](job, data)", False, False),
        ("job.handlers['another'](job, data)", False, False),
    ],
)
async def test_nested_dispatch_must_use_the_registered_table_and_original_receiver(
    caller: str, dispatch: str, handlers: bool, callback: bool
) -> None:
    state, rows = _case(callback=True)
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.data = data; self.meter = meter; self.handlers = handlers\n"
        "        self.child = Child(); self._handlers = {'round': fixed_round}",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, n): return 0", 3)
    query = _CALLBACK
    if caller == "entry":
        rows[0].body = "    def apply_rules(self, data): return dispatch(self, data)\n"
        rows.append(_unit("api", "dispatch", f"def dispatch(job, data): return {dispatch}", 14))
        query = query.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    else:
        rows[0].body = (
            "    def apply_rules(self, data): "
            "return self.handlers['bundle'](self, self.data['bundle'])\n"
        )
        if caller == "helper":
            rows.append(_unit("ops", "dispatch", f"def dispatch(job, data): return {dispatch}", 14))
            dispatch = "dispatch(job, data)"
        rows[9].body = f"def bundle(job, data): return {dispatch}\n"
    order = await _order(state, rows, query)
    assert ("round_off" in state.body_group) is handlers
    assert ("Meter::add_fee" in state.body_group) is callback
    if not handlers:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ("", False),
        (" return job._handlers['round'](job, data)", False),
        (" return job.handlers['round'](job, data)", True),
    ],
)
async def test_a_module_delegate_can_call_another_visible_helper(body: str, accepted: bool) -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): run = dispatch; return run(self, data)\n"
    rows.append(_unit("api", "dispatch", "def dispatch(job, data): return finish(job, data)", 14))
    finish = _unit("api", "finish", f"def finish(job, data):{body}", 17)
    unrelated = _unit("ops", "finish", "def finish(job, data): return DEFAULTS['x'](data)", 19)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [finish, unrelated])
    assert (order is not rows) is accepted
    assert ("Meter::add_fee" in state.body_group) is accepted


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("table", ["handlers", "_handlers"])
async def test_a_helper_alongside_the_entry_can_delegate_back_to_the_job(
    local: bool, table: str
) -> None:
    state, rows = _case(callback=True)
    entry = "def apply_rules(self, data): return dispatch(self, data)"
    run = f"def run(self, data): return self.{table}['round'](self, data)"
    if local:
        rows[3] = _unit(
            "plans",
            "build",
            "def build(rules):\n"
            "    class Runner(Job):\n"
            "        handlers = dict(rules)\n"
            "        def __init__(self, data, meter): self.meter = meter\n"
            f"        {entry}\n        {run}\n"
            "    return Runner",
            3,
        )
        rows[6].body = rows[6].body.replace("handlers=", "rules=")
    else:
        rows[0].body = f"    {entry}\n"
        rows.append(_unit("api", "Job::run", f"    {run}", 14))
    module = "plans" if local else "api"
    rows.append(_unit(module, "dispatch", "def dispatch(job, data): return job.run(data)", 17))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [])
    assert (order is not rows) is (table == "handlers")


@pytest.mark.parametrize("helper", [True, False])
@pytest.mark.parametrize(
    ("dispatch", "handlers", "callback"),
    [
        ("self.handlers['round'](self, data)", True, True),
        ("self.handlers['round'](self.child, data)", True, False),
        ("self._handlers['round'](self, data)", False, False),
        ("self.handlers['other'](self, data)", False, False),
    ],
)
async def test_a_handler_can_delegate_nested_dispatch_back_to_the_job(
    helper: bool, dispatch: str, handlers: bool, callback: bool
) -> None:
    state, rows = _case(callback=True)
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['bundle'](self, self.data['bundle'])\n"
    )
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.data = data; self.meter = meter; self.handlers = handlers\n"
        "        self.child = Child(); self._handlers = {'round': fixed_round}",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, n): return 0", 3)
    if helper:
        rows[9].body = "def bundle(job, parts): return dispatch(job, parts)\n"
        rows.append(
            _unit(
                "ops",
                "dispatch",
                "def dispatch(job, parts): run = job.process; return run(parts)",
                12,
            )
        )
    rows.append(_unit("api", "Job::process", f"    def process(self, data): return {dispatch}", 14))
    order = await _order(state, rows, _CALLBACK)
    assert ("round_off" in state.body_group) is handlers
    assert ("Meter::add_fee" in state.body_group) is callback
    if not handlers:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize("receiver", ["job", "job.child"])
@pytest.mark.parametrize("helper", [True, False])
async def test_a_direct_handler_call_can_pass_a_child_job(receiver: str, helper: bool) -> None:
    state, rows = _case(callback=True)
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['bundle'](self, self.data['bundle'])\n"
    )
    call = f"run = round_off; return run({receiver}, data['round'])"
    if helper:
        rows.append(_unit("ops", "dispatch", f"def dispatch(job, data): {call}", 14))
        call = "return dispatch(job, data)"
    rows[9].body = f"def bundle(job, data): {call}\n"
    order = await _order(state, rows, _CALLBACK)
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (receiver == "job")


def _inherited_entry(module: str, field: str) -> tuple[_SearchState, list[CodeUnit]]:
    state, rows = _case(callback=True)
    rows[0].symbol = "cart.api::Base::apply_rules"
    rows[0].unit_id = "Base::apply_rules"
    rows[0].body = "    def apply_rules(self, data): return self.handlers['round'](self, data)\n"
    rows[2] = _unit(
        module,
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.meter = meter; self.handlers = handlers\n"
        f"        self.{field} = replacement",
        15,
    )
    rows.append(
        _unit(
            module,
            "Job",
            "class Job(Base):\n    def __init__(self, data, meter, handlers):\n    # … body elided …",
            14,
            "class_skeleton",
        )
    )
    return state, rows


@pytest.mark.parametrize("module", ["api", "orders"])
@pytest.mark.parametrize("field", ["meter", "meter.add_fee", "unrelated"])
async def test_an_inherited_entry_uses_the_concrete_initializer(module: str, field: str) -> None:
    state, rows = _inherited_entry(module, field)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[2].unit_id == "round_off"
    assert ("Meter::add_fee" in state.body_group) is (field == "unrelated")


@pytest.mark.parametrize("table", ["handlers", "_handlers"])
async def test_a_subclass_delegate_uses_helpers_in_its_own_module(table: str) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows[0].body = "    def apply_rules(self, data): return self.handlers['bundle'](self, data)\n"
    rows.append(
        _unit(
            "orders", "Job::process", "    def process(self, data): return dispatch(self, data)", 19
        )
    )
    rows.append(
        _unit(
            "orders",
            "dispatch",
            "def dispatch(job, data):\n"
            "    if data: return job.apply_rules(data[1:])\n"
            f"    return job.{table}['round'](job, data)",
            22,
        )
    )
    other = _unit(
        "api", "dispatch", "def dispatch(job, data): return OTHER['round'](job, data)", 22
    )
    order = await place_factory_handlers(state, rows, _CALLBACK, [other])
    assert (order is not rows) is (table == "handlers")


def _job_case(setup: str) -> tuple[_SearchState, list[CodeUnit]]:
    state, rows = _case(callback=True)
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter, handlers):\n"
        "        self.data = data; self.meter = meter; self.handlers = handlers\n"
        f"        {setup}",
        6,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    return state, rows


@pytest.mark.parametrize(
    "delegate", ["fixed_round(self, value)", "self.compute(value)", "self.run(value)", "0"]
)
async def test_an_entry_can_bypass_the_registered_handler(delegate: str) -> None:
    state, rows = _job_case("pass")
    rows[
        0
    ].body = f"    def apply_rules(self, data): value = self.data['round']; return {delegate}\n"
    rows.append(
        _unit(
            "api",
            "Job::compute",
            "    def compute(self, value): return fixed_round(self, value)",
            14,
        )
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    "change", ["pass", "pairs.clear()", "pairs = [(fixed_round, v) for v in self.data.values()]"]
)
@pytest.mark.parametrize("source", ["pairs", "self.others"])
async def test_an_entry_can_collect_the_registered_handlers_before_invoking_them(
    source: str,
    change: str,
) -> None:
    state, rows = _job_case("pass")
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n"
        "        pairs = [(self.handlers[k], v) for k, v in self.data.items()]\n"
        f"        {change}\n"
        f"        for transform, value in {source}:\n"
        "            yield transform(self, value)",
        10,
    )
    rows[0].via = "both"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if source == "pairs" and change == "pass":
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize("loop", [True, False])
@pytest.mark.parametrize("result", ["parts['round'] * 5", "fixed_round(self, parts['round'])"])
async def test_a_handler_can_finish_without_dispatching_a_nested_key(
    result: str, loop: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['bundle'](self, self.data['bundle'])\n"
    )
    if loop:
        rows[0] = _loop_entry()
    else:
        rows[3], rows[9] = rows[9], rows[3]
    rows.append(rows[4])
    rows[4] = _unit("api", "Job::process", f"    def process(self, parts): return {result}", 15)
    order = await _order(state, rows, _CALLBACK)
    assert order[:5] == rows[:5]
    assert not state.body_group


def _loop_entry(source: str = "self.data.items()", key: str = "k") -> CodeUnit:
    entry = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n"
        f"        pairs = [(self.handlers[{key}], v) for k, v in {source}]\n"
        "        for transform, value in pairs:\n"
        "            yield transform(self, value)",
        10,
    )
    entry.via = "both"
    return entry


@pytest.mark.parametrize(
    ("source", "key", "matches"),
    [
        ("self.defaults.items()", "k", False),
        ("self.data.items() if k != 'round'", "k", False),
        ("self.data.items() if k in self.defaults", "k", False),
        ("self.data.items()", "v", False),
        ("self.data.items() if k in self.handlers", "k", True),
    ],
)
async def test_the_loop_must_select_keys_from_the_supplied_mapping(
    source: str, key: str, matches: bool
) -> None:
    state, rows = _job_case("self.defaults = {'base': 3}")
    rows[0] = _loop_entry(source, key)
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("where", ["entry", "relay", "unrelated"])
@pytest.mark.parametrize(
    ("change", "safe"),
    [
        ("pass", True),
        ("n = self.data.get('round')", True),
        ("self.data = {'base': 3}", False),
        ("self.data['base'] = self.data.pop('round')", False),
        ("table = self.data; table.clear()", False),
        ("setattr(self, 'data', {})", False),
        ("del self.data['round']", False),
    ],
)
async def test_a_caller_can_replace_the_input_before_a_delegated_loop(
    where: str, change: str, safe: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0].body = (
        "    def apply_rules(self, data):\n"
        f"        {change if where == 'entry' else 'pass'}\n"
        "        return list(self.prepare(data))\n"
    )
    rows[0].end_line = 12
    rows.append(
        _unit(
            "api",
            "Job::prepare",
            "    def prepare(self, data):\n"
            f"        {change if where == 'relay' else 'pass'}\n"
            "        return self.run(data)",
            14,
        )
    )
    rows.append(_unit("api", "Job::unused", f"    def unused(self): {change}", 30))
    rows.append(
        _unit("api", "Job::run", _loop_entry().body.rstrip().replace("apply_rules", "run"), 19)
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if where == "unrelated" and change.startswith("setattr"):
        # Dynamic setters prevent the separate callback check.
        assert order[2].unit_id == "round_off"
        assert "Meter::add_fee" not in state.body_group
    elif safe or where == "unrelated":
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("call", "params", "passes_job"),
    [
        ("prepare(self)", "job", True),
        ("prepare(job=self)", "*, job", True),
        ("prepare(data, self)", "items, job", True),
        ("prepare(data, job=self)", "items, *, job", True),
        ("plan = self; prepare(job=plan)", "job", True),
        ("prepare(job=data)", "job", False),
        ("relay(data, self)", "*, job", True),
        ("relay(data, task=self)", "*, job", True),
        ("relay(self, task=data)", "*, job", False),
    ],
)
@pytest.mark.parametrize("module", ["api", "setup"])
@pytest.mark.parametrize("write", [True, False])
async def test_a_helper_can_change_the_job_input_before_a_delegated_loop(
    call: str, params: str, passes_job: bool, module: str, write: bool
) -> None:
    state, rows = _job_case("pass")
    if module != "api":
        rows.append(_unit("api", "", "from cart import setup", 1, "other"))
        call = call.replace("prepare(", "setup.prepare(").replace("relay(", "setup.relay(")
    change = "job.data = {'base': 3}" if write else "job.data.get('base')"
    rows.append(_unit(module, "prepare", f"def prepare({params}): {change}", 30))
    if "relay(" in call:
        rows.append(_unit(module, "relay", "def relay(items, task): prepare(job=task)", 32))
    await _check_delegated_input(state, rows, call, changed=passes_job and write)


@pytest.mark.parametrize(
    ("setup", "changed"),
    [
        ("self.data = job.data.get('round')", False),
        ("self.data = 7", False),
        ("side = self; side.data = 7", False),
        ("self.data = 7; job.data.clear()", True),
        ("job.data = {'base': 3}", True),
        ("task = job; task.data.clear()", True),
        ("job.reset()", True),
        ("task = job; task.reset()", True),
    ],
)
@pytest.mark.parametrize("call", ["Child().prepare(self)", "Child().prepare(job=self)"])
async def test_only_the_job_supplies_the_input_to_the_delegated_loop(
    setup: str, changed: bool, call: str
) -> None:
    state, rows = _job_case("pass")
    rows.append(_unit("api", "Child::prepare", f"    def prepare(self, job): {setup}", 30))
    rows.append(_unit("api", "Job::reset", "    def reset(self): self.data = {'base': 3}", 32))
    await _check_delegated_input(state, rows, call, changed=changed)


@pytest.mark.parametrize("call", ["prepare(self)", "prepare(job=self)", "prepare(data, self)"])
@pytest.mark.parametrize(
    "invoke",
    ["job.reset()", "job.child.reset(job)", "other = job; other.child.reset(job=other)"],
)
async def test_a_helper_can_call_a_job_method_that_changes_the_input(
    call: str, invoke: str
) -> None:
    state, rows = _job_case("self.child = Child()")
    params = "items, job" if "data" in call else "job"
    rows.append(_unit("api", "prepare", f"def prepare({params}): {invoke}", 30))
    rows.append(_unit("api", "Job::reset", "    def reset(self): self.data = {'base': 3}", 32))
    rows.append(
        _unit("api", "Child::reset", "    def reset(self, job): job.data = {'base': 3}", 34)
    )
    await _check_delegated_input(state, rows, call, changed=True)


@pytest.mark.parametrize(
    ("call", "params"),
    [
        ("prepare(self, data)", "job, items"),
        ("prepare(data, self)", "items, job"),
        ("prepare(data, job=self)", "items, *, job"),
    ],
)
@pytest.mark.parametrize("guard_in_helper", [True, False])
async def test_a_delegate_can_skip_the_handler(
    call: str, params: str, guard_in_helper: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0].body = f"    def apply_rules(self, data): return {call}\n"
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    if guard_in_helper:
        helper = f"def prepare({params}):\n    if items: return job.adjust(items[0])\n    return 7"
        adjust = "    def adjust(self, value): return ops.round_off(self, value)"
    else:
        helper = f"def prepare({params}): return job.adjust(items)"
        adjust = (
            "    def adjust(self, items):\n"
            "        if items: return ops.round_off(self, items[0])\n"
            "        return 7"
        )
    rows.append(_unit("api", "prepare", helper, 30))
    rows.append(_unit("api", "Job::adjust", adjust, 36))
    rows.append(_unit("api", "", "from cart import ops", 42, "other"))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("bind", ["if job is None: job = Job()", "job = use_default(job)"])
async def test_the_explicit_job_parameter_can_be_reassigned(bind: str) -> None:
    state, rows = _job_case("pass")
    helper = f"def prepare(items, *, job=None):\n    {bind}\n    job.reset()"
    rows.append(_unit("api", "prepare", helper, 30))
    rows.append(_unit("api", "Job::reset", "    def reset(self): self.data = {'base': 3}", 36))
    await _check_delegated_input(state, rows, "prepare(data, job=self)", changed=True)


async def _check_delegated_input(
    state: _SearchState, rows: list[CodeUnit], call: str, *, changed: bool
) -> None:
    rows[
        0
    ].body = (
        f"    def apply_rules(self, data):\n        {call}\n        return list(self.run(data))\n"
    )
    rows[0].end_line = 12
    rows.append(
        _unit("api", "Job::run", _loop_entry().body.rstrip().replace("apply_rules", "run"), 19)
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if changed:
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]


@pytest.mark.parametrize(
    "dispatch",
    [
        "return transform(self, value)",
        "yield transform(self, value)\n            break",
        "yield transform(self, value)\n            if value: return",
    ],
)
async def test_a_loop_can_stop_before_the_second_registered_key(dispatch: str) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry()
    rows[0].body = rows[0].body.replace("yield transform(self, value)", dispatch)
    rows[0].end_line += dispatch.count("\n")
    rows[9].body = "def bundle(job, parts): return len(parts)\n"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'bundle': [1], 'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    "dispatch",
    [
        "return 7 if not parts['round'] else CALL",
        "if not parts['round']: return 7\n    return CALL",
        "if parts['round']: return CALL\n    return 7",
    ],
)
async def test_a_registered_handler_can_skip_the_nested_dispatch(dispatch: str) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry()
    body = dispatch.replace("CALL", "job.handlers['round'](job, parts['round'])")
    rows[9].body = f"def bundle(job, parts):\n    {body}\n"
    rows[9].end_line = rows[9].start_line + 1 + body.count("\n")
    query = _CALLBACK.replace("'round': 2", "'round': 0")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    "setup",
    ["self.prepare()", "prepare = self.prepare; prepare()", "other = self; other.prepare()"],
)
async def test_setup_can_replace_the_mapping_before_collection(setup: str) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry()
    rows[0].body = rows[0].body.replace("pairs =", f"{setup}\n        pairs =")
    rows[0].end_line += 1
    rows.append(
        _unit("api", "Job::prepare", "    def prepare(self): self.data = {'bundle': [1]}", 15)
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


def _factory_loop(worker: str) -> CodeUnit:
    return _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        def __init__(self, data, meter): self.data = data; self.meter = meter\n"
        "        def apply_rules(self, data):\n"
        "            pairs = [(self.RULES[k], v) for k, v in self.data.items()]\n"
        "            for transform, value in pairs:\n"
        "                yield transform(self, value)\n"
        f"{worker}\n"
        "    return Runner",
        5,
    )


@pytest.mark.parametrize(
    ("field", "promoted"),
    [
        ("other: dict = field(default_factory=dict)", False),
        ("other: dict = field(default_factory=dict, kw_only=True)", True),
        ("other: dict = field(init=False, default_factory=dict)", True),
        ("other: ClassVar[dict]", True),
    ],
)
async def test_a_generated_base_can_receive_the_first_positional_argument(
    field: str, promoted: bool
) -> None:
    from tests.unit.test_code_python_context_manager import _chunks

    state, rows = _case(callback=True)
    rows[0] = _loop_entry()
    rows[0].body = rows[0].body.replace("self.handlers", "self.RULES")
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    @dataclass\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict = field(default_factory=dict)\n"
        "        meter: Meter = field(kw_only=True)\n"
        "    return Runner",
        5,
    )
    rows[6].start_line = rows[6].end_line = 18
    rows.append(_unit("plans", "", "from cart.api import Job", 2, "other"))
    chunks = _chunks(
        "cart/api.py",
        f"from dataclasses import dataclass, field\n\n@dataclass\nclass Job:\n    {field}\n",
        6000,
    )
    rows.extend(c for c in chunks if c.kind == "class_skeleton")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert ("round_off" in state.body_group) is promoted
    if not promoted:
        assert order[:5] == rows[:5]


def _job_with_outline() -> tuple[_SearchState, list[CodeUnit]]:
    state, rows = _case(callback=True)
    rows.append(
        _unit("api", "Job", "class Job:\n    def apply_rules(self, data): ...", 9, "class_skeleton")
    )
    return state, rows


@pytest.mark.parametrize("parent", ["Job", "Other", "Job, Other", ""])
@pytest.mark.parametrize("outline", ["absent", "pass", "ancestor", "partial"])
async def test_a_generated_job_needs_the_base_fields_for_its_positional_input(
    parent: str, outline: str
) -> None:
    state, rows = _case(callback=True)
    rows[0] = _loop_entry()
    rows[0].body = rows[0].body.replace("self.handlers", "self.RULES")
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    @dataclass\n"
        f"    class Runner({parent}):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict = field(default_factory=dict)\n"
        "        meter: Meter = field(kw_only=True)\n"
        "    return Runner",
        5,
    )
    rows[6].start_line = rows[6].end_line = 18
    if outline != "absent":
        base = "(Parent)" if outline == "ancestor" else ""
        unit = _unit(
            "api",
            "Job",
            f"class Job{base}:\n    def apply_rules(self, data): ...",
            9,
            "class_skeleton",
        )
        unit.elided = outline == "partial"
        rows.append(unit)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if not parent or (parent == "Job" and outline == "pass"):
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("copy", [True, False])
@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize(
    "nested", ["{'unknown': 1, 'round': 2}", "{'round': 2, 'unknown': 1}", "{'round': 2}"]
)
async def test_a_nested_mapping_must_be_checked_before_dispatch(
    copy: bool, filtered: bool, nested: str
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    if copy:
        rows[3] = _factory_loop(
            "        def copy(self, data): return self.__class__(data, self.meter)\n"
            "        def execute(self): return list(self.apply_rules([]))"
        )
        if filtered:
            rows[3].body = rows[3].body.replace(
                "self.data.items()]", "self.data.items() if k in self.RULES]"
            )
        rows[9] = _unit(
            "ops",
            "bundle",
            "def bundle(job, bundle):\n    nested = job.copy(data=bundle)\n    return nested.execute()",
            6,
        )
        rows[9].via = "both"
    else:
        check = "                if key not in table: continue\n" if filtered else ""
        rows[3] = _factory_loop(
            "        def process(self, parts):\n"
            "            table = self.RULES\n"
            "            for key, child in parts.items():\n"
            f"{check}"
            "                transform = table[key]\n"
            "                yield transform(self, child)"
        )
    order = await _order(state, rows, _CALLBACK.replace("{'round': 2}", nested))
    if filtered or "unknown" not in nested:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
        if copy:
            assert order[4].unit_id == "Meter::add_fee"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("source", ["self.RULES", "other.RULES", "self.other"])
@pytest.mark.parametrize("mapping", ["parts", "self.defaults"])
async def test_a_factory_handler_can_dispatch_a_nested_mapping(source: str, mapping: str) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def process(self, parts):\n"
        f"            table = {source}\n"
        f"            for key, child in {mapping}.items():\n"
        "                transform = table[key]\n"
        "                yield transform(self, child)"
    )
    rows[9].body = "def bundle(job, bundle): return job.process(bundle)\n"
    order = await _order(state, rows, _CALLBACK)
    if source == "self.RULES" and mapping == "parts":
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
        assert "Meter::add_fee" not in state.body_group
    else:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize(
    ("guard", "dispatch"),
    [
        ("not parts", True),
        ("not other", False),
        ("not settings.enabled()", False),
        ("not self.enabled()", False),
        ("not self.enabled(parts)", False),
    ],
)
async def test_a_mapping_guard_can_only_skip_an_empty_input(guard: str, dispatch: bool) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def process(self, parts):\n"
        f"            if {guard}: return\n"
        "            table = self.RULES\n"
        "            for key, child in parts.items():\n"
        "                transform = table[key]\n"
        "                yield transform(self, child)"
    )
    rows[9].body = "def bundle(job, bundle): return job.process(bundle)\n"
    order = await _order(state, rows, _CALLBACK)
    if dispatch:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("guard", "dispatch"),
    [
        ("job.is_kind(items, 'list')", True),
        ("job.is_kind(parts, 'list')", False),
        ("other.is_kind(items, 'list')", False),
        ("job.enabled()", False),
    ],
)
async def test_only_a_filter_on_the_iterated_argument_can_skip_items(
    guard: str, dispatch: bool
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def is_kind(self, items, name): return type(items).__name__ == name\n"
        "        def copy(self, data): return self.__class__(data, self.meter)\n"
        "        def execute(self): return list(self.apply_rules([]))"
    )
    rows[3].body = rows[3].body.replace("transform(self, value)", "transform(self, value, data)")
    rows[5].body = "def round_off(job, value, items): return job.meter.add_fee(value)\n"
    rows[5].start_line = rows[5].end_line = 12
    rows[9] = _unit(
        "ops",
        "bundle",
        "def bundle(job, parts, items):\n"
        f"    if not {guard}: return\n"
        "    nested = job.copy(data=parts)\n"
        "    for item in items:\n"
        "        yield nested.execute()",
        6,
    )
    rows[9].via = "both"
    order = await _order(state, rows, _CALLBACK.replace("apply_rules([])", "apply_rules([1])"))
    if dispatch:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("config", "present"),
    [
        ("standard", True),
        ("unknown", False),
        ("override", False),
        ("other_import", False),
        ("values", False),
        ("local", False),
    ],
)
async def test_only_a_known_iterator_can_preserve_a_mapping(
    nested: bool, config: str, present: bool
) -> None:
    state, rows = _job_with_outline()
    default = ", pairs=read('values')" if config == "values" else ", pairs=read('items')"
    if config == "unknown":
        default = ""
    source = "self.data.items()" if nested else "pairs(self.data)"
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers{default}):\n"
        "    @dataclass\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict\n"
        "        meter: Meter\n"
        "        def apply_rules(self, values):\n"
        f"            steps = [(self.RULES[k], v) for k, v in {source} if k in self.RULES]\n"
        "            for transform, value in steps:\n"
        "                yield transform(self, value)\n"
        "        def process(self, parts):\n"
        "            table = self.RULES\n"
        "            for key, child in pairs(parts):\n"
        "                transform = table[key]\n"
        "                yield transform(self, child)\n"
        "    return Runner",
        5,
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].start_line = rows[6].end_line = 22
    rows[6].body = rows[6].body.replace("'bundle':", "'base': ops.fixed_round, 'bundle':")
    if config == "override":
        rows[6].body = rows[6].body.replace("build(", "build(pairs=ops.defaults, ")
    origin = "local" if config == "other_import" else "operator"
    rows[8].body = f"from cart import ops; from {origin} import methodcaller as read\n"
    if config == "unknown":
        rows.append(_unit("plans", "pairs", "def pairs(data): return {'base': 0}.items()", 2))
    if config == "local":
        rows[3].body = rows[3].body.replace(
            "    @dataclass", "    pairs = ops.defaults\n    @dataclass"
        )
        rows[3].end_line += 1
    rows[9].body = "def bundle(job, parts): return job.process(parts)\n"
    query = _CALLBACK if nested else _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    k = 4 if nested else 3
    order = await _order(state, rows, query, k=k)
    if present:
        assert order[k - 1].unit_id == "round_off"
    else:
        assert order[:k] == rows[:k]
        assert not state.body_group


@pytest.mark.parametrize("copied", [False, True])
@pytest.mark.parametrize("location", ["handler", "worker", "branch", "nested", "unconditional"])
async def test_reentry_needs_a_call_before_any_competing_result(
    copied: bool, location: str
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 30
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(value): return 7", 3)
    if copied:
        call = "job.copy(data=parts).execute()"
        header = (
            "        def copy(self, data): return self.__class__(data, self.meter)\n"
            "        def execute(self):\n"
        )
        value = "self.data['round']"
        action = "return list(self.apply_rules([]))"
    else:
        call = "job.process(parts)"
        header = "        def process(self, parts):\n"
        value = "parts['round']"
        action = (
            "table = self.RULES\n"
            "            for key, child in parts.items():\n"
            "                transform = table[key]\n"
            "                yield transform(self, child)"
        )
    if location == "worker":
        header += f"            if not {value}: return fixed_round({value})\n"
    rows[3] = _factory_loop(header + "            " + action)
    body = f"return {call}"
    if location == "handler":
        body = "if not parts['round']: return fixed_round(parts['round'])\n    " + body
    elif location == "branch":
        body = f"return {call} if parts['round'] else fixed_round(parts['round'])"
    elif location == "nested":
        body = f"def later(): return {call}\n    return fixed_round(parts['round'])"
    rows[9] = _unit("ops", "bundle", f"def bundle(job, parts):\n    {body}", 6)
    rows[9].via = "both"
    query = _CALLBACK.replace("'round': 2", "'round': 0")
    order = await _order(state, rows, query)
    if location == "unconditional":
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("source", "valid"),
    [
        ("table = other.RULES", False),
        ("other = Fixed(); table = other.RULES", False),
        ("other = self.copy(data=parts); table = other.RULES", True),
        ("other = self.copy(data=parts); other = Fixed(); table = other.RULES", False),
        ("other = self.copy(data=parts); table = replaced.RULES", False),
    ],
)
async def test_each_assignment_must_read_the_registered_class_table(
    source: str, valid: bool
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def __init_subclass__(cls):\n"
        "            def copy(self, data): return cls(data)\n"
        "            cls.copy = copy\n"
        "        def copy(self, data): return self.__class__(data, self.meter)\n"
        "        def process(self, parts):\n"
        "            table = self.RULES\n"
        f"            if 'round' in parts: {source}\n"
        "            for key, child in parts.items():\n"
        "                transform = table[key]\n"
        "                yield transform(self, child)"
    )
    rows[9].body = "def bundle(job, bundle): return job.process(bundle)\n"
    order = await _order(state, rows, _CALLBACK)
    if valid:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("base", ["unrelated", "forwarded", "replacement"])
async def test_a_copy_uses_the_returned_class_initializer(base: str) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def copy(self, data): return self.__class__(data, self.meter)\n"
        "        def execute(self): return list(self.apply_rules([]))"
    )
    if base != "unrelated":
        rows[3].body = rows[3].body.replace(
            "self.data = data; self.meter = meter", "super().__init__(data, meter)"
        )
    rows[2] = _unit(
        "api",
        "Job::__init__",
        "    def __init__(self, data, meter):\n"
        "        self.data = data; self.meter = meter"
        + ("; self.data = {}" if base == "replacement" else ""),
        6,
    )
    rows[9].body = "def bundle(job, bundle): return job.copy(data=bundle).execute()\n"
    order = await _order(state, rows, _CALLBACK)
    if base == "replacement":
        assert order[:5] == rows[:5]
    else:
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]


@pytest.mark.parametrize("rebind", [True, False])
@pytest.mark.parametrize("receiver", ["self", "other"])
@pytest.mark.parametrize(
    "constructor",
    [
        "self.__class__(data, self.meter)",
        "Other(data, self.meter)",
        "self.__class__(data, Fixed())",
        "self.__class__({'base': 3}, self.meter)",
    ],
)
async def test_a_copy_must_dispatch_through_the_factory_entry(
    receiver: str, constructor: str, rebind: bool
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    setup = "cls = Runner" if rebind else "pass"
    rows[3] = _factory_loop(
        "        def __init_subclass__(cls):\n"
        "            def replacement(self, data): cls = type(self); return cls(data)\n"
        f"            {setup}\n"
        "            cls.copy = replacement\n"
        f"        def copy(self, data): return {constructor}\n"
        f"        def execute(self): return list({receiver}.apply_rules([]))"
    )
    rows[9] = _unit(
        "ops",
        "bundle",
        "def bundle(job, bundle):\n    nested = job.copy(data=bundle)\n    return nested.execute()",
        6,
    )
    rows[9].via = "both"
    rows[4] = _unit("plans", "Fixed::add_fee", "    def add_fee(self, n): return 0", 3)
    order = await _order(state, rows, _CALLBACK)
    if receiver == "self" and constructor == "self.__class__(data, self.meter)" and not rebind:
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize(
    ("change", "replacement"),
    [
        ("", ""),
        ("return cls(**changes)", "return cls()"),
        ("return cls(**changes)", "changes['data'] = {}; return cls(**changes)"),
        ("return cls(**changes)", "changes['meter'] = Fixed(); return cls(**changes)"),
        ("select(data, default=self.__class__)", "Fixed"),
    ],
)
async def test_a_generated_job_can_copy_fields_around_the_nested_input(
    change: str, replacement: str
) -> None:
    state, rows = _job_with_outline()
    rows[6].start_line = rows[6].end_line = 40
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers, items=methodcaller('items')):\n"
        "    @define\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict\n"
        "        meter: Meter\n"
        "        def apply_rules(self, values, _data=None):\n"
        "            if _data is not None:\n"
        "                pairs = [(self.RULES[k], k, v) for k, v in items(_data) if k in self.RULES]\n"
        "            else:\n"
        "                _data = self.data\n"
        "                pairs = self._pairs\n"
        "                if pairs is None:\n"
        "                    pairs = self._pairs = ([] if _data is False else [\n"
        "                        (self.RULES[k], k, v) for k, v in items(_data) if k in self.RULES\n"
        "                    ])\n"
        "            for transform, key, value in pairs:\n"
        "                yield transform(self, value)\n"
        "        def copy(self, **changes):\n"
        "            data = changes.setdefault('data', self.data)\n"
        "            cls = self.__class__ if 'kind' not in data else select(data, default=self.__class__)\n"
        "            for attr, name in fields:\n"
        "                if name not in changes: changes[name] = getattr(self, attr)\n"
        "            return cls(**changes)\n"
        "        def execute(self): return list(self.apply_rules([]))\n"
        "    return Runner",
        5,
    )
    rows[3].body = rows[3].body.replace(change, replacement)
    rows[8].body = "from cart import ops; from operator import methodcaller\n"
    rows[9].body = "def bundle(job, parts): return job.copy(data=parts).execute()\n"
    order = await _order(state, rows, _CALLBACK)
    if change:
        assert order[:5] == rows[:5]
    else:
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]


@pytest.mark.parametrize("receiver", ["self", "self.child"])
async def test_an_outer_loop_can_pass_a_different_job_to_a_nested_handler(receiver: str) -> None:
    state, rows = _job_case("self.child = Child()")
    rows[0] = _loop_entry()
    rows.append(
        _unit(
            "api",
            "Job::process",
            f"    def process(self, parts): return self.handlers['round']({receiver}, parts['round'])",
            15,
        )
    )
    order = await _order(state, rows, _CALLBACK)
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (receiver == "self")


@pytest.mark.parametrize(
    "body",
    [
        "if not data: return self.default\n        return CALL",
        "if not data: raise ValueError(self.default)\n        return CALL",
        "if data: return CALL\n        return self.default",
        "return CALL if data else self.default",
        "return data and CALL",
        "value = self.default\n        if data: value = CALL\n        return value",
        "def inner(): return CALL\n        return self.default",
        "for item in data: return CALL\n        return self.default",
        "return next((CALL for x in data), self.default)",
    ],
)
async def test_an_entry_can_exit_before_using_the_registered_handler(body: str) -> None:
    state, rows = _job_case("self.default = 7")
    rows[2], rows[4] = rows[4], rows[2]
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n        "
        + body.replace("CALL", "self.handlers['round'](self, self.data['round'])"),
        10,
    )
    rows[0].via = "both"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize(
    "guard",
    [
        "if not data: return self.default\n    return CALL",
        "if data: return CALL\n    return self.default",
        "value = self.default\n    if data: value = CALL\n    return value",
    ],
)
async def test_a_delegate_can_bypass_the_registered_handler(local: bool, guard: str) -> None:
    state, rows = _job_case("self.default = 7")
    delegate = "self.run(data)" if local else "run(self, data)"
    rows[0].body = f"    def apply_rules(self, data): return {delegate}\n"
    body = guard.replace("CALL", "self.handlers['round'](self, self.data['round'])")
    rows.append(
        _unit("api", "Job::run" if local else "run", f"def run(self, data):\n    {body}", 15)
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query, k=3))[:3] == rows[:3]
    assert not state.body_group


async def test_a_competing_return_can_bypass_a_guarded_handler() -> None:
    state, rows = _job_case("pass")
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n"
        "        if data: return self.handlers['round'](self, self.data['round'])\n"
        "        return fixed_round(self, self.data['round'])",
        10,
    )
    rows[0].via = "both"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    ("binding", "parameter", "call"),
    [
        ("", "pricing=Fixed()", "pricing.round_off"),
        ("from cart import ops", "ops=Fixed()", "ops.round_off"),
        ("from cart import ops as fees", "fees=Fixed()", "fees.round_off"),
        (
            "import cart.ops\nfrom types import SimpleNamespace",
            "cart=SimpleNamespace(ops=Fixed())",
            "cart.ops.round_off",
        ),
        ("from cart.ops import round_off", "round_off=fixed_round", "round_off"),
        ("from .ops import round_off as run", "run=fixed_round", "run"),
    ],
)
async def test_a_parameter_can_shadow_the_registered_handler_or_its_module(
    binding: str, parameter: str, call: str
) -> None:
    state, rows = _job_case("pass")
    if binding:
        rows.append(_unit("api", "", binding, 1, "other"))
    if "." in call:
        rows[4] = _unit("api", "Fixed::round_off", "    def round_off(self, job, n): return 7", 3)
    dispatch = f"{call}(self, self.data['round'])"
    rows[0].body = f"    def apply_rules(self, data, {parameter}): return {dispatch}\n"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("receiver", ["self", "self.child"])
@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize(
    ("binding", "call"),
    [
        ("from cart import ops", "ops.round_off"),
        ("from cart import ops as actions", "actions.round_off"),
        ("from cart.ops import round_off", "round_off"),
        ("from .ops import round_off as apply", "apply"),
    ],
)
async def test_an_imported_handler_can_receive_a_child_job(
    receiver: str, local: bool, binding: str, call: str
) -> None:
    state, rows = _job_case("self.child = Child()")
    if not local:
        rows.append(_unit("api", "", binding, 1, "other"))
    rows.append(_unit("api", "Child::__init__", "    def __init__(self): self.meter = Fixed()", 14))
    prelude = binding + "; " if local else ""
    rows[
        0
    ].body = (
        f"    def apply_rules(self, data): {prelude}return {call}({receiver}, self.data['round'])\n"
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[2].unit_id == "round_off"
    assert ("Meter::add_fee" in state.body_group) is (receiver == "self")


@pytest.mark.parametrize("table", ["handlers", "_handlers"])
@pytest.mark.parametrize(
    ("binding", "call"),
    [
        ("from cart import ops", "ops.dispatch"),
        ("import cart.ops", "cart.ops.dispatch"),
        ("import cart.ops as operations", "operations.dispatch"),
        ("from cart.ops import dispatch", "dispatch"),
        ("from .ops import dispatch as run", "run"),
    ],
)
@pytest.mark.parametrize("module", ["ops", "rules"])
async def test_an_imported_delegate_can_use_its_own_table(
    table: str, binding: str, call: str, module: str
) -> None:
    state, rows = _job_case("self._handlers = {'round': fixed_round}")
    binding = binding.replace("ops", module)
    call = call.replace("ops", module)
    rows.append(_unit("api", "", binding, 1, "other"))
    rows[0].body = f"    def apply_rules(self, data): return {call}(self, data)\n"
    # Only the continuation of an unrelated import or a type-only block
    # may survive in the pool. Neither is a complete top-level statement.
    rows.append(_unit("ops", "", "    tax,\n)\nfrom math import floor", 11, "other"))
    rows.append(_unit("api", "", "    from cart.ops import Price", 3, "other"))
    delegate = f"def dispatch(job, data): return job.{table}['round'](job, data['round'])"
    rows.append(_unit(module, "dispatch", delegate, 15))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if table == "handlers":
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    "local", ["from outside import round_off", "from outside import fixed as round_off"]
)
async def test_a_local_import_outside_the_pool_can_hide_the_module_binding(local: str) -> None:
    state, rows = _job_case("pass")
    rows[0].body = f"    def apply_rules(self, data): {local}; return round_off(self, data)\n"
    rows.append(_unit("api", "", "from cart.ops import round_off", 1, "other"))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(
    ("extra", "promote"),
    [
        ("import cart.rules", True),
        ("import cart.ops", True),
        ("import cart", True),
        ("import cart.rules as cart", False),
        ("from cart import rules as cart", False),
        ("cart = replacement", False),
    ],
)
async def test_repeated_dotted_imports_can_bind_the_same_package(
    together: bool, extra: str, promote: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0].body = "    def apply_rules(self, data): return cart.ops.round_off(self, data)\n"
    rows.append(_unit("rules", "other", "def other(): pass", 1))
    header = "import cart.ops"
    if together:
        header += "\n" + extra
    else:
        rows.append(_unit("api", "", extra, 2, "other"))
    rows.append(_unit("api", "", header, 1, "other"))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if promote:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(
    ("statement", "visible"),
    [
        ("CustomJob = SpecialJob", False),
        ("CustomJob: type = SpecialJob", False),
        ("if local: CustomJob = SpecialJob", False),
        ("another = CustomJob", True),
    ],
)
async def test_imported_constructor_binding_must_survive_module_statements(
    statement: str, visible: bool, together: bool
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows[3].body = rows[3].body.replace("return Job(", "return CustomJob(")
    header = "from cart.orders import Job as CustomJob"
    if together:
        header += "\n" + statement
    else:
        rows.append(_unit("plans", "", statement, 3, "other"))
    rows.append(_unit("plans", "", header, 2, "other"))
    rows.append(
        _unit(
            "plans",
            "SpecialJob::__init__",
            "    def __init__(self, data, meter, handlers): self.handlers = {'round': fixed_round}",
            18,
        )
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if visible:
        assert order[2].unit_id == "round_off"
        assert "Meter::add_fee" in state.body_group
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("receiver", ["job", "job.child"])
async def test_an_imported_helper_can_delegate_across_modules(receiver: str) -> None:
    state, rows = _job_case("self.child = Child()")
    rows.append(_unit("api", "", "from cart.rules import dispatch", 1, "other"))
    rows[0].body = "    def apply_rules(self, data): return dispatch(self, data)\n"
    rows.append(_unit("rules", "", "from .ops import round_off as charge", 1, "other"))
    rows.append(
        _unit(
            "rules",
            "dispatch",
            f"def dispatch(job, data): return charge({receiver}, data['round'])",
            3,
        )
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[2].unit_id == "round_off"
    assert ("Meter::add_fee" in state.body_group) is (receiver == "job")


@pytest.mark.parametrize("name", ["dispatch", "dispatch#2"])
async def test_a_second_declaration_makes_a_factory_helper_ambiguous(name: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _unit(
        "plans",
        "build",
        "def build(rules):\n"
        "    class Runner(Job):\n"
        "        handlers = dict(rules)\n"
        "        def __init__(self, data, meter): self.meter = meter\n"
        "        def apply_rules(self, data): return dispatch(self, data)\n"
        "    return Runner",
        3,
    )
    rows[6].body = rows[6].body.replace("handlers=", "rules=")
    dispatch = "def dispatch(job, data): return job.handlers['round'](job, data)"
    rows.append(_unit("plans", "dispatch", dispatch, 17))
    other = _unit("plans", name, dispatch.replace("job.handlers", "job._handlers"), 20)
    other.unit_id = "competing"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    assert await place_factory_handlers(state, rows, query, [other]) is rows


@pytest.mark.parametrize("scope", ["local", "import", "qualified", "caller"])
@pytest.mark.parametrize(
    "change", ["dispatch = fixed_round", "if live: dispatch = fixed_round", "alias = dispatch"]
)
async def test_a_module_can_replace_the_helper_called_by_the_receiver(
    scope: str, change: str
) -> None:
    state, rows = _job_case("pass")
    module = "api" if scope == "local" else "rules"
    name = "rules.dispatch" if scope in {"qualified", "caller"} else "dispatch"
    rows[0].body = f"    def apply_rules(self, data): return {name}(self, data)\n"
    if scope != "local":
        header = (
            "from cart.rules import dispatch" if scope == "import" else "from cart import rules"
        )
        rows.append(_unit("api", "", header, 1, "other"))
    path = "api" if scope == "caller" else module
    rows[4] = _unit(path, "fixed_round", "def fixed_round(job, data): return 7", 3)
    rows.append(
        _unit(
            module,
            "dispatch",
            "def dispatch(job, data): return job.handlers['round'](job, data)",
            15,
        )
    )
    statement = change.replace("dispatch", "rules.dispatch") if scope == "caller" else change
    rows.append(_unit(path, "", statement, 18, "other"))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if change == "alias = dispatch":
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("mapping", ["data", "options"])
@pytest.mark.parametrize(
    ("decorator", "field", "slot"),
    [
        ("dataclass", "field(default_factory=dict, kw_only=True)", "data"),
        ("define", "field(factory=dict, kw_only=True)", "data"),
        ("dataclass", "field(init=False, default_factory=dict)", "data"),
        ("dataclass", "field(kw_only=False)", "options"),
        ("dataclass", "field(kw_only=dynamic)", ""),
        ("dataclass(kw_only=True)", "field(default_factory=dict)", ""),
        ("dataclass(kw_only=True)", "field(kw_only=False)", "options"),
    ],
)
async def test_the_first_positional_field_receives_the_mapping(
    mapping: str, decorator: str, field: str, slot: str
) -> None:
    state, rows = _job_with_outline()
    rows[0] = _loop_entry(f"self.{mapping}.items()")
    rows[0].body = rows[0].body.replace("self.handlers", "self.RULES")
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    @{decorator}\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        f"        options: dict = {field}\n"
        "        data: dict = field(default_factory=dict)\n"
        "        meter: Meter = field(kw_only=True)\n"
        "    return Runner",
        5,
    )
    rows[6].start_line = rows[6].end_line = 18
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert ("round_off" in state.body_group) is (mapping == slot)
    if mapping != slot:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize(
    "mapping", ["{'unknown': 0, 'round': 2}", "{'round': 2, 'unknown': 0}", "{'round': 2}"]
)
async def test_a_missing_key_can_interrupt_collection_before_the_loop(
    filtered: bool, mapping: str
) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry(
        "self.data.items() if k in self.handlers" if filtered else "self.data.items()"
    )
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", mapping))
    if filtered or "unknown" not in mapping:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


async def test_a_callback_can_share_the_registered_handler_name() -> None:
    state, rows = _job_case("self.child = Child()")
    rows[
        0
    ].body = (
        "    def apply_rules(self, data): return self.handlers['round'](self, self.data['round'])\n"
    )
    rows[1].body = rows[1].body.replace("add_fee", "round_off")
    rows[5].body = rows[5].body.replace("add_fee", "round_off")
    rows[7] = _unit("fees", "Meter::round_off", "    def round_off(self, n): return n + 1", 2)
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::round_off"]


@pytest.mark.parametrize("receiver", ["job", "job.child"])
async def test_a_child_delegate_can_select_a_different_handler_table(receiver: str) -> None:
    state, rows = _job_case("self.child = Child()")
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['bundle'](self, self.data['bundle'])\n"
    )
    rows[9].body = f"def bundle(job, parts): return {receiver}.process(parts)\n"
    rows.append(
        _unit(
            "api",
            "Child::__init__",
            "    def __init__(self): self.rules = {'round': fixed_round}",
            14,
        )
    )
    for owner, field in (("Job", "handlers"), ("Child", "rules")):
        rows.append(
            _unit(
                "api",
                f"{owner}::process",
                f"    def process(self, data): return self.{field}['round'](self, data['round'])",
                11 if owner == "Job" else 15,
            )
        )
    order = await _order(state, rows, _CALLBACK)
    if receiver == "job":
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("binding", "setup", "action"),
    [
        ("from .children import Child", "self.child: Child = Child()", "self.child.process"),
        ("from .children import Child as Kid", "self.child = Kid()", "self.child.process"),
        (
            "from .children import Child as Kid",
            "node = Kid(); self.child = node",
            "self.child.process",
        ),
        ("from . import children as kids", "self.child = kids.Child()", "self.child.process"),
        ("from .children import Child", "self.child = Child()", "self.child.process"),
        ("from .children import Child as Kid", "pass", "Kid().process"),
        ("from .children import Child", "pass", "child.process"),
    ],
)
@pytest.mark.parametrize("delegate", ["own", "direct", "nested"])
async def test_child_methods_keep_their_own_dispatch_table(
    binding: str, setup: str, action: str, delegate: str
) -> None:
    state, rows = _job_case(setup)
    rows[4] = _unit("children", "fixed_round", "def fixed_round(job, n): return 0", 3)
    rows.append(_unit("api", "", binding, 1, "other"))
    rows.append(_unit("plans", "", "from cart.api import Job", 2, "other"))
    rows.append(
        _unit(
            "children",
            "Child::__init__",
            "    def __init__(self): self.handlers = {'round': fixed_round}",
            6,
        )
    )
    dispatch = "return self.handlers['round'](self, data['round'])"
    if delegate == "own":
        dispatch = "return data['round']"
    elif delegate == "nested":
        rows.append(_unit("children", "Child::run", f"    def run(self, data): {dispatch}", 9))
        dispatch = "return self.run(data)"
    rows.append(_unit("children", "Child::process", f"    def process(self, data): {dispatch}", 8))
    before = "child = Child(); " if action == "child.process" else ""
    call = f"{action}(self.data)"
    if delegate == "own":
        call = f"self.handlers['round'](self, {call})"
    rows[0].body = f"    def apply_rules(self, data): {before}return {call}\n"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if delegate == "own":
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("field", ["handlers", "meter"])
@pytest.mark.parametrize(
    "write",
    [
        "self.__dict__.update(FIELD=other)",
        "self.__dict__.update({'FIELD': other})",
        "self.__dict__['FIELD'] = other",
        "vars(self)['FIELD'] = other",
        "object.__setattr__(self, 'FIELD', other)",
        "self.__setattr__('FIELD', other)",
    ],
)
async def test_a_namespace_write_can_replace_the_job_table(write: str, field: str) -> None:
    other = "{'round': fixed_round}" if field == "handlers" else "Fixed()"
    state, rows = _job_case(f"other = {other}; {write.replace('FIELD', field)}")
    rows[
        0
    ].body = (
        "    def apply_rules(self, data): return self.handlers['round'](self, self.data['round'])\n"
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if field == "handlers":
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert order[2].unit_id == "round_off"
        assert "Meter::add_fee" not in state.body_group


@pytest.mark.parametrize(
    ("binding", "constructor"),
    [
        ("from cart.orders import Job as CustomJob", "CustomJob"),
        ("from .orders import Job as CustomJob", "CustomJob"),
        ("import cart.orders as orders", "orders.Job"),
        ("import cart.orders", "cart.orders.Job"),
    ],
)
@pytest.mark.parametrize("field", ["handlers", "meter", "unrelated"])
async def test_imported_constructor_checks_the_named_module(
    binding: str, constructor: str, field: str
) -> None:
    state, rows = _inherited_entry("orders", field)
    rows[3].body = rows[3].body.replace("return Job(", f"return {constructor}(")
    rows.append(_unit("plans", "", binding, 2, "other"))
    rows.append(_unit("legacy", "Job::__init__", "    def __init__(self): pass", 2))
    rows[-1].unit_id = "legacy_init"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if field == "handlers":
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert order[2].unit_id == "round_off"
        assert ("Meter::add_fee" in state.body_group) is (field == "unrelated")


@pytest.mark.parametrize("field", ["handlers", "unrelated"])
async def test_imported_constructor_receives_a_copied_table_through_partial(field: str) -> None:
    state, rows = _inherited_entry("orders", field)
    rows[2].body = rows[2].body.replace("data, meter, handlers", "handlers, data, meter")
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    from .orders import Job as CustomJob\n"
        "    table = dict(handlers)\n"
        "    return partial(CustomJob, table)",
        5,
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert (order[2].unit_id == "round_off") is (field == "unrelated")


@pytest.mark.parametrize("table", ["handlers", "{'round': fixed_round}"])
async def test_super_uses_the_initializer_behind_a_base_alias(table: str) -> None:
    params = "data, meter, handlers"
    state, rows, base = _base_case(params, params, f"self.handlers = {table}; self.meter = meter")
    rows[-1].body = rows[-1].body.replace("Job(Base)", "Job(Parent)")
    rows[0].body = "    def apply_rules(self, data): return self.handlers['round'](self, data)\n"
    base.path = "cart/base.py"
    base.symbol = "cart.base::Base::__init__"
    rows.extend([base, _unit("api", "", "from .base import Base as Parent", 1, "other")])
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if table == "handlers":
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("value", ["meter", "Fixed()"])
async def test_an_imported_base_can_replace_the_callback(value: str) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory("super().__init__(data, meter)")
    rows[3].body = rows[3].body.replace("Runner(Job)", "Runner(Parent)")
    rows.append(_unit("plans", "", "from cart.base import Base as Parent", 2, "other"))
    body = f"    def __init__(self, data, meter): self.meter = {value}"
    base = _unit("base", "Base::__init__", body, 3)
    order = await place_factory_handlers(state, rows, _CALLBACK, [base])
    assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    assert ("Meter::add_fee" in state.body_group) is (value == "meter")


@pytest.mark.parametrize(
    ("source", "receiver"),
    [
        ("self._handlers['round']", "self"),
        ("self.handlers['round']", "self.child"),
        ("execute", "self"),
    ],
)
async def test_a_stored_callable_can_change_the_handler_or_its_receiver(
    source: str, receiver: str
) -> None:
    state, rows = _job_case(
        f"self.child = Child(); self._handlers = {{'round': fixed_round}}; self.execute = {source}"
    )
    if source == "execute":
        rows[2].body = rows[2].body.replace("handlers):", "handlers, execute=fixed_round):")
    rows.append(_unit("api", "Child::__init__", "    def __init__(self): self.meter = Fixed()", 14))
    dispatch = f"self.execute({receiver}, self.data['round'])"
    rows[0].body = f"    def apply_rules(self, data): return {dispatch}\n"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    ("binding", "target", "constructor"),
    [
        ("from cart.orders import Job as CustomJob", "CustomJob", "CustomJob"),
        ("import cart.orders as orders", "orders", "orders.Job"),
    ],
)
async def test_a_factory_can_rebind_the_imported_constructor(
    binding: str, target: str, constructor: str
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows.append(_unit("plans", "", binding, 2, "other"))
    rows[3].body = rows[3].body.replace(
        "return Job(", f"{target} = replacement; return {constructor}("
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize(
    ("parent", "parameter", "change", "promoted"),
    [
        ("Base", "Base=SpecialJob", "", False),
        ("Base", "", "Base = SpecialJob", False),
        ("api.Job", "api=other", "", False),
        ("api.Job", "", "api = other", False),
        ("api.Job", "", "api.Job = SpecialJob", False),
        ("api.Job", "", "setattr(api, 'Job', SpecialJob)", False),
        ("api.Job", "", "api.other = SpecialJob", True),
        ("Base", "other=SpecialJob", "alias = SpecialJob", True),
    ],
)
async def test_a_factory_can_replace_its_imported_base(
    parent: str, parameter: str, change: str, promoted: bool
) -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): return self.RULES['round'](self, data)\n"
    rows[2] = _unit(
        "api", "Job::__init__", "    def __init__(self, data, meter): self.meter = meter", 6
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows.append(
        _unit(
            "api",
            "SpecialJob::__init__",
            "    def __init__(self, data, meter): self.RULES = {'round': fixed_round}",
            16,
        )
    )
    rows.append(
        _unit(
            "plans",
            "",
            "from cart.api import Job as Base, SpecialJob\nfrom cart import api",
            2,
            "other",
        )
    )
    rows[3] = _unit(
        "plans",
        "build",
        f"def build(handlers, {parameter}):\n"
        f"    {change or 'pass'}\n"
        f"    class Runner({parent}):\n"
        "        RULES = dict(handlers)\n"
        "    return Runner",
        5,
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if promoted:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    "change", ["api.Job = api.SpecialJob", "setattr(api, 'Job', api.SpecialJob)", "other = api.Job"]
)
async def test_a_factory_can_replace_a_qualified_constructor(change: str) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows.append(_unit("plans", "", "from cart import orders as api", 2, "other"))
    rows[3].body = rows[3].body.replace("return Job(", f"{change}; return api.Job(")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert (order[2].unit_id == "round_off") is (change == "other = api.Job")


@pytest.mark.parametrize("construct", [True, False])
@pytest.mark.parametrize(
    ("change", "promoted"),
    [
        ("api.Job = alternate.SpecialJob", False),
        ("if strict: api.Job = alternate.SpecialJob", False),
        ("setattr(api, 'Job', alternate.SpecialJob)", False),
        ("other = api.Job", True),
        ("api.other = alternate.SpecialJob", True),
    ],
)
async def test_a_module_can_replace_a_qualified_receiver(
    construct: bool, change: str, promoted: bool
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows.append(_unit("plans", "", "from cart import orders as api, alternate", 2, "other"))
    rows.append(_unit("plans", "", change, 3, "other"))
    if construct:
        rows[3].body = rows[3].body.replace("return Job(", "return api.Job(")
    else:
        rows[0].body = "    def apply_rules(self, data): return self.RULES['round'](self, data)\n"
        rows[3] = _class_factory("self.data = data; self.meter = meter")
        rows[3].body = rows[3].body.replace("Runner(Job)", "Runner(api.Job)")
        rows[6].start_line = rows[6].end_line = 18
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    assert ("round_off" in state.body_group) is promoted
    if not promoted:
        assert order[:5] == rows[:5]


@pytest.mark.parametrize(
    ("binding", "parent"),
    [
        ("from cart.api import OtherJob as Parent", "Parent"),
        ("from cart import api", "api.OtherJob"),
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.parametrize(
    "change",
    ["self.RULES = {'round': fixed_round}", "self.RULES.update(round=fixed_round)", ""],
)
async def test_a_factory_class_can_inherit_its_initializer_and_entry_from_different_bases(
    change: str, hidden: bool, binding: str, parent: str
) -> None:
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): return self.RULES['round'](self, data)\n"
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    class Runner({parent}):\n"
        "        RULES = dict(handlers)\n"
        "    return Runner",
        5,
    )
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, value): return 0", 3)
    rows.append(_unit("plans", "", binding, 2, "other"))
    rows.append(
        _unit(
            "api",
            "OtherJob",
            "class OtherJob(Job):\n    def __init__(self, data, meter):\n    # … body elided …",
            12,
            "class_skeleton",
        )
    )
    init = _unit(
        "api",
        "OtherJob::__init__",
        "    def __init__(self, data, meter):\n"
        "        self.meter = meter\n"
        f"        {change or 'self.data = data'}",
        13,
    )
    if not hidden:
        rows[2] = init
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await place_factory_handlers(state, rows, query, [init] if hidden else [])
    if change:
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert order[2].unit_id == "round_off"


@pytest.mark.parametrize(
    ("binding", "promoted"),
    [
        ("apply_rules = fixed_round", False),
        ("if enabled: apply_rules = fixed_round", False),
        ("__init__ = configure", False),
        ("other = fixed_round", True),
        ("def helper(self, apply_rules): return apply_rules", True),
        ("def helper(self): apply_rules = fixed_round; return apply_rules", True),
    ],
)
async def test_a_class_assignment_can_replace_the_entry(binding: str, promoted: bool) -> None:
    state, rows = _case(callback=True)
    rows[
        0
    ].body = (
        "    def apply_rules(self, data): return self.RULES['round'](self, self.data['round'])\n"
    )
    rows[3] = _class_factory("self.data = data; self.meter = meter")
    rows[3].body = rows[3].body.replace(
        "    return Runner", f"        {binding}\n    return Runner"
    )
    rows[3].end_line += 1
    rows[4] = _unit("api", "fixed_round", "def fixed_round(job, data): return 7", 3)
    rows[6].start_line = rows[6].end_line = 15
    rows.append(_unit("plans", "", "from cart.api import Job, fixed_round, configure", 2, "other"))
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    if promoted:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("base", "derived", "promoted"),
    [
        ("dispatch", "items", False),
        ("items", "dispatch", False),
        ("stub", "dispatch", True),
        ("dispatch", "stub", False),
        ("dispatch", "empty", False),
        ("dispatch", "docstring", False),
        ("dispatch", "inherited", True),
    ],
)
async def test_a_delegated_method_needs_one_implementation(
    base: str, derived: str, promoted: bool
) -> None:
    actions = {
        "dispatch": "return self.RULES['round'](self, self.data['round'])",
        "items": "return self.data.get('round')",
        "stub": "...",
        "empty": "pass",
        "docstring": "'Handled by the caller.'",
    }
    state, rows = _case(callback=True)
    rows[0].body = "    def apply_rules(self, data): return self.run(data)\n"
    rows[3] = _class_factory("self.data = data; self.meter = meter")
    if derived != "inherited":
        rows[3].body = rows[3].body.replace(
            "    return Runner",
            f"        def run(self, data): {actions[derived]}\n    return Runner",
        )
        rows[3].end_line += 1
    rows.append(_unit("api", "Job::run", f"    def run(self, data): {actions[base]}", 13))
    rows[6].start_line = rows[6].end_line = 15
    rows.append(_unit("plans", "", "from cart.api import Job", 2, "other"))
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    if promoted:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("init", ["plan", "local", "super", "no_base_init"])
@pytest.mark.parametrize("override", ["pass", "return fixed_round(self, data)", "inherited"])
async def test_a_delegate_on_the_middle_class_can_override_the_entry_base(
    init: str, override: str
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows[0].body = "    def apply_rules(self, data): return self.run(data)\n"
    fields = "self.data = data; self.meter = meter"
    if init == "plan":
        rows[2].body = rows[2].body.replace("self.unrelated = replacement", "self.data = data")
        dispatch = "self.handlers"
    else:
        rows[2] = _unit(
            "orders", "Job::__init__", f"    def __init__(self, data, meter): {fields}", 15
        )
        rows[3] = _class_factory("super().__init__(data, meter)" if init == "super" else fields)
        rows[6].start_line = rows[6].end_line = 15
        dispatch = "self.RULES"
        if init == "no_base_init":
            rows[2] = _unit("fees", "record", "def record(): pass", 12)
            rows[-1].body = "class Job(Base):\n    # … body elided …\n"
    rows[4] = _unit("orders", "fixed_round", "def fixed_round(job, data): return 7", 30)
    rows.extend(
        [
            _unit(
                "api",
                "Base::run",
                f"    def run(self, data): return {dispatch}['round'](self, self.data['round'])",
                12,
            ),
            _unit("plans", "", "from cart.orders import Job", 2, "other"),
            _unit("orders", "", "from cart.api import Base", 2, "other"),
        ]
    )
    if override != "inherited":
        rows.append(_unit("orders", "Job::run", f"    def run(self, data): {override}", 22))
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    if override == "inherited":
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("middle", ["pass", "...", "absent"])
@pytest.mark.parametrize("initializer", ["invalid", "replaces", "unchanged"])
@pytest.mark.parametrize("delegate", [True, False])
async def test_a_returned_class_can_override_a_middle_stub_and_initializer(
    middle: str, initializer: str, delegate: bool
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows[0].body = "    def apply_rules(self, data): return self.run(data)\n"
    bodies = {
        "invalid": "    def __init__(self, data, meter):",
        "replaces": "    def __init__(self, data, meter): self.RULES = {}",
        "unchanged": "    def __init__(self, data, meter): self.meter = meter",
    }
    rows[2] = _unit("orders", "Job::__init__", bodies[initializer], 15)
    change = "super().__init__(data, meter)" if delegate else "self.meter = meter"
    rows[3] = _class_factory(change)
    rows[3].body = rows[3].body.replace(
        "    return Runner",
        "        def run(self, data): return self.RULES['round'](self, data)\n    return Runner",
    )
    rows[3].end_line += 1
    rows[6].start_line = rows[6].end_line = 15
    rows.append(_unit("plans", "", "from cart.orders import Job", 2, "other"))
    rows.append(_unit("orders", "", "from cart.api import Base", 2, "other"))
    if middle != "absent":
        rows.append(_unit("orders", "Job::run", f"    def run(self, data): {middle}", 22))
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if delegate and initializer != "unchanged":
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert order[2].unit_id == "round_off"


@pytest.mark.parametrize("owner", ["Base", "Job"])
@pytest.mark.parametrize("where", ["class", "module"])
@pytest.mark.parametrize("target", ["apply_rules", "run", "__init__", "unrelated"])
async def test_a_class_assignment_can_replace_the_dispatch_method(
    owner: str, where: str, target: str
) -> None:
    state, rows = _inherited_entry("orders", "unrelated")
    rows[0].body = "    def apply_rules(self, data): return self.run(data)\n"
    rows[2].body = rows[2].body.replace("self.unrelated = replacement", "self.data = data")
    rows[4] = _unit("orders", "fixed_round", "def fixed_round(job, data): return 7", 3)
    rows.extend(
        [
            _unit(
                "api",
                "Base::run",
                "    def run(self, data): return self.handlers['round'](self, self.data['round'])",
                12,
            ),
            _unit("plans", "", "from cart.orders import Job", 2, "other"),
            _unit("orders", "", "from cart.api import Base", 2, "other"),
        ]
    )
    module = "orders" if owner == "Job" else "api"
    if owner == "Base":
        rows.append(
            _unit(
                "api",
                "Base",
                "class Base:\n    def apply_rules(self, data):\n    def run(self, data):",
                9,
                "class_skeleton",
            )
        )
    if where == "class":
        outline = next(u for u in rows if u.unit_id == owner)
        outline.body += f"    {target} = fixed_round\n"
        outline.end_line += 1
    else:
        rows.append(_unit(module, "", f"{owner}.{target} = fixed_round", 24, "other"))
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    if target == "unrelated":
        assert order[2].unit_id == "round_off"
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("where", ["ranked", "decorator", "module"])
@pytest.mark.parametrize("member", ["apply_rules", "run", "__init__", "unrelated"])
async def test_a_decorator_can_replace_the_entry_or_its_delegate(where: str, member: str) -> None:
    state, rows, publish = _decorated()
    rows[8].body = "from cart import ops; from cart.api import Job, replace\n"
    rows[3].body = rows[3].body.replace("class Runner:", "class Runner(Job):")
    rows[2].body = "    def apply_rules(self, data): return self.run(data)\n"
    rows[
        1
    ].body = "def bundle(job, parts): return [job.RULES['round'](job, p['round']) for p in parts]\n"
    rows[4] = _unit("api", "replace", "def replace(self, data): return [7]", 1)
    rows.append(_unit("api", "Job::__init__", "    def __init__(self, data): self.data = data", 6))
    rows.append(
        _unit(
            "api",
            "Job::run",
            "    def run(self, data): return self.RULES['bundle'](self, self.data['bundle'])",
            12,
        )
    )
    if where != "module":
        publish.body = publish.body.replace("catalogue[key] = cls", f"cls.{member} = replace")
    if where == "ranked":
        rows.append(publish)

    async def verify(plan: RankedSources) -> str | None:
        source = "".join(u.body for u in (rows[8], publish, rows[3], rows[6]))
        if where == "module":
            source += f"Plan.{member} = replace\n"
        return plan.match({"cart/plans.py": source})

    order = await place_factory_handlers(state, rows, _QUERY, [], verify=verify)
    if member == "unrelated":
        assert "round_off" in state.body_group
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("configure", ["configure(self)", "target = self; configure(target)"])
@pytest.mark.parametrize(
    ("decorator", "hook"),
    [
        ("", "__init__"),
        ("@dataclass", "__post_init__"),
        ("@define", "__attrs_pre_init__"),
        ("@define", "__attrs_post_init__"),
    ],
)
async def test_a_helper_can_replace_the_registered_class_table(
    configure: str, decorator: str, hook: str
) -> None:
    state, rows = _case(callback=True)
    rows[3] = _class_factory(f"self.meter = meter; {configure}")
    if decorator:
        rows[3] = _unit(
            "plans",
            "build",
            "def build(handlers):\n"
            f"    {decorator}\n"
            "    class Runner(Job):\n"
            "        RULES = dict(handlers)\n"
            "        data: dict\n"
            "        meter: Meter\n"
            f"        def {hook}(self): {configure}\n"
            "    return Runner",
            5,
        )
        rows[6].start_line = rows[6].end_line = 19
    rows[0].body = "    def apply_rules(self, data): return self.RULES['round'](self, 2)\n"
    rows[4] = _unit("plans", "fixed_round", "def fixed_round(job, value): return 7", 13)
    rows.append(
        _unit("plans", "configure", "def configure(job): job.RULES = {'round': fixed_round}", 16)
    )
    order = await _order(state, rows, _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}"))
    assert order[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("kind", ["staticmethod", "classmethod"])
async def test_a_decorator_can_derive_a_registry_key_without_passing_the_class(kind: str) -> None:
    state, rows, publish = _decorated()
    rows[3].body = rows[3].body.replace(
        "RULES = dict(handlers)",
        f"RULES = dict(handlers); tag = {kind}(identifier); options = dict(enabled=True)",
    )
    publish.body = publish.body.replace("catalogue[key]", "catalogue[cls.tag(cls.options)]")
    rows.append(publish)
    order = await place_factory_handlers(state, rows, _QUERY, [])
    assert (order is not rows) is (kind == "staticmethod")


@pytest.mark.parametrize("ranked", [True, False])
@pytest.mark.parametrize(
    "change",
    [
        "configure(cls)",
        "target = cls; configure(target)",
        "prepare = cls.configure; prepare()",
        "enabled = cls.configure()",
        "if cls.configure(): pass",
    ],
)
async def test_a_helper_can_replace_the_entry_in_a_decorator(ranked: bool, change: str) -> None:
    state, rows, publish = _decorated()
    publish.body = publish.body.replace("catalogue[key] = cls", change)
    rows[8].body = "from cart import ops; from cart.config import configure\n"
    rows[4] = _unit("config", "configure", "def configure(cls): cls.apply_rules = fixed", 15)
    if ranked:
        rows.append(publish)

    async def verify(plan: RankedSources) -> str | None:
        source = "".join(u.body for u in (rows[8], publish, rows[3], rows[6]))
        return plan.match({"cart/plans.py": source})

    order = await place_factory_handlers(state, rows, _QUERY, [], verify=verify)
    assert order is rows
    assert not state.body_group


@pytest.mark.parametrize("scope", ["factory", "factory base", "inherited", "nested"])
@pytest.mark.parametrize("separate_table", [True, False])
async def test_a_child_alias_belongs_to_the_initializer_that_assigns_it(
    scope: str, separate_table: bool
) -> None:
    setup = "node = Kid(); self.child = node"
    if scope in {"factory", "factory base"}:
        state, rows = _case(callback=True)
        if scope == "factory base":
            rows[8].body = "from cart import ops; from cart.base import Parent\n"
            init = f"    def __init__(self, data, meter): self.meter = meter; {setup}"
            rows.append(_unit("base", "Parent::__init__", init, 3))
            setup = "node = None; super().__init__(data, meter)"
            module = "base"
        else:
            rows[8].body = "from cart import ops; from cart.api import Job as Parent\n"
            setup = f"self.meter = meter; {setup}"
            module = "plans"
        rows[3] = _unit(
            "plans",
            "build",
            "def build(rules):\n"
            "    class Runner(Parent):\n"
            "        handlers = dict(rules)\n"
            f"        def __init__(self, data, meter): {setup}\n"
            "        def preview(self): node = None; return node\n"
            "    return Runner",
            4,
        )
        rows[6].body = rows[6].body.replace("handlers=", "rules=")
    elif scope == "inherited":
        params = "data, meter, handlers"
        state, rows, base = _base_case(
            params, params, f"self.handlers = handlers; self.meter = meter; {setup}"
        )
        rows[2].body = rows[2].body.replace("super()", "node = None; super()")
        base.path = "cart/base.py"
        base.symbol = "cart.base::Base::__init__"
        rows.extend([base, _unit("api", "", "from .base import Base", 1, "other")])
        module = "base"
    else:
        state, rows = _job_case(f"def preview(): node = None; return node\n        {setup}")
        module = "api"
    line = 2 if module == "plans" else 1
    rows.append(_unit(module, "", "from .children import Child as Kid", line, "other"))
    action = "self.handlers['round'](self, data)" if separate_table else "len(data)"
    rows.append(
        _unit("children", "Child::process", f"    def process(self, data): return {action}", 6)
    )
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['round'](self, self.child.process(data))\n"
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if separate_table:
        assert order[:5] == rows[:5]
        assert not state.body_group
    else:
        assert order[2].unit_id == "round_off"


@pytest.mark.parametrize(
    ("binding", "parameter", "setup"),
    [
        ("from .children import Child", ", Child=Clean", "self.child = Child()"),
        ("from .children import Child as Kid", ", Kid=Clean", "self.child = Kid()"),
        ("from . import children as kids", ", kids=other", "self.child = kids.Child()"),
        ("from . import children as kids", "", "kids = other; self.child = kids.Child()"),
        ("from .children import Child", "", "other.child = Child(); self.child = Clean()"),
    ],
)
async def test_a_shadowed_constructor_does_not_select_an_unrelated_child_method(
    binding: str, parameter: str, setup: str
) -> None:
    state, rows = _job_case(setup)
    rows[2].body = rows[2].body.replace("handlers):", f"handlers{parameter}):")
    rows.append(_unit("api", "", binding, 1, "other"))
    rows.append(
        _unit(
            "children",
            "Child::process",
            "    def process(self, data): return self.handlers['round'](self, data)",
            6,
        )
    )
    rows[0].body = (
        "    def apply_rules(self, data): "
        "return self.handlers['round'](self, self.child.process(data))\n"
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]


@pytest.mark.parametrize(
    ("argument", "change", "source", "matches"),
    [
        ("", "if data is None: data = self.data", "data", True),
        ("None", "if data is None: data = self.data", "data", True),
        ("{'base': 11}", "if data is None: data = self.data", "data", False),
        ("data={'base': 11}", "if data is None: data = self.data", "data", False),
        ("", "self.data = {'base': 11}", "self.data", False),
        ("", "if data is None: return 7", "self.data", False),
        ("", "if self.data: raise ValueError()", "self.data", False),
        ("", "data = self.data\n        if data is False: return 7", "data", True),
        ("", "data = self.data\n        if data is not None: return 7", "data", False),
        ("", "if data is None: return 7\n        data = self.data", "data", False),
        ("", "self.data.clear()", "self.data", False),
        ("", "data = self.data; del data['round']", "data", False),
        ("", "data = self.data; data.update(base=11)", "data", False),
    ],
)
async def test_a_loop_must_keep_the_constructor_mapping_until_it_collects_handlers(
    argument: str, change: str, source: str, matches: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data=None):\n"
        f"        {change}\n"
        f"        pairs = [(self.handlers[k], v) for k, v in {source}.items()]\n"
        "        for transform, value in pairs:\n"
        "            return transform(self, value)",
        10,
    )
    rows[0].via = "both"
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}").replace("[]", argument)
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("inherited", [True, False])
@pytest.mark.parametrize(
    ("change", "forwarded"),
    [
        ("pass", True),
        ("self.value = self.data['round']", True),
        ("self.data = {'base': 11}", False),
        ("data.clear()", False),
        ("self.prepare()", False),
        ("other = self; other.prepare()", False),
        ("prepare = self.prepare; prepare()", False),
        ("configure(self)", False),
    ],
)
async def test_a_constructor_can_change_the_mapping_before_dispatch(
    inherited: bool, change: str, forwarded: bool
) -> None:
    if inherited:
        params = "data, meter, handlers"
        state, rows, base = _base_case(
            params,
            params,
            f"self.data = data; self.meter = meter; self.handlers = handlers; {change}",
        )
        rows.append(base)
    else:
        state, rows = _job_case(change)
    rows.extend(
        [
            _unit(
                "api",
                "Job::prepare",
                "    def prepare(self): self.data = {'base': self.data.pop('round')}",
                21,
            ),
            _unit("api", "configure", "def configure(job): job.prepare()", 24),
        ]
    )
    rows[0] = _loop_entry()
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if forwarded:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("body", "matches"),
    [
        ("return fn(self, v)", True),
        ("result = fn(self, v) or ()\n            return result", True),
        ("if v not in data: continue\n            return fn(self, v)", False),
        ("if data: return fn(self, v)", False),
        ("break\n            return fn(self, v)", False),
        ("return data and fn(self, v)", False),
        ("return fn(self, v) if data else self.default", False),
    ],
)
async def test_the_first_iteration_must_call_the_collected_handler(
    body: str, matches: bool
) -> None:
    state, rows = _job_case("self.default = 7")
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n"
        "        pairs = [(self.handlers[k], v) for k, v in self.data.items()]\n"
        "        for fn, v in pairs:\n"
        f"            {body}\n"
        "        return self.default",
        10,
    )
    rows[0].via = "both"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query, k=3)
    if matches:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:3] == rows[:3]
        assert not state.body_group


@pytest.mark.parametrize(
    ("collection", "matches"),
    [
        ("pairs = [] if self.default else ITEMS", False),
        ("pairs = [] if self.data is not None else ITEMS", False),
        ("pairs = [] if self.data is True or self.default else ITEMS", False),
        ("pairs = [] if self.data is True or self.data is False else ITEMS", True),
        ("pairs = [] if self.data is None else ITEMS", True),
        ("pairs = self._pairs\n        if pairs is None: pairs = self._pairs = ITEMS", False),
        ("pairs = ITEMS\n        if data:", False),
    ],
)
async def test_an_empty_collection_or_an_outer_guard_can_skip_dispatch(
    collection: str, matches: bool
) -> None:
    state, rows = _job_case("self.default = 7; self._pairs = []")
    expression = "[(self.handlers[k], v) for k, v in self.data.items()]"
    indent = "    " if collection.endswith(":") else ""
    rows[0] = _unit(
        "api",
        "Job::apply_rules",
        "    def apply_rules(self, data):\n"
        f"        {collection.replace('ITEMS', expression)}\n"
        f"        {indent}for fn, v in pairs:\n"
        f"            {indent}return fn(self, v)\n"
        "        return self.default",
        10,
    )
    rows[0].via = "both"
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query, k=3)
    if matches:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:3] == rows[:3]
        assert not state.body_group


@pytest.mark.parametrize(
    ("setup", "matches"),
    [
        ("_pairs = field(default=None, init=False)", True),
        ("_pairs = []", False),
        ("_pairs = field(default_factory=list, init=False)", False),
        ("def __attrs_post_init__(self): self._pairs = []", False),
    ],
)
async def test_a_generated_cache_can_skip_the_first_collection(setup: str, matches: bool) -> None:
    state, rows = _job_with_outline()
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    @define\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict\n"
        "        meter: Meter\n"
        f"        {setup}\n"
        "        def apply_rules(self, values):\n"
        "            pairs = self._pairs\n"
        "            if pairs is None:\n"
        "                pairs = self._pairs = [(self.RULES[k], v) for k, v in self.data.items()]\n"
        "            for fn, v in pairs:\n"
        "                return fn(self, v)\n"
        "            return 7\n"
        "    return Runner",
        5,
    )
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query, k=3)
    if matches:
        assert order[2].unit_id == "round_off"
    else:
        assert order[:3] == rows[:3]
        assert not state.body_group


@pytest.mark.parametrize(
    ("guard", "matches"),
    [
        ("if child: continue", False),
        ("if child: break", False),
        ("if child: return", False),
        ("if other is None: other = self", True),
    ],
)
async def test_a_nested_loop_can_skip_the_handler_after_lookup(guard: str, matches: bool) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 25
    rows[3] = _factory_loop(
        "        def process(self, parts):\n"
        "            other = None\n"
        "            table = self.RULES\n"
        "            for key, child in parts.items():\n"
        "                if key not in table: continue\n"
        "                transform = table[key]\n"
        f"                {guard}\n"
        "                yield transform(other, child)"
    )
    rows[9].body = "def bundle(job, bundle): return job.process(bundle)\n"
    order = await _order(state, rows, _CALLBACK)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("change", "matches"),
    [
        ("value = data['round']", True),
        ("data.clear(); data['base'] = 42", False),
        ("alias = data; alias.clear()", False),
        ("rewrite(data)", False),
        ("def change(): data.clear()\n        change()", False),
        ("box = Holder(); box.value = data; box.value.clear()", False),
    ],
)
async def test_a_factory_closure_can_change_the_mapping_before_construction(
    change: str, matches: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry()
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        "    def plan(data, meter):\n"
        f"        {change}\n"
        "        return Job(data, meter, handlers=handlers)\n"
        "    return plan",
        5,
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("decorator", "hook"), [("dataclass", "__post_init__"), ("define", "__attrs_post_init__")]
)
@pytest.mark.parametrize(
    ("change", "matches"),
    [
        ("value = self.data['round']; self.other = value", True),
        ("resource = reader.load(self.data); ident = identify(self.data)", True),
        ("self.data = {'base': self.data['round']}", False),
        ("alias = self.data; alias.clear()", False),
        ("self.data.pop('round')", False),
        ("self.data['base'] = self.data.pop('round')", False),
        ("rewrite(self.data)", False),
        ("unused = dict.clear(self.data)", False),
        ("self.prepare()", False),
        ("rewrite(self)", False),
        ("box = Holder(); box.mapping = self.data; box.mapping.clear()", False),
    ],
)
async def test_a_generated_initializer_can_change_the_mapping_before_dispatch(
    decorator: str, hook: str, change: str, matches: bool
) -> None:
    state, rows = _job_with_outline()
    rows[0] = _loop_entry()
    rows[0].body = rows[0].body.replace("self.handlers", "self.RULES")
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    @{decorator}\n"
        "    class Runner(Job):\n"
        "        RULES = dict(handlers)\n"
        "        data: dict\n"
        "        meter: Meter\n"
        f"        def {hook}(self): {change}\n"
        "    return Runner",
        5,
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].start_line = rows[6].end_line = 18
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("params", "update", "matches"),
    [
        ("data, meter", "job.other = 3", True),
        ("data, meter", "job.data = {'base': 11}", False),
        ("options, meter, data={'base': 11}", "job.other = 3", False),
    ],
)
async def test_the_job_must_keep_the_leading_closure_argument(
    params: str, update: str, matches: bool
) -> None:
    state, rows = _job_case("pass")
    rows[0] = _loop_entry()
    rows[3] = _unit(
        "plans",
        "build",
        "def build(handlers):\n"
        f"    def plan({params}):\n"
        "        job = Job(data=data, meter=meter, handlers=handlers)\n"
        f"        {update}\n"
        "        return job\n"
        "    return plan",
        5,
    )
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[6].body = rows[6].body.replace("'bundle': ops.bundle", "'base': ops.fixed_round")
    query = _CALLBACK.replace("{'bundle': {'round': 2}}", "{'round': 2}")
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("copied", "location"),
    [
        (False, "handler"),
        (False, "item"),
        (True, "handler"),
        (False, "process"),
        (True, "copy"),
        (True, "execute"),
        (True, "copied job"),
    ],
)
@pytest.mark.parametrize(
    ("change", "matches"),
    [
        ("MAPPING['base'] = MAPPING.pop('round')", False),
        ("alias = MAPPING; alias.clear()", False),
        ("other = {}; other['base'] = MAPPING.get('round')", True),
    ],
)
async def test_nested_dispatch_must_keep_the_original_mapping(
    copied: bool, location: str, change: str, matches: bool
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 35
    rows[6].body = rows[6].body.replace("ops.round_off", "ops.round_off, 'base': ops.fixed_round")
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)

    def setup(site: str, mapping: str) -> str:
        return change.replace("MAPPING", mapping) if site == location else "pass"

    if copied:
        worker = (
            "        def copy(self, data):\n"
            f"            {setup('copy', 'data')}\n"
            "            return self.__class__(data, self.meter)\n"
            "        def execute(self):\n"
            f"            {setup('execute', 'self.data')}\n"
            "            return list(self.apply_rules([]))"
        )
        action = (
            "nested = job.copy(data=parts)\n"
            f"    {setup('copied job', 'nested.data')}\n"
            "    return nested.execute()"
        )
    else:
        worker = (
            "        def process(self, parts):\n"
            f"            {setup('process', 'parts')}\n"
            "            table = self.RULES\n"
            "            for key, child in parts.items():\n"
            "                transform = table[key]\n"
            "                yield transform(self, child)"
        )
        action = "return job.process(parts)"
    rows[3] = _factory_loop(worker)
    query = _CALLBACK
    body = f"    {setup('handler', 'parts')}\n    {action}"
    if location == "item":
        query = query.replace("{'round': 2}", "[{'round': 2}]")
        body = (
            "    for index, item in enumerate(parts):\n"
            f"        {setup('item', 'item')}\n"
            "        yield from job.process(item)"
        )
    rows[9] = _unit("ops", "bundle", f"def bundle(job, parts):\n{body}", 12)
    rows[9].via = "both"
    order = await _order(state, rows, query)
    if matches:
        assert [u.unit_id for u in order[2:4]] == ["bundle", "round_off"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize("change", ["pass", "selected['base'] = selected.pop('round')"])
async def test_a_generated_copy_can_change_the_mapping_returned_by_setdefault(change: str) -> None:
    state, rows = _job_with_outline()
    rows[6].start_line = rows[6].end_line = 35
    rows[6].body = rows[6].body.replace("ops.round_off", "ops.round_off, 'base': ops.fixed_round")
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[3] = _factory_loop(
        "        def copy(self, **changes):\n"
        "            selected = changes.setdefault('data', self.data)\n"
        f"            {change}\n"
        "            for attr, name in fields:\n"
        "                if name not in changes: changes[name] = getattr(self, attr)\n"
        "            return self.__class__(**changes)\n"
        "        def execute(self): return list(self.apply_rules([]))"
    )
    source = rows[3].body.replace("    class Runner", "    @define\n    class Runner")
    rows[3].body = source.replace(
        "def __init__(self, data, meter): self.data = data; self.meter = meter",
        "data: dict\n        meter: Meter",
    )
    rows[3].end_line += 2
    rows[9].body = "def bundle(job, parts): return job.copy(data=parts).execute()\n"
    order = await _order(state, rows, _CALLBACK)
    if change == "pass":
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group


@pytest.mark.parametrize(
    ("collected", "passed", "reentry", "matches"),
    [
        ("v", "value", "[]", True),
        ("v", "value", "[], None", True),
        ("v", "value", "[], options=None", True),
        ("v", "value", "[], {'base': 11}", False),
        ("v", "value", "[], options={'base': 11}", False),
        ("v", "value", "[], **overrides", False),
        ("{'base': 11}", "value", "[]", False),
        ("v", "{'base': 11}", "[]", False),
    ],
)
async def test_reentry_must_use_the_value_collected_for_the_nested_key(
    collected: str, passed: str, reentry: str, matches: bool
) -> None:
    state, rows = _case(callback=True)
    rows[6].start_line = rows[6].end_line = 30
    rows[6].body = rows[6].body.replace("ops.round_off", "ops.round_off, 'base': ops.fixed_round")
    rows[4] = _unit("ops", "fixed_round", "def fixed_round(job, value): return 7", 3)
    rows[3] = _factory_loop(
        "        def copy(self, data): return self.__class__(data, self.meter)\n"
        f"        def execute(self): return list(self.apply_rules({reentry}))"
    )
    rows[3].body = (
        rows[3]
        .body.replace(
            "def apply_rules(self, data):",
            "def apply_rules(self, data, options=None):\n"
            "            if options is None: options = self.data",
        )
        .replace("v) for k, v in self.data.items()", f"{collected}) for k, v in options.items()")
        .replace("transform(self, value)", f"transform(self, {passed})")
    )
    rows[3].end_line += 1
    rows[9].body = "def bundle(job, parts): return job.copy(data=parts).execute()\n"
    order = await _order(state, rows, _CALLBACK)
    if matches:
        assert [u.unit_id for u in order[2:5]] == ["bundle", "round_off", "Meter::add_fee"]
    else:
        assert order[:5] == rows[:5]
        assert not state.body_group

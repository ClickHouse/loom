"""Every label scope render follows the rows the request reads.

A read names no per-item mode: each render of `label_scope` that takes one (`per_item`,
typed `per_item_scope.Rows`) renders under at most the rows its request's per-item scope
reads (`per_item_scope.rows_served`), so a call that passes none reads what the request
serves. A render added with a `per_item` of its own fails the census below until it is
checked here too.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, get_type_hints

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows

SHADOW = "n~derived"
WRITER = "sa:x"
# Set 9 carries items the caller's check admits; set 11's items a collection limit refuses,
# so it is read on the caller's own rows alone.
SCOPE = LabelScope(
    targets=("n",),
    shadows={SHADOW: (7, 9)},
    per_item={SHADOW: frozenset({9})},
    own_only={SHADOW: frozenset({11})},
    own_actor=WRITER,
    org="o",
)
TABLE = "loom.memory"
ROWS = [
    {"namespace": "n", "label_set_id": 0, "actor": "sa:w"},
    {"namespace": SHADOW, "label_set_id": 7, "actor": "sa:w"},
    {"namespace": SHADOW, "label_set_id": 9, "actor": "sa:w"},
    {"namespace": SHADOW, "label_set_id": 9, "actor": WRITER},
    {"namespace": SHADOW, "label_set_id": 11, "actor": WRITER},
]


def _admits(per_item: Rows | None) -> Any:
    mode = {} if per_item is None else {"per_item": per_item}
    return [label_scope.admits(r, SCOPE, table=TABLE, **mode) for r in ROWS]


def _namespaces_sql(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    return label_scope.namespaces_sql(SCOPE, params, table=TABLE, **mode), params


def _key_sql(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    return label_scope.key_sql(SCOPE, params, table=TABLE, **mode), params


def _fill(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    sql = "SELECT 1 WHERE /*label*/ AND x IN (SELECT 1 WHERE /*key*/)"
    return label_scope.fill(sql, SCOPE, params, table=TABLE, **mode), params


def _pg(render: Callable[..., str]) -> Callable[[Rows | None], Any]:
    def rendered(per_item: Rows | None) -> Any:
        args: list[Any] = []

        def bind(value: Any) -> str:
            args.append(value)
            return f"${len(args)}"

        mode = {} if per_item is None else {"per_item": per_item}
        return render(SCOPE, bind, table=TABLE, **mode), args

    return rendered


def _read_names(per_item: Rows | None) -> Any:
    mode = {} if per_item is None else {"per_item": per_item}
    return label_scope.read_names(SCOPE, **mode)


def _reads_shadows(per_item: Rows | None) -> Any:
    mode = {} if per_item is None else {"per_item": per_item}
    return label_scope.reads_shadows(SCOPE, ["n"], table=TABLE, **mode)


async def _where(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    return await label_scope.where(params, org="o", targets=["n"], table=TABLE, **mode), params


async def _where_pg(per_item: Rows | None) -> Any:
    args: list[Any] = []
    mode = {} if per_item is None else {"per_item": per_item}
    return await label_scope.where_pg(args, org="o", targets=["n"], table=TABLE, **mode), args


async def _terms(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    return await label_scope.terms(params, org="o", targets=["n"], **mode), params


async def _filled(per_item: Rows | None) -> Any:
    params: dict[str, Any] = {}
    mode = {} if per_item is None else {"per_item": per_item}
    sql = "SELECT 1 WHERE /*label*/"
    return await label_scope.filled(sql, params, org="o", targets=["n"], **mode), params


# Each render that takes a mode, called with none (None) or with the one given.
RENDERS: dict[str, Callable[[Rows | None], Any]] = {
    "admits": _admits,
    "namespaces_sql": _namespaces_sql,
    "key_sql": _key_sql,
    "fill": _fill,
    "pg_namespaces": _pg(label_scope.pg_namespaces),
    "pg_key": _pg(label_scope.pg_key),
    "read_names": _read_names,
    "reads_shadows": _reads_shadows,
    "where": _where,
    "where_pg": _where_pg,
    "terms": _terms,
    "filled": _filled,
}


def _taking_a_mode() -> dict[str, Callable[..., Any]]:
    return {
        name: fn
        for name, fn in inspect.getmembers(label_scope, inspect.isfunction)
        if fn.__module__ == label_scope.__name__
        and not name.startswith("_")
        and "per_item" in inspect.signature(fn).parameters
    }


def test_every_render_that_takes_a_mode_is_checked() -> None:
    """Fails when a render of `label_scope` takes a `per_item` this file does not check
    against the request's rows."""
    assert set(_taking_a_mode()) == set(RENDERS)


def test_a_renders_mode_is_the_rows_a_request_reads() -> None:
    """Fails when a render's mode drifts from `per_item_scope.Rows`, the rows an answer's
    `include_per_item` entry names, or reads every row unless a call says otherwise."""
    for name, fn in _taking_a_mode().items():
        assert get_type_hints(fn)["per_item"] is Rows, name
        assert inspect.signature(fn).parameters["per_item"].default is Rows.ADMITTED, name
    assert {r.value for r in Rows} == {"none", "own", "admitted"}


@pytest.fixture(autouse=True)
def loader(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == ("n",)
        return SCOPE

    monkeypatch.setattr(label_scope, "_loader", load)


async def _rendered(render: Callable[[Rows | None], Any], per_item: Rows | None) -> Any:
    out = render(per_item)
    return await out if isinstance(out, Awaitable) else out


@pytest.mark.parametrize("name", sorted(RENDERS))
@pytest.mark.parametrize("rows", list(Rows), ids=[r.value for r in Rows])
async def test_a_call_that_passes_no_mode_renders_under_the_requests_rows(
    name: str, rows: Rows
) -> None:
    """Fails when a render that is passed no mode reads more, or less, than the request's
    rows serve: a call outside a request in that mode renders the same."""
    render = RENDERS[name]
    items = Items.ADMITTED if rows is Rows.ADMITTED else Items.NONE
    with per_item_scope.bound(PerItemScope(items, rows, own_actor=WRITER, counts=True)):
        bound = await _rendered(render, None)
        # A call that asks for more than the request reads is bound to it too.
        wider = await _rendered(render, Rows.ADMITTED)
    assert bound == await _rendered(render, rows)
    assert wider == bound


async def test_the_modes_render_apart() -> None:
    """The check above holds of renders that differ by mode."""
    none, own, every = (_admits(r) for r in (Rows.NONE, Rows.OWN, Rows.ADMITTED))
    assert none == [True, True, False, False, False]
    assert own == [True, True, False, True, True]
    assert every == [True, True, True, True, True]

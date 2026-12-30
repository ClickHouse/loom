"""The additive pool arms (anchor pool, key match, digest descent) apply the fact leg's
read-scope and as-of predicates, so a `read_scope=user|session` read or an as-of replay
cannot be served another user's, another session's, or a later row through them. The legs
that read rows beside the fact leg (the current-state observation, a date difference's
operands, session digests, records, the derived aggregate) bind the read's user, session
and session set in their own statements, and an entity summary and an entity vector, which
store no session, are not read for a search bounded to one."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import retrieval
from server.memory.app.retrieval.side_legs import _search_memory_records
from server.memory.app.search import computed, side_legs
from server.memory.app.search.filters import read_filters
from server.memory.app.search.sql import (
    _anchor_pool_where,
    _digest_descent_where,
    _key_match_where,
    key_match_component_sql,
)
from server.memory.domain.search_sql import identity_bounds
from server.memory.domain.search_types import SearchQuery

# The plain label scope of the namespace the inputs name.
_LABEL = LabelScope(targets=("n",))
# The namespace names the key-match statements read, as the statements bind them here.
_NAMES = "namespace = {ns:String}"

_ARMS = [(_anchor_pool_where, "e."), (_key_match_where, "e."), (_digest_descent_where, "")]


def _input(**extra: Any) -> MemorySearchInput:
    return MemorySearchInput(org="o", namespace="n", agent="a", query="q", **extra)


@pytest.mark.parametrize(("arm", "col"), _ARMS)
def test_each_arm_carries_the_read_scope(arm: Any, col: str) -> None:
    params: dict[str, Any] = {}
    where = " AND ".join(
        arm(
            _input(
                user_id="u1",
                session_id="s1",
                session_ids=["s1", "s2"],
            ),
            params,
            _LABEL,
        )
    )
    assert f"{col}user_id = {{rs_user_id:String}}" in where
    assert f"{col}session_id = {{rs_session_id:String}}" in where
    assert f"{col}session_id IN {{rs_session_ids:Array(String)}}" in where
    assert params["rs_user_id"] == "u1" and params["rs_session_ids"] == ["s1", "s2"]


@pytest.mark.parametrize(("arm", "col"), _ARMS)
def test_a_namespace_read_adds_nothing(arm: Any, col: str) -> None:
    params: dict[str, Any] = {}
    where = " AND ".join(arm(_input(), params, _LABEL))
    assert "rs_" not in where and not any(k.startswith("rs_") for k in params)


@pytest.mark.parametrize(("arm", "col"), _ARMS)
def test_each_arm_keeps_the_layer_type_and_category_of_the_fact_read(arm: Any, col: str) -> None:
    params: dict[str, Any] = {}
    request = _input(scope="shared", memory_type="procedural", category="instructions")
    # This leg reads a second team. Category names belong to that team.
    where = " AND ".join(arm(request, params, LabelScope(targets=("other",))))
    assert f"{col}scope = {{scope:String}}" in where and params["scope"] == "shared"
    assert f"{col}memory_type = {{type:String}}" in where and params["type"] == "procedural"
    assert f"{col}memory_key IN (" in where and "loom.memory_categories FINAL" in where
    assert params["ns"] == "other" and params["category"] == "instructions"

    params = {}
    soft = _input(category="hint", category_soft=True)
    where = " AND ".join(arm(soft, params, _LABEL))
    assert "loom.memory_categories" not in where and "category" not in params
    assert f"{col}memory_type NOT IN " in where and "reflection" in params["non_searchable"]
    assert params["scope"] == "private"


def test_the_component_statement_selects_the_columns_the_predicates_read() -> None:
    sql = key_match_component_sql("TRUE", _NAMES)
    for column in (
        "scope",
        "memory_type",
        "user_id",
        "session_id",
        "created_at",
        "valid_at",
        "invalid_at",
    ):
        assert column in sql


# ------------------------------------------------ the legs beside the fact leg

# A search bounded to one user, one session and a session set, as the gate pins it.
_SCOPED: dict[str, Any] = {
    "user_id": "u1",
    "session_id": "s1",
    "session_ids": ["s1", "s2"],
    "read_scope": "own_session",
}


class _Statements:
    """A client that keeps each statement with its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


def _bound(sql: str, params: dict[str, Any], test: str) -> Any:
    """The value `sql` binds in its `test` of a row column (`session_id =`), under
    whichever parameter name the statement gives it."""
    found = re.search(re.escape(test) + r" \{(\w+):", sql)
    assert found, f"the statement holds no `{test}` term"
    return params[found[1]]


def _query(request: MemorySearchInput) -> SearchQuery:
    """The query the fact leg reads `request` with."""
    return SearchQuery(
        org="o",
        namespace="n",
        **read_filters(request),
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
        query_text="current employer",
    )


def _ctx(request: MemorySearchInput, **extra: Any) -> Any:
    """What the legs beside the fact leg read of a search's context."""
    return SimpleNamespace(
        input=request,
        embedder=SimpleNamespace(model_name="m"),
        namespaces=["n"],
        query_vec=[0.1],
        entity_filter_by_ns={},
        effective_entity_filter=["employer"],
        actual_work={"embedding_calls": 0},
        **extra,
    )


async def _observation(request: MemorySearchInput, monkeypatch: pytest.MonkeyPatch) -> str:
    task = side_legs._launch_observation_leg(_ctx(request, stated_value_update=True))
    assert task is not None
    await task
    return ""


async def _date_difference(request: MemorySearchInput, monkeypatch: pytest.MonkeyPatch) -> str:
    async def _embed(*_a: Any, **_kw: Any) -> list[float]:
        return [0.1]

    monkeypatch.setattr(computed, "bounded_embed", _embed)
    spec = {"operands": ["a", "b"], "to_observation": False}
    ctx = _ctx(request, temporal_diff_cache={}, temporal_diff_spec=spec, obs_date=None)
    assert await computed._maybe_temporal_diff(ctx) is None
    return ""


async def _session_digests(request: MemorySearchInput, monkeypatch: pytest.MonkeyPatch) -> str:
    assert await side_legs._launch_summary_leg(_ctx(request)) == []
    return ""


async def _records(request: MemorySearchInput, monkeypatch: pytest.MonkeyPatch) -> str:
    assert await _search_memory_records(side_legs.get_client(), _query(request)) == []
    return "r."


async def _derived_aggregate(request: MemorySearchInput, monkeypatch: pytest.MonkeyPatch) -> str:
    ctx = _ctx(
        request,
        derived_aggregate_cache={},
        query_shape="aggregational",
        stated_value_update=False,
        parser_derived_intent={"op": "sum", "subject": "user", "predicate": "spent"},
        search_budget=SimpleNamespace(note_llm_call=lambda *_a: None),
        llm_free=True,
    )
    assert await computed._maybe_derived_aggregate(ctx) is None
    return ""


# Each leg run as its search runs it; it answers the alias its statement reads the row by.
_Leg = Callable[[MemorySearchInput, pytest.MonkeyPatch], Awaitable[str]]
# The legs whose hit quotes one row of the fact leg's own table.
_ROW_LEGS = [_observation, _date_difference]
_SIDE_LEGS = [*_ROW_LEGS, _session_digests, _records, _derived_aggregate]


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> _Statements:
    ch = _Statements()
    monkeypatch.setattr(side_legs, "get_client", lambda: ch)
    monkeypatch.setattr(computed, "get_client", lambda: ch)
    return ch


@pytest.mark.parametrize("leg", _SIDE_LEGS)
async def test_each_leg_beside_the_fact_leg_carries_the_read_scope(
    leg: _Leg, statements: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a statement of a leg beside the fact leg leaves out the read's session,
    its session set or its user: the leg's hit would rest on a row outside the read's user
    and session bounds."""
    col = await leg(_input(**_SCOPED), monkeypatch)
    assert statements.calls
    for sql, params in statements.calls:
        assert _bound(sql, params, f"{col}session_id =") == "s1"
        assert _bound(sql, params, f"{col}session_id IN") == ["s1", "s2"]
        assert _bound(sql, params, f"{col}user_id =") == "u1"


@pytest.mark.parametrize("leg", _ROW_LEGS)
async def test_a_row_leg_spells_its_bounds_as_the_fact_leg_does(
    leg: _Leg, statements: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The observation and a date difference's operands read the fact leg's table, so
    their user and session terms are the fact leg's own (`identity_bounds`), values
    included."""
    request = _input(**_SCOPED)
    await leg(request, monkeypatch)
    bound: dict[str, Any] = {}
    terms = identity_bounds(_query(request), bound, alias="")
    assert len(terms) == 3 and statements.calls
    for sql, params in statements.calls:
        assert [term for term in terms if term not in sql] == []
        assert {name: params.get(name) for name in bound} == bound


@pytest.mark.parametrize("leg", _ROW_LEGS)
async def test_a_read_of_no_user_or_session_reads_the_rows_no_user_owns(
    leg: _Leg, statements: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no user named, the observation and a date difference's operands read the rows
    written for no user, of every session."""
    await leg(_input(), monkeypatch)
    assert statements.calls
    for sql, params in statements.calls:
        assert _bound(sql, params, "user_id =") == "-"
        assert "session_id =" not in sql and "session_id IN" not in sql
        assert "session_id" not in params and "session_ids" not in params


@pytest.mark.parametrize("bound", [{"session_id": "s1"}, {"session_ids": ["s1", "s2"]}])
async def test_no_entity_summary_is_read_for_a_search_bounded_to_sessions(
    bound: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entity summary restates one user's memories of every session and stores no
    session its statement could test, so a search bounded to a session or to a session set
    opens no entity-summary leg; one bounded to a user alone does."""
    read: list[str] = []

    async def _present(*_a: Any, **_kw: Any) -> frozenset[str]:
        read.append("vocabulary")
        return frozenset()

    monkeypatch.setattr(retrieval, "summary_entities_present", _present)
    monkeypatch.setattr(side_legs, "get_client", lambda: None)

    def ctx(**scope: Any) -> Any:
        return SimpleNamespace(
            input=_input(user_id="u1", **scope),
            embedder=None,
            namespaces=["n"],
            effective_entity_filter=[],
        )

    assert await side_legs._launch_entity_summary_leg(ctx(**bound)) is None
    assert read == []
    await side_legs._launch_entity_summary_leg(ctx(read_scope="own_user"))
    assert read == ["vocabulary"]


@pytest.mark.parametrize("bound", [{"session_id": "s1"}, {"session_ids": ["s1", "s2"]}])
async def test_no_entity_boost_is_read_for_a_search_bounded_to_sessions(
    bound: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entity vector names its memory's key and stores no session its statement could
    test, so a search bounded to a session or to a session set opens no entity boost; one
    bounded to a user alone does, over that user's vectors."""
    read: list[str | None] = []

    async def _boosts(*, user_id: str | None, **_kw: Any) -> dict[tuple[str, str], float]:
        read.append(user_id)
        return {}

    monkeypatch.setattr(side_legs, "_ann_entity_boosts", _boosts)

    def ctx(**scope: Any) -> Any:
        return _ctx(_input(user_id="u1", **scope), identity_by_ns={})

    assert side_legs._launch_entity_boost(ctx(**bound)) is None
    task = side_legs._launch_entity_boost(ctx(read_scope="own_user"))
    assert task is not None
    await task
    assert read == ["u1"]

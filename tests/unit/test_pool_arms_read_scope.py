"""The additive pool arms (anchor pool, key match, digest descent) apply the fact leg's
read-scope and as-of predicates, so a `read_scope=user|session` read or an as-of replay
cannot be served another user's, another session's, or a later row through them."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.sql import (
    _anchor_pool_where,
    _digest_descent_where,
    _key_match_where,
    key_match_component_sql,
)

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

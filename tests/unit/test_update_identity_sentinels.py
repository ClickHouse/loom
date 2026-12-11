"""memory.update resolves its key with `agent` "*" / "-" and `user_id` /
`session_id` "-" read as unset, as memory.ask does: the SDKs' `Agent.call`
stamps "-" on every call, which must not narrow the key to rows written with
no user and no session."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_common import IdentityName, _Identity
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_crud import (
    MemoryGetInput,
    MemoryListInput,
    MemorySetInput,
    MemoryUpdateInput,
)
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryPromoteInput
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import update as update_mod
from server.operations.registry import ALL_OPERATIONS

_SCOPE = {"org": "o", "namespace": "ns", "agent": "a"}


@pytest.mark.parametrize(
    ("model", "scope", "user", "session"),
    [
        (MemorySetInput, {**_SCOPE, "memory_key": "k", "value": "v"}, "user_id", "session_id"),
        (MemoryGetInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (MemoryHistoryInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (MemoryListInput, _SCOPE, "user_id", "session_id"),
        # A model that declares the two fields again keeps the rule.
        (ContextPackInput, _SCOPE, "user_id", "session_id"),
        (MemoryPromoteInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (
            MemoryCopyToInput,
            {"from_org": "o", "from_namespace": "ns", "memory_key": "k", "to_namespace": "t"},
            "from_user_id",
            "from_session_id",
        ),
    ],
)
def test_an_empty_user_or_session_is_the_absent_one(
    model: Any, scope: dict[str, Any], user: str, session: str
) -> None:
    """A write that sends an empty `user_id` or `session_id` stores the row under `-`,
    and an op that addresses the row by its identity asks for `-` when it is sent one:
    a read, a promotion, and a copy by the source row's user and session. A write that
    kept the empty string stored a row `memory.history`, which reads a version's user as
    `-`, never listed."""
    sent = model(**scope, **{user: "", session: ""})
    assert (getattr(sent, user), getattr(sent, session)) == ("-", "-")
    named = model(**scope, **{user: "u1", session: " "})
    assert (getattr(named, user), getattr(named, session)) == ("u1", " ")


def test_every_op_on_the_shared_identity_model_reads_an_empty_one_as_absent() -> None:
    """The rule is the field's type, which a model that declares `user_id` or
    `session_id` again replaces: one declared as a plain `str` drops it."""
    (rule,) = IdentityName.__metadata__
    plain = [
        f"{op.name}: {op.input_model.__name__}.{field}"
        for op in ALL_OPERATIONS
        if issubclass(op.input_model, _Identity)
        for field in ("user_id", "session_id")
        if rule not in op.input_model.model_fields[field].metadata
    ]
    assert not plain, plain


def test_an_empty_run_id_is_kept() -> None:
    """The rule covers the user and the session only: the run ops read an empty
    `run_id` as sent."""
    assert _Identity(**_SCOPE, run_id="").run_id == ""


async def _resolution_params(**identity: str) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, _sql: str, params: Any = None) -> list[dict[str, Any]]:
            seen.append(params)
            return [{"memory_id": "m"}]

    inp = MemoryUpdateInput(org="o", namespace="ns", memory_key="k", value="v", **identity)
    await update_mod.live_rows_for_key(inp, _CH())
    return seen[0]


@pytest.mark.parametrize(
    "identity",
    [
        {"agent": "-", "user_id": "-", "session_id": "-"},
        {"agent": "*", "user_id": "-", "session_id": "-"},
        {"agent": "", "user_id": "", "session_id": ""},
    ],
)
async def test_the_identity_sentinels_resolve_the_key_namespace_wide(identity):
    params = await _resolution_params(**identity)
    assert not {"agent", "user_id", "session_id"} & params.keys()


async def test_a_user_or_session_star_is_a_literal_value_as_in_ask():
    params = await _resolution_params(user_id="*", session_id="*")
    assert (params["user_id"], params["session_id"]) == ("*", "*")


async def test_a_named_identity_still_narrows_the_key():
    params = await _resolution_params(agent="writer", user_id="u1", session_id="s1")
    assert (params["agent"], params["user_id"], params["session_id"]) == ("writer", "u1", "s1")

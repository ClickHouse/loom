"""The op registry refuses a duplicate op name or MCP tool name at import, and a
`keeps_answer=no_dry_run` on an op whose input takes no boolean `dry_run`.

`OPERATIONS_BY_NAME` (and MCP's tool map) is a dict over the registry, so a
second declaration under the same name — or two names that derive the same
`loom_<name>` tool — would silently shadow the first on every transport. The rule
reads `dry_run` from the input, so on an op without the field it would keep every
call's replay.
"""

from __future__ import annotations

import dataclasses

import pytest
from pydantic import BaseModel

from server.operations.base import Operation, Role, no_dry_run
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME, index_by_name


class _M(BaseModel):
    pass


async def _h(inp: _M) -> _M:
    return inp


def _op(name: str) -> Operation:
    return Operation(
        name=name,
        input_model=_M,
        output_model=_M,
        handler=_h,
        idempotent=True,
        required_role=Role.VIEWER,
    )


def test_the_registry_indexes_every_op_once() -> None:
    assert len(OPERATIONS_BY_NAME) == len(ALL_OPERATIONS)
    assert len({op.mcp_tool_name for op in ALL_OPERATIONS}) == len(ALL_OPERATIONS)


def test_a_duplicate_op_name_is_refused() -> None:
    with pytest.raises(ValueError, match="declared twice"):
        index_by_name([_op("x.get"), _op("x.get")])


def test_two_names_deriving_one_tool_name_are_refused() -> None:
    with pytest.raises(ValueError, match="share the MCP tool name 'loom_a_b_c'"):
        index_by_name([_op("a.b_c"), _op("a_b.c")])


def test_an_explicit_tool_name_counts() -> None:
    renamed = dataclasses.replace(_op("q.find"), mcp_tool="loom_x_get")
    with pytest.raises(ValueError, match="share the MCP tool name"):
        index_by_name([_op("x.get"), renamed])


class _DryText(BaseModel):
    dry_run: str = ""


class _Dry(BaseModel):
    dry_run: bool = False


@pytest.mark.parametrize("model", [_M, _DryText])
def test_a_dry_run_switch_needs_a_boolean_dry_run_field(model: type[BaseModel]) -> None:
    op = dataclasses.replace(_op("x.set"), input_model=model, keeps_answer=no_dry_run)
    with pytest.raises(ValueError, match="'x.set' declares keeps_answer=no_dry_run"):
        index_by_name([op])


def test_a_dry_run_switch_on_a_boolean_dry_run_field_is_admitted() -> None:
    op = dataclasses.replace(_op("x.set"), input_model=_Dry, keeps_answer=no_dry_run)
    assert index_by_name([op]) == {"x.set": op}

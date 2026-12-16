"""A `code.read` call in the built-in Read tool's words reads the range it names over MCP."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.api.models_read import CodeReadInput
from server.code.app.read import _request_ranges
from server.core.errors import ValidationError
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.arg_check import ignored_block
from server.transport.mcp_call import _scope_arguments
from server.transport.mcp_defaults import READ_TOOL_LINES


def _ranges(arguments: dict[str, Any]) -> list[tuple[str, int, int]]:
    """The ranges the op reads for an MCP call with these arguments."""
    _scope_arguments("code.read", arguments, None, False)
    assert ignored_block(OPERATIONS_BY_NAME["code.read"], arguments) == {}
    return _request_ranges(CodeReadInput.model_validate(arguments))


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        # The calls the op refused before: a first line and a line count.
        ({"path": "server/llm/client.py", "offset": 198, "limit": 12}, (198, 209)),
        ({"path": "server/code/app/index/ingest.py", "offset": 542, "limit": 46}, (542, 587)),
        # A path alone reads from the top, as many lines as the Read tool would.
        ({"path": "server/knowledge/api/models_sources.py"}, (1, READ_TOOL_LINES)),
        ({"path": "a.py", "offset": 40}, (40, 40 + READ_TOOL_LINES - 1)),
        ({"path": "a.py", "limit": 5}, (1, 5)),
        # A zero offset is the first line; digits sent as text are numbers.
        ({"path": "a.py", "offset": 0, "limit": 3}, (1, 3)),
        ({"path": "a.py", "offset": "7", "limit": "2"}, (7, 8)),
    ],
)
def test_a_read_tool_call_reads_the_range_it_names(
    arguments: dict[str, Any], expected: tuple[int, int]
) -> None:
    assert _ranges(arguments) == [(arguments["path"], *expected)]


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "a.py", "start_line": 3, "offset": 9, "limit": 2},
        {"path": "a.py", "end_line": 3, "offset": 9},
        {"ranges": ["a.py:1-2"], "offset": 9},
        {"prefix": "server/", "offset": 9},
        {"offset": 9, "limit": 2},
        {"path": "a.py", "offset": -1.5},
        {"path": "a.py", "limit": 0},
        {"path": "a.py", "offset": True},
    ],
)
def test_a_call_that_names_its_own_range_or_no_path_is_left_alone(
    arguments: dict[str, Any],
) -> None:
    before = dict(arguments)
    _scope_arguments("code.read", arguments, None, False)
    assert arguments == before


def test_another_op_keeps_its_offset_and_limit() -> None:
    arguments = {"path": "a.py", "offset": 3, "limit": 2}
    _scope_arguments("code.outline", arguments, None, False)
    assert arguments == {"path": "a.py", "offset": 3, "limit": 2}


def test_a_path_alone_was_refused_by_the_op_itself() -> None:
    """Over HTTP the op keeps its own words: a path with no start line is refused."""
    with pytest.raises(ValidationError, match="Provide ranges or path and start_line"):
        _request_ranges(CodeReadInput.model_validate({"path": "a.py"}))

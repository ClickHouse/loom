"""A source whose spec declares named live operations adds no tool and no op. The
registry is built at import and no handler adds to it: a spec's operations reach the
server only as the `live_ops` word in a qualification report and a declared contract. So
after a worker turn records both, every toolset's `tools/list`, in every schema profile,
is the same, byte for byte, and the registry holds the ops it held."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.knowledge.app import conformance
from server.knowledge.domain import source_contract
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import MCP_TOOLSETS
from server.settings import settings
from server.transport import mcp_tools
from server.transport.mcp_schemas import (
    DEFAULT_SCHEMA_PROFILE,
    PLUGIN_SCHEMA_PROFILES,
    SCHEMA_PROFILES,
)
from tests.unit import test_source_worker_ops as ops
from tests.unit.test_source_worker_ops import world as world  # the fixture

NAMED = 10


def _listings(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """Every toolset's `tools/list` in every schema profile, as the bytes a client reads."""
    monkeypatch.setattr(settings, "mcp_code_tools", True)
    monkeypatch.setattr(settings, "mcp_schema_profile", DEFAULT_SCHEMA_PROFILE)
    out = {}
    for toolset in MCP_TOOLSETS:
        for profile in (*SCHEMA_PROFILES, *PLUGIN_SCHEMA_PROFILES):
            listing = asyncio.run(
                mcp_tools._tools_descriptor(schema_profile=profile, toolset=toolset)
            )
            out[toolset, profile] = json.dumps(listing, sort_keys=True)
    return out


def test_a_spec_with_named_operations_lists_no_new_tool(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _listings(monkeypatch)
    names = sorted(OPERATIONS_BY_NAME)
    world.assign()
    claim = ops._claim().claim
    report = ops._qualification()
    live = source_contract.WORDS.index("live_ops")
    report["results"][live] = {"word": "live_ops", "outcome": "proven", "fixture": "fixtures"}
    declared = {
        "data_sets": [{"name": f"op-{n}", "words": ["listing", "live_ops"]} for n in range(NAMED)]
    }
    assert ops._done(claim, qualification=report, contract=declared).qualification == "stored"
    stored = world.detail()
    assert len(stored[conformance.CONTRACT_KEY]["contract"]["data_sets"]) == NAMED
    after = _listings(monkeypatch)
    assert after.keys() == before.keys() and len(before) >= len(MCP_TOOLSETS)
    for key, listing in before.items():
        assert after[key] == listing, key
    assert sorted(OPERATIONS_BY_NAME) == names

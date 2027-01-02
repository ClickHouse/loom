"""context.pack `omit_abstained`: an abstaining search's `memories` and `decisions`
sections print nothing and take none of the budget; their meta keeps the verdict."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom.context import ContextClient

from server.memory.api.models_context import ContextPackInput
from server.memory.app.context_pack import handle_context_pack
from server.transport.lean_results import mcp_op_result
from tests.unit.test_context_pack_decisions import (
    _DECISION,
    _FACT,
    _as_read,
    _dead_other_sections,
    _search_stub,
)
from tests.unit.test_sdk_context_offload import _Agent


@pytest.fixture
def pack(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Pack a search that serves one fact and one decision, abstaining or not."""
    _dead_other_sections(monkeypatch)

    async def records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {"d1": _as_read({"scenario": "pick a store", "outcome": "ClickHouse"})}

    monkeypatch.setattr("server.memory.app.decision._decision_records", records)

    def run(*, abstain: bool, **more: Any) -> Any:
        monkeypatch.setattr(
            "server.memory.app.search.handle_memory_search",
            _search_stub([_FACT, _DECISION], abstain=abstain),
        )
        asked = ContextPackInput(org="o", namespace="ns", agent="a", query="which store", **more)
        return asyncio.run(handle_context_pack(asked))

    return run


def test_an_abstaining_search_still_prints_both_sections_by_default(pack: Any) -> None:
    out = pack(abstain=True)
    assert "deploys are Tue/Thu" in out.sections["memories"]
    assert "ClickHouse" in out.sections["decisions"]


def test_omitting_prints_neither_section_and_keeps_the_verdict(pack: Any) -> None:
    out = pack(abstain=True, omit_abstained=True)
    assert "memories" not in out.sections and "decisions" not in out.sections
    assert "deploys are Tue/Thu" not in out.rendered and "ClickHouse" not in out.rendered
    assert not {block.section for block in out.blocks} & {"memories", "decisions"}
    for name in ("memories", "decisions"):
        meta = out.section_meta[name]
        assert (meta["abstain"], meta["abstain_reason"]) == (True, "low_confidence")
        assert (meta["citations"], meta["char_count"]) == ([], 0)


def test_mcp_keeps_the_verdict_of_a_bundle_the_omission_left_empty(pack: Any) -> None:
    out = pack(abstain=True, omit_abstained=True)
    assert out.rendered == ""
    answer = out.model_dump(mode="json")
    sent = mcp_op_result("context.pack", answer, {"omit_abstained": True}, None)
    assert sent == {
        "rendered": "",
        "abstain": True,
        "retrieval_risk": out.section_meta["memories"]["retrieval_risk"],
    }


def test_omitting_changes_nothing_when_the_search_answers(pack: Any) -> None:
    served = pack(abstain=False)
    out = pack(abstain=False, omit_abstained=True)
    assert out.rendered == served.rendered
    assert out.section_meta == served.section_meta


def test_the_sdk_sends_omit_abstained_only_when_true() -> None:
    agent = _Agent()
    client = ContextClient(agent)
    asyncio.run(client.pack("can I deploy on Friday", omit_abstained=True))
    asyncio.run(client.pack("can I deploy on Friday"))
    (_, strict), (_, plain) = agent.transport.calls
    assert strict == {**plain, "omit_abstained": True}
    assert "omit_abstained" not in plain

"""An unrelated query against a running server: `omit_below_threshold` leaves memory.search
with no row, `omit_abstained` leaves context.pack without the section, and a call that
sends neither is answered as before."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("strict-abstain")
ROWS = {
    "deploy/window": "deploys go out on Tuesday and Thursday mornings",
    "deploy/owner": "the release captain owns the deploy checklist",
    "deploy/rollback": "a rollback restores the previous container image",
}
UNRELATED = "zqxv quokka habitats in western australia"


async def test_an_unrelated_query_can_be_answered_with_nothing(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"strict-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        for key, value in ROWS.items():
            await a.memory.set(key, value, memory_type="semantic")
        search = {"org": ORG, "namespace": ns, "agent": "w", "query": UNRELATED}

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            return await a.transport.post(f"/v1/{op}", body)

        async def all_three() -> dict[str, Any]:
            out = await post("memory.search", search)
            return out if len(out["results"]) == len(ROWS) else {}

        served = await eventually(all_three, description="the search serves the three rows")
        assert served["abstain"] and served["abstain_code"] == "below_threshold"
        assert all(hit["below_threshold"] for hit in served["results"])
        assert "below_threshold_dropped" not in served

        out = await post("memory.search", {**search, "omit_below_threshold": True})
        assert out["results"] == []
        assert out["below_threshold_dropped"] == len(ROWS)
        for name in ("abstain", "abstain_code", "abstain_reason"):
            assert out[name] == served[name]
        assert "omit_below_threshold" not in out.get("ignored_args", [])

        pack = {**search, "only_sections": ["memories", "decisions"]}
        full = await post("context.pack", pack)
        assert "Tuesday" in full["rendered"]
        strict = await post("context.pack", {**pack, "omit_abstained": True})
        assert strict["rendered"] == "" and "memories" not in strict["sections"]
        meta = strict["section_meta"]["memories"]
        assert meta["abstain"] is True
        assert meta["abstain_reason"] == full["section_meta"]["memories"]["abstain_reason"]
        assert "omit_abstained" not in strict.get("ignored_args", [])

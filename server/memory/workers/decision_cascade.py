"""Lineage backfill: gives each standing mined decision with no lineage edge of its own the
edge its citation names. A pass backfills a namespace after a write there, after a pass
that stopped at its row bound, or every six hours (`server.memory.app.decision_cascade`;
docs/architecture/decision-lineage.md)."""

from __future__ import annotations

from typing import Any

WORKER = "decision_cascade"


async def run_pass() -> dict[str, Any]:
    from server.memory.app import decision_cascade

    return await decision_cascade.run(WORKER)

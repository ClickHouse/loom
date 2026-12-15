"""Lineage backfill and review reconcile: gives each standing mined decision with no lineage
edge of its own the edge its citation names, and repairs each decision whose attestation
disagrees with its review records. A pass backfills a namespace after a write there, after
a pass that stopped at its row bound, or every six hours; its review leg reads the
decisions with a review record written since its last pass, and stores the record of each
attestation no record explains (`review_records_backfilled`)
(`server.memory.app.decision_cascade`; docs/architecture/decision-lineage.md,
docs/architecture/memory-architecture.md "Decision reviews")."""

from __future__ import annotations

from typing import Any

WORKER = "decision_cascade"


async def run_pass() -> dict[str, Any]:
    from server.memory.app import decision_cascade

    return await decision_cascade.run(WORKER)

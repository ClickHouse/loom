"""Cause authority in `code.bisect_candidates` on a live tracker database and link store,
in this process (`tests/integration/_bisect_links.py`): a tracker `caused_by` edge,
which carries no provenance, is a lead the bisect ranks, never a named culprit, and a
strong `caused_by` link a caller reads names the culprit. A defect these fail on: an
edge read as the culprit, which skips the scan and the fix candidate's read; a lead
dropped because no stored document holds its pull request; or a strong link the read
path loses between the link tables and the ranking.

The leakage half, a link whose owner the caller cannot read, is in
`test_cross_principal_leakage.py`."""

from __future__ import annotations

import pytest

from tests.integration._bisect_links import PR, answer, blame
from tests.integration._tracker_contract_db import TrackerContractDb

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]


async def test_a_tracker_edge_alone_is_a_lead_and_a_strong_link_names_the_culprit(
    bisect_world: TrackerContractDb,
) -> None:
    db = bisect_world
    edge = await answer(db)
    await blame(db, "pub")
    linked = await answer(db)

    assert edge["verdict"] != "graph_named" and edge["named_by_graph"] == []
    assert PR in edge["issue"]["caused_by"]  # the record holds the edge
    (lead,) = [c for c in edge["candidates"] if c["pr_number"] == PR]
    assert lead["named_by"] == "caused_by_lead" and lead["why"][0] == "caused_by_lead"
    assert lead["url"].endswith(f"/pull/{PR}")
    assert linked["verdict"] == "graph_named" and linked["named_by_graph"] == [PR]
    assert [(c["pr_number"], c["named_by"]) for c in linked["candidates"]] == [
        (PR, "caused_by_edge")
    ]

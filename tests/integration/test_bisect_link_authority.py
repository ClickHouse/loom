"""Cause authority in `code.bisect_candidates` on a live tracker database and link store,
in this process (`tests/integration/_bisect_links.py`): a tracker `caused_by` edge,
which carries no provenance, is a lead the bisect ranks, never a named culprit, and a
strong `caused_by` link a caller reads names the culprit. A source's verdict block
naming the pull request writes that link: strong by the author a trust entry names, a
lead by any other account, a listed author the entry does not name among them, though
`caused_by` is a strong relation. A defect these fail on: an edge read as the culprit,
which skips the scan and the fix candidate's read; a lead dropped because no stored
document holds its pull request; a block link the read path loses between the link
tables and the ranking; or a block link lifted past its lead ceiling by the relation's
authority class.

The leakage half, a link whose owner the caller cannot read, is in
`test_cross_principal_leakage.py`."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._bisect_links import PR, REVIEW, TRIAGE, answer, blame, verdict
from tests.integration._bisect_links import edgeless_world as edgeless_world  # the fixture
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


async def test_a_verdict_block_by_the_trusted_author_names_the_culprit(
    edgeless_world: TrackerContractDb, ch_client: Any
) -> None:
    db = edgeless_world
    before = await answer(db)
    await verdict(db, ch_client, TRIAGE)
    named = await answer(db)

    # Before the block nothing names PR 41: the fusion's window may rank it, unmarked
    assert before["named_by_graph"] == [] and before["verdict"] != "graph_named"
    assert all("named_by" not in c for c in before["candidates"])
    assert named["verdict"] == "graph_named" and named["named_by_graph"] == [PR]
    assert [(c["pr_number"], c["named_by"]) for c in named["candidates"]] == [
        (PR, "caused_by_edge")
    ]


@pytest.mark.parametrize("author", ["someone@example.com", REVIEW], ids=["unlisted", "untrusted"])
async def test_a_verdict_block_by_another_author_is_a_lead_under_a_strong_relation(
    edgeless_world: TrackerContractDb, ch_client: Any, author: str
) -> None:
    """`caused_by` is a strong relation here: an unlisted author's block, and a listed
    author's that no trust entry names, keep the lead ceiling all the same."""
    db = edgeless_world
    await verdict(db, ch_client, author)
    got = await answer(db)

    assert got["verdict"] != "graph_named" and got["named_by_graph"] == []
    (lead,) = [c for c in got["candidates"] if c["pr_number"] == PR]
    assert lead["named_by"] == "caused_by_lead" and lead["why"][0] == "caused_by_lead"

"""How a document check asks which addresses a report names (`named`, one call for a list):
a page of one rule's places, the near-duplicate rule, a report of one document and an
inspection.

A defect these fail on: a call for each place, for each group or for each partner, which
under a native withhold is one statement for each address; a partner the read leaves out
named in a detail; a left-out document whose report of one document answers places; and
an inspection that asks for addresses one at a time.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.knowledge.api.models_inspect import KnowledgeInspectInput
from server.knowledge.app import copy_freshness, marks_read
from server.knowledge.app import document_checks as dc
from server.knowledge.app import inspect as ki
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.near_duplicates import NearDuplicates
from server.knowledge.store import documents
from tests.unit.test_document_checks import ORG, REPO, World, _anchor, _group
from tests.unit.test_document_checks import world as world  # the fixture

NS = "docs"
A, B, C = ("a.md", "k-a"), ("b.md", "k-b"), ("c.md", "k-c")


class Named:
    """A `named` that leaves out `hidden` and records each list it was asked."""

    def __init__(self, *hidden: str) -> None:
        self.hidden = set(hidden)
        self.asked: list[list[str]] = []

    async def __call__(self, uris: Sequence[str]) -> list[str]:
        self.asked.append(list(uris))
        return [u for u in uris if u not in self.hidden]


async def _run(named: Named, codes: list[str], **kw: Any) -> dc.DocumentChecks:
    return await dc.run_checks(
        ORG,
        NS,
        codes=codes,
        sample_limit=20,
        named=named,
        mark_namespaces=marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP),
        **kw,
    )


async def test_a_page_asks_once_whatever_the_number_of_places(world: World) -> None:
    world.repo_ids = [REPO.repo_id]
    world.anchors = [_anchor(f"d{n}.md", f"k{n}") for n in range(6)]
    named = Named("d2.md")
    (f,) = (await _run(named, ["anchor_broken"])).findings
    assert named.asked == [[f"d{n}.md" for n in range(6)]]
    assert f.count == 6 and "d2.md" not in [s.source_uri for s in f.sections]


async def test_the_near_duplicate_rule_asks_once_and_skips_a_left_out_partner(
    world: World,
) -> None:
    world.near = NearDuplicates(groups=[_group(1, A, B, C), _group(2, ("d.md", "k"), B)])
    named = Named("b.md")
    (f,) = (await _run(named, ["near_duplicate_sections"])).findings
    # One call for the rule's partners, one for its page.
    assert len(named.asked) == 2 and sorted(named.asked[0]) == ["a.md", "b.md", "c.md", "d.md"]
    details = {s.source_uri: s.detail for s in f.sections}
    assert "b.md" not in details and all("b.md" not in d for d in details.values())


async def test_a_report_of_a_left_out_document_asks_once_and_answers_no_place(
    world: World,
) -> None:
    world.gone = [("a.md", "1", "gone")]
    named = Named("a.md")
    out = await _run(named, ["derived_from_gone"], source_uri="a.md")
    assert named.asked == [["a.md"]]
    assert [f.count for f in out.findings] == [0] and "derived_sources" not in world.calls


async def test_an_inspection_reads_the_tags_once_for_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(ki._Inspect, "hides")
    asked: list[list[str]] = []
    reads: list[list[str]] = []
    held = Withheld(org=ORG, tagged=frozenset({(NS, "source:wiki")}))

    async def withheld(org: str, names: Any, **_: Any) -> Withheld:
        reads.append(list(names))
        return held

    async def tags_of(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, list[str]]:
        asked.append(list(uris))
        return {"w.md": ["source:wiki"]}

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(documents, "tags_of", tags_of)
    inspection = ki._Inspect(KnowledgeInspectInput(org=ORG, namespace=NS))
    uris = ["a.md", "w.md", "b.md"]
    assert await inspection.named(uris) == ["a.md", "b.md"]
    assert await inspection.named(["c.md"]) == ["c.md"]
    assert asked == [uris, ["c.md"]] and reads == [[NS]]

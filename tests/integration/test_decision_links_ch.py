"""A mined decision's lineage links on the real schema: each document that states the
decision runs a `decided_in` link to it, and one that no longer states it loses its link;
each version links the version said before it by `supersedes`, a version mined out of
order taking its place by said time; a decision and a version it holds resolve as link
ends, titled with their outcome, and one it does not hold resolves to nothing; and
`knowledge.get` of a mined meeting, over HTTP in this process, lists the decisions decided
in it to a reader of its namespace and to no token bounded to one user.

Documents, mining and reads run in-process with the fleet gates open, the link writers'
too; the support check finds the decisions a test names no longer stated. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.addresses import canonical, decision_address
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose, and every live server past the lineage marks and running the link writers."""
    from server.core.ch import get_client
    from server.knowledge.app import item_links_write
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)

    async def opened() -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    return unique_org("dlinks")


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> v.Model:
    return v.scripted(monkeypatch)


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def test_each_source_links_the_decision_and_a_source_that_drops_it_loses_its_link(
    org: str, model: v.Model
) -> None:
    """Fails when a document that states a decision runs no `decided_in` link to it, or
    when one that no longer states it keeps its link."""
    key = v.key()
    owner = decision_address(NS, key)
    assert v.action(await v.mine(org, NS, "design/m.md", v.doc(v.THREE)), key) == "written"
    report = await v.mine(org, NS, "design/t.md", v.doc(v.THREE))
    assert v.action(report, key) == "restated", report.records

    links = await v.links_of(org, NS, key)
    assert links == {
        "decided_in": sorted([(canonical("design/m.md"), owner), (canonical("design/t.md"), owner)])
    }

    model.gone = {key}
    report = await v.mine(org, NS, "design/m.md", v.BACKUPS, settle=False)
    model.gone = set()
    assert report.retired_sources == [key], report

    assert await v.links_of(org, NS, key) == {"decided_in": [(canonical("design/t.md"), owner)]}


async def test_versions_link_in_said_order_after_one_mined_out_of_order(org: str) -> None:
    """Fails when a version mined after a later-said one is chained in the order it was
    written rather than said, or when a version's source is not linked."""
    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    assert v.action(await v.mine(org, NS, "design/first.md", v.doc(v.THREE), at=t1), key) == (
        "written"
    )
    v1 = v.active(await v.records_of(org, NS, key))
    assert v.action(await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3), key) == (
        "version"
    )
    v3 = v.active(await v.records_of(org, NS, key))
    await asyncio.sleep(1.1)
    assert v.action(await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2), key) == (
        "history"
    )
    (v2,) = [rid for rid in await v.records_of(org, NS, key) if rid not in (v1, v3)]

    links = await v.links_of(org, NS, key)
    version = {rid: decision_address(NS, key, rid) for rid in (v1, v2, v3)}
    assert links["supersedes"] == sorted([(version[v2], version[v1]), (version[v3], version[v2])])
    owner = decision_address(NS, key)
    assert links["decided_in"] == sorted(
        (canonical(f"design/{n}.md"), owner) for n in ("first", "second", "third")
    )


async def test_a_decision_and_its_versions_resolve_as_link_ends_where_the_reader_reads(
    org: str,
) -> None:
    """Fails when a decision or a held version does not resolve titled with its outcome,
    when one in a namespace the reader does not read resolves, or when a version the
    decision does not hold does."""
    from server.memory.app import decision_ends

    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE), at=_days_ago(2))
    v1 = v.active(await v.records_of(org, NS, key))
    await v.mine(org, NS, "design/b.md", v.doc(v.FIVE), at=_days_ago(1))
    current, first = decision_address(NS, key), decision_address(NS, key, v1)
    missing = decision_address(NS, key, "00000000-0000-0000-0000-000000000000")

    got = await decision_ends.resolve(org, [NS], [current, first, missing])
    assert got == {
        current: decision_ends.DecisionEnd(NS, v.FIVE, "derived"),
        first: decision_ends.DecisionEnd(NS, v.THREE, "derived"),
        missing: None,
    }
    assert await decision_ends.resolve(org, ["elsewhere"], [current]) == {current: None}
    assert list(await lineage.rows(org, NS)) == [key]


async def test_knowledge_get_of_a_mined_meeting_lists_the_decisions_decided_in_it(
    org: str, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when `knowledge.get` of a meeting with `links` does not list the decision
    mined from it as a `decided_in` link to a live decision node titled with its
    outcome, or when a token bounded to one user, which reads no mined decision, is shown
    the link, the node or a degree that counts it."""
    from tests.integration import _in_process
    from tests.integration.test_knowledge_github_boards import _ok

    ns = "meetings"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    one_user = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="uma", read_user_id="u1"
    )
    async with _in_process.served(monkeypatch) as client:
        uri = await lineage.add_meeting(org, ns)
        (key,) = await lineage.mine(org, ns, uri)
        recs = await v.records_of(org, ns, key)
        outcome = str(recs[v.active(recs)]["record"]["outcome"])
        asked = {"org": org, "namespace": ns, "source_uri": uri, "links": {"authority": "all"}}

        graph = (await _ok(client, viewer, "knowledge.get", asked))["graph"]
        seed, decision = graph["nodes"][0]["address"], decision_address(ns, key)
        assert [(e["from"], e["to"], e["relation"]) for e in graph["edges"]] == [
            (seed, decision, "decided_in")
        ]
        (node,) = [n for n in graph["nodes"] if n["address"] == decision]
        assert (node["kind"], node["state"], node["namespace"]) == ("decision", "live", ns)
        assert node["title"] == outcome[:120] and outcome

        graph = (await _ok(client, one_user, "knowledge.get", asked))["graph"]
        assert graph["edges"] == [] and graph["nodes"][0]["degree"] == 0, graph
        assert decision not in json.dumps(graph)

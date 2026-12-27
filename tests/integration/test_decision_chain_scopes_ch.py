"""`memory.chain` from a mined decision on the real schema: a decision of one scope that
revises a decision of another under the same key shows that decision as a node of its own
to a reader of both, named with its namespace, and nothing, counted nowhere, to a reader of
the other scope alone; a decision of three versions shows each version as a node, the one
said latest nearest the decision, and a version whose outcome a deletion refused with no
text; and the walk's own nodes, edges and count are the same with the decision leg as
without it.

Documents, mining and chain reads run in-process with the fleet gates open, the link
writers' too, and the default answer sets stand in for the stored settings. A reader's
scope is the set of namespaces its read names (`named_scope`). Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

import pytest

from server.core.datetimes import utc_now
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def scopes(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    """A fresh org and two namespaces, a company-wide one and a team's, each in the
    other's default answer set, with this process's client connected, the fake model
    chosen on purpose, and every live server past the lineage marks, running the link
    writers and reading the link tables."""
    from server.core.ch import get_client
    from server.identity.app import answer_defaults
    from server.knowledge.app import item_links_write
    from server.memory.app import decision_history
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    company, team = f"company-{tag}", f"team-{tag}"

    async def opened(*_: Any) -> bool:
        return True

    async def stored(org: str, namespace: str) -> list[str]:
        return [company, team] if namespace in (company, team) else []

    async def stored_sets(org: str, namespaces: list[str]) -> dict[str, list[str]]:
        return {ns: await stored(org, ns) for ns in namespaces}

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(decision_history, "fleet_at_cached", opened)
    monkeypatch.setattr(answer_defaults, "stored", stored)
    monkeypatch.setattr(answer_defaults, "stored_sets", stored_sets)
    return unique_org("dchain"), company, team


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def _chain(
    org: str,
    namespace: str,
    key: str,
    reads: Sequence[str],
    direction: Literal["why", "impact", "both"] = "why",
) -> Any:
    """`memory.chain` from `key` in `namespace`, for a reader whose read names `reads`."""
    from server.auth.fanout import named_scope
    from server.memory.api.models_chain import MemoryChainInput
    from server.memory.app.chain import handle_memory_chain

    with named_scope(org, list(reads)):
        return await handle_memory_chain(
            MemoryChainInput(org=org, namespace=namespace, memory_key=key, direction=direction)
        )


async def _revised(org: str, company: str, team: str) -> str:
    """The key of a decision said company-wide three days ago that the team's decision,
    said a day ago with another outcome, revises."""
    key = v.key()
    report = await v.mine(org, company, "notes/plan.md", v.doc(v.THREE), at=_days_ago(3))
    assert v.action(report, key) == "written", report.records
    report = await v.mine(org, team, "notes/review.md", v.doc(v.FIVE), at=_days_ago(1))
    assert v.action(report, key) == "written", report.records
    assert [to for _, to in (await v.links_of(org, team, key)).get("revises", [])], (
        await v.links_of(org, team, key)
    )
    return key


async def test_a_reader_of_both_scopes_sees_the_decision_the_team_revises(
    scopes: tuple[str, str, str],
) -> None:
    """Fails when the company's decision under the same key is not a node of its own named
    with its namespace, when the edge to it does not name its namespace or its sentence
    does not, or when its node is counted as not shown."""
    org, company, team = scopes
    key = await _revised(org, company, team)

    out = await _chain(org, team, key, [team, company])

    nodes = [(n.memory_key, n.namespace, n.version_id, n.hop, n.direction) for n in out.nodes]
    assert nodes == [(key, "", "", 0, "seed"), (key, company, "", 1, "why")]
    (row,) = out.nodes[1].rows
    assert v.THREE.rstrip(".") in row.excerpt
    (edge,) = [e for e in out.edges if e.relation == "revises"]
    assert (edge.from_key, edge.to_key, edge.from_namespace, edge.to_namespace) == (
        key,
        key,
        "",
        company,
    )
    assert f"revises {key} in {company} (decision" in edge.sentence
    assert out.not_shown == 0 and not out.cut

    impact = await _chain(org, company, key, [company, team], direction="impact")
    assert [(n.namespace, n.direction) for n in impact.nodes[1:]] == [(team, "impact")]
    (back,) = impact.edges
    assert (back.relation, back.from_namespace, back.to_namespace) == ("revises", team, "")


async def test_a_reader_of_the_company_scope_alone_sees_no_node_and_counts_none(
    scopes: tuple[str, str, str],
) -> None:
    """Fails when a reader who does not read the team's scope is shown its decision, an
    edge to it, or a count of it."""
    org, company, team = scopes
    key = await _revised(org, company, team)

    out = await _chain(org, company, key, [company], direction="both")

    assert [(n.memory_key, n.namespace, n.version_id) for n in out.nodes] == [(key, "", "")]
    assert out.edges == []
    assert out.not_shown == 0 and not out.cut


async def _three_versions(org: str, namespace: str) -> tuple[str, list[str]]:
    """The key of a decision said three times, five, three and one day ago, and its
    record ids by said time."""
    key = v.key()
    said = [_days_ago(5), _days_ago(3), _days_ago(1)]
    for uri, outcome, at, did in (
        ("design/first.md", v.THREE, said[0], "written"),
        ("design/second.md", v.FIVE, said[1], "version"),
        ("design/third.md", v.SEVEN, said[2], "version"),
    ):
        assert v.action(await v.mine(org, namespace, uri, v.doc(outcome), at=at), key) == did
    records = await v.records_of(org, namespace, key)
    by_said = sorted(records, key=lambda rid: records[rid]["valid_at"])
    assert len(by_said) == 3
    return key, by_said


async def test_a_decision_of_three_versions_shows_each_version_by_said_time(
    scopes: tuple[str, str, str],
) -> None:
    """Fails when a version is not a node carrying its record id, when the versions are
    not placed newest said nearest the decision, or when a `supersedes` edge does not name
    the versions it joins."""
    org, _, team = scopes
    key, by_said = await _three_versions(org, team)

    out = await _chain(org, team, key, [team])

    versions = [(n.version_id, n.hop) for n in out.nodes if n.version_id]
    assert versions == [(by_said[2], 1), (by_said[1], 2), (by_said[0], 3)]
    assert all(n.namespace == "" for n in out.nodes)
    texts = [n.rows[0].excerpt for n in out.nodes if n.version_id]
    assert [w for w, t in zip(("seven", "five", "three"), texts, strict=True) if w in t] == [
        "seven",
        "five",
        "three",
    ]
    joined = sorted((e.from_version, e.to_version) for e in out.edges if e.relation == "supersedes")
    assert joined == sorted([(by_said[2], by_said[1]), (by_said[1], by_said[0])])
    assert out.not_shown == 0


async def test_a_refused_version_shows_no_text_and_its_sentence_quotes_none(
    scopes: tuple[str, str, str],
) -> None:
    """Fails when a version whose outcome a deletion refused shows it on its node or quotes
    it in the sentence of the link to the version it replaced, or when a version the
    refusal does not match loses its text: the refusal probe and the key's current life
    are read for the mined decision's key, in the reader's scope."""
    from server.memory.api.models_crud import MemoryDeleteInput, MemorySetInput
    from server.memory.app.handlers import handle_memory_delete
    from server.memory.app.write import handle_memory_set

    org, _, team = scopes
    key, by_said = await _three_versions(org, team)
    # A point deletion refuses its text to its user in the namespace, the mined decision's
    # user too.
    note = f"note:retries-{uuid.uuid4().hex[:6]}"
    identity = {"org": org, "namespace": team, "agent": "writer", "memory_key": note}
    await handle_memory_set(MemorySetInput(**identity, value=v.FIVE))
    await handle_memory_delete(MemoryDeleteInput(**identity))

    out = await _chain(org, team, key, [team])

    texts = {n.version_id: n.rows[0].excerpt for n in out.nodes if n.version_id}
    assert texts[by_said[1]] == "", texts
    assert "seven" in texts[by_said[2]] and "three" in texts[by_said[0]], texts
    said = {
        (e.from_version, e.to_version): e.sentence for e in out.edges if e.relation == "supersedes"
    }
    assert ': "' not in said[(by_said[1], by_said[0])], said
    assert "seven" in said[(by_said[2], by_said[1])], said


async def test_the_walk_counts_and_edges_are_the_same_with_the_decision_leg(
    scopes: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the decision leg changes what the walk shows over memory edges: its
    nodes, its edges of other relations or its count of keys not shown."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app import decision_history
    from server.memory.app.ops import handle_memory_link
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.decision_lineage_links import CHAIN_RELATIONS

    org, company, team = scopes
    key = await _revised(org, company, team)
    note = f"note:queue-{uuid.uuid4().hex[:6]}"
    await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=team,
            agent="writer",
            memory_key=note,
            value="The queue backs exports.",
        )
    )
    for target in (note, "note:never-written"):
        await handle_memory_link(
            MemoryLinkInput(
                org=org,
                namespace=team,
                from_key=key,
                to_key=target,
                relation="depends_on",
                explanation="the decision rests on the queue note",
            )
        )

    def walked(out: Any) -> tuple[Any, ...]:
        nodes = [(n.memory_key, n.hop) for n in out.nodes if not n.namespace and not n.version_id]
        edges = [(e.from_key, e.to_key, e.relation) for e in out.edges]
        others = [x for x in edges if x[2] not in CHAIN_RELATIONS]
        return nodes, others, out.not_shown

    with_leg = await _chain(org, team, key, [team, company])

    async def no_chain(*_: Any, **__: Any) -> decision_history.DecisionChain:
        return decision_history.NO_CHAIN

    monkeypatch.setattr(decision_history, "chain_ends", no_chain)
    without = await _chain(org, team, key, [team, company])

    assert walked(with_leg) == walked(without)
    assert walked(without) == ([(key, 0), (note, 1)], [(key, note, "depends_on")], 1)
    assert [n.namespace for n in with_leg.nodes if n.namespace] == [company]

"""The labels of mined decisions and of what their placement writes, on the real schema with
the real label computation (`labels.derive_label`): a decision a placement lands on, one
the model compares a candidate with, and one of another link scope, each beside a decision
that carries a removal.

A document whose own label carries a removal (a collection granted to everyone in the org:
`<collection>#0:everyone`) is mined into a decision that carries it. An unlabelled document
of the same namespace that states the decision again lands its edge on it, and the
decision keeps the removal. One that states another decision, which the model is shown
beside the first, is written new with the first decision's removal. One said earlier that
states a change joins the history as a closed record that carries the removal too, and
once the removal lapses for a reader, that reader is served neither the decision's row
nor any of its records, now or at a time inside the earlier version. One said later that
states a change becomes the current version, which carries the removal; once a person
pinned the decision, a later change waits as a proposal, and a reader for whom the
removal lapsed is served neither the decision nor its proposal. A link scope's decision
that carries a removal is neither shown to the model nor linked; one that carries none, of
a namespace everyone in the org reads, is compared and linked, and the candidate carries
that namespace's removal. Between two such namespaces, two candidates on each side link
in turn: a decision that took the other namespace's removal from one comparison is still
compared, from either side. Between a namespace everyone in the org reads and one only
some read, a restatement is linked whichever side was mined first: the narrow side's
decision mined first is asked to be compared again once the wide side's restatement is
written, and the later-said decision owns the link, which a reader of both is shown in
the chain and a reader of the wide namespace alone is not.

A defect these fail on: a decision's own removal derived back as a string its row does not
carry, so every document that states it again writes it anew; a decision written after a
placement call with its document's label alone, which a reader the read decision's removal
leaves out is then served; a history version, a current version or a proposal served
without the decision's removal; a link scope's decision that carries a removal compared or
linked; no link scope's decision ever compared once its namespace passes on a removal; a
candidate, or a decision, that took a link scope's removal from one comparison compared
with that scope no more; and a restatement that cannot be shown the decision it restates
never linked to it, as the side that may be shown both had mined first.

Documents, mining and reads run in-process on this process's ClickHouse with the fake
model and every fleet gate open, and with auth on: with auth off every caller reads every
namespace, so no row is labelled. A labelled document is stored as a labelled write stores
one, its removal entry first. The placement's searches are pinned to the decisions each case
compares with, and the link scopes to the other namespace, so no case rests on the
embedder's similarity or on a collection's settings. A reader whose removal lapsed (the
collection's grant to everyone revoked, which `tests/integration/test_label_lapse.py`
drives against a live server) is the label scope such a reader's requests are bound to.
The decision rows are read from ClickHouse, so the cases skip under the Postgres
authority. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from server.core import pg
from server.memory.app import decision_lineage_write as placing
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
URI = "design/retries.md"


async def _ready(migration: int) -> bool:
    return True  # this process sends no heartbeat: every live build runs this one


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, auth on, the fake model chosen on
    purpose (the extractor refuses one it fell back to) and every live build past the
    lineage, label and removal marks."""
    from server.core import instances
    from server.core.ch import get_client
    from server.knowledge.app import item_links_write
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    if pg.enabled():
        pytest.skip("the cases read the decision rows from ClickHouse")
    await get_client().connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    monkeypatch.setattr(instances, "fleet_at_cached", _ready)
    monkeypatch.setattr(item_links_write, "fleet_at_cached", _ready)
    v.open_gates(monkeypatch)
    return unique_org("minedlabels")


class _Model(v.Model):
    """The fake model, keeping the ids of the decisions each placement call was shown."""

    def __init__(self, fake: Any) -> None:
        super().__init__(fake)
        self.shown: list[list[str]] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        from server.memory.domain import decision_extract as dx

        if system.startswith(dx.LINEAGE_SYSTEM):
            self.shown.append([str(r["id"]) for r in json.loads(user)["recorded"]])
        return await super().complete(system, user, **kw)


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> _Model:
    from server.llm import client as llm_client

    scripted = _Model(llm_client.get_llm_client())
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: scripted)
    return scripted


def _pinned(monkeypatch: pytest.MonkeyPatch, hits: Mapping[str, Sequence[str]]) -> None:
    """Each placement search of a namespace of `hits` answers its keys, below the conflict
    floor a frozen restatement needs; any other namespace's answers none."""

    async def decision_hits(org: str, namespace: str, inp: Any, **kw: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, similarity=0.5) for k in hits.get(namespace, ())]

    monkeypatch.setattr(placing, "_decision_hits", decision_hits)


async def _granted_to_everyone(org: str, *names: str) -> None:
    """Collections of `org`, each granted to everyone in it, as collection.create and
    grants.create write them: a row that reads one carries a removal of it."""
    from server.core import grant_cache
    from server.identity.store import collections as collections_repo
    from server.identity.store import grants as grants_repo

    for n in names:
        await collections_repo.write(collections_repo.collection_row(org, n))
    await grant_cache.changed(org, kind=grant_cache.COLLECTIONS)
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await grants_repo.insert_rows(
        [
            {
                "org": org,
                "namespace": n,
                "subject": "everyone",
                "role": "viewer",
                "status": "active",
                "pending_role": None,
                "pending_since": None,
                "granted_at": now,
                "granted_by": "user:admin@example.com",
                "revoked_at": None,
                "expires_at": None,
                "reason": "",
                "version": time.time_ns(),
            }
            for n in names
        ]
    )
    await grant_cache.changed(org, ["everyone"])


async def _add_labelled(org: str, namespace: str, uri: str, content: str, removal: str) -> None:
    """Write the document with a label that carries `removal`, as a labelled write stores
    one: its removal entry in the namespace's summary, then the document."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.app import labels
    from server.memory.domain.labels import LabelSet

    label = LabelSet((), (removal,), "bot", "workload")
    await labels.record_write(org, namespace, label, actor=SYNC_WORKER_ACTOR)
    body = KnowledgeUpsertInput(org=org, namespace=namespace, source_uri=uri, content=content)
    body._label_columns = labels.label_columns(label)
    out = await handle_knowledge_upsert(body)
    assert out.written, out


async def _mine(org: str, namespace: str, uri: str, **kw: Any) -> Any:
    from tests.integration import _lineage as lineage

    report = await lineage.extract(org, namespace, uri, **kw)
    await v.edges_settled(org)
    return report


async def _removals(org: str, namespace: str, key: str) -> list[str]:
    """The removals the extractor's row of `key` carries."""
    return sorted((await v.head(org, namespace, key)).reach_removed)


async def test_a_decision_keeps_its_removal_and_passes_it_to_a_candidate_compared_with_it(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unlabelled document that states a labelled decision again writes it
    anew or strips its removal, rather than landing its edge on it, or when a decision
    the model was shown beside a candidate leaves the candidate without its removal."""
    held = f"col-held-{uuid.uuid4().hex[:6]}"
    removal = f"{held}#0:everyone"
    await _granted_to_everyone(org, held)
    key = v.key()

    await _add_labelled(org, NS, URI, v.doc(v.THREE), removal)
    first = await _mine(org, NS, URI)
    assert v.action(first, key) == "written", first.records
    assert await _removals(org, NS, key) == [removal]

    # Its own key's decision is the closest: it is shown, and its removal comes back as it
    # stores it, so it is the target.
    await v.add(org, NS, "design/again.md", v.doc(v.THREE))
    again = await _mine(org, NS, "design/again.md")
    assert v.action(again, key) == "restated", again.records
    assert model.shown == [[key]]
    assert await _removals(org, NS, key) == [removal]
    edges = await v.edges_of(org, NS, key)
    assert edges["design/again.md"]["stance"] == "restates"
    assert list(edges["design/again.md"]["record_ids"]) == [
        v.active(await v.records_of(org, NS, key))
    ]

    # Another decision, compared with the first: written new, with the first one's removal.
    _pinned(monkeypatch, {NS: [key]})
    await v.add(org, NS, "design/backups.md", v.BACKUPS)
    other = await _mine(org, NS, "design/backups.md")
    (written,) = [r for r in other.records if r.action == "written"]
    assert written.memory_key != key and model.shown[-1] == [key]
    assert await _removals(org, NS, written.memory_key) == [removal]
    assert await _removals(org, NS, key) == [removal]


async def _record_removals(org: str, key: str) -> list[list[str]]:
    """The removals each of the key's decision records carries, as ClickHouse holds them."""
    from server.core.ch import get_client
    from server.memory.domain.decision_schema import SCHEMA_NAME

    await v.records_of(org, NS, key)  # once the records are projected
    rows = await get_client().query_all(
        "SELECT reach_removed FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String}",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME, "key": key},
    )
    return [sorted(r["reach_removed"]) for r in rows]


def _reader(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> None:
    """The label scope of a reader for whom the removal entries `unheld` lapsed in `NS`."""
    from server.core import label_scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _records_at(org: str, key: str, at: datetime | None) -> list[Any]:
    """The key's records `memory.record.query` serves about the world time `at`."""
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import records as record_app
    from server.memory.domain.decision_schema import SCHEMA_NAME

    query = MemoryRecordQueryInput(org=org, namespace=NS, schema_name=SCHEMA_NAME, as_of=at)
    rows = (await record_app.handle_memory_record_query(query)).rows
    return [r for r in rows if r.memory_key == key]


async def test_a_history_version_carries_the_removal_and_none_is_served_once_it_lapsed(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change said before a labelled decision's current version joins its
    history as a record without the decision's removal, or when a reader for whom the
    removal lapsed is served the decision's row, its current record or that earlier
    version."""
    from server.core import label_scope

    held = f"col-held-{uuid.uuid4().hex[:6]}"
    removal = f"{held}#0:everyone"
    await _granted_to_everyone(org, held)
    key = v.key()
    await _add_labelled(org, NS, URI, v.doc(v.THREE), removal)
    assert v.action(await _mine(org, NS, URI), key) == "written"

    said = datetime.now(UTC) - timedelta(days=1)
    await v.add(org, NS, "design/old.md", v.doc(v.FIVE), at=said)
    report = await _mine(org, NS, "design/old.md")
    assert v.action(report, key) == "history", report.records
    assert await _record_removals(org, key) == [[removal], [removal]]

    for lapsed in (False, True):
        _reader(monkeypatch, (removal,) if lapsed else ())
        assert await label_scope.admits_row(org, NS, await v.head(org, NS, key)) is not lapsed
        for at in (None, said + timedelta(hours=1)):
            assert len(await _records_at(org, key, at)) == (0 if lapsed else 1), (lapsed, at)


@pytest.mark.parametrize("carries", [True, False], ids=["carries a removal", "plain"])
async def test_a_link_scopes_decision_is_compared_only_when_it_carries_no_removal(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch, carries: bool
) -> None:
    """Fails when a link scope's decision that carries a removal is shown to the model or
    linked, whose readers the candidate's label does not bound; or when one that carries
    none, of a namespace everyone in the org reads, is not compared, or its candidate is
    written without that namespace's removal."""
    from server.knowledge.domain.addresses import decision_address

    tag = uuid.uuid4().hex[:6]
    held, other = f"col-held-{tag}", f"col-other-{tag}"
    await _granted_to_everyone(org, held, other)
    key = v.key()

    async def link_scopes(org: str, scope: Any) -> list[str]:
        return [other] if scope.store == NS else [NS]

    monkeypatch.setattr(placing, "link_scopes", link_scopes)
    if carries:
        await _add_labelled(org, other, URI, v.doc(v.THREE), f"{held}#0:everyone")
    else:
        await v.add(org, other, URI, v.doc(v.THREE))
    assert v.action(await _mine(org, other, URI), key) == "written"
    assert await _removals(org, other, key) == ([f"{held}#0:everyone"] if carries else [])

    _pinned(monkeypatch, {other: [key]})
    calls = len(model.shown)
    await v.add(org, NS, URI, v.doc(v.THREE))
    report = await _mine(org, NS, URI)
    assert v.action(report, key) == "written", report.records
    if carries:
        assert model.shown[calls:] == []
        for namespace in (NS, other):
            # Each keeps the link to its own document alone.
            assert set(await v.links_of(org, namespace, key)) == {"decided_in"}
        assert await _removals(org, NS, key) == []
    else:
        assert model.shown[calls:] == [["d1"]]
        to = decision_address(other, key)
        assert (await v.links_of(org, NS, key))["restates"] == [(decision_address(NS, key), to)]
        assert await _removals(org, NS, key) == [f"{other}#0:everyone"]


async def _served(org: str, key: str) -> Any:
    """The extractor's decision `key` as `memory.get` serves it to a person reading `NS`."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from tests.integration import _lineage as lineage

    with lineage.as_person(org, [NS], lineage.ANA):
        return await handle_memory_get(
            MemoryGetInput(org=org, namespace=NS, agent=EXTRACTOR_AGENT, memory_key=key)
        )


async def test_a_current_version_and_a_proposal_carry_the_removal_and_none_is_served_once_it_lapsed(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change from an unlabelled document said after a labelled decision's
    current version becomes the current version without the decision's removal, or when a
    reader for whom the removal lapsed is served the decision, its current version or the
    proposal a later change left once a person pinned it."""
    from tests.integration import _lineage as lineage

    held = f"col-held-{uuid.uuid4().hex[:6]}"
    removal = f"{held}#0:everyone"
    await _granted_to_everyone(org, held)
    key = v.key()
    await _add_labelled(org, NS, URI, v.doc(v.THREE), removal)
    assert v.action(await _mine(org, NS, URI), key) == "written"

    await asyncio.sleep(1.1)  # said a second later than the version it changes
    await v.add(org, NS, "design/later.md", v.doc(v.FIVE))
    report = await _mine(org, NS, "design/later.md")
    assert v.action(report, key) == "version", report.records
    assert await _record_removals(org, key) == [[removal], [removal]]
    assert await _removals(org, NS, key) == [removal]

    await lineage.pin(org, NS, key)
    assert await _removals(org, NS, key) == [removal]
    await asyncio.sleep(1.1)
    await v.add(org, NS, "design/newer.md", v.doc(v.SEVEN))
    report = await _mine(org, NS, "design/newer.md")
    assert v.action(report, key) == "proposal", report.records

    for lapsed in (False, True):
        _reader(monkeypatch, (removal,) if lapsed else ())
        served = await _served(org, key)
        assert served.found is not lapsed
        if not lapsed:
            revision = served.proposed_revision
            assert revision is not None
            assert [c.proposed for c in revision.changes if c.field == "outcome"] == [v.SEVEN]
        assert len(await _records_at(org, key, None)) == (0 if lapsed else 1)


async def test_two_link_scopes_link_two_candidates_on_each_side(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision that took a link scope's removal from one comparison is left
    out of that scope's later searches, or when a candidate that took it from such a
    decision shown in its placement is compared with that scope no more: once both
    namespaces hold decisions, no link would form between them."""
    from server.knowledge.domain.addresses import decision_address
    from server.memory.domain.decision_scope import decision_key

    tag = uuid.uuid4().hex[:6]
    a, b = f"col-a-{tag}", f"col-b-{tag}"
    await _granted_to_everyone(org, a, b)
    retries, backups = v.key(), decision_key("design:fake", "Storage > Backups")
    a_removed, b_removed = f"{a}#0:everyone", f"{b}#0:everyone"

    async def link_scopes(org: str, scope: Any) -> list[str]:
        return [b] if scope.store == a else [a]

    monkeypatch.setattr(placing, "link_scopes", link_scopes)

    async def mined(namespace: str, uri: str, content: str, key: str) -> None:
        await v.add(org, namespace, uri, content)
        report = await _mine(org, namespace, uri)
        assert v.action(report, key) == "written", report.records

    # B's first decision: nothing in A to compare with.
    _pinned(monkeypatch, {})
    await mined(b, "design/backups.md", v.BACKUPS, backups)
    assert model.shown == []

    # A's first: compared with B's, which states another decision, it takes B's removal.
    _pinned(monkeypatch, {b: [backups]})
    await mined(a, URI, v.doc(v.THREE), retries)
    assert model.shown == [["d1"]]
    assert await _removals(org, a, retries) == [b_removed]
    assert "restates" not in await v.links_of(org, a, retries)

    # B's second: placed beside B's first, then compared with A's first, which carries
    # B's removal, and linked to it.
    _pinned(monkeypatch, {b: [backups], a: [retries]})
    await mined(b, URI, v.doc(v.THREE), retries)
    assert model.shown[1:] == [[backups], ["d1"]]
    assert await _removals(org, b, retries) == [a_removed]
    assert (await v.links_of(org, b, retries))["restates"] == [
        (decision_address(b, retries), decision_address(a, retries))
    ]

    # A's second: placed beside A's first, from which it takes B's removal, then compared
    # with both of B's decisions and linked to the one it states.
    _pinned(monkeypatch, {a: [retries], b: [backups, retries]})
    await mined(a, "design/backups.md", v.BACKUPS, backups)
    assert model.shown[3:] == [[retries], ["d1", "d2"]]
    assert await _removals(org, a, backups) == [b_removed]
    assert (await v.links_of(org, a, backups))["restates"] == [
        (decision_address(a, backups), decision_address(b, backups))
    ]


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(days=n)


async def _mined_row(org: str, namespace: str, uri: str) -> tuple[str, str, str]:
    """The mining state of the document as the decision mining worker leaves it once it
    mined it, which an ask of another link scope reaches; its key."""
    from server.knowledge.store import decision_mining as mining_store

    now = datetime.now(UTC)
    row = mining_store.MiningRow(
        namespace,
        str(uuid.uuid4()),
        namespace,
        uri,
        "r1",
        "document",
        now,
        now,
        "mined",
        mined_revision="r1",
        mined_at=now,
        version=time.time_ns(),
    )
    await mining_store.write(org, [row])
    return row.key


async def _asked(org: str, key: tuple[str, str, str]) -> tuple[str, tuple[str, ...]]:
    """The state of the mining row `key` and the decisions it is asked to compare again."""
    from server.knowledge.store import decision_mining as mining_store

    row = (await mining_store.rows_of(org, [key]))[key]
    return row.state, row.compare_keys


async def _chain(
    org: str, namespace: str, key: str, reads: list[str], direction: Literal["why", "both"]
) -> Any:
    """`memory.chain` from `key` in `namespace` for a person who reads `reads`."""
    from server.auth.fanout import named_scope
    from server.memory.api.models_chain import MemoryChainInput
    from server.memory.app.chain import handle_memory_chain
    from tests.integration import _lineage as lineage

    with lineage.as_person(org, reads, lineage.ANA), named_scope(org, reads):
        return await handle_memory_chain(
            MemoryChainInput(org=org, namespace=namespace, memory_key=key, direction=direction)
        )


@pytest.mark.parametrize("first", ["narrow", "wide"])
async def test_a_restatement_across_link_scopes_is_linked_whichever_side_was_mined_first(
    org: str, model: _Model, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Fails when a decision of a namespace only some read, mined before a link scope that
    everyone reads restates it, is never linked to the restatement: the restatement cannot
    be shown it, so its mining must ask the decision's document to compare it again, and
    that comparison must give the link to the later-said decision and the narrow decision
    the wide namespace's removal. Also when the side mined second, which is shown the
    first, asks anything; or when a reader of the wide namespace alone is shown the
    narrow decision or the link in the chain, or a reader of both is not."""
    from server.knowledge.domain.addresses import decision_address
    from server.memory.app import decision_history

    wide = f"col-wide-{uuid.uuid4().hex[:6]}"
    await _granted_to_everyone(org, wide)
    key = v.key()

    async def link_scopes(org: str, scope: Any) -> list[str]:
        return [wide] if scope.store == NS else [NS]

    monkeypatch.setattr(placing, "link_scopes", link_scopes)
    monkeypatch.setattr(decision_history, "fleet_at_cached", _ready)
    rows = {NS: await _mined_row(org, NS, URI), wide: await _mined_row(org, wide, URI)}
    earlier, later = (NS, wide) if first == "narrow" else (wide, NS)

    _pinned(monkeypatch, {})
    await v.add(org, earlier, URI, v.doc(v.THREE), at=_days_ago(3))
    assert v.action(await _mine(org, earlier, URI), key) == "written"
    _pinned(monkeypatch, {earlier: [key]})
    calls = len(model.shown)
    await v.add(org, later, URI, v.doc(v.THREE), at=_days_ago(1))
    assert v.action(await _mine(org, later, URI), key) == "written"
    if first == "narrow":
        # The wide side's candidate is shown nothing of the narrow side, and asks the
        # narrow decision's document to compare it again.
        assert model.shown[calls:] == []
        assert await _asked(org, rows[NS]) == ("pending", (key,))
        assert "restates" not in await v.links_of(org, wide, key)
        _pinned(monkeypatch, {wide: [key]})
        report = await _mine(org, NS, URI, compare_again=(key,))
        assert v.action(report, key) == "revised", report.records
    assert model.shown[calls:] == [["d1"]]
    assert await _asked(org, rows[wide]) == ("mined", ())
    if first == "wide":
        assert await _asked(org, rows[NS]) == ("mined", ())
    # The decision said later owns the link, from either side's mining.
    assert (await v.links_of(org, later, key))["restates"] == [
        (decision_address(later, key), decision_address(earlier, key))
    ]
    assert "restates" not in await v.links_of(org, earlier, key)
    assert await _removals(org, NS, key) == [f"{wide}#0:everyone"]
    assert await _removals(org, wide, key) == []

    both = await _chain(org, later, key, [NS, wide], "why")
    assert [(n.memory_key, n.namespace) for n in both.nodes] == [(key, ""), (key, earlier)]
    (edge,) = [e for e in both.edges if e.relation == "restates"]
    assert (edge.from_namespace, edge.to_namespace) == ("", earlier)
    assert both.not_shown == 0
    alone = await _chain(org, wide, key, [wide], "both")
    assert [(n.memory_key, n.namespace) for n in alone.nodes] == [(key, "")]
    assert alone.edges == [] and alone.not_shown == 0

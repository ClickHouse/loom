"""`memory.chain`'s decision leg: `decision_history.chain_ends` over a fake link store and
decision resolver, and the nodes, edges and counts `handle_memory_chain` builds from its
ends over a fake walk."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import naming, request_work
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import item_links_read
from server.knowledge.app.item_links_read import EndRef, NodeLinks, Resolved, SeedRef, ServedRow
from server.knowledge.domain import addresses
from server.knowledge.domain.addresses import (
    DecisionRef,
    decision_address,
    parse_decision_address,
)
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, LogicalLink
from server.memory.api.models_chain import MemoryChainInput
from server.memory.api.models_decision import DecisionRow
from server.memory.app import chain, decision_history, decision_versions_read, past_time
from server.memory.app.decision_history import (
    ChainEnd,
    ChainLink,
    DecisionChain,
    Side,
    StartSide,
)
from server.memory.domain.decision_people import People
from server.memory.domain.decision_versions import VersionRead, VersionStamp
from server.memory.domain.lineage import EXTRACTOR_WRITER, MemoryKey
from server.memory.domain.record_kinds import KindHead
from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges
from server.memory.store.operator_edges import ChainEdgeRead
from server.memory.store.past_time import KeyId
from server.memory.store.records import DecisionRecord
from server.observability import degradations
from server.settings import settings

pytestmark = pytest.mark.asyncio

ORG, TEAM, COMPANY = "acme", "team", "company"
KEY = "decision:queue"
_AT = datetime(2026, 12, 14, tzinfo=UTC)


def _day(n: int) -> datetime:
    return _AT - timedelta(days=n)


def _at(namespace: str, version: str = "") -> str:
    return decision_address(namespace, KEY, version)


# The team's decision, which every case but one reads.
_TEAM_READ: Mapping[str, str] = {_at(TEAM): "Use the table"}
# The team's decision as a chain's seed, followed on each side asked.
_SEED: Mapping[DecisionRef, tuple[int, StartSide]] = {DecisionRef(TEAM, KEY): (0, "seed")}


class _Store:
    """The link store, the decision resolver and the version reads as a chain sees them:
    lineage links `(from address, to address, relation)`, each end and start resolving for
    the reader only when `titles` holds it, titled with its outcome; the mined decision
    records of each namespace, `(record id, said day, active)`, each version written on
    its said day and stating its title in the memory version `100 - said day`; the texts
    the refusal policy matches (`refused`); and per namespace the key's current life as
    `memory.history` lists it: begun `began` days ago (40 by default), with the newest
    memory version an expiry anonymized (`anonymized`), `high` in some version in the
    namespaces of `high`, a namespace absent from `marked` listing none. A links read
    holding more than it wants keeps the first `want + 1` in key order past each seed's
    position in `after`, as `node_links` does. Records the seeds of each links read, each
    version read and each refusal probe."""

    def __init__(
        self,
        links: Iterable[tuple[str, str, str]],
        titles: Mapping[str, str],
        records: Mapping[str, Sequence[tuple[str, int, bool]]] | None = None,
        *,
        refused: Collection[str] = (),
        anonymized: Mapping[str, int] | None = None,
        began: Mapping[str, int] | None = None,
        marked: Collection[str] = (TEAM, COMPANY),
        high: Collection[str] = (),
    ) -> None:
        self.links = list(links)
        self.titles = dict(titles)
        self.records = {ns: list(of_ns) for ns, of_ns in (records or {}).items()}
        self.refused = set(refused)
        self.anonymized = dict(anonymized or {})
        self.began = dict(began or {})
        self.marked = set(marked)
        self.high = set(high)
        self.reads: list[tuple[list[str], str]] = []
        self.version_reads: list[dict[str, Any]] = []
        self.probes: list[tuple[str, list[str]]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def opened(_migration: int) -> bool:
            return True

        monkeypatch.setattr(decision_history, "fleet_at_cached", opened)
        monkeypatch.setattr(item_links_read, "scope_for", self.scope_for)
        monkeypatch.setattr(item_links_read, "with_keys", self.with_keys)
        monkeypatch.setattr(item_links_read, "node_links", self.node_links)
        monkeypatch.setattr(item_links_read, "resolve", self.resolve)
        monkeypatch.setattr(item_links_read, "authority_terms", lambda scope, authority: None)
        monkeypatch.setattr(item_links_read, "walk_limits", lambda: SimpleNamespace(hub_degree=8))
        monkeypatch.setattr(decision_history, "active_decision_records", self.active)
        monkeypatch.setattr(decision_versions_read, "versions", self.versions)
        monkeypatch.setattr(past_time, "served_lives", self.served_lives)
        monkeypatch.setattr(past_time, "refused_texts", self.refused_texts)

    async def scope_for(self, org: str, namespace: str, *, also: Iterable[str] = ()) -> Any:
        return SimpleNamespace(org=org, namespaces=(namespace, *also))

    async def with_keys(self, org: str, refs: Sequence[SeedRef]) -> list[SeedRef]:
        return [replace(r, keys=(addresses.key(org, r.address),)) for r in refs]

    def _resolved(self, address: str) -> Resolved:
        ref = parse_decision_address(address)
        assert ref is not None
        return Resolved(
            address,
            ref.namespace,
            ref.namespace,
            address,
            "live",
            self.titles[address],
            kind="decision",
            source_class="derived",
        )

    async def node_links(
        self,
        scope: Any,
        seeds: Sequence[SeedRef],
        pairs: Sequence[tuple[str, str]],
        terms: Any,
        want: int,
        *,
        hub_degree: int,
        skip: Sequence[str],
        direction: str = "both",
        after: Mapping[SeedRef, tuple[str, int, int]] | None = None,
        **_: Any,
    ) -> dict[SeedRef, NodeLinks]:
        self.reads.append(([s.address for s in seeds], direction))
        relations = {relation for relation, _ in pairs}
        out: dict[SeedRef, NodeLinks] = {}
        for s in seeds:
            start = (after or {}).get(s)
            links: list[LogicalLink] = []
            resolved: dict[tuple[str, int, int], Resolved] = {}
            for a, b, relation in self.links:
                if relation not in relations:
                    continue
                other = b if direction == "out" and a == s.address else None
                other = a if direction == "in" and b == s.address else other
                # A link whose other end does not resolve is never served.
                if other is None or other not in self.titles:
                    continue
                link = LogicalLink(
                    end_key=s.keys[0],
                    direction="out" if direction == "out" else "in",
                    other_key=addresses.key(ORG, other),
                    other_address=other,
                    relation=relation,
                    asserters=(LINEAGE_ASSERTER,),
                    owners=(),
                    authority="strong",
                    basis="",
                    attributes={},
                    valid_from=None,
                    valid_to=None,
                    asserted_at=_AT.replace(tzinfo=None),
                )
                if start is None or link.link > start:
                    links.append(link)
                    resolved[link.link] = self._resolved(other)
            links.sort(key=lambda x: x.link)
            bounded = len(links) > want
            links = links[: want + 1]
            last = links[-1].link if bounded else None
            out[s] = NodeLinks(links, len(links), bounded, last, resolved, {})
        return out

    async def resolve(
        self, scope: Any, ends: Mapping[Any, EndRef], owners: Collection[Any] = (), **_: Any
    ) -> tuple[dict[Any, Resolved], dict[Any, Any]]:
        found = {k: self._resolved(e.address) for k, e in ends.items() if e.address in self.titles}
        return found, {}

    def _record(self, rid: str, day: int) -> DecisionRecord:
        return DecisionRecord(KEY, "{}", _day(day), False, rid, EXTRACTOR_WRITER, _day(day))

    async def active(self, org: str, namespace: str, keys: Sequence[str]) -> list[DecisionRecord]:
        return [
            self._record(rid, day)
            for rid, day, live in self.records.get(namespace, ())
            if live and KEY in keys
        ]

    async def versions(
        self, org: str, namespace: str, keys: Sequence[str], **kw: Any
    ) -> dict[MemoryKey, list[VersionRead]]:
        self.version_reads.append({"namespace": namespace, "keys": list(keys), **kw})
        held = self.records.get(namespace, ())
        if KEY not in keys or not held:
            return {}
        return {(namespace, *EXTRACTOR_WRITER, KEY): [self._version(namespace, *r) for r in held]}

    def _version(self, namespace: str, rid: str, day: int, live: bool) -> VersionRead:
        title = self.titles.get(_at(namespace, rid), "")
        return VersionRead(
            version_id=rid,
            said_at=_day(day),
            ingested_at=_day(day),
            status="active" if live else "superseded",
            current=live,
            texts={"outcome": title},
            people=People(),
            edges=(),
            memory_versions=(100 - day,),
            statement=f"Decided {title}.",
        )

    async def served_lives(
        self, org: str, namespace: str, ids: Sequence[KeyId], started_s: int
    ) -> dict[KeyId, past_time.KeyLife]:
        assert list(ids) == [(*EXTRACTOR_WRITER, KEY)] and started_s > 0
        if namespace not in self.marked:
            return {}
        life = past_time.KeyLife(
            _day(self.began.get(namespace, 40)),
            self.anonymized.get(namespace),
            namespace in self.high,
        )
        return dict.fromkeys(ids, life)

    async def refused_texts(
        self, org: str, namespace: str, user_id: str, values: Sequence[Any], *, erasure_only: bool
    ) -> set[int]:
        assert (user_id, erasure_only) == (EXTRACTOR_WRITER[1], False)
        self.probes.append((namespace, list(values)))
        return {at for at, value in enumerate(values) if value in self.refused}


def _nodes(found: DecisionChain) -> list[tuple[str, str, int, str]]:
    return [(e.namespace, e.version_id, e.hop, e.side) for e in found.ends]


def _versions_store(
    links: Iterable[tuple[str, str, str]] = (), titles: Mapping[str, str] | None = None, **kw: Any
) -> _Store:
    """The team's decision said three times, each version replacing the one before, with
    `links` and the `titles` of their ends besides."""
    v1, v2, v3 = (_at(TEAM, rid) for rid in ("v1", "v2", "v3"))
    return _Store(
        [(v3, v2, "supersedes"), (v2, v1, "supersedes"), *links],
        {
            **_TEAM_READ,
            v1: "Use cron",
            v2: "Use the table",
            v3: "Use the stream",
            **(titles or {}),
        },
        {TEAM: [("v1", 9, False), ("v2", 6, False), ("v3", 3, True)]},
        **kw,
    )


async def test_a_decision_reaches_the_decision_of_another_scope_it_revises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the decision another scope holds under the same key is not an end of its
    own, keyed by its namespace, when its link is not kept from the decision said later,
    when a link is read out of a node on the impact side, or when `current_across` does not
    stamp a decision end with its current version."""
    _Store(
        [(_at(TEAM), _at(COMPANY), "revises")],
        {**_TEAM_READ, _at(COMPANY): "Use the stream"},
        {COMPANY: [("c1", 9, True)]},
    ).install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert _nodes(found) == [(COMPANY, "", 1, "why")]
    (end,) = found.ends
    assert (end.title, end.source_class, end.said) == ("Use the stream", "derived", None)
    assert found.links == [ChainLink((TEAM, KEY, ""), (COMPANY, KEY, ""), "revises", _AT)]
    assert not found.cut
    assert await decision_history.current_across(ORG, found.ends) == end

    impact = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200, sides=("impact",))
    assert impact.ends == []
    revised = await decision_history.chain_ends(
        ORG, {DecisionRef(COMPANY, KEY): (0, "seed")}, depth=3, limit=200, sides=("impact",)
    )
    assert _nodes(revised) == [(TEAM, "", 1, "impact")]


async def test_a_link_a_labelled_document_asserts_is_noted_on_the_run_s_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a chain link a labelled document asserts beside the decision that owns it
    notes no row on the run's record of the reader's reads: the chain serves the link on
    that document's word, and a write drawn from it carries no label. The owning decision,
    a node of the chain its leg notes, adds nothing here. Fails too when the link the
    chain leaves out for want of room notes nothing: the cut tells that it exists, so the
    document of another set asserting it is noted as well, and so is a labelled document
    that is no decision where a link the chain passes over ends."""
    shadow = naming.shadow_of("pub")
    adr, other = (shadow, "docs/adr.md"), (shadow, "docs/other.md")
    owner = (TEAM, _at(TEAM))
    store = _Store(
        [(_at(TEAM), _at(COMPANY), "revises"), (_at(COMPANY), _at("ops"), "revises")],
        {**_TEAM_READ, _at(COMPANY): "Use the stream", _at("ops"): "Use the queue"},
    )
    store.install(monkeypatch)
    plain = store.node_links
    rows = {
        adr: ServedRow(shadow, 7, ()),
        other: ServedRow(shadow, 8, ()),
        owner: ServedRow(TEAM),
    }

    doc = Resolved("docs/doc.md", shadow, "pub", "docs/doc.md", "live", row=ServedRow(shadow, 9))

    async def node_links(*a: Any, **kw: Any) -> dict[SeedRef, NodeLinks]:
        got = await plain(*a, **kw)
        out: dict[SeedRef, NodeLinks] = {}
        for s, nl in got.items():
            links = [
                replace(x, owners=(owner, adr) if s.address == _at(TEAM) else (other,))
                for x in nl.links
            ]
            resolved = dict(nl.resolved)
            if s.address == _at(COMPANY):
                to_doc = replace(links[0], other_key=1, other_address=doc.address, owners=())
                links.append(to_doc)
                resolved[to_doc.link] = doc
            out[s] = replace(nl, links=links, resolved=resolved, owner_rows=rows)
        return out

    monkeypatch.setattr(item_links_read, "node_links", node_links)

    with request_work.collect_served() as served:
        found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)

    assert found.links == [ChainLink((TEAM, KEY, ""), (COMPANY, KEY, ""), "revises", _AT)]
    assert found.cut
    assert served.label_sets == {(shadow, 7), (shadow, 8), (shadow, 9)}
    assert served.namespaces == {"pub"}


@pytest.mark.parametrize("limit", [1, 200])
async def test_a_per_item_decision_the_chain_reaches_is_noted_as_a_read_of_its_item(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Fails when a per-item decision the chain reaches, as an end or as the item asserting
    a link, is not noted as a read of the item it governs from, which its row carries: no
    leg serves it, and its check noted nothing, so a write drawn from the chain, whose
    room or cut it took, would reach people that item's list does not admit. Placed, its
    kept link notes it; cut, every link read notes it."""
    from server.core.label_scope import ItemRef

    mirror = "acl-0123456789abcdef01234567"
    owner = (mirror, decision_address(mirror, KEY))
    store = _Store(
        [(_at(TEAM), _at(COMPANY), "revises"), (_at(COMPANY), _at("ops"), "revises")],
        {**_TEAM_READ, _at(COMPANY): "Use the stream", _at("ops"): "Use the queue"},
    )
    store.install(monkeypatch)
    plain = store.node_links

    def per_item(end: Resolved, item: str) -> Resolved:
        return replace(end, row=ServedRow(end.namespace, item=(mirror, item)))

    async def node_links(*a: Any, **kw: Any) -> dict[SeedRef, NodeLinks]:
        got = await plain(*a, **kw)
        out: dict[SeedRef, NodeLinks] = {}
        for s, nl in got.items():
            links = [replace(x, owners=(owner,)) for x in nl.links]
            resolved = {k: per_item(e, f"item-{e.namespace}") for k, e in nl.resolved.items()}
            rows = {owner: ServedRow(COMPANY, item=(mirror, "item-owner"))}
            out[s] = replace(nl, links=links, resolved=resolved, owner_rows=rows)
        return out

    monkeypatch.setattr(item_links_read, "node_links", node_links)

    with request_work.collect_served() as served:
        found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=limit)

    assert found.cut is (limit == 1)
    assert served.items == {
        ItemRef(mirror, "item-company"),
        ItemRef(mirror, "item-ops"),
        ItemRef(mirror, "item-owner"),
    }


async def test_the_link_past_a_bounded_read_that_cuts_the_side_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the link a read past a node's kept links finds, which cuts the side,
    notes no row on the run's record of the reader's reads: a labelled document asserts
    it, the chain serves nothing of it but the cut, and a write drawn from the chain would
    carry no label of that document."""
    shadow = naming.shadow_of("pub")
    adr, other = (shadow, "docs/adr.md"), "elsewhere"
    twice = [(_at(TEAM), _at(COMPANY), "restates"), (_at(TEAM), _at(COMPANY), "revises")]
    titles = {**_TEAM_READ, _at(COMPANY): "Use the stream", _at(other): "Use the queue"}
    store = _Store([*twice, (_at(TEAM), _at(other), "revises")], titles)
    store.install(monkeypatch)
    plain = store.node_links

    async def node_links(*a: Any, **kw: Any) -> dict[SeedRef, NodeLinks]:
        got = await plain(*a, **kw)
        return {
            s: replace(
                nl,
                links=[
                    replace(x, owners=(adr,)) if x.other_address == _at(other) else x
                    for x in nl.links
                ],
                owner_rows={adr: ServedRow(shadow, 7, ())},
            )
            for s, nl in got.items()
        }

    monkeypatch.setattr(item_links_read, "node_links", node_links)

    with request_work.collect_served() as served:
        found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)

    assert _nodes(found) == [(COMPANY, "", 1, "why")] and found.cut
    assert served.label_sets == {(shadow, 7)}


async def test_an_end_the_reader_cannot_resolve_is_no_end_and_no_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision the reader cannot read is an end, or leaves a link behind."""
    _Store([(_at(TEAM), _at(COMPANY), "revises")], _TEAM_READ).install(monkeypatch)

    found = await decision_history.chain_ends(
        ORG, _SEED, depth=3, limit=200, sides=("why", "impact")
    )

    assert found == decision_history.NO_CHAIN


async def test_a_supersedes_chain_places_each_version_by_its_said_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the versions of a decision are not ends carrying their record ids and
    outcomes, the current one a hop past the decision and each older one a hop further, or
    when `current_across` does not name the version said latest."""
    _versions_store().install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert _nodes(found) == [(TEAM, "v3", 1, "why"), (TEAM, "v2", 2, "why"), (TEAM, "v1", 3, "why")]
    said = [e.said.said_at if e.said else None for e in found.ends]
    assert said == [_day(3), _day(6), _day(9)]
    assert [e.title for e in found.ends] == ["Use the stream", "Use the table", "Use cron"]
    assert [(x.from_node[2], x.to_node[2]) for x in found.links] == [("v2", "v1"), ("v3", "v2")]
    latest = await decision_history.current_across(ORG, list(reversed(found.ends)))
    assert latest is not None and latest.version_id == "v3"
    assert await decision_history.current_across(ORG, []) is None

    shallow = await decision_history.chain_ends(
        ORG, {DecisionRef(TEAM, KEY): (1, "why")}, depth=3, limit=200
    )
    assert _nodes(shallow) == [(TEAM, "v3", 2, "why"), (TEAM, "v2", 3, "why")]


async def test_a_decision_of_one_version_shows_no_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the one version of a decision that replaces none is an end: alone it
    would repeat the decision."""
    _Store([], {**_TEAM_READ, _at(TEAM, "v1"): "Use cron"}, {TEAM: [("v1", 9, True)]}).install(
        monkeypatch
    )

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert found.ends == [] and not found.cut


async def test_a_refused_version_serves_no_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a version whose outcome or statement the refusal policy matches serves
    its outcome, or when the versions are not probed under the mined decision's user, the
    statement `memory.history` probes beside the outcome a node shows."""
    store = _versions_store(refused={"Use the table", "Decided Use cron."})
    store.install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert [(e.version_id, e.title) for e in found.ends] == [
        ("v3", "Use the stream"),
        ("v2", ""),
        ("v1", ""),
    ]
    assert len(found.links) == 2
    ((namespace, probed),) = store.probes
    assert namespace == TEAM and "Decided Use the stream." in probed and "Use cron" in probed


async def test_an_anonymized_version_serves_no_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a version whose memory versions an expiry anonymized serves its outcome,
    the current one too once the live row was anonymized, when an anonymized version loses
    the said time `memory.history` still lists it with, or when a version of a key whose
    history the history guards hide serves its outcome or its said time."""
    _versions_store(anonymized={TEAM: 94}).install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert [(e.version_id, e.title) for e in found.ends] == [
        ("v3", "Use the stream"),
        ("v2", ""),
        ("v1", ""),
    ]
    assert all(e.said is not None for e in found.ends)

    _versions_store(anonymized={TEAM: 97}).install(monkeypatch)
    shell = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)
    assert [e.title for e in shell.ends] == ["", "", ""]

    _versions_store(marked=()).install(monkeypatch)
    hidden = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)
    assert [(e.title, e.said) for e in hidden.ends] == [("", None)] * 3
    assert await decision_history.current_across(ORG, hidden.ends) is None


async def test_a_version_of_a_key_high_in_any_version_serves_no_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.history` audits each statement it serves of a decision with a `high`
    version, and the chain audits no read. Fails when a version of such a key serves its
    outcome, the current one included and whatever its head's label, when it loses the
    said time the history lists it with, or when its texts are probed."""
    store = _versions_store(high={TEAM})
    store.install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert [(e.version_id, e.title) for e in found.ends] == [("v3", ""), ("v2", ""), ("v1", "")]
    assert [e.said.said_at if e.said else None for e in found.ends] == [_day(3), _day(6), _day(9)]
    assert all(not texts for _, texts in store.probes)


async def test_a_version_is_read_again_without_its_sources_and_of_the_mined_writer_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain checks a version's text, never its sources, and only the mined decision
    holds lineage links. Fails when the versions are read again with their edges, or with
    those of every other writer holding a decision record at the key."""
    store = _versions_store()
    store.install(monkeypatch)

    await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert store.version_reads == [
        {"namespace": TEAM, "keys": [KEY], "with_edges": False, "writer": EXTRACTOR_WRITER}
    ]


async def test_a_version_of_an_earlier_life_serves_no_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key deleted and written again keeps the closed records of its earlier life, which
    the lineage writer chains by said time with the new life's. Fails when a version
    written before the key's current life began serves its outcome or its said time, which
    `memory.history` never lists, or when its texts are probed."""
    # The current life began four days ago, after v1 and v2 were written.
    store = _versions_store(began={TEAM: 4})
    store.install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)

    assert [(e.version_id, e.title) for e in found.ends] == [
        ("v3", "Use the stream"),
        ("v2", ""),
        ("v1", ""),
    ]
    assert [e.said.said_at if e.said else None for e in found.ends] == [_day(3), None, None]
    assert len(found.links) == 2
    assert store.probes == [(TEAM, ["Decided Use the stream.", "Use the stream"])]


async def test_a_start_is_followed_on_the_side_it_was_reached_on_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `both`, a decision the walk reached on one side of the seed is followed on that
    side alone: a decision that revises one the seed rests on does not rest on the seed,
    and the versions of a decision that rests on the seed are not what the seed rests on.
    Fails when a why-side start reads links into it or places the decision that revises
    it, when an impact-side start places its versions or reads links out of it, or when
    the seed is not followed on each side."""
    both: tuple[Side, Side] = ("why", "impact")

    def store() -> _Store:
        # The company's decision revises the team's, which was said three times.
        made = _versions_store(
            [(_at(COMPANY), _at(TEAM), "revises")], {_at(COMPANY): "Use the stream"}
        )
        made.install(monkeypatch)
        return made

    why = store()
    found = await decision_history.chain_ends(
        ORG, {DecisionRef(TEAM, KEY): (1, "why")}, depth=3, limit=200, sides=both
    )
    assert _nodes(found) == [(TEAM, "v3", 2, "why"), (TEAM, "v2", 3, "why")]
    assert {direction for _, direction in why.reads} == {"out"}

    impact = store()
    found = await decision_history.chain_ends(
        ORG, {DecisionRef(TEAM, KEY): (1, "impact")}, depth=3, limit=200, sides=both
    )
    assert _nodes(found) == [(COMPANY, "", 2, "impact")]
    assert {direction for _, direction in impact.reads} == {"in"}

    store()
    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200, sides=both)
    assert _nodes(found) == [
        (COMPANY, "", 1, "impact"),
        (TEAM, "v3", 1, "why"),
        (TEAM, "v2", 2, "why"),
        (TEAM, "v1", 3, "why"),
    ]


async def test_a_start_the_reader_does_not_read_reads_no_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a start that does not resolve for the reader, so whose decision the
    reader does not read, reads or serves the links that decision owns."""
    store = _Store([(_at(TEAM), _at(COMPANY), "revises")], {_at(COMPANY): "Use the stream"})
    store.install(monkeypatch)

    found = await decision_history.chain_ends(
        ORG, _SEED, depth=3, limit=200, sides=("why", "impact")
    )

    assert found == decision_history.NO_CHAIN and store.reads == []


async def test_a_lone_current_version_takes_no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a current version that replaces no version takes the last place, cutting
    an end of another scope and then leaving itself out."""
    zeta = "zeta"
    _Store(
        [(_at(TEAM), _at(zeta), "revises")],
        {**_TEAM_READ, _at(TEAM, "v1"): "Use cron", _at(zeta): "Use the stream"},
        {TEAM: [("v1", 9, True)]},
    ).install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)

    assert _nodes(found) == [(zeta, "", 1, "why")] and not found.cut


async def test_the_limit_and_a_full_read_cut_the_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a side places more ends than its limit, or does not say it was cut past
    it, or when a node holding a link past those its read kept does not say so."""
    other = "elsewhere"
    links = [(_at(TEAM), _at(COMPANY), "revises"), (_at(TEAM), _at(other), "restates")]
    titles = {**_TEAM_READ, _at(COMPANY): "Use the stream", _at(other): "Use the stream"}
    _Store(links, titles).install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)

    assert _nodes(found) == [(COMPANY, "", 1, "why")] and found.cut
    assert [x.to_node[0] for x in found.links] == [COMPANY]

    # The read wants one link and keeps the first two in key order, both to the company,
    # which takes the one place: the link past them cuts the side.
    twice = [(_at(TEAM), _at(COMPANY), "restates"), (_at(TEAM), _at(COMPANY), "revises")]
    _Store([*twice, (_at(TEAM), _at(other), "revises")], titles).install(monkeypatch)
    past = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)
    assert _nodes(past) == [(COMPANY, "", 1, "why")] and len(past.links) == 2 and past.cut


def _wide(far: int = 0) -> tuple[_Store, list[str]]:
    """The team's decision restates five decisions, each of which revises the next two:
    with room for six, the five take all but one place, and each of their reads, which
    wants one link, keeps both of its links and is bounded. The first `far` of them each
    revise a decision of their own besides, sorting past all of them. Returns the store
    and the five decisions."""
    names = sorted((f"s{i}" for i in range(7)), key=lambda n: addresses.key(ORG, _at(n)))
    ds, past = names[:5], names[5:]
    links = [(_at(TEAM), _at(d), "restates") for d in ds]
    links += [(_at(d), _at(ds[(i + j) % 5]), "revises") for i, d in enumerate(ds) for j in (1, 2)]
    links += [(_at(ds[i]), _at(past[i]), "revises") for i in range(far)]
    titles = {**_TEAM_READ, **{_at(n): f"Use {n}" for n in names}}
    return _Store(links, titles), ds


async def test_the_reads_past_every_bounded_node_of_a_side_are_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reads past the bounded nodes of a side take a statement each, which
    a wide chain multiplies past what the shared pool holds, or when any of them is left
    out: one read past all five, which finds no more and cuts nothing. With a decision
    past two of them, each asserted by a labelled document, both are found, the side is
    cut and each document is noted."""
    store, ds = _wide()
    store.install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=6)

    assert sorted(n[0] for n in _nodes(found)) == sorted(ds) and not found.cut
    assert len(store.reads) == 3  # each hop's links, then the one read past
    assert sorted(store.reads[-1][0]) == sorted(_at(d) for d in ds)

    shadow = naming.shadow_of("pub")
    adr, other = (shadow, "docs/adr.md"), (shadow, "docs/other.md")
    rows = {adr: ServedRow(shadow, 7, ()), other: ServedRow(shadow, 8, ())}
    store, ds = _wide(far=2)
    store.install(monkeypatch)
    plain = store.node_links
    # The link past each of the first two, which a labelled document asserts.
    owner_of = {_at(ds[0]): adr, _at(ds[1]): other}

    async def node_links(*a: Any, **kw: Any) -> dict[SeedRef, NodeLinks]:
        got = await plain(*a, **kw)
        if not kw.get("after"):
            return got
        return {
            s: replace(
                nl,
                links=[replace(x, owners=(owner_of[s.address],)) for x in nl.links],
                owner_rows=rows,
            )
            if s.address in owner_of
            else nl
            for s, nl in got.items()
        }

    monkeypatch.setattr(item_links_read, "node_links", node_links)

    with request_work.collect_served() as served:
        cut = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=6)

    assert sorted(n[0] for n in _nodes(cut)) == sorted(ds) and cut.cut
    assert len(store.reads) == 3
    assert served.label_sets == {(shadow, 7), (shadow, 8)}


async def test_a_failed_read_past_the_bounded_nodes_fails_the_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read past the bounded nodes is taken as finding none: the side
    would answer uncut. Its error escapes `chain_ends`, whose leg then serves the walk
    alone and names it (`decision_links_unread`)."""
    store, _ = _wide()
    store.install(monkeypatch)
    plain = store.node_links

    async def node_links(*a: Any, **kw: Any) -> dict[SeedRef, NodeLinks]:
        if kw.get("after"):
            raise ConnectionError("the read past the nodes failed")
        return await plain(*a, **kw)

    monkeypatch.setattr(item_links_read, "node_links", node_links)

    with pytest.raises(ConnectionError):
        await decision_history.chain_ends(ORG, _SEED, depth=3, limit=6)


async def test_a_read_that_kept_every_link_of_its_node_cuts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that holds one link more than it wants says the side was cut
    though its node holds no other: both links reach the company, which takes the one
    place, and nothing lies past them."""
    twice = [(_at(TEAM), _at(COMPANY), "restates"), (_at(TEAM), _at(COMPANY), "revises")]
    store = _Store(twice, {**_TEAM_READ, _at(COMPANY): "Use the stream"})
    store.install(monkeypatch)

    found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=1)

    assert _nodes(found) == [(COMPANY, "", 1, "why")] and len(found.links) == 2
    assert not found.cut


async def test_no_chain_past_the_depth_or_before_the_link_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a start at the depth reads links, or when any link is read before every
    live replica reads the link tables."""
    store = _Store(
        [(_at(TEAM), _at(COMPANY), "revises")], {**_TEAM_READ, _at(COMPANY): "Use the stream"}
    )
    store.install(monkeypatch)

    assert (
        await decision_history.chain_ends(
            ORG, {DecisionRef(TEAM, KEY): (3, "why")}, depth=3, limit=200
        )
        == decision_history.NO_CHAIN
    )

    async def closed(_migration: int) -> bool:
        return False

    monkeypatch.setattr(decision_history, "fleet_at_cached", closed)
    assert (
        await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)
        == decision_history.NO_CHAIN
    )
    assert store.reads == []


async def test_served_lives_lists_a_key_where_the_history_lists_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key the head check does not serve (stamped in place, or a history
    behind its head), one with no head or one the erasure fence drops has a life, when a
    served key's life does not begin at its head's `created_at` with the newest version an
    expiry anonymized and whether a version is `high`, or when the bounds and heads are
    not read in the request's scope, with sequential consistency and at no record
    bound."""
    from server.core import ch
    from server.memory.store import past_time as store

    born = _day(10)
    served, marked, labelled, stamped, behind, gone = (
        (*EXTRACTOR_WRITER, f"decision:{name}")
        for name in ("served", "marked", "labelled", "stamped", "behind", "gone")
    )

    def bounds(anonymized: int | None = None, *, high: bool = False) -> store.KeyBounds:
        return store.KeyBounds(5, None, None, anonymized, high, born, "", "active")

    asked: list[tuple[list[KeyId], int, Any, bool]] = []

    async def bounds_and_heads(
        org: str, namespace: str, ids: Sequence[KeyId], record_ns: int, *, scope: Any, **_: Any
    ) -> Any:
        asked.append((list(ids), record_ns, scope, ch.sequential_reads_active()))
        held = {
            served: bounds(),
            marked: bounds(3),
            labelled: bounds(high=True),
            stamped: bounds(),
            behind: bounds(),
        }
        heads = {
            served: store.Head(5, None, None, born, "active"),
            marked: store.Head(5, None, None, born, "active"),
            labelled: store.Head(5, None, None, born, "active"),
            stamped: store.Head(5, born, None, born, "active"),
            behind: store.Head(6, None, None, born, "active"),
        }
        # Each key under the namespace alone (`store.ByName`).
        return (
            {key: {TEAM: b} for key, b in held.items()},
            {key: {TEAM: h} for key, h in heads.items()},
            None,
        )

    def fence_of(fence: past_time.Fence) -> Any:
        async def read(org: str, namespace: str, started_s: int) -> past_time.Fence:
            return fence

        return read

    monkeypatch.setattr(store, "bounds_and_heads", bounds_and_heads)
    monkeypatch.setattr(past_time, "_fence", fence_of(past_time.Fence()))
    monkeypatch.setattr(past_time, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(settings, "retention_memory_days", 0)
    ids = [served, marked, labelled, stamped, behind, gone]

    lives = await past_time.served_lives(ORG, TEAM, ids, 1)

    assert lives == {
        served: past_time.KeyLife(born, None, high=False),
        marked: past_time.KeyLife(born, 3, high=False),
        labelled: past_time.KeyLife(born, None, high=True),
    }
    assert asked == [(ids, 0, WHOLE_NAMESPACE, True)]

    monkeypatch.setattr(past_time, "_fence", fence_of(past_time.Fence(extractor=True)))
    assert await past_time.served_lives(ORG, TEAM, ids, 1) == {}


# --- The chain's nodes and edges -----------------------------------------------------------


def _head(
    namespace: str,
    key: str,
    text: str,
    *,
    mined: bool = True,
    at: datetime = _AT,
    source_class: str = "derived",
) -> KindHead:
    agent, user_id, session_id = EXTRACTOR_WRITER if mined else ("writer", "-", "-")
    return KindHead(
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=key,
        memory_id=f"id-{namespace}-{key}-{agent}",
        memory_type="decision" if key.startswith("decision:") else "note",
        tags=(),
        actor="w",
        created_at=at,
        version=1,
        sensitivity="low",
        text=text,
        source_class=source_class,
    )


def _newer(namespace: str, n: int) -> KindHead:
    """A row another writer holds at KEY, `n` hours newer than the mined decision."""
    h = _head(namespace, KEY, f"Note {n}", mined=False, at=_AT + timedelta(hours=n))
    return replace(h, agent=f"writer-{n}", memory_id=f"{h.memory_id}-{n}")


def _end(
    namespace: str, version: str, hop: int, title: str, said: int, source_class: str = "derived"
) -> ChainEnd:
    stamp = VersionStamp(version or "c", _day(said), _day(said))
    return ChainEnd(namespace, KEY, version, hop, "why", title, source_class, stamp)


class _Chain:
    """A walk over fake reads: live rows by (namespace, key), memory edges, and the
    decision chain `chain_ends` answers, with the arguments it was called with."""

    def __init__(
        self,
        heads: Iterable[KindHead],
        edges: Iterable[tuple[str, str, str]],
        decided: DecisionChain,
    ) -> None:
        self.heads = list(heads)
        self.edges = [Edge(a, b, r, _day(1)) for a, b, r in edges]
        self.decided = decided
        self.asked: list[dict[str, Any]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def kind_heads(
            org: str, namespace: str, keys: Sequence[str], **_: Any
        ) -> list[KindHead]:
            return [h for h in self.heads if h.namespace == namespace and h.memory_key in keys]

        async def chain_edges(
            org: str, namespace: str, keys: Sequence[str], **_: Any
        ) -> ChainEdgeRead:
            out: list[Any] = [("from", e) for e in self.edges if e.from_key in keys]
            return ChainEdgeRead(out, False)

        async def chain_ends(org: str, starts: Any, **kw: Any) -> DecisionChain:
            self.asked.append({"starts": dict(starts), **kw})
            return self.decided

        async def facts(*_: Any) -> chain._Facts:
            return chain._Facts({}, set(), {}, [])

        async def nothing(*_: Any) -> list[Any]:
            return []

        async def no_decision(*_: Any) -> None:
            return None

        monkeypatch.setattr(chain, "request_scope", lambda: WHOLE_NAMESPACE)
        monkeypatch.setattr(chain, "kind_heads", kind_heads)
        monkeypatch.setattr(operator_edges, "chain_edges", chain_edges)
        monkeypatch.setattr(decision_history, "chain_ends", chain_ends)
        monkeypatch.setattr(chain, "_facts", facts)
        monkeypatch.setattr(chain, "_suggested", nothing)
        monkeypatch.setattr(chain, "seed_decision", no_decision)


async def _answer(**kw: Any) -> Any:
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(
            MemoryChainInput(org=ORG, namespace=TEAM, memory_key=KEY, **kw)
        )
    return out, served.namespaces


async def test_the_chain_keys_each_node_by_namespace_key_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one key in two namespaces is not two nodes, when a node of another
    namespace does not name it or one of the request's does, when a version does not carry
    its record id and the decision's row with its outcome, when an edge does not name each
    end's namespace and version, when a sentence does not name another namespace or a
    version's said day, or quotes a decision end by a row other than its mined one, when
    the leg is not asked from each decision node at its hop with the room the walk left,
    or when the run's record does not note the other namespace."""
    links = [
        ChainLink((TEAM, KEY, ""), (COMPANY, KEY, ""), "revises", _AT),
        ChainLink((TEAM, KEY, "v3"), (TEAM, KEY, "v1"), "supersedes", _AT),
    ]
    decided = DecisionChain(
        [
            _end(COMPANY, "", 1, "Use the stream", 9),
            _end(TEAM, "v3", 1, "Use the table", 3),
            _end(TEAM, "v1", 2, "Use cron", 9),
        ],
        links,
        False,
    )
    walk = _Chain(
        [
            _head(TEAM, KEY, "Use the table for the export jobs"),
            # The newest row at the key, which a version's row is never built on.
            _head(TEAM, KEY, "Keep the table", mined=False, at=_AT + timedelta(hours=1)),
            _head(TEAM, "note:queue", "The queue backs exports"),
            _head(COMPANY, KEY, "Use the stream for every export"),
        ],
        [(KEY, "note:queue", "depends_on")],
        decided,
    )
    walk.install(monkeypatch)

    out, served = await _answer()

    named = [(n.memory_key, n.namespace, n.version_id, n.hop, n.direction) for n in out.nodes]
    assert named == [
        (KEY, "", "", 0, "seed"),
        (KEY, "", "v3", 1, "why"),
        (KEY, COMPANY, "", 1, "why"),
        ("note:queue", "", "", 1, "why"),
        (KEY, "", "v1", 2, "why"),
    ]
    dumped = [n.model_dump(mode="json") for n in out.nodes]
    assert "namespace" not in dumped[0] and "version_id" not in dumped[0]
    assert dumped[1]["version_id"] == "v3" and "namespace" not in dumped[1]
    assert dumped[2]["namespace"] == COMPANY and "version_id" not in dumped[2]
    (company,) = out.nodes[2].rows
    assert (company.memory_id, company.excerpt) == (
        f"id-{COMPANY}-{KEY}-{EXTRACTOR_WRITER[0]}",
        "Use the stream for every export",
    )
    (version,) = out.nodes[1].rows
    assert (version.memory_id, version.agent, version.excerpt, version.written_at) == (
        f"id-{TEAM}-{KEY}-{EXTRACTOR_WRITER[0]}",
        EXTRACTOR_WRITER[0],
        "Use the table",
        _day(3),
    )

    by_relation = {e.relation: e for e in out.edges}
    revises = by_relation["revises"].model_dump(mode="json")
    assert revises["to_namespace"] == COMPANY
    assert not {"from_namespace", "from_version", "to_version"} & revises.keys()
    # The link is the mined decision's, so its sentence quotes that row, not a newer one.
    assert by_relation["revises"].sentence == (
        f"{KEY} (decision, decided) revises {KEY} in {COMPANY} (decision, decided): "
        '"Use the table for the export jobs" (14 Dec).'
    )
    supersedes = by_relation["supersedes"]
    assert (supersedes.from_version, supersedes.to_version, supersedes.author) == ("v3", "v1", "")
    assert supersedes.sentence == (
        f"{KEY} as said 11 Dec (decision) replaces {KEY} as said 5 Dec (decision): "
        '"Use the table" (14 Dec).'
    )
    assert [e.relation for e in out.edges] == ["supersedes", "revises", "depends_on"]

    (asked,) = walk.asked
    assert asked == {
        "starts": _SEED,
        "depth": 3,
        "limit": chain.MAX_CHAIN_NODES - 1,
        "sides": ["why"],
    }
    assert COMPANY in served


@pytest.mark.parametrize(
    ("row", "record", "named", "quoted"),
    [
        ("imported", "derived", "imported", False),
        ("external", "derived", "external", False),
        ("external", "imported", "imported", False),
        ("derived", "external", "external", False),
        ("derived", "derived", "", True),
        ("asserted", "derived", "", True),
    ],
    ids=[
        "imported row",
        "external row",
        "external row, imported record",
        "external record",
        "an inference",
        "a row written in loom",
    ],
)
async def test_a_version_names_the_copied_class_its_decision_is_read_by(
    monkeypatch: pytest.MonkeyPatch, row: str, record: str, named: str, quoted: bool
) -> None:
    """Fails when a version of a decision names the class of its own record alone: a
    version stored as an inference, of a decision whose mined row a copy wrote, would
    serve its outcome as written in Loom and a sentence would quote it. A version whose
    row and record were both written in Loom names no class and is quoted."""
    decided = DecisionChain(
        [
            _end(TEAM, "v3", 1, "Use the table", 3, source_class=record),
            _end(TEAM, "v1", 2, "Use cron", 9, source_class=record),
        ],
        [ChainLink((TEAM, KEY, "v3"), (TEAM, KEY, "v1"), "supersedes", _AT)],
        False,
    )
    _Chain([_head(TEAM, KEY, "Use the table", source_class=row)], [], decided).install(monkeypatch)

    out, _ = await _answer()

    versions = [n for n in out.nodes if n.version_id]
    assert [n.version_id for n in versions] == ["v3", "v1"]
    assert [r.source_class for n in versions for r in n.rows] == [named, named]
    (edge,) = out.edges
    assert ('"Use the table"' in edge.sentence) is quoted


async def test_a_link_sentence_quotes_a_decision_end_by_its_mined_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a lineage link's sentence quotes a decision of another namespace by a
    newer row another writer holds at its key rather than by the mined decision that holds
    the link, or when that decision's node stops serving the newer row."""
    decided = DecisionChain(
        [ChainEnd(COMPANY, KEY, "", 1, "impact", "Use the stream", "derived")],
        [ChainLink((COMPANY, KEY, ""), (TEAM, KEY, ""), "revises", _AT)],
        False,
    )
    _Chain(
        [
            _head(TEAM, KEY, "Use the table"),
            _head(COMPANY, KEY, "Use the stream for every export"),
            _head(COMPANY, KEY, "Drop the stream", mined=False, at=_AT + timedelta(hours=1)),
        ],
        [],
        decided,
    ).install(monkeypatch)

    out, _ = await _answer(direction="impact")

    (company,) = [n for n in out.nodes if n.namespace == COMPANY]
    assert [r.excerpt for r in company.rows] == [
        "Drop the stream",
        "Use the stream for every export",
    ]
    (edge,) = out.edges
    assert edge.sentence == (
        f"{KEY} in {COMPANY} (decision, decided) revises {KEY} (decision, decided): "
        '"Use the stream for every export" (14 Dec).'
    )


async def test_a_node_shows_the_mined_row_its_link_sentence_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a node whose key holds more live rows than an answer shows leaves out the
    mined decision that holds a lineage link, so the link's sentence quotes a row no node
    serves: the walk's node and the leg's end alike."""
    decided = DecisionChain(
        [_end(COMPANY, "", 1, "Use the stream", 9)],
        [ChainLink((TEAM, KEY, ""), (COMPANY, KEY, ""), "revises", _AT)],
        False,
    )
    _Chain(
        [
            _head(TEAM, KEY, "Use the table"),
            _head(COMPANY, KEY, "Use the stream"),
            *(_newer(ns, n) for ns in (TEAM, COMPANY) for n in range(1, chain.ROWS_SHOWN + 1)),
        ],
        [],
        decided,
    ).install(monkeypatch)

    out, _ = await _answer()

    # The mined row takes the place of the oldest of the newer rows.
    shown = [f"Note {n}" for n in range(chain.ROWS_SHOWN, 1, -1)]
    assert [[r.excerpt for r in n.rows] for n in out.nodes] == [
        [*shown, "Use the table"],
        [*shown, "Use the stream"],
    ]
    (edge,) = out.edges
    assert edge.sentence == (
        f"{KEY} (decision, decided) revises {KEY} in {COMPANY} (decision, decided): "
        '"Use the table" (14 Dec).'
    )


async def test_a_seed_whose_mined_decision_sits_behind_newer_notes_serves_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the seed's decision record is not read and served because its key holds
    as many newer rows of other writers, none a decision, as an answer shows: the seed's
    node shows its mined decision, so the seed is a decision."""
    _Chain(
        [
            _head(TEAM, KEY, "Use the table"),
            *(replace(_newer(TEAM, n), memory_type="note") for n in range(1, chain.ROWS_SHOWN + 1)),
        ],
        [],
        decision_history.NO_CHAIN,
    ).install(monkeypatch)
    record = DecisionRow(memory_key=KEY, namespace=TEAM, outcome="Use the table")
    asked: list[tuple[str, str, str]] = []

    async def seed_decision(org: str, namespace: str, key: str) -> DecisionRow:
        asked.append((org, namespace, key))
        return record

    monkeypatch.setattr(chain, "seed_decision", seed_decision)

    out, _ = await _answer()

    (seed,) = out.nodes
    assert [r.memory_type for r in seed.rows] == [*["note"] * (chain.ROWS_SHOWN - 1), "decision"]
    assert asked == [(ORG, TEAM, KEY)]
    assert out.seed_decision == record


async def test_an_end_with_no_row_adds_no_node_no_edge_and_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an end whose decision serves no row to the reader is a node or leaves its
    edge, or when the leg changes what the walk counts: `not_shown` counts the walk's
    hidden keys alone."""
    decided = DecisionChain(
        [_end(COMPANY, "", 1, "Use the stream", 9)],
        [ChainLink((TEAM, KEY, ""), (COMPANY, KEY, ""), "revises", _AT)],
        False,
    )
    _Chain(
        [_head(TEAM, KEY, "Use the table"), _head(TEAM, "note:queue", "The queue")],
        [(KEY, "note:queue", "depends_on"), (KEY, "note:gone", "depends_on")],
        decided,
    ).install(monkeypatch)

    out, served = await _answer()

    assert [(n.memory_key, n.namespace) for n in out.nodes] == [(KEY, ""), ("note:queue", "")]
    assert [e.relation for e in out.edges] == ["depends_on"]
    assert out.not_shown == 1 and not out.cut
    assert COMPANY not in served


async def test_a_per_item_decision_the_chain_reaches_is_no_node_and_no_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a per-item decision a lineage link reaches, which resolves under the
    collection that shows it while its rows live in the collection's mirror, is a node,
    leaves its edge or is walked past: the leg reads an end's rows in the namespace its
    node names, where the decision holds none, so the handler drops it with its link and
    notes nothing of it. The place it takes in the walk notes the item it governs from as
    read (`decision_history._item_rows`)."""
    from server.core.label_scope import ItemRef

    mirror, item = "acl-0123456789abcdef01234567", "chat://acme/general/1#source-1"
    stored, shown = _at(mirror), _at(COMPANY)
    store = _Store([(_at(TEAM), stored, "revises")], {**_TEAM_READ, stored: "Use the stream"})
    store.install(monkeypatch)
    plain = store._resolved

    def resolved(address: str) -> Resolved:
        if address != stored:
            return plain(address)
        row = ServedRow(COMPANY, item=(mirror, item))
        return Resolved(shown, mirror, COMPANY, stored, "live", "Use the stream",
                        kind="decision", source_class="derived", access="per_item", row=row)  # fmt: skip

    monkeypatch.setattr(store, "_resolved", resolved)
    with request_work.collect_served() as reached:
        found = await decision_history.chain_ends(ORG, _SEED, depth=3, limit=200)
    assert _nodes(found) == [(COMPANY, "", 1, "why")]
    assert [s for read, _ in store.reads for s in read] == [_at(TEAM), shown]

    _Chain(
        [_head(TEAM, KEY, "Use the table"), _head(mirror, KEY, "Use the stream")], [], found
    ).install(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(
            MemoryChainInput(org=ORG, namespace=TEAM, memory_key=KEY)
        )

    assert [(n.memory_key, n.namespace) for n in out.nodes] == [(KEY, "")]
    assert out.edges == []
    assert reached.items == {ItemRef(mirror, item)} and served.items == set()
    assert served.namespaces.isdisjoint({COMPANY, mirror})


async def test_the_leg_shares_the_node_cap_and_says_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the leg is not given the room the walk left of MAX_CHAIN_NODES on each
    side the request asks for, or when the answer does not say it was cut when the leg
    was."""
    walk = _Chain([_head(TEAM, KEY, "Use the table")], [], DecisionChain([], [], True))
    walk.install(monkeypatch)

    out, _ = await _answer(direction="both")

    assert out.cut
    (asked,) = walk.asked
    assert (asked["limit"], asked["sides"]) == (chain.MAX_CHAIN_NODES, ["why", "impact"])


async def test_a_decision_end_the_walk_shows_stays_the_walk_s_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision of the request's namespace that the walk already shows is
    shown twice, or when its link is dropped, or when the leg is not asked to follow it on
    the side the walk placed it and the seed on each."""
    other = "decision:export"
    decided = DecisionChain(
        [ChainEnd(TEAM, other, "", 1, "why", "Use the stream", "derived")],
        [ChainLink((TEAM, KEY, ""), (TEAM, other, ""), "restates", _AT)],
        False,
    )
    walk = _Chain(
        [_head(TEAM, KEY, "Use the table"), _head(TEAM, other, "Use the stream")],
        [(KEY, other, "depends_on")],
        decided,
    )
    walk.install(monkeypatch)

    out, _ = await _answer()

    assert [(n.memory_key, n.namespace, n.version_id) for n in out.nodes] == [
        (KEY, "", ""),
        (other, "", ""),
    ]
    assert sorted(e.relation for e in out.edges) == ["depends_on", "restates"]

    await _answer(direction="impact")
    assert [asked["starts"] for asked in walk.asked] == [
        {**_SEED, DecisionRef(TEAM, other): (1, "why")},
        {**_SEED, DecisionRef(TEAM, other): (1, "impact")},
    ]


async def test_a_failed_decision_links_read_serves_the_walk_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the decision links fails the chain, or serves the walk
    without naming the partial answer."""
    walk = _Chain(
        [_head(TEAM, KEY, "Use the table"), _head(TEAM, "note:queue", "The queue")],
        [(KEY, "note:queue", "depends_on")],
        decision_history.NO_CHAIN,
    )
    walk.install(monkeypatch)

    async def unread(*_: Any, **__: Any) -> DecisionChain:
        raise RuntimeError("links unread")

    monkeypatch.setattr(decision_history, "chain_ends", unread)
    with degradations.scoped():
        out, _ = await _answer()
        noted = degradations.current()

    assert [n.memory_key for n in out.nodes] == [KEY, "note:queue"]
    assert [e.relation for e in out.edges] == ["depends_on"] and not out.cut
    assert any("decision_links_unread" in n for n in noted), noted


async def test_an_agent_s_decision_row_starts_no_decision_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision row no extractor wrote, which holds no lineage link, asks the
    leg for links."""
    walk = _Chain(
        [_head(TEAM, KEY, "Use the table", mined=False)],
        [],
        DecisionChain([_end(COMPANY, "", 1, "Use the stream", 9)], [], True),
    )
    walk.install(monkeypatch)

    out, _ = await _answer()

    assert walk.asked == []
    assert [n.memory_key for n in out.nodes] == [KEY] and not out.cut

"""A mined decision's lineage links: the whole set it owns, built from its lineage
(`server.memory.domain.decision_lineage_links`), and how its events send that set through the link
writer's lineage door (`server.memory.app.decision_lineage_links`)."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.domain.addresses import canonical, decision_address
from server.knowledge.domain.item_links import ItemRef, LineageLink
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_current, decision_ends, decision_gates, decision_review
from server.memory.app import decision_lineage_links as app
from server.memory.domain import decision_lineage_links as links
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER, LineageEdge
from server.memory.store.records import DecisionRecord, KindRecord
from server.observability import degradations

T0 = datetime(2026, 3, 2, 9, tzinfo=UTC)
KEY = "decision:" + "a" * 32
OTHER = decision_address("payments", "decision:" + "b" * 32)
EXTRACTOR = EXTRACTOR_WRITER


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _edge(uri: str, *, record_ids: tuple[str, ...] = ("v1",), **over: Any) -> LineageEdge:
    edge = LineageEdge(
        org="acme",
        key=("team", EXTRACTOR_AGENT, "-", "-", KEY),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        record_ids=record_ids,
        stance="states",
    )
    return replace(edge, **over)


def _version(rid: str, said: float | None, ingested: float) -> VersionStamp:
    return VersionStamp(rid, None if said is None else _at(said), _at(ingested))


def _address(version: str = "") -> str:
    return decision_address("team", KEY, version)


# --- the set a decision owns ----------------------------------------------------------


def test_a_decision_links_each_kept_source_each_version_in_said_order_and_its_scope_links() -> None:
    """Fails when a source lineage keeps is not linked, when versions are chained in the
    order they were written rather than said, or when a scope link is dropped."""
    edges = [
        _edge("docs/standup.md", record_ids=("v1",)),
        _edge("docs/review.md", record_ids=("v2",)),
        _edge("docs/retro.md", record_ids=("v3",)),
    ]
    # Written v2, v1, v3; said v1, v3, v2.
    versions = [_version("v2", 30, 31), _version("v1", 10, 40), _version("v3", 20, 50)]

    got = links.link_set(
        "team",
        KEY,
        edges=edges,
        versions=versions,
        active_id="v2",
        scope=[ScopeLink("restates", OTHER)],
    )

    owner = _address()
    assert got == [
        *(
            LineageLink("decided_in", canonical(u), owner)
            for u in sorted(["docs/retro.md", "docs/review.md", "docs/standup.md"])
        ),
        LineageLink("supersedes", _address("v3"), _address("v1")),
        LineageLink("supersedes", _address("v2"), _address("v3")),
        LineageLink("restates", owner, OTHER),
    ]


def test_a_version_with_no_said_time_takes_its_place_by_ingest_time() -> None:
    versions = [_version("late", None, 25), _version("early", 5, 6), _version("mid", 20, 21)]
    got = links.link_set("team", KEY, edges=[], versions=versions, active_id=None)
    assert [(link.from_address, link.to_address) for link in got] == [
        (_address("mid"), _address("early")),
        (_address("late"), _address("mid")),
    ]


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"state": "retired"}, id="retired"),
        pytest.param({"stance": "folded"}, id="folded past the cap"),
        pytest.param({"cause": "retention"}, id="privacy removal"),
        pytest.param({"record_ids": ("proposal-1",)}, id="a proposal's"),
        pytest.param({"record_ids": ()}, id="untagged, no active version"),
        pytest.param({"source_uri": ""}, id="no address"),
        pytest.param({"source_uri": OTHER}, id="a decision address"),
    ],
)
def test_a_source_lineage_does_not_keep_links_nothing(over: dict[str, Any]) -> None:
    """Fails when a retired, folded, privacy-removed or unsupporting source, or one with no
    item address, still runs a `decided_in` link to the decision."""
    edge = _edge("docs/standup.md", **over)
    got = links.link_set("team", KEY, edges=[edge], versions=[_version("v1", 1, 1)], active_id=None)
    assert got == []


def test_an_untagged_source_supports_the_active_version() -> None:
    edge = _edge("docs/standup.md", record_ids=())
    got = links.link_set("team", KEY, edges=[edge], versions=[_version("v1", 1, 1)], active_id="v1")
    assert got == [LineageLink("decided_in", canonical("docs/standup.md"), _address())]


def test_merged_keeps_one_link_per_decision_the_added_one_winning() -> None:
    third = decision_address("billing", KEY)
    stored = [ScopeLink("restates", OTHER), ScopeLink("revises", third)]
    assert links.merged(stored, [ScopeLink("revises", OTHER)]) == [
        ScopeLink("revises", third),
        ScopeLink("revises", OTHER),
    ]
    assert links.merged(stored, drop={OTHER}) == [ScopeLink("revises", third)]
    assert links.merged(stored, [ScopeLink("revises", OTHER)], drop={OTHER}) == [
        ScopeLink("revises", third)
    ]


# --- sending the set ------------------------------------------------------------------


def _row(**over: Any) -> SimpleNamespace:
    row = {
        "namespace": "team",
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "memory_id": "00000000-0000-0000-0000-000000000009",
        "actor": "ops@example.com",
        "version": 4,
        "status": "active",
        "tombstoned_at": None,
    }
    return SimpleNamespace(**(row | over))


class _Lineage:
    """The decision's head row, edges, versions and stored scope links, the lease, and what
    the lineage door was sent."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.row: SimpleNamespace | None = _row()
        self.edges = [_edge("docs/standup.md", record_ids=("v1",))]
        self.held = [KindRecord(KEY, ("loom", "-", "-"), "v1", "{}", _at(1), valid_at=_at(1))]
        self.scope: list[tuple[str, str, str]] = []  # (relation, owner, other end)
        self.sent: list[tuple[ItemRef, list[LineageLink], Any, bool]] = []
        self.leases: list[str] = []
        self.lease_busy = False
        self.holders: list[tuple[str, str]] = []
        self.failing: set[str] = set()  # owner addresses whose send raises
        self.gates_open = True
        self._patch(mp)

    def _patch(self, mp: pytest.MonkeyPatch) -> None:
        world = self

        async def gate() -> bool:
            return world.gates_open

        async def head(idents: list[Any], **kw: Any) -> dict[Any, Any]:
            return {i: world.row for i in idents if world.row is not None}

        async def key_edges(org: str, key: Any, memory_id: str | None) -> list[LineageEdge]:
            return list(world.edges)

        async def held_versions(org: str, ns: str, key: str) -> list[KindRecord]:
            return list(world.held)

        async def owned_ends(
            org: str, ns: str, ends: list[str], *, relation: str, **kw: Any
        ) -> dict[str, list[Any]]:
            return {
                end: [
                    SimpleNamespace(owner_uri=owner, other_address=other)
                    for r, owner, other in world.scope
                    if r == relation
                ]
                for end in ends
            }

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> Any:
            if world.lease_busy:
                raise OverloadedError("the decision is being reviewed", retry_after_s=1)
            world.leases.append(memory_id)
            yield

        async def door(owner: ItemRef, sent: Any, *, writer: Any, erase: bool = False) -> None:
            if owner.owner_uri in world.failing:
                raise RuntimeError("write failed")
            world.sent.append((owner, list(sent), writer, erase))

        async def holders(org: str, address: str) -> list[tuple[str, str]]:
            return list(world.holders)

        mp.setattr(decision_gates, "versions_ready", gate)
        mp.setattr(item_links_write, "links_open", gate)
        mp.setattr(item_links_write, "may_hold_rows", gate)
        mp.setattr(item_links_write, "assert_lineage_links", door)
        mp.setattr(item_links_read, "owned_ends", owned_ends)
        mp.setattr(item_links_read, "lineage_holders", holders)
        mp.setattr(app, "memory_rows_by_identity_keys", head)
        mp.setattr(decision_current, "key_edges", key_edges)
        mp.setattr(decision_current, "held_versions", held_versions)
        mp.setattr(decision_review, "review_lease", lease)


@pytest.fixture
def lineage(monkeypatch: pytest.MonkeyPatch) -> _Lineage:
    return _Lineage(monkeypatch)


async def test_nothing_is_sent_or_read_before_the_gates_open(lineage: _Lineage) -> None:
    lineage.gates_open = False
    assert not await app.assert_set("acme", "team", KEY)
    assert lineage.sent == [] and lineage.leases == []


async def test_the_whole_set_is_sent_under_the_lease_with_its_stored_and_added_links(
    lineage: _Lineage,
) -> None:
    """Fails when a set leaves out the scope links the decision holds, which the link
    writer would retract, or is sent without the decision's lease or identity."""
    third = decision_address("billing", KEY)
    lineage.scope = [
        ("restates", _address(), OTHER),
        ("revises", decision_address("billing", "decision:other"), _address()),  # not its own
    ]

    assert await app.assert_set("acme", "team", KEY, add=[ScopeLink("revises", third)])

    [(owner, sent, writer, erase)] = lineage.sent
    assert owner == ItemRef("acme", "team", _address(), 4)
    assert (writer.actor, writer.source_class, writer.agent) == (
        "ops@example.com",
        "derived",
        EXTRACTOR_AGENT,
    )
    assert sent == [
        LineageLink("decided_in", canonical("docs/standup.md"), _address()),
        LineageLink("restates", _address(), OTHER),
        LineageLink("revises", _address(), third),
    ]
    assert not erase and lineage.leases == [lineage.row.memory_id]  # type: ignore[union-attr]


async def test_a_decision_no_longer_served_sends_an_empty_set(lineage: _Lineage) -> None:
    lineage.row = _row(status="rejected", actor="")
    lineage.scope = [("restates", _address(), OTHER)]
    assert await app.assert_set("acme", "team", KEY, erase=True)
    [(_owner, sent, writer, erase)] = lineage.sent
    assert sent == [] and erase and writer.actor == SYNC_WORKER_ACTOR


async def test_a_key_no_row_ever_held_sends_an_empty_set_without_the_lease(
    lineage: _Lineage,
) -> None:
    lineage.row = None
    assert await app.assert_set("acme", "team", KEY)
    assert [(o.revision, s) for o, s, _w, _e in lineage.sent] == [(0, [])]
    assert lineage.leases == []


async def test_a_busy_lease_leaves_the_set_to_the_next_event(lineage: _Lineage) -> None:
    lineage.lease_busy = True
    assert not await app.assert_set("acme", "team", KEY)
    assert lineage.sent == []


async def test_a_purge_erases_the_decisions_rows_and_drops_the_links_others_hold_to_it(
    lineage: _Lineage,
) -> None:
    """Fails when a purged decision keeps a link row, when a decision of another scope
    keeps its link to it, or when a key whose delete failed is reported gone."""
    gone, kept = "decision:" + "c" * 32, "decision:" + "d" * 32
    holder = decision_address("payments", KEY)
    lineage.failing = {decision_address("team", kept)}
    lineage.holders = [
        ("payments", holder),
        ("payments", decision_address("payments", KEY, "v2")),  # a version owns none
        ("mirror", decision_address("payments", KEY)),  # stored apart from its address
    ]
    lineage.row = _row(namespace="payments")
    lineage.scope = [("restates", holder, decision_address("team", gone))]

    assert await app.erase_purged("acme", "team", [gone, kept]) == [gone]

    erased, relinked = lineage.sent
    assert erased[0] == ItemRef("acme", "team", decision_address("team", gone), 0)
    assert erased[1] == [] and erased[3]
    assert relinked[0].owner_uri == holder and relinked[0].namespace == "payments"
    assert [link.relation for link in relinked[1]] == ["decided_in"]


async def test_a_purge_before_the_link_writers_ran_has_no_rows_to_delete(
    lineage: _Lineage,
) -> None:
    lineage.gates_open = False
    assert await app.erase_purged("acme", "team", [KEY]) == [KEY]
    assert lineage.sent == []


async def test_a_scope_link_is_counted_once_sent(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(app, "record_decision_lineage", counted.append)
    assert await app.link_scope("acme", "team", KEY, ScopeLink("restates", OTHER))
    lineage.lease_busy = True
    assert not await app.link_scope("acme", "team", KEY, ScopeLink("restates", OTHER))
    assert counted == ["linked"]
    assert lineage.sent[0][1][-1] == LineageLink("restates", _address(), OTHER)


# --- decisions as link ends -------------------------------------------------------------


class _Decisions:
    """The active decision records and versions of each namespace, and the reads made."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        # (namespace, key) -> (writer identity, outcome, active record id)
        self.active: dict[tuple[str, str], tuple[tuple[str, str, str], str, str]] = {}
        # (namespace, key, record id) -> outcome
        self.versions: dict[tuple[str, str, str], str] = {}
        self.reads: list[tuple[str, str]] = []
        self.failing = False
        world = self

        def record(key: str, rid: str, identity: Any, outcome: str, cls: str) -> DecisionRecord:
            body = json.dumps({"outcome": outcome})
            return DecisionRecord(key, body, _at(1), False, rid, identity, None, cls)

        async def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[Any]:
            world.reads.append(("active", ns))
            if world.failing:
                raise ConnectionError("store down")
            return [
                record(k, rid, ident, outcome, "derived")
                for k in keys
                if (got := world.active.get((ns, k))) is not None
                for ident, outcome, rid in [got]
            ]

        async def versions(org: str, ns: str, refs: list[tuple[str, str]], **kw: Any) -> list[Any]:
            world.reads.append(("versions", ns))
            return [
                record(k, rid, EXTRACTOR, world.versions[(ns, k, rid)], "")
                for k, rid in refs
                if (ns, k, rid) in world.versions
            ]

        mp.setattr(decision_ends, "active_decision_records", active)
        mp.setattr(decision_ends, "decision_record_versions", versions)
        mp.setattr(decision_ends, "request_narrowed", lambda: False)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> _Decisions:
    return _Decisions(monkeypatch)


async def test_a_decision_resolves_in_a_namespace_the_reader_reads_titled_with_its_outcome(
    stored: _Decisions,
) -> None:
    """Fails when a decision the reader cannot read, another writer's, or a version not
    held resolves, or when a resolved one is not titled with its outcome and of its
    record's class."""
    extractor = EXTRACTOR
    stored.active[("team", KEY)] = (extractor, "x" * 200, "v2")
    stored.active[("team", "decision:agent")] = (("agent-x", "-", "-"), "Ship it", "r1")
    stored.active[("payments", KEY)] = (extractor, "Ship it", "r9")
    stored.versions[("team", KEY, "v1")] = "Ship on Friday"
    held, missing = _address("v1"), _address("v7")
    agent, hidden = decision_address("team", "decision:agent"), decision_address("payments", KEY)

    got = await decision_ends.resolve(
        "acme", ["team"], [_address(), held, missing, agent, hidden, "docs/notes.md"]
    )

    assert got == {
        _address(): decision_ends.DecisionEnd("team", "x" * decision_ends.TITLE_CHARS, "derived"),
        # A record an older build wrote stores no class: its text is fenced as copied.
        held: decision_ends.DecisionEnd("team", "Ship on Friday", "imported"),
        missing: None,
        agent: None,
        hidden: None,
    }
    assert stored.reads == [("active", "team"), ("versions", "team")]


async def test_no_decision_resolves_when_none_is_named_or_the_request_is_narrowed(
    stored: _Decisions, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await decision_ends.resolve("acme", ["team"], ["docs/notes.md"]) == {}
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: True)
    assert await decision_ends.resolve("acme", ["team"], [_address()]) == {_address(): None}
    assert stored.reads == []


async def test_decisions_that_cannot_be_read_resolve_nothing_and_degrade_the_read(
    stored: _Decisions,
) -> None:
    stored.failing = True
    with degradations.scoped():
        got = await decision_ends.resolve("acme", ["team"], [_address()])
        notes = degradations.current()
    assert got == {_address(): None}
    assert "knowledge: decisions_unread (ConnectionError)" in notes, notes

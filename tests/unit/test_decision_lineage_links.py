"""A mined decision's lineage links: the whole set it owns, built from its lineage
(`server.memory.domain.decision_lineage_links`), how its events send that set through the
link writer's lineage door (`server.memory.app.decision_lineage_links`) from the cascade
(`decision_cascade`) and the extractor (`decision_extract`), and a decision as a link end
(`server.memory.app.decision_ends`)."""

from __future__ import annotations

import contextlib
import json
import logging
from collections import Counter
from collections.abc import Callable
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
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.app import decision_current, decision_ends, decision_gates, decision_review
from server.memory.app import decision_extract as de
from server.memory.app import decision_lineage_links as app
from server.memory.app import decision_lineage_write as placing
from server.memory.domain import decision_lineage_links as links
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    LineageEdge,
    Verdict,
)
from server.memory.domain.provenance import pipeline_actor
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


def test_merged_names_a_moved_decision_at_its_new_address_by_the_same_relation() -> None:
    """Fails when a link to a decision that moved keeps its old address, which resolves
    nothing once the move purged it, changes relation, or is dropped."""
    moved_to = decision_address("docs", KEY)
    stored = [ScopeLink("restates", OTHER), ScopeLink("revises", _address())]
    assert links.merged(stored, moved={_address(): moved_to}) == [
        ScopeLink("restates", OTHER),
        ScopeLink("revises", moved_to),
    ]


# --- sending the set ------------------------------------------------------------------

M_ROW = "00000000-0000-0000-0000-000000000009"


def _row(**over: Any) -> SimpleNamespace:
    row = {
        "namespace": "team",
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "memory_id": M_ROW,
        "actor": "ops@example.com",
        "version": 4,
        "status": "active",
        "tombstoned_at": None,
    }
    return SimpleNamespace(**(row | over))


class _Lineage:
    """The decisions' head rows and the keys whose head was read (`head_reads`), the
    edges, versions and stored links every set is read from, the lease, and what the
    lineage door was sent."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        # (namespace, key) -> the extractor's newest row of the decision
        self.heads: dict[tuple[str, str], SimpleNamespace] = {("team", KEY): _row()}
        self.head_reads: list[str] = []
        self.edges = [_edge("docs/standup.md", record_ids=("v1",))]
        self.held = [KindRecord(KEY, ("loom", "-", "-"), "v1", "{}", _at(1), valid_at=_at(1))]
        self.scope: list[tuple[str, str, str]] = []  # (relation, owner, other end)
        self.decided: list[tuple[str, str]] = []  # (source, owning decision) of `decided_in`
        self.sent: list[tuple[ItemRef, list[LineageLink], Any, bool]] = []
        self.leases: list[str] = []
        self.waits: list[float] = []  # how long each lease take waits for another holder
        self.lease_busy = False
        self.in_lease = False
        self.on_lease: Callable[[], None] | None = None  # runs once a lease is taken
        self.holders: list[tuple[str, str]] = []
        self.failing: set[str] = set()  # owner addresses whose send raises
        self.gates_open = True
        self._patch(mp)

    @property
    def row(self) -> SimpleNamespace | None:
        """The head of the decision `KEY` of `team`, or the one a test puts in its place."""
        return self.heads.get(("team", KEY))

    @row.setter
    def row(self, row: SimpleNamespace | None) -> None:
        self.heads.pop(("team", KEY), None)
        if row is not None:
            self.heads[(row.namespace, row.memory_key)] = row

    def _patch(self, mp: pytest.MonkeyPatch) -> None:
        world = self

        async def gate() -> bool:
            return world.gates_open

        async def head(idents: list[Any], **kw: Any) -> dict[Any, Any]:
            world.head_reads.extend(i[-1] for i in idents)
            return {i: r for i in idents if (r := world.heads.get((i[1], i[-1]))) is not None}

        async def key_edges(org: str, key: Any, memory_id: str | None) -> list[LineageEdge]:
            return list(world.edges)

        async def held_versions(org: str, ns: str, key: str) -> list[KindRecord]:
            return list(world.held)

        async def held_by_key(org: str, ns: str, keys: list[str]) -> dict[str, list[KindRecord]]:
            return {k: list(world.held) for k in keys}

        async def owned_ends(
            org: str, ns: str, ends: list[str], *, relation: str, **kw: Any
        ) -> dict[str, list[Any]]:
            if relation == "decided_in":
                return {
                    end: [
                        SimpleNamespace(owner_uri=owner, other_address=owner)
                        for source, owner in world.decided
                        if source == end
                    ]
                    for end in ends
                }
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
            world.waits.append(wait_s)
            if world.lease_busy:
                raise OverloadedError("the decision is being reviewed", retry_after_s=1)
            world.leases.append(memory_id)
            if world.on_lease is not None:
                world.on_lease()
            world.in_lease = True
            try:
                yield
            finally:
                world.in_lease = False

        async def door(owner: ItemRef, sent: Any, *, writer: Any, erase: bool = False) -> None:
            if owner.owner_uri in world.failing:
                raise RuntimeError("write failed")
            world.sent.append((owner, list(sent), writer, erase))
            # The owner's live scope rows are now the set's: those it leaves out are gone.
            world.scope = [
                *(row for row in world.scope if row[1] != owner.owner_uri),
                *(
                    (link.relation, link.from_address, link.to_address)
                    for link in sent
                    if link.relation in links.SCOPE_RELATIONS
                ),
            ]

        async def holders(org: str, address: str) -> list[tuple[str, str]]:
            return list(world.holders)

        mp.setattr(decision_gates, "links_ready", gate)
        mp.setattr(item_links_write, "links_open", gate)
        mp.setattr(item_links_write, "may_hold_rows", gate)
        mp.setattr(item_links_write, "assert_lineage_links", door)
        mp.setattr(item_links_read, "owned_ends", owned_ends)
        mp.setattr(item_links_read, "lineage_holders", holders)
        mp.setattr(app, "memory_rows_by_identity_keys", head)
        mp.setattr(decision_current, "key_edges", key_edges)
        mp.setattr(decision_current, "held_versions", held_versions)
        mp.setattr(decision_current, "held_versions_by_key", held_by_key)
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
    assert (writer.source_class, writer.agent, writer.user_id) == ("derived", EXTRACTOR_AGENT, "-")
    assert sent == [
        LineageLink("decided_in", canonical("docs/standup.md"), _address()),
        LineageLink("restates", _address(), OTHER),
        LineageLink("revises", _address(), third),
    ]
    assert not erase and lineage.leases == [M_ROW]


async def test_a_set_carries_the_sending_paths_actor_never_the_rows_last_writer(
    lineage: _Lineage,
) -> None:
    """Fails when a set is stamped with the actor of the decision row's last write, a
    reviewer who made none of its links, rather than the stage that sends it."""
    lineage.row = _row(actor="human:reviewer@example.com")
    with pipeline_actor(CASCADE_ACTOR):
        assert await app.assert_set("acme", "team", KEY)
    assert await app.assert_set("acme", "team", KEY)
    assert [w.actor for _o, _s, w, _e in lineage.sent] == [CASCADE_ACTOR, SYNC_WORKER_ACTOR]


@pytest.mark.parametrize(
    "unserved",
    [
        pytest.param({"status": "rejected"}, id="marked wrong"),
        pytest.param({"tombstoned_at": T0}, id="retired"),
    ],
)
async def test_a_decision_no_longer_served_keeps_its_scope_links_alone(
    lineage: _Lineage, unserved: dict[str, Any]
) -> None:
    """Fails when a decision no longer served still runs a link from a source or a
    version, or loses the `restates` link it holds, which lives only as its link: served
    again, it would send its sources and versions but never that link."""
    lineage.row = _row(**unserved)
    lineage.scope = [("restates", _address(), OTHER)]
    restates = LineageLink("restates", _address(), OTHER)

    assert await app.assert_set("acme", "team", KEY, erase=True)
    assert await app.assert_set("acme", "team", KEY)
    lineage.row = _row()
    assert await app.assert_set("acme", "team", KEY)

    assert [(s, e) for _o, s, _w, e in lineage.sent] == [
        ([restates], True),
        ([restates], False),
        ([LineageLink("decided_in", canonical("docs/standup.md"), _address()), restates], False),
    ]


async def test_a_key_no_row_holds_sends_an_empty_set_with_erase_and_no_lease(
    lineage: _Lineage,
) -> None:
    lineage.row = None
    assert await app.assert_set("acme", "team", KEY)
    assert [(o.revision, s, e) for o, s, _w, e in lineage.sent] == [(0, [], True)]
    assert lineage.leases == []


async def test_a_busy_lease_leaves_the_set_to_the_next_event(lineage: _Lineage) -> None:
    lineage.lease_busy = True
    assert not await app.assert_set("acme", "team", KEY)
    assert lineage.sent == []


async def test_a_rewrite_sends_its_set_without_waiting_for_another_holder(
    lineage: _Lineage,
) -> None:
    """Fails when the set sent after decision.outcome or a reviewer's correction waits for
    another holder of the review lease, which holds the answer back for a send that may
    wait for the decision's next lineage event, or when a busy lease fails the answer."""
    await app.after_rewrite("acme", "team", KEY, EXTRACTOR)
    assert lineage.waits == [0] and len(lineage.sent) == 1
    lineage.lease_busy = True
    await app.after_rewrite("acme", "team", KEY, EXTRACTOR)
    assert len(lineage.sent) == 1
    await app.after_rewrite("acme", "team", KEY, ("agent-1", "-", "-"))
    assert lineage.waits == [0, 0]


async def test_a_decision_changed_under_the_lease_is_sent_as_it_now_stands(
    lineage: _Lineage,
) -> None:
    """Fails when a set is built from a row read before the lease: another row taken
    since sends nothing, and a row purged since sends no link at all, never one rebuilt
    from edges the purge has not yet marked deleted."""
    lineage.on_lease = lambda: setattr(lineage, "row", _row(memory_id="m-taken-again"))
    assert not await app.assert_set("acme", "team", KEY)
    assert lineage.sent == []

    lineage.row = _row()
    lineage.on_lease = lambda: setattr(lineage, "row", None)
    assert await app.assert_set("acme", "team", KEY)
    assert [(s, e) for _o, s, _w, e in lineage.sent] == [([], True)]


async def test_a_purge_erases_each_decision_under_its_lease_and_the_links_others_hold_to_it(
    lineage: _Lineage,
) -> None:
    """Fails when a purged decision keeps a link row or is erased without the lease of the
    row it held, when a decision of another scope keeps its link to it or only tombstones
    it, or when a key whose delete failed is reported gone."""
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

    erased = await app.erase_purged("acme", "team", [gone, kept], {gone: "m-gone", kept: "m-kept"})

    assert erased == [gone]
    purged, relinked = lineage.sent
    assert purged[0] == ItemRef("acme", "team", decision_address("team", gone), 0)
    assert purged[1] == [] and purged[3]
    assert relinked[0].owner_uri == holder and relinked[0].namespace == "payments"
    assert [link.relation for link in relinked[1]] == ["decided_in"] and relinked[3]
    assert sorted(lineage.leases) == sorted(["m-gone", "m-kept", M_ROW])


async def test_a_purged_key_taken_again_since_its_rows_were_read_is_left_for_the_next_call(
    lineage: _Lineage,
) -> None:
    gone = "decision:" + "c" * 32
    lineage.heads[("team", gone)] = _row(memory_key=gone, memory_id="m-new")
    assert await app.erase_purged("acme", "team", [gone], {gone: "m-old"}) == []
    assert lineage.sent == [] and lineage.leases == ["m-old"]


async def test_a_purge_under_the_callers_lease_erases_without_taking_it_again(
    lineage: _Lineage,
) -> None:
    """Fails when a purge whose caller holds the purged decision's review lease (a move)
    takes that lease again, which would wait for the caller itself, or erases the links of
    a key taken again since its rows were read."""
    gone = "decision:" + "c" * 32
    erased = await app.erase_purged("acme", "team", [gone], {gone: "m-gone"}, leased={"m-gone"})
    assert erased == [gone]
    assert lineage.leases == [] and [s for _o, s, _w, _e in lineage.sent] == [[]]
    lineage.sent.clear()
    lineage.heads[("team", gone)] = _row(memory_key=gone, memory_id="m-new")
    assert await app.erase_purged("acme", "team", [gone], {gone: "m-old"}, leased={"m-old"}) == []
    assert lineage.sent == [] and lineage.leases == []


async def test_a_holder_whose_lease_the_caller_holds_drops_its_link_under_it(
    lineage: _Lineage,
) -> None:
    """Fails when a purge sends the set of a decision holding a link to the purged one by
    taking that decision's lease while its caller holds it (another decision of the same
    move), which would wait for the caller itself and leave the link, or reads that
    decision's head more than once; or no longer takes the lease of a holder the caller
    does not hold."""
    gone = "decision:" + "c" * 32
    holder = decision_address("team", KEY)
    lineage.holders = [("team", holder)]
    lineage.scope = [("restates", holder, decision_address("team", gone))]
    erased = await app.erase_purged(
        "acme", "team", [gone], {gone: "m-gone"}, leased={"m-gone", M_ROW}
    )
    assert erased == [gone] and lineage.leases == []
    assert lineage.head_reads.count(KEY) == 1
    relinked = lineage.sent[-1]
    assert relinked[0].owner_uri == holder and relinked[3]
    assert [link.relation for link in relinked[1]] == ["decided_in"]
    lineage.sent.clear()
    lineage.head_reads.clear()
    lineage.scope = [("restates", holder, decision_address("team", gone))]
    assert await app.erase_purged("acme", "team", [gone], {gone: "m-gone"}, leased={"m-gone"})
    # Read once to name the lease, once more under it: no second read before the lease is
    # taken.
    assert lineage.leases == [M_ROW] and lineage.head_reads.count(KEY) == 2


async def test_a_moves_purge_names_the_moved_decisions_where_they_landed_once_per_holder(
    lineage: _Lineage,
) -> None:
    """Fails when the purge of decisions a move put in another namespace drops the links
    other decisions hold to them, which live only as those links, or renames a link to
    one it did not purge; or sends a holder's set once for each purged decision it links
    to, where the later send, built from links read before the earlier landed, would put
    back the old address."""
    first, second = "decision:" + "c" * 32, "decision:" + "d" * 32
    holder = decision_address("team", KEY)
    lineage.holders = [("team", holder)]
    lineage.scope = [
        ("restates", holder, decision_address("team", first)),
        ("revises", holder, decision_address("team", second)),
        ("restates", holder, OTHER),
    ]
    erased = await app.erase_purged(
        "acme", "team", [first, second], {first: "m-1", second: "m-2"}, moved_to="docs"
    )
    assert erased == [first, second]
    (relinked,) = [s for s in lineage.sent if s[0].owner_uri == holder]
    assert relinked[3] and lineage.leases.count(M_ROW) == 1
    assert [link for link in relinked[1] if link.relation != "decided_in"] == [
        LineageLink("restates", holder, decision_address("docs", first)),
        LineageLink("restates", holder, OTHER),
        LineageLink("revises", holder, decision_address("docs", second)),
    ]


async def test_a_holders_set_not_sent_is_logged_and_the_purge_goes_on(
    lineage: _Lineage, caplog: pytest.LogCaptureFixture
) -> None:
    gone = "decision:" + "c" * 32
    lineage.row = _row(namespace="payments")
    lineage.holders = [("payments", decision_address("payments", KEY))]
    lineage.lease_busy = True  # the holder's; the purged key held no row to lease
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        assert await app.erase_purged("acme", "team", [gone], {}) == [gone]
    assert [s for _o, s, _w, _e in lineage.sent] == [[]]
    assert "left to its next event" in caplog.text


async def test_a_purge_before_the_link_writers_ran_has_no_rows_to_delete(
    lineage: _Lineage,
) -> None:
    lineage.gates_open = False
    assert await app.erase_purged("acme", "team", [KEY], {}) == [KEY]
    assert lineage.sent == []


async def test_a_scope_link_is_counted_once_it_is_in_the_set_sent(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link is counted though its set was not sent, or was sent empty for a
    key whose row is gone."""
    counted: list[str] = []
    monkeypatch.setattr(app, "record_decision_lineage", counted.append)
    assert await app.link_scope("acme", "team", KEY, ScopeLink("restates", OTHER))
    lineage.lease_busy = True
    assert not await app.link_scope("acme", "team", KEY, ScopeLink("restates", OTHER))
    lineage.lease_busy = False
    lineage.row = None
    assert await app.link_scope("acme", "team", KEY, ScopeLink("restates", OTHER))
    assert counted == ["linked"]
    assert lineage.sent[0][1][-1] == LineageLink("restates", _address(), OTHER)
    assert lineage.sent[-1][1] == []


async def test_unlinked_names_the_decisions_no_set_holding_the_sources_link_was_sent_for(
    lineage: _Lineage,
) -> None:
    """Fails when a decision whose set holding this source's link was sent counts as
    unlinked, which compares it with the link scopes on every mining, or one whose set
    was never sent does not; or when a source lineage does not keep counts: a folded
    one, or a pending proposal's, which supports no held version, so no set ever holds
    its link."""
    first, second, third, folded, proposal = (f"decision:{c * 32}" for c in "efghi")
    source = "docs/standup.md"
    edges = {
        first: _edge(source),
        second: _edge(source),
        third: _edge(source),
        folded: _edge(source, stance="folded"),
        proposal: _edge(source, record_ids=("p1",)),
    }
    lineage.decided = [
        (canonical(source), decision_address("team", first)),
        (canonical(source), decision_address("payments", second)),  # another scope's
    ]
    assert await app.unlinked("acme", "team", edges) == {second: _at(1), third: _at(1)}
    assert await app.unlinked("acme", "team", {}) == {}


async def test_unlinked_names_a_linked_decision_another_scope_asked_to_compare_again(
    lineage: _Lineage,
) -> None:
    """Fails when a decision another link scope asked to compare again counts as linked
    because a set holding this source's link was sent: its document's mining would not
    compare it, and a decision of the other scope said later would stay unlinked; or when
    an ask names one whose lineage does not keep this source."""
    first, folded = (f"decision:{c * 32}" for c in "ef")
    source = "docs/standup.md"
    edges = {first: _edge(source), folded: _edge(source, stance="folded")}
    lineage.decided = [(canonical(source), decision_address("team", first))]
    assert await app.unlinked("acme", "team", edges) == {}
    assert await app.unlinked("acme", "team", edges, also={first, folded}) == {first: _at(1)}


async def test_unlinked_names_when_each_decisions_current_version_was_said(
    lineage: _Lineage,
) -> None:
    """Fails when a decision compared again is given another version's said time than its
    active one's, or none for a version that stores none (its ingest time then)."""
    lineage.held = [
        KindRecord(KEY, EXTRACTOR, "v1", "{}", _at(1), status="superseded", valid_at=_at(1)),
        KindRecord(KEY, EXTRACTOR, "v2", "{}", _at(6), valid_at=_at(5)),
    ]
    edges = {KEY: _edge("docs/standup.md", record_ids=("v1",))}
    assert await app.unlinked("acme", "team", edges) == {KEY: _at(5)}
    lineage.held = [KindRecord(KEY, EXTRACTOR, "v1", "{}", _at(2))]
    assert await app.unlinked("acme", "team", edges) == {KEY: _at(2)}


# --- the cascade's sends ----------------------------------------------------------------


def _batch(
    edges: list[LineageEdge], *, gone: frozenset[str] = frozenset(), cause: str = ""
) -> acts.Batch:
    """A cascade batch of the decision `KEY` of `team`: the documents of `gone` left every
    read, each removed for `cause`."""
    return acts.Batch(
        org="acme",
        namespace="team",
        pass_id="p1",
        heads={},
        edges={KEY: edges},
        live=lambda ref: ref[1] not in gone,
        causes={(KEY, "docs", uri): (cause, T0) for uri in gone},
        counts=Counter(),
    )


@pytest.mark.parametrize(
    ("verdict_cause", "edge_cause", "doc_cause", "removed"),
    [
        ("deleted", "", "", None),
        ("retention", "", "", set()),
        ("deleted", "erasure", "", {canonical("docs/standup.md")}),
        ("deleted", "", "store_deleted", {canonical("docs/standup.md")}),
    ],
    ids=["no privacy cause", "on the verdict", "on an edge", "on the document's removal"],
)
def test_a_privacy_cause_on_the_verdict_an_edge_or_a_document_makes_the_send_an_erase(
    verdict_cause: str, edge_cause: str, doc_cause: str, removed: set[str] | None
) -> None:
    """Fails when a privacy removal that reached the decision, by its verdict, an edge's
    own cause or its document's removal, sends its set as a plain one, or another cause
    does."""
    edges = [_edge("docs/standup.md", cause=edge_cause), _edge("docs/review.md")]
    gone = frozenset({"docs/standup.md"} if doc_cause else ())
    batch = _batch(edges, gone=gone, cause=doc_cause)
    assert dc._privately_removed(batch, KEY, Verdict("keep", verdict_cause)) == removed


def _acts(monkeypatch: pytest.MonkeyPatch, lineage: _Lineage) -> list[bool]:
    """Each act the cascade runs, recorded as whether it ran under the decision's lease;
    it marks the removed document's edge `kept` under the privacy cause."""
    acted: list[bool] = []

    async def act(batch: acts.Batch, memory_key: str, verdict: Verdict) -> bool:
        acted.append(lineage.in_lease)
        lineage.edges = [
            _edge("docs/standup.md", state="kept", cause="retention"),
            _edge("docs/review.md"),
        ]
        return True

    monkeypatch.setattr(dc, "act", act)
    return acted


async def test_a_privacy_keep_erases_the_removed_items_link_before_it_acts(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the act runs before the erase or outside the decision's lease, or when
    a set it sends still runs a `decided_in` from the removed item."""
    acted = _acts(monkeypatch, lineage)
    lineage.edges = [_edge("docs/standup.md"), _edge("docs/review.md")]
    verdict = Verdict("keep", "retention")
    batch = _batch(lineage.edges, gone=frozenset({"docs/standup.md"}), cause="retention")

    removed = dc._privately_removed(batch, KEY, verdict)
    assert removed is not None
    assert await dc._act_privately(batch, KEY, verdict, removed)

    kept = [LineageLink("decided_in", canonical("docs/review.md"), _address())]
    assert [(s, e, w.actor) for _o, s, w, e in lineage.sent] == [
        (kept, True, CASCADE_ACTOR),
        (kept, False, CASCADE_ACTOR),
    ]
    assert acted == [True] and lineage.leases == [M_ROW]


async def test_a_privacy_keep_whose_erase_is_not_sent_is_left_unacted_for_the_next_pass(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a privacy keep acts, which settles its key, while its erase could not be
    sent (the lease busy, the write failed): the link row naming the removed item would
    stay, with no pass selecting the key again."""
    acted = _acts(monkeypatch, lineage)
    monkeypatch.setattr(dc, "verdict_of", lambda *_: (Verdict("keep", "retention"), ""))
    batch = _batch(lineage.edges, gone=frozenset({"docs/standup.md"}), cause="retention")
    row = dc.Candidate(memory_key=KEY, memory_id=M_ROW, edges=(), fresh=False)

    lineage.lease_busy = True
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {}, set(), res)
    assert res.left == 1 and acted == [] and lineage.sent == []

    lineage.lease_busy = False
    lineage.failing = {_address()}
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {}, set(), res)
    assert res.left == 1 and acted == []


async def test_before_the_gates_open_a_privacy_keep_acts_alone(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    acted = _acts(monkeypatch, lineage)
    lineage.gates_open = False
    batch = _batch(lineage.edges, gone=frozenset({"docs/standup.md"}), cause="retention")
    assert await dc._act_privately(batch, KEY, Verdict("keep", "retention"), set())
    assert acted == [False] and lineage.sent == [] and lineage.leases == []


async def test_a_retire_sends_its_set_after_the_act_with_no_erase(
    lineage: _Lineage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key acted on with no privacy cause sends its set before its act, under
    `erase`, or as another actor than the cascade."""
    acted = _acts(monkeypatch, lineage)
    other = "decision:" + "e" * 32
    lineage.heads[("team", other)] = _row(memory_key=other, memory_id="m-other")
    monkeypatch.setattr(dc, "verdict_of", lambda *_: (Verdict("retire", "deleted"), ""))
    batch = _batch(lineage.edges, gone=frozenset({"docs/standup.md"}), cause="deleted")
    rows = [dc.Candidate(memory_key=KEY, memory_id=M_ROW, edges=(), fresh=False)]
    res = dc.SweepResult()

    await dc._decide_batch(batch, rows, {}, set(), res)
    await dc._relink(batch, [other])

    assert acted == [False] and res.left == 0
    assert sorted((o.owner_uri, e, w.actor) for o, _s, w, e in lineage.sent) == [
        (_address(), False, CASCADE_ACTOR),
        (decision_address("team", other), False, CASCADE_ACTOR),
    ]


# --- the extractor's sends --------------------------------------------------------------


def _report(*records: tuple[str, str]) -> de.ExtractReport:
    """A run's report holding a line of each (key, action) of `records`."""
    report = de.ExtractReport("docs/standup.md", dry_run=False)
    report.records = [de.RecordReport(k, a, {}) for k, a in records]  # type: ignore[arg-type]
    return report


def test_a_run_sends_the_set_of_each_decision_whose_lineage_it_changed() -> None:
    """Fails when a decision the run wrote, revised, restated, placed a version onto or
    dropped a row or source of sends no set, when one it found unchanged and linked
    sends its set again on every mining, or when one left unchanged or with its outcome
    known that no set holding this document's link was sent for does not; or when one it
    flags, one whose comparison with the link scopes was deferred, or one of this
    document's decisions left standing by a run that could not read which are linked
    while it has link scopes or could not read them, restated or given a version
    included, sends a set that would clear its mark. A run with no link scopes protects
    no mark: it still sends the set of each decision whose lineage it changed."""
    report = _report(
        *((f"k-{a}", a) for a in ("written", "revised", "restated", "version", "history")),
        ("k-proposal", "proposal"),
        ("k-deferred", "deferred"),
        ("k-linked", "unchanged"),
        ("k-unlinked", "unchanged"),
        ("k-new-edge", "unchanged"),
        ("k-known", "outcome_known"),
        ("k-flagged", "flagged"),
    )
    report.retired, report.retired_sources = ["k-retired"], ["k-source"]
    report.replaced = ["k-old -> k-written"]
    state = de._Kept(max_per_section=3)
    unlinked = ("k-unlinked", "k-known", "k-flagged")
    own = ("k-linked", "k-restated", "k-version", *unlinked)
    state.edges = {k: _edge("docs/standup.md") for k in own}
    state.unlinked = dict.fromkeys(unlinked, T0)

    changed = {"k-written", "k-revised", "k-restated", "k-version", "k-history"}
    dropped = {"k-retired", "k-source", "k-old"}
    sent = {"k-unlinked", "k-new-edge", "k-known"}
    assert de._linked_keys(report, state) == changed | dropped | sent
    state.undecided = {"k-unlinked", "k-revised"}
    assert not {"k-unlinked", "k-revised"} & de._linked_keys(report, state)
    state.undecided, state.unlinked = set(), None
    assert de._linked_keys(report, state) == changed | dropped | {"k-new-edge"}
    own_standing = {"k-restated", "k-version"}
    for scopes in (("payments",), None):
        state.link_scopes = scopes
        assert de._linked_keys(report, state) == (changed - own_standing) | dropped | {"k-new-edge"}


class _Sends:
    """What a run's `_assert_links` asks of the lineage links: each scope link and each
    set, and the links whose send answers not sent."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.links: list[tuple[str, str, ScopeLink]] = []
        self.sets: list[tuple[str, str]] = []
        self.refused: set[str] = set()  # owner keys whose scope link is not sent

        async def link_scope(org: str, namespace: str, memory_key: str, link: ScopeLink) -> bool:
            self.links.append((namespace, memory_key, link))
            return memory_key not in self.refused

        async def assert_set(org: str, namespace: str, memory_key: str, **kw: Any) -> bool:
            self.sets.append((namespace, memory_key))
            return True

        mp.setattr(app, "link_scope", link_scope)
        mp.setattr(app, "assert_set", assert_set)


def _scoped_state() -> de._Kept:
    """A run that sends links, with a scope match for a candidate that owns its link, one
    whose match in another scope owns it, and one the run left as a proposed change."""
    state = de._Kept(max_per_section=3)
    state.links, state.unlinked = True, {}
    later = ScopeLink("restates", decision_address("team", "k-later"))
    state.scope_links = {
        "k-own": placing.ScopeMatch("team", "k-own", ScopeLink("restates", OTHER)),
        "k-later": placing.ScopeMatch("payments", "k-there", later),
        "k-proposed": placing.ScopeMatch("team", "k-proposed", ScopeLink("revises", OTHER)),
    }
    return state


async def test_a_run_joins_each_standing_candidate_and_sends_every_set_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope link is sent for a candidate the run did not leave standing as
    its own decision, when another scope's decision that owns the link is not sent it,
    or when the candidate that owns its link has its set sent a second time."""
    sends = _Sends(monkeypatch)
    state = _scoped_state()
    report = _report(
        ("k-own", "written"),
        ("k-later", "written"),
        ("k-proposed", "proposal"),
        ("k-revised", "revised"),
    )

    await de._assert_links("acme", de.Target("docs", "docs", "team"), state, report)

    assert sorted((ns, k) for ns, k, _l in sends.links) == [
        ("payments", "k-there"),
        ("team", "k-own"),
    ]
    assert sorted(sends.sets) == [("team", "k-later"), ("team", "k-revised")]
    assert report.refused == []


async def test_a_scope_link_not_sent_refuses_the_run_and_holds_back_the_candidates_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope link that was not sent is dropped silently: the run must count
    as a failed try and leave the candidate with no set holding this document's link, so
    the next mining finds it unlinked and compares it with the link scopes again."""
    sends = _Sends(monkeypatch)
    sends.refused = {"k-own", "k-there"}
    state = _scoped_state()
    report = _report(("k-own", "written"), ("k-later", "unchanged"))

    await de._assert_links("acme", de.Target("docs", "docs", "team"), state, report)

    assert sorted(report.refused) == [
        "k-later: failed: its scope link was not sent",
        "k-own: failed: its scope link was not sent",
    ]
    assert sends.sets == []


def _asks(monkeypatch: pytest.MonkeyPatch, fails: Exception | None = None) -> list[dict[str, Any]]:
    """The asks each run sends (`placing.ask_compare`), or what an ask that fails raises."""
    sent: list[dict[str, Any]] = []

    async def ask_compare(org: str, namespace: str, asks: Any) -> None:
        if fails is not None:
            raise fails
        assert namespace == "team"
        sent.append(dict(asks))

    monkeypatch.setattr(placing, "ask_compare", ask_compare)
    return sent


async def test_a_run_asks_for_the_decisions_its_standing_candidates_could_not_be_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a standing candidate's comparison that could not be shown another
    scope's decisions asks nothing of their mining, so a decision there said before it
    stays unlinked once mined first; or when a candidate the run did not leave standing,
    whose comparison was deferred or whose label waits asks anything."""
    sends = _Sends(monkeypatch)
    sent = _asks(monkeypatch)
    state = _scoped_state()
    there = [SimpleNamespace(namespace="payments", memory_key="k-b")]
    keys = ("k-own", "k-proposed", "k-revised", "k-deferred", "k-waits")
    state.asks = dict.fromkeys(keys, there)
    state.undecided = {"k-deferred"}
    report = _report(
        ("k-own", "written"),
        ("k-proposed", "proposal"),
        ("k-revised", "revised"),
        ("k-deferred", "unchanged"),
        ("k-waits", "written"),
    )
    report.records[-1].label_wait = "derivation_pending"

    await de._assert_links("acme", de.Target("docs", "docs", "team"), state, report)

    assert sent == [{"k-own": there, "k-revised": there}]
    assert ("team", "k-own") in {(ns, k) for ns, k, _l in sends.links}
    assert report.refused == []


@pytest.mark.parametrize("waits", [False, True], ids=["store down", "label unread"])
async def test_an_ask_not_sent_holds_back_the_candidates_link_and_set_for_the_next_mining(
    monkeypatch: pytest.MonkeyPatch, waits: bool
) -> None:
    """Fails when an ask that was not sent is dropped silently, or the candidate's scope
    link or set is sent anyway: the candidate must be left with no set holding this
    document's link, so the next mining compares it again and asks again. A failed ask
    counts as a failed try of the run; one whose label cannot be derived yet (503) is the
    run's label wait, as a candidate's is, never a try that gives the document up."""
    from server.core.errors import DerivationPendingError

    sends = _Sends(monkeypatch)
    _asks(monkeypatch, DerivationPendingError("unread") if waits else ConnectionError("down"))
    state = _scoped_state()
    state.asks = {"k-own": [SimpleNamespace(namespace="payments", memory_key="k-b")]}
    report = _report(("k-own", "written"), ("k-revised", "revised"))

    await de._assert_links("acme", de.Target("docs", "docs", "team"), state, report)

    if waits:
        assert report.refused == [] and report.label_wait == "derivation_pending"
        assert report.label_wait_own
    else:
        assert report.refused == ["k-own: failed: its asks to compare again were not sent"]
        assert report.label_wait == ""
    assert sends.links == [] and sends.sets == [("team", "k-revised")]


async def test_a_run_before_the_gates_open_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sends = _Sends(monkeypatch)
    state = _scoped_state()
    state.links = False
    await de._assert_links(
        "acme", de.Target("docs", "docs", "team"), state, _report(("k-own", "written"))
    )
    assert sends.links == [] and sends.sets == []


# --- decisions as link ends -------------------------------------------------------------

_SERVED: dict[str, Any] = {"status": "active", "sensitivity": "", "tombstoned_at": None}


class _Decisions:
    """The active decision records, versions and extractor's heads of each namespace, and
    the reads made."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        # (namespace, key) -> (writer identity, outcome, active record id)
        self.active: dict[tuple[str, str], tuple[tuple[str, str, str], str, str]] = {}
        # (namespace, key, record id) -> outcome
        self.versions: dict[tuple[str, str, str], str] = {}
        # (namespace, key) -> what the extractor's head row holds of those `_SERVED` names;
        # a key with an active record and none here is served
        self.heads: dict[tuple[str, str], dict[str, Any]] = {}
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

        async def heads(idents: list[Any]) -> dict[Any, dict[str, Any]]:
            world.reads.append(("heads", idents[0][1]))
            assert all(tuple(i[2:5]) == EXTRACTOR for i in idents)
            return {
                i: {**_SERVED, **world.heads.get((i[1], i[-1]), {})}
                for i in idents
                if (i[1], i[-1]) in world.active
            }

        async def versions(org: str, ns: str, refs: list[tuple[str, str]], **kw: Any) -> list[Any]:
            if not refs:  # the store reads nothing for no version
                return []
            world.reads.append(("versions", ns))
            return [
                record(k, rid, EXTRACTOR, world.versions[(ns, k, rid)], "")
                for k, rid in refs
                if (ns, k, rid) in world.versions
            ]

        mp.setattr(decision_ends, "active_decision_records", active)
        mp.setattr(decision_ends, "guidance_heads", heads)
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
    assert stored.reads == [("active", "team"), ("heads", "team"), ("versions", "team")]


@pytest.mark.parametrize(
    "head",
    [
        pytest.param({"status": "rejected"}, id="marked wrong"),
        pytest.param({"status": "superseded"}, id="superseded"),
        pytest.param({"tombstoned_at": T0}, id="tombstoned"),
    ],
)
async def test_a_decision_whose_row_is_not_served_resolves_nothing(
    stored: _Decisions, head: dict[str, Any]
) -> None:
    """Fails when a decision marked wrong or deleted, whose record stays active, still
    resolves, or one of its versions does: its links would be served as live."""
    stored.active[("team", KEY)] = (EXTRACTOR, "Ship it", "v2")
    stored.versions[("team", KEY, "v1")] = "Ship on Friday"
    stored.heads[("team", KEY)] = head
    got = await decision_ends.resolve("acme", ["team"], [_address(), _address("v1")])
    assert got == {_address(): None, _address("v1"): None}


async def test_a_high_decision_resolves_with_no_title(stored: _Decisions) -> None:
    """Fails when the outcome of a decision whose row is `high` is served as a node
    title, which a list never shows and a read by id audits."""
    stored.active[("team", KEY)] = (EXTRACTOR, "Pay the vendor in cash", "v2")
    stored.versions[("team", KEY, "v1")] = "Pay the vendor by card"
    stored.heads[("team", KEY)] = {"sensitivity": "high"}
    got = await decision_ends.resolve("acme", ["team"], [_address(), _address("v1")])
    assert got == {
        _address(): decision_ends.DecisionEnd("team", "", "derived"),
        _address("v1"): decision_ends.DecisionEnd("team", "", "imported"),
    }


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

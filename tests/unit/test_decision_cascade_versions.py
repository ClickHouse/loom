"""The decision cascade judging a served decision version by version
(`server.memory.app.decision_cascade_acts.by_version`, `act_versions`), over fakes of the
lease, the version reader, the review records, the purge and the edge store: which keys
are judged so, a removal that leaves a version applies the plan under the decision's lease
with its edges written last, a privacy removal's link erase sent before any write and the
links after, one that leaves none, or whose version left the row cannot state, hands the
whole key to the delete, a lock read before any write holds the row, a version a standing
review names stays, the purge waits while the mutation tables are behind while the row
still moves off what goes, and the purge lag counts that wait from the removed document's
removal, the writes run past the protection rule, a decision that goes whole notes the
versions its remaining sources could have stated again purged once its delete took it out
of every read, a plan under a pin after a person's restore keeps a newly kept edge for the
restore, and one after a document's restore keeps none for a restore, a busy lease or a
head moved since the read leaves the key, an edge the whole decision's release turns live
unmarks its versions under the lease, or under the one a privacy keep holds through its
act, before the version gate the whole decision is judged as before, a decision a person
keeps by its row in the derived shadow takes the plan's steps that leave the row, under
the decision's lease, a plan that takes the version the row beside the head states takes
that row, in either stage form, and a privacy plan holds its purge and edges until nothing
is left under the key's other name, whether or not a row there was read. Where that name
holds a row no verdict judged, or a served row stating a text the plan keeps, only the
texts the plan takes leave its history, in either stage form, from the versions it scrubs
and after a strip that emptied a version on a pass behind; a row that states such a text
is taken whether its versions state it now or only the scrubbed ones did, a live row no
verdict judges is tombstoned before its redaction, a head the redaction refuses ends the
wait with a failure noted, and a version not yet in ClickHouse's history holds it on every
pass. A row a person keeps there keeps its own text in either form, and a delete under it
takes the decision's other texts from its history before the purge of the namespace's
name."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import audit_label
from server.core.errors import OverloadedError
from server.core.hashing import sha256_value
from server.core.naming import shadow_of
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.app import decision_rederive
from server.memory.domain import decision_rederive as rd
from server.memory.domain import protection
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Verdict
from server.memory.domain.redaction_lineage import Version
from server.memory.domain.review_state import ReviewRecord
from server.memory.store.decision_rederivations import Receipt
from server.memory.store.decision_reviews import RecordsRead
from server.memory.store.decision_sources import CandidateEdge
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.records import KeyRecord, KindRecord
from server.observability import audit
from tests.unit._audit_served import served_plain, served_with_and_without

pytestmark = pytest.mark.asyncio

NS = "eng"
KEY = "decision:k1"
MKEY = (NS, EXTRACTOR_AGENT, "-", "-", KEY)
MID = "00000000-0000-0000-0000-0000000000b2"
# The id of a row under the shadow's name that a write of its own stored there.
MID_APART = "00000000-0000-0000-0000-0000000000b3"
T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)


def _head(**over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="acme",
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=KEY,
        memory_id=MID,
        version=9,
        status="active",
        tombstoned_at=None,
        source_trace="",
        tags=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


def _edge(uri: str, stance: str, record_ids: tuple[str, ...], **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="acme",
        key=MKEY,
        doc_namespace="docs",
        source_uri=uri,
        memory_id=MID,
        section="Intro",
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
        version=3,
        record_ids=record_ids,
        stance=stance,
    )
    base.update(over)
    return LineageEdge(**base)


def _batch(head: Any, edges: list[LineageEdge], *, gone: dict[str, str]) -> acts.Batch:
    return acts.Batch(
        org="acme",
        namespace=NS,
        pass_id="p1",
        heads={KEY: head},
        edges={KEY: edges},
        live=lambda ref: ref[1] not in gone,
        causes={(KEY, "docs", uri): (cause, T0) for uri, cause in gone.items()},
        counts=Counter(),
    )


def _version(
    rid: str, hours: int, status: str, memory_versions: tuple[int, ...] = ()
) -> VersionRead:
    at = T0 + timedelta(hours=hours)
    return VersionRead(rid, at, at, status, status == "active", {}, People(), (), memory_versions)


# v1 stated in a.md, the current v2 changed in m.md alone; memory versions 1 and 2 held
# their texts.
EDGES = [_edge("a.md", "states", ("v1",)), _edge("m.md", "changes", ("v2",))]
VERSIONS = [_version("v1", 1, "superseded", (1,)), _version("v2", 2, "active", (2,))]


def _confirm(sha: str) -> ReviewRecord:
    """A person's standing confirmation of the content `sha`."""
    return ReviewRecord("r1", MID, "confirm", "dashboard", "human:ana", T0, False, sha, sha, ())


class _World:
    """The lease, the reads and every write `act_versions` makes, recorded in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, head: Any, versions: list[Any]) -> None:
        self.calls: list[tuple[str, Any]] = []
        # The decision's row each settle was given, whose label its audit row carries.
        self.settled_rows: list[Any] = []
        self.head = head
        self.busy = False
        self.stored = list(EDGES)
        self.reviews: list[ReviewRecord] = []
        # What the purge raises: a refusal of the row's move to the version left.
        self.refusal: HTTPException | None = None
        self.links_open = True
        self.links_failing = False
        # The purges under the key's other name, and whether each finds rows left there.
        self.other_purges: list[Any] = []
        self.other_left = False
        world = self

        class Links:
            """The decision's lineage link sends under the lease `holding` holds."""

            def __init__(self, org: str, ns: str, key: str, memory_id: str | None) -> None:
                self.memory_key, self.memory_id = key, memory_id

            async def send(self, *, without: Any = (), erase: bool = False) -> list[Any]:
                if world.links_failing:
                    raise RuntimeError("the link write failed")
                world.calls.append(("links", (sorted(without), erase)))
                return []

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
            if self.busy:
                raise OverloadedError("busy", retry_after_s=1)
            self.calls.append(("lease", wait_s))
            yield

        async def heads(idents: Any, **kw: Any) -> Any:
            return {i: self.head for i in idents}

        async def key_edges(org: str, key: Any, memory_id: Any) -> list[LineageEdge]:
            return self.stored

        async def read(org: str, ns: str, keys: Any, **kw: Any) -> Any:
            return {MKEY: versions}

        async def records_of(org: str, pairs: Any, **kw: Any) -> RecordsRead:
            return RecordsRead({MID: list(self.reviews)}, frozenset())

        async def writer_versions(org: str, ns: str, writers: Any, **kw: Any) -> Any:
            return {w: [Version(1, "sha-v1"), Version(2, "sha-v2")] for w in writers}

        async def settle_versions(org: str, key: Any, plan: Any, *, row: Any = None) -> None:
            self.calls.append(("settle_versions", (plan.purged, plan.current)))
            self.settled_rows.append(row)
            self.calls.append(("exempt", protection.exempt_now()))
            if self.refusal is not None:
                raise self.refusal

        async def purge_versions(org: str, key: Any, plan: Any) -> None:
            self.calls.append(("purge_versions", plan.purged))

        async def purge_other_name(org: str, keys: Any, **kw: Any) -> list[Any]:
            self.other_purges.append(list(keys))
            return [] if self.other_left else list(keys)

        async def stating_none(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
            return {}  # no version under the other name states a text the plan takes

        async def unmark(org: str, ns: str, key: str, edges: Any) -> bool:
            self.calls.append(("unmark", [e.source_uri for e in edges]))
            return True

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            self.calls.append(("set_edge_state", [e.source_uri for e in edges]))
            self.calls.append(("edge_write", ([e.source_uri for e in edges], kw)))
            return len(edges)

        async def drop_edges(org: str, edges: Any, **kw: Any) -> None:
            self.calls.append(("drop_edges", ([e.source_uri for e in edges], kw)))

        async def links_ready() -> bool:
            return self.links_open

        @contextlib.asynccontextmanager
        async def holding(
            org: str, ns: str, key: str, memory_id: str | None = None, *, wait_s: float = 5.0
        ) -> AsyncIterator[Links]:
            """The decision's lease, held: any other take of it meanwhile finds it busy."""
            if self.busy:
                raise OverloadedError("busy", retry_after_s=1)
            self.calls.append(("holding", wait_s))
            self.busy = True
            try:
                yield Links(org, ns, key, MID)
            finally:
                self.busy = False

        async def assert_set(org: str, ns: str, key: str, **kw: Any) -> None:
            self.calls.append(("relinked", key))

        async def no_rows(org: str, key: Any) -> list[Any]:
            return []  # no re-derivation row of the decision

        monkeypatch.setattr(acts, "review_lease", lease)
        monkeypatch.setattr(acts.decision_rederive.store, "of_key", no_rows)
        monkeypatch.setattr(acts, "memory_rows_by_identity_keys", heads)
        monkeypatch.setattr(acts.decision_current, "key_edges", key_edges)
        monkeypatch.setattr(acts.decision_versions_read, "versions", read)
        monkeypatch.setattr(acts.decision_reviews, "records_of", records_of)
        monkeypatch.setattr(acts.records, "writer_versions", writer_versions)
        monkeypatch.setattr(acts.decision_current, "unmark_source_gone", unmark)
        monkeypatch.setattr(acts.decision_purge, "settle_versions", settle_versions)
        monkeypatch.setattr(acts.decision_purge, "purge_versions", purge_versions)
        monkeypatch.setattr(acts.decision_purge, "purge_other_name", purge_other_name)
        monkeypatch.setattr(acts.decision_purge.store, "versions_stating", stating_none)
        monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
        monkeypatch.setattr(acts.store, "drop_edges", drop_edges)
        monkeypatch.setattr(acts.decision_lineage_links, "ready", links_ready)
        monkeypatch.setattr(acts.decision_lineage_links, "holding", holding)
        monkeypatch.setattr(acts.decision_lineage_links, "assert_set", assert_set)

    def named(self, name: str) -> list[Any]:
        return [args for call, args in self.calls if call == name]


async def test_a_served_decision_a_removal_reached_in_part_is_judged_by_version() -> None:
    head = _head()
    assert acts.by_version(_batch(head, EDGES, gone={"m.md": "retention"}), KEY)
    # One document gone with no privacy cause while another is left.
    assert acts.by_version(_batch(head, EDGES, gone={"m.md": "deleted"}), KEY)
    # Every document gone with no privacy cause: the whole decision retires.
    assert not acts.by_version(
        _batch(head, EDGES, gone={"a.md": "deleted", "m.md": "deleted"}), KEY
    )
    assert not acts.by_version(_batch(head, EDGES, gone={}), KEY)
    # A row marked wrong, a row not served, an earlier row's edge a privacy removal marks.
    refused = [EDGES[0], _edge("m.md", "changes", ("v2",), state="refused")]
    assert not acts.by_version(_batch(head, refused, gone={"m.md": "retention"}), KEY)
    tombstoned = _head(tombstoned_at=T0)
    assert not acts.by_version(_batch(tombstoned, EDGES, gone={"m.md": "retention"}), KEY)
    earlier = [*EDGES, _edge("old.md", "states", (), memory_id="m-old", cause="retention")]
    assert not acts.by_version(_batch(head, earlier, gone={"m.md": "retention"}), KEY)


async def test_a_removal_that_leaves_a_version_purges_the_rest_and_writes_the_edges_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    whole = Verdict("delete", "retention")
    removed = dc._privately_removed(batch, KEY, whole)
    assert removed
    verdict = await acts.act_versions(batch, KEY, whole, "", T0, removed=removed)
    assert verdict == Verdict("none")
    assert [call for call, _ in world.calls] == [
        "holding",
        "links",
        "settle_versions",
        "exempt",
        "purge_versions",
        "drop_edges",
        "links",
    ]
    assert world.named("holding") == [0]
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("purge_versions") == [("v2",)]
    ((dropped, kw),) = world.named("drop_edges")
    assert dropped == ["m.md"] and kw == {"wait": True, "any_state": True}
    # The erase without the removed document first, then the set as the plan left it.
    assert world.named("links") == [(sorted(removed), True), ([], False)]
    # Nothing was read under the other name, which is purged all the same.
    assert world.other_purges == [[MKEY]]
    assert batch.counts == Counter(versions_purged=1)
    (subject,) = batch.subjects
    assert (subject["action"], subject["cause"], subject["versions_purged"]) == (
        "versions",
        "retention",
        1,
    )


# The settle itself, which `_World` stands in for.
SETTLE = acts.decision_purge.settle_versions
# The removal entry of the document the decision was mined from, which its head carries.
REMOVAL = "docs#2:default_label"


def _held(rid: str, hours: int, status: str) -> KindRecord:
    """The extractor's held record `rid`, said `hours` in."""
    at = T0 + timedelta(hours=hours)
    body = json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join"})
    return KindRecord(KEY, (EXTRACTOR_AGENT, "-", "-"), rid, body, at, status, at, None, hours)


async def test_the_settle_and_receipt_of_a_version_leg_are_served_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal that leaves a version of a decision whose head carries its document's
    removal entry and purges the other for want of a notice on its remaining source, the
    settle (`decision_purge.settle_versions`) and the removal's receipt
    (`decision_rederive.after_purge`) run as stored. Fails when the settle's or the
    receipt's `decision.version` row carries no label of the head the pass read: the pass
    reads heads without noting them, and a row that does not move takes no note, so every
    reader of the namespace would be served the decision's key and that a removal purged
    versions of it, a reader the removal hides included. A reader that holds the entry is
    served each."""
    head = _head(reach_removed=[REMOVAL])
    _World(monkeypatch, head, VERSIONS)
    q = decision_rederive.Queueing("rm-1", T0 + timedelta(hours=24), {}, {"v2": rd.NOTICE})
    _rederiving(monkeypatch, q)
    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
        emitted.append(subject)
        return "h"

    async def held(org: str, ns: str, key: str) -> list[KindRecord]:
        return [_held("v1", 1, "superseded"), _held("v2", 2, "active")]

    async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
        return len(changes)

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return None

    async def unmoved(*_a: Any, **_k: Any) -> bool:
        return False

    async def no_history(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def receipt(*_a: Any) -> Receipt:
        return Receipt(0, 1, 0, 0.0)

    monkeypatch.setattr(acts.decision_rederive.store, "write", nothing)
    monkeypatch.setattr(acts.decision_rederive.store, "receipt", receipt)
    current = acts.decision_current
    monkeypatch.setattr(acts.decision_purge, "settle_versions", SETTLE)
    monkeypatch.setattr(acts.decision_purge, "_restamp_kept", nothing)
    monkeypatch.setattr(acts.decision_purge, "clear_tags", nothing)
    monkeypatch.setattr(current, "held_versions", held)
    monkeypatch.setattr(current.records, "held_decision_record_history", no_history)
    monkeypatch.setattr(current, "restamp_records", restamp)
    monkeypatch.setattr(current, "_move_row", unmoved)
    monkeypatch.setattr(audit, "emit", emit)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    whole = Verdict("delete", "retention")
    removed = dc._privately_removed(batch, KEY, whole)
    assert await acts.act_versions(batch, KEY, whole, "", T0, removed=removed) == Verdict("none")
    (settled,) = [s for s in emitted if s["action"] == "settled"]
    assert settled["purged_record_ids"] == ["v2"]
    (purged,) = [s for s in emitted if s["action"] == "rederive_purged"]
    assert (purged["record_id"], purged["reason"]) == ("v2", rd.NOTICE)
    for subject in (settled, purged):
        served = await served_with_and_without(
            monkeypatch, current.VERSION_AUDIT, "acme", NS, subject, REMOVAL
        )
        assert served == [True, False], subject["action"]


async def test_a_privacy_plan_whose_erase_is_not_sent_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a privacy removal's plan writes while the erase of the removed
    document's links failed: the plan settles the key, and the link row naming the removed
    item stays with no pass selecting the key again. Before the gates open no link is
    sent and the plan runs alone."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    world.links_failing = True
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    whole = Verdict("delete", "retention")
    removed = dc._privately_removed(batch, KEY, whole)
    assert await acts.act_versions(batch, KEY, whole, "", T0, removed=removed) is None
    assert world.named("settle_versions") == [] and world.named("drop_edges") == []

    world = _World(monkeypatch, head, VERSIONS)
    world.links_open = False
    assert await acts.act_versions(batch, KEY, whole, "", T0, removed=removed) == Verdict("none")
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("links") == []


async def test_an_edge_that_names_no_version_is_pinned_before_another_turns_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan that makes another version active settles while an own edge
    names no version: that edge supports whichever version is active, so a replay after
    the settle reads it as a source of the new one, and a removed document's edge strips
    it. The edge is pinned to the version active now, and the key is planned again at the
    next pass, with nothing else written."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    untagged = _edge("m.md", "changes", ())
    world.stored = [EDGES[0], untagged]
    batch = _batch(head, [EDGES[0], untagged], gone={"m.md": "retention"})
    pinned: list[tuple[list[str], str]] = []

    async def pin_edges(org: str, edges: Any, record_id: str, **kw: Any) -> int:
        pinned.append(([e.source_uri for e in edges], record_id))
        return len(edges)

    monkeypatch.setattr(acts.store, "pin_edges", pin_edges)
    whole = Verdict("delete", "retention")
    assert await acts.act_versions(batch, KEY, whole, "", T0, removed={"x"}) is None
    assert pinned == [(["m.md"], "v2")]
    assert [call for call, _ in world.calls] == ["holding"]


async def test_a_version_a_person_stood_behind_keeps_its_removed_edge_emptied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    assert await acts.act_versions(batch, KEY, Verdict("keep"), "pinned", T0) == Verdict("none")
    assert world.named("settle_versions") == [((), "v2")]
    assert world.named("set_edge_state") == [["m.md"]]
    assert world.named("drop_edges") == []


async def test_a_removal_that_leaves_no_version_hands_the_key_to_the_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    gone = {"a.md": "retention", "m.md": "retention"}
    verdict = await acts.act_versions(
        _batch(head, EDGES, gone=gone), KEY, Verdict("delete"), "", T0
    )
    assert verdict == Verdict("delete", "retention")
    assert [call for call, _ in world.calls] == ["holding"]


def _rederiving(monkeypatch: pytest.MonkeyPatch, q: decision_rederive.Queueing) -> list[Any]:
    """`rederivable` answering `q`; what the decision's queue and whole delete note, in
    order, the whole delete with the head its receipt takes its label from."""
    noted: list[Any] = []

    async def rederivable(*_a: Any) -> decision_rederive.Queueing:
        return q

    async def queue(org: str, key: Any, plan: Any, got: Any, cause: str) -> None:
        noted.append(("queue", [s.record_id for s in plan.rederived]))

    async def whole(org: str, key: Any, got: Any, cause: str, *, head: Any) -> None:
        noted.append(("whole", key, dict(got.sources), dict(got.purged), cause, head))

    monkeypatch.setattr(acts.decision_rederive, "rederivable", rederivable)
    monkeypatch.setattr(acts.decision_rederive, "queue", queue)
    monkeypatch.setattr(acts.decision_rederive, "purged_whole", whole)
    return noted


@pytest.mark.parametrize("reason", [rd.NOTICE, rd.REMOVAL_CAP])
async def test_a_decision_left_with_no_version_notes_its_restatable_ones_purged(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails when a decision whose one version the removal's pass purges, for want of a
    notice on its remaining source or past the removal's cap, goes whole with no `purged`
    row: the removal's receipt undercounts what it purged. The rows are kept for the
    delete, which notes them with the verdict that deletes the decision."""
    head = _head()
    edges = [_edge("m.md", "states", ("v1",)), _edge("c.md", "restates", ("v1",))]
    world = _World(monkeypatch, head, [_version("v1", 1, "active", (1,))])
    world.stored = edges
    q = decision_rederive.Queueing("rm-1", T0 + timedelta(hours=24), {}, {"v1": reason})
    noted = _rederiving(monkeypatch, q)
    batch = _batch(head, edges, gone={"m.md": "retention"})
    verdict = await acts.act_versions(batch, KEY, Verdict("delete", "retention"), "", T0)
    assert verdict == Verdict("delete", "retention")
    assert noted == [] and batch.gone_whole == {KEY: q}
    assert world.named("holding") == [0] and world.named("settle_versions") == []
    await acts.note_gone_whole(batch, [(KEY, verdict)])
    assert noted == [("whole", MKEY, {}, {"v1": reason}, "retention", head)]


async def test_a_queued_version_whose_row_cannot_move_goes_whole_noted_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version queued in the pass is left pending until its deadline once
    the blacklist refuses the row's move and the decision goes whole."""
    head = _head()
    edges = [*EDGES, _edge("c.md", "restates", ("v2",))]
    world = _World(monkeypatch, head, VERSIONS)
    world.stored = edges
    world.refusal = HTTPException(status_code=422, detail={"code": "BLACKLISTED"})
    left = (("docs", "c.md"),)
    q = decision_rederive.Queueing("rm-1", T0 + timedelta(hours=24), {"v2": left}, {})
    noted = _rederiving(monkeypatch, q)
    batch = _batch(head, edges, gone={"m.md": "retention"})
    verdict = await acts.act_versions(batch, KEY, Verdict("delete", "retention"), "", T0)
    assert verdict == Verdict("delete", "retention")
    assert noted == [("queue", ["v2"])] and batch.gone_whole == {KEY: q}
    assert world.named("purge_versions") == []
    await acts.note_gone_whole(batch, [(KEY, verdict)])
    assert noted[1:] == [("whole", MKEY, {"v2": left}, {}, "retention", head)]


async def test_a_delete_notes_its_restatable_versions_only_once_out_of_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the versions a whole delete takes are noted purged before its phase 1
    took the decision out of every read, so a stripped version is served as settled with
    its review actions open, or noted for a key whose phase 1 did not land, or after the
    purge that deletes their rows."""
    head = _head()
    other = "decision:k2"
    batch = _batch(head, list(EDGES), gone={"m.md": "retention"})
    q = decision_rederive.Queueing("rm-1", T0 + timedelta(hours=24), {"v2": ()}, {})
    batch.gone_whole.update({KEY: q, other: q})
    noted = _rederiving(monkeypatch, q)

    async def retire(_batch: Any, deletes: Any) -> set[str]:
        noted.append(("retire", [k for k, _v in deletes]))
        return {KEY}

    async def behind() -> bool:
        noted.append(("purge",))
        return True

    monkeypatch.setattr(dc, "retire_for_privacy", retire)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", behind)
    verdict = Verdict("delete", "retention")
    rows = [dc.Candidate(memory_key=k, memory_id=MID, edges=(), fresh=False) for k in (KEY, other)]
    await dc._delete_batch(batch, [(r, verdict) for r in rows], T0, dc.SweepResult())
    assert noted == [
        ("retire", [KEY, other]),
        ("whole", MKEY, {"v2": ()}, {}, "retention", head),
        ("purge",),
    ]


async def test_a_busy_lease_or_a_head_moved_since_the_read_leaves_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    world.busy = True
    assert await acts.act_versions(batch, KEY, Verdict("delete"), "", T0) is None
    world.busy = False
    world.head = _head(version=10)
    assert await acts.act_versions(batch, KEY, Verdict("delete"), "", T0) is None
    world.head = head
    world.stored = [EDGES[0], _edge("m.md", "changes", ("v2",), version=4)]
    assert await acts.act_versions(batch, KEY, Verdict("delete"), "", T0) is None
    assert world.named("settle_versions") == [] and batch.subjects == []


async def test_a_terms_removal_purges_a_pinned_version_past_the_protection_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the plan a provider's terms decide runs where the protection rule judges
    its writes: in a namespace with the rule on, the move of a pinned row to the version
    left is refused once its records settled, and every later pass fails the same way."""
    head = _head(
        pinned=True,
        pinned_by="",
        verified_by="",
        verified_sha256="",
        content_sha256="sha-v2",
        value="Decided.",
        tags=["decision"],
    )
    world = _World(monkeypatch, head, VERSIONS)

    async def ready() -> bool:
        return True

    async def not_behind() -> bool:
        return False

    async def derived_gone(batch: Any, keys: Any, **kw: Any) -> set[str]:
        world.calls.append(("purge_derived", sorted(keys)))
        return set(keys)

    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", not_behind)
    monkeypatch.setattr(acts, "purge_derived_of", derived_gone)
    batch = _batch(head, EDGES, gone={"m.md": "rolling_expired"})
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: "worker:knowledge-source-sync"}, set(), res)
    # The terms ignore the pin: the pinned v2 goes, and the derived rows before it.
    assert world.named("purge_derived") == [[KEY]]
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("purge_versions") == [("v2",)]
    assert world.named("exempt") == [True]
    assert res.left == 0 and batch.counts["versions_purged"] == 1
    assert not protection.exempt_now()


async def test_a_plan_s_purge_waits_while_the_mutation_tables_are_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a removal's plan sends its purge while the mutation tables are behind,
    which the whole decision's purge defers, or when it leaves the row serving the version
    to purge, or an edge quoting the removed document, until they catch up: the whole
    decision's delete takes its row out of every read at once."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    quoted = _edge("m.md", "changes", ("v2",), speaker="Ana", speaker_keys=("pk-ana",))
    world.stored = [EDGES[0], quoted]
    batch = _batch(head, [EDGES[0], quoted], gone={"m.md": "retention"})
    verdict = Verdict("delete", "retention")
    assert await acts.act_versions(batch, KEY, verdict, "", T0, behind=True) is None
    # The row moves to v1, and m.md's edge loses its words and waits for its drop.
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []
    ((written, kw),) = world.named("edge_write")
    assert written == ["m.md"]
    assert (kw["state"], kw["cause"], kw["scrub_text"]) == ("live", "retention", True)
    assert batch.counts == Counter(purge_deferred=1) and batch.subjects == []
    assert world.named("links") == []

    # A plan that purges nothing has no purge to wait for: a retire runs whole.
    world = _World(monkeypatch, head, VERSIONS)
    batch = _batch(head, EDGES, gone={"m.md": "deleted"})
    verdict = Verdict("retire", "deleted")
    assert await acts.act_versions(batch, KEY, verdict, "", T0, behind=True) == Verdict("none")
    assert world.named("purge_versions") == [()]
    assert [uris for uris, _kw in world.named("drop_edges")] == [["m.md"]]
    assert batch.counts == Counter(versions_retired=1)
    # Nor anything under the key's other name.
    assert world.other_purges == []


async def test_each_key_judged_by_version_reads_whether_the_mutation_tables_are_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch reads whether the mutation tables are behind once, before its
    first key: a key whose plan purged a version can put them behind, and the next key's
    plan must then wait as the whole decision's purge does. Once behind, no read is made
    again for the batch."""
    head = _head()
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    keys = [KEY, "decision:k2", "decision:k3"]
    batch.heads.update((k, head) for k in keys[1:])
    batch.edges.update((k, EDGES) for k in keys[1:])
    reads = iter([False, True])
    seen: list[tuple[str, bool]] = []

    async def ready() -> bool:
        return True

    async def mutations_behind() -> bool:
        return next(reads)

    async def act_versions(batch: Any, key: str, *a: Any, behind: bool, **kw: Any) -> None:
        seen.append((key, behind))

    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", mutations_behind)
    monkeypatch.setattr(dc, "act_versions", act_versions)
    monkeypatch.setattr(dc, "by_version", lambda batch, key: True)
    monkeypatch.setattr(dc, "verdict_of", lambda *a: (Verdict("delete", "retention"), ""))
    rows = [dc.Candidate(memory_key=k, memory_id=MID, edges=(), fresh=False) for k in keys]
    await dc._decide_batch(batch, rows, {}, set(), dc.SweepResult())
    assert seen == [(KEY, False), ("decision:k2", True), ("decision:k3", True)]


async def test_a_version_purge_left_for_the_mutation_tables_counts_in_the_purge_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version whose purge waits for the mutation tables leaves its key as
    any unfinished act does: `loom.decision.purge.lag_s` reads 0 for as long as the
    removed document's words stay stored. The wait runs from the document's removal."""
    head = _head(
        pinned=False,
        pinned_by="",
        verified_by="",
        verified_sha256="",
        content_sha256="sha-v2",
        value="Decided.",
        tags=["decision"],
    )
    world = _World(monkeypatch, head, VERSIONS)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", ready)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    # m.md's edge as the candidate read saw it: its document tombstoned at T0.
    removed = CandidateEdge(
        doc_namespace="docs",
        source_uri="m.md",
        state="live",
        cause="",
        kept_by="",
        changed_at=None,
        judged_version=3,
        present=True,
        live=False,
        superseded_at=T0,
        doc_id="d-m",
        earlier=False,
    )
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(removed,), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: "worker:knowledge-source-sync"}, set(), res)
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("purge_versions") == []
    assert batch.purge_waits == {KEY}
    assert (res.left, res.purge_waiting_since) == (1, T0.timestamp())


async def test_a_lock_read_before_any_write_holds_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan whose row would move off a version a `read_only` lock holds
    settles the records before the row's move is refused, leaving the records and the row
    stating different versions for as long as the lock holds: a privacy removal goes to
    the whole delete, another waits without leaving the key (a key left keeps its
    namespace swept every pass for as long as the lock stands), and a `no_delete` lock
    lets the row move."""
    for mode, cause, left, settled in (
        ("read_only", "retention", Verdict("delete", "retention"), 0),
        ("read_only", "deleted", Verdict("none"), 0),
        ("no_delete", "retention", Verdict("none"), 1),
    ):
        head = _head(lock_mode=mode, lock_until=None)  # a lock with no end
        world = _World(monkeypatch, head, VERSIONS)
        batch = _batch(head, EDGES, gone={"m.md": cause})
        assert await acts.act_versions(batch, KEY, Verdict("delete", cause), "", T0) == left
        assert len(world.named("settle_versions")) == settled


@pytest.mark.parametrize(
    ("code", "status", "cause", "left"),
    [
        ("BLACKLISTED", 422, "retention", Verdict("delete", "retention")),
        ("BLACKLISTED", 422, "deleted", Verdict("retire", "deleted")),
        ("LOCKED", 423, "retention", Verdict("delete", "retention")),
        ("LOCKED", 423, "deleted", Verdict("none")),
        ("PINNED_CONFLICT", 409, "retention", None),
    ],
)
async def test_a_row_that_cannot_state_the_version_left_goes_whole(
    monkeypatch: pytest.MonkeyPatch, code: str, status: int, cause: str, left: Verdict | None
) -> None:
    """Fails when the move of the row to the version left, refused because the blacklist
    refuses its text or a lock its change, leaves the key for a next pass that meets the
    same refusal: the decision goes whole, but a lock holds it against a removal with no
    privacy cause, without leaving the key; another refusal leaves the key."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    world.refusal = HTTPException(status_code=status, detail={"code": code})
    batch = _batch(head, EDGES, gone={"m.md": cause})
    assert await acts.act_versions(batch, KEY, Verdict("delete", cause), "", T0) == left
    assert world.named("drop_edges") == [] and batch.subjects == []


async def test_a_version_a_standing_review_names_stays_without_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a superseded version a person confirmed, whose record holds no outcome,
    is purged once the document that alone stated it is removed: a person stood behind
    it. A withdrawn confirmation stands behind nothing."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    world.reviews = [_confirm("sha-v1")]
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    assert await acts.act_versions(batch, KEY, Verdict("keep"), "", T0) == Verdict("none")
    assert world.named("settle_versions") == [((), "v2")]
    assert world.named("set_edge_state") == [["a.md"]]

    world = _World(monkeypatch, head, VERSIONS)
    withdraw = ReviewRecord(
        "r2", MID, "withdraw", "dashboard", "human:ana", T0, False, "", "", (), withdraws="r1"
    )
    world.reviews = [_confirm("sha-v1"), withdraw]
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    assert await acts.act_versions(batch, KEY, Verdict("keep"), "", T0) == Verdict("none")
    assert world.named("settle_versions") == [(("v1",), "v2")]


async def test_a_pass_stopped_before_the_tag_clear_clears_the_tag_on_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the people tags a plan clears are read off the versions: a pinned v2
    whose owner came from the removed issue's assignee field loses that owner in its
    record, then the tag clear fails, and the next pass finds no owner to clear, so the
    row keeps the issue's owner tag for good while a chat still restates v2."""
    owner = People(owner=PersonRef("Dana", ("pk-dana",)), owner_basis="field")
    versions = [VERSIONS[0], dataclasses.replace(VERSIONS[1], people=owner)]
    head = _head(tags=["decision", "decision:owner:pk-dana"])
    edges = [*EDGES, _edge("c.md", "restates", ("v2",))]
    world = _World(monkeypatch, head, versions)
    world.stored = edges
    stale: list[tuple[str, ...]] = []

    async def settle(org: str, key: Any, plan: Any, *, row: Any = None) -> None:
        stale.append(plan.stale_tags)
        if len(stale) == 1:
            raise AdmissionContendedError("the row kept changing")

    monkeypatch.setattr(acts.decision_purge, "settle_versions", settle)
    batch = _batch(head, edges, gone={"m.md": "retention"})
    assert await acts.act_versions(batch, KEY, Verdict("keep"), "pinned", T0) is None
    # The first pass's restamp landed: v2's record names no owner any more.
    versions[1] = VERSIONS[1]
    assert await acts.act_versions(batch, KEY, Verdict("keep"), "pinned", T0) == Verdict("none")
    assert stale == [("decision:owner:pk-dana",), ("decision:owner:pk-dana",)]
    assert [uris for uris, _kw in world.named("drop_edges")] == [["m.md"]]


async def test_a_restore_holds_while_one_of_its_documents_is_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision a person restored after both its documents went, one of
    which is back, has the `retired` edge at the document still gone dropped: the restore
    it marks is lost, and a privacy removal of the document that came back would purge a
    decision a person restored. The edge is kept for the restore, and the other turns
    live."""
    head = _head()
    retired = [
        _edge("a.md", "states", ("v1",), state="retired", cause="deleted"),
        _edge("m.md", "restates", ("v1",), state="retired", cause="deleted"),
    ]
    world = _World(monkeypatch, head, [_version("v1", 1, "active", (1,))])
    world.stored = retired
    batch = _batch(head, retired, gone={"a.md": "deleted"})
    assert await acts.act_versions(batch, KEY, Verdict("none"), "", T0) == Verdict("none")
    assert world.named("settle_versions") == [((), "v1")]
    (kept, live) = world.named("edge_write")
    assert kept[0] == ["a.md"]
    assert (kept[1]["state"], kept[1]["kept_by"], kept[1]["cause"]) == (
        "kept",
        "restored",
        "deleted",
    )
    assert not kept[1]["scrub_text"]
    assert live == (["m.md"], {"state": "live", "pass_id": "p1", "judged_version": 9})
    assert world.named("unmark") == [["m.md"]] and world.named("drop_edges") == []


async def test_a_restore_holds_after_a_pin_and_a_privacy_removal_of_a_document_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision above, restored while a.md is gone and m.md back, is pinned; m.md is
    then removed for privacy, and the plan keeps both edges. Once an earlier row's
    document is removed for privacy too, the decision is judged whole, and it is unpinned.
    Fails when the plan keeps m.md's edge for the pin while a.md's keeps the restore: a
    pass that reads m.md's edge first finds nothing frozen, and R9 purges the decision a
    person restored."""
    frozen = {"verified_by": "", "verified_sha256": "", "content_sha256": "sha"}
    pinned = _head(pinned=True, value="Decided.", **frozen)
    own = [
        _edge("m.md", "restates", ("v1",)),
        _edge("a.md", "states", ("v1",), state="kept", cause="deleted", kept_by="restored"),
    ]
    world = _World(monkeypatch, pinned, [_version("v1", 1, "active", (1,))])
    world.stored = own
    gone = {"a.md": "deleted", "m.md": "retention"}
    batch = _batch(pinned, own, gone=gone)
    keep = Verdict("keep", "retention", "pinned")
    removed = dc._privately_removed(batch, KEY, keep)
    assert await acts.act_versions(batch, KEY, keep, "pinned", T0, removed=removed) == Verdict(
        "none"
    )
    written = {uri: kw for uris, kw in world.named("edge_write") for uri in uris}
    stored = [
        dataclasses.replace(e, state="kept", cause=gone[e.source_uri], kept_by=w["kept_by"])
        if (w := written.get(e.source_uri))
        else e
        for e in own
    ]
    earlier = _edge("old.md", "states", (), memory_id="m-old", cause="retention")
    unpinned = _head(pinned=False, value="Decided.", version=10, **frozen)
    batch = _batch(unpinned, [*stored, earlier], gone=gone)
    assert not acts.by_version(batch, KEY)
    verdict, _frozen = acts.verdict_of(batch, KEY, {KEY: "worker:knowledge-source-sync"}, set(), T0)
    assert verdict == Verdict("keep", "retention", "restored")
    assert {e.kept_by for e in stored} == {"restored"}


async def test_a_pin_after_a_document_restore_keeps_no_edge_for_a_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision mined from a.md and m.md, both deleted, so the cascade retired it (R10),
    every own edge `retired`. `knowledge.restore` of m.md brought the row back and turned
    m.md's edge live; a.md's stays `retired`. The row is pinned, m.md is then removed for
    privacy, and the plan keeps both edges for the pin. Once an earlier row's document is
    removed for privacy too, the decision is judged whole, and it is unpinned: no person
    restored it and no one stands behind it, so R9 purges it. Fails when the plan writes
    a.md's `retired` edge `kept` for a restore no one made, which R8 then keeps the row
    by."""
    frozen = {"verified_by": "", "verified_sha256": "", "content_sha256": "sha"}
    pinned = _head(pinned=True, value="Decided.", **frozen)
    own = [
        _edge("m.md", "restates", ("v1",)),
        _edge("a.md", "states", ("v1",), state="retired", cause="deleted"),
    ]
    world = _World(monkeypatch, pinned, [_version("v1", 1, "active", (1,))])
    world.stored = own
    gone = {"a.md": "deleted", "m.md": "retention"}
    batch = _batch(pinned, own, gone=gone)
    authors = {KEY: "worker:knowledge-source-sync"}
    keep, _frozen = acts.verdict_of(batch, KEY, authors, set(), T0)
    assert keep == Verdict("keep", "retention", "pinned")
    removed = dc._privately_removed(batch, KEY, keep)
    assert await acts.act_versions(batch, KEY, keep, "pinned", T0, removed=removed) == Verdict(
        "none"
    )
    written = {uri: kw for uris, kw in world.named("edge_write") for uri in uris}
    assert {uri: kw["kept_by"] for uri, kw in written.items()} == {
        "a.md": "pinned",
        "m.md": "pinned",
    }
    stored = [
        dataclasses.replace(e, state="kept", cause=gone[e.source_uri], kept_by=w["kept_by"])
        for e in own
        if (w := written.get(e.source_uri))
    ]
    earlier = _edge("old.md", "states", (), memory_id="m-old", cause="retention")
    unpinned = _head(pinned=False, value="Decided.", version=10, **frozen)
    batch = _batch(unpinned, [*stored, earlier], gone=gone)
    assert not acts.by_version(batch, KEY)
    verdict, _frozen = acts.verdict_of(batch, KEY, authors, set(), T0)
    assert verdict == Verdict("delete", "retention")


async def test_an_edge_turned_live_unmarks_the_versions_it_supports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `kept` edge at a document that is back turns live while the versions
    it supports still read `source_gone`: a read would show a gone source that is live."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    kept = _edge("a.md", "states", ("v1",), state="kept", kept_by="pinned", cause="deleted")
    world.stored = [kept, EDGES[1]]
    batch = _batch(head, [kept, EDGES[1]], gone={"m.md": "retention"})
    assert await acts.act_versions(batch, KEY, Verdict("delete"), "", T0) == Verdict("none")
    assert world.named("unmark") == [["a.md"]]
    assert [call for call, _ in world.calls if call in ("unmark", "set_edge_state")] == [
        "unmark",
        "set_edge_state",
    ]


async def test_an_edge_the_whole_decision_releases_unmarks_its_versions_under_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the whole decision's release turns a `kept` edge live and takes the
    `source_gone` mark off the version it supports without the decision's review lease,
    which every other writer of its records holds: a placement swapping the active record
    meanwhile would be written over. A busy lease leaves the key."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    kept = _edge("a.md", "states", ("v1",), state="kept", kept_by="pinned", cause="deleted")
    batch = _batch(head, [kept, EDGES[1]], gone={})
    assert await acts.act(batch, KEY, Verdict("release"))
    assert [call for call, _ in world.calls if call in ("lease", "unmark", "set_edge_state")] == [
        "lease",
        "unmark",
        "set_edge_state",
    ]
    assert world.named("lease") == [0] and world.named("unmark") == [["a.md"]]

    world = _World(monkeypatch, head, VERSIONS)
    world.busy = True
    assert not await acts.act(batch, KEY, Verdict("release"))
    assert world.named("unmark") == [] and world.named("set_edge_state") == []


async def test_a_privacy_keep_turns_an_edge_live_under_the_lease_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keep a privacy removal runs under the decision's lease, held from
    its link erase through the act, takes that lease again to turn an edge at a document
    that is back live: the lease reads busy, so the key is left on every pass."""
    head = _head()
    world = _World(monkeypatch, head, VERSIONS)
    back = _edge("a.md", "states", ("v1",), state="kept", kept_by="pinned", cause="deleted")
    batch = _batch(head, [back, EDGES[1]], gone={"m.md": "retention"})
    verdict = Verdict("keep", "retention", "pinned")
    removed = dc._privately_removed(batch, KEY, verdict)
    assert removed is not None
    assert await dc._act_privately(batch, KEY, verdict, removed)
    assert world.named("unmark") == [["a.md"]] and world.named("lease") == []
    assert world.named("links") == [(sorted(removed), True), ([], False)]
    assert batch.leased == set()


async def test_before_the_version_gate_the_whole_decision_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a served decision whose own edge a privacy removal marked, with another
    document left, is judged version by version while some live server still keeps a
    decision whole: the whole delete runs, and no plan."""
    head = _head(
        pinned=False,
        pinned_by="",
        verified_by="",
        verified_sha256="",
        content_sha256="sha-v2",
        value="Decided.",
        tags=["decision"],
    )
    world = _World(monkeypatch, head, VERSIONS)
    deletes: list[Any] = []

    async def closed() -> bool:
        return False

    async def delete_batch(batch: Any, rows: Any, now: Any, res: Any) -> None:
        deletes.extend((row.memory_key, verdict) for row, verdict in rows)

    monkeypatch.setattr(dc.decision_gates, "versions_ready", closed)
    monkeypatch.setattr(dc, "_delete_batch", delete_batch)
    marked = [EDGES[0], _edge("m.md", "changes", ("v2",), cause="retention")]
    world.stored = marked
    batch = _batch(head, marked, gone={"m.md": "retention"})
    assert acts.by_version(batch, KEY)
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: "worker:knowledge-source-sync"}, set(), res)
    assert deletes == [(KEY, Verdict("delete", "retention"))]
    assert world.named("holding") == [] and world.named("settle_versions") == []
    assert world.named("purge_versions") == []


SHADOW = shadow_of(NS)
EXTRACTOR_WRITER = "worker:knowledge-source-sync"


def _text(rid: str, stage: str = "Decided") -> str:
    """The content hash of a row stating version `rid` in `stage`'s form."""
    return sha256_value(f"{stage} {rid}.")


# The versions, each with the statement its row states and the hashes of both its forms.
STATED = [
    dataclasses.replace(
        v,
        statement=f"Decided {v.version_id}.",
        statement_hashes=frozenset({_text(v.version_id), _text(v.version_id, "Proposed")}),
    )
    for v in VERSIONS
]


def _row(namespace: str, *, pinned: bool = False, states: str = "v2", **over: Any) -> Any:
    """The decision's row under `namespace`, stating the version `states`."""
    base: dict[str, Any] = dict(
        namespace=namespace,
        pinned=pinned,
        pinned_by="user:u-1" if pinned else "",
        verified_by="",
        verified_sha256="",
        content_sha256=sha256_value(f"Decided {states}."),
        value=f"Decided {states}.",
        tags=["decision"],
    )
    return _head(**(base | over))


async def _open_gates(monkeypatch: pytest.MonkeyPatch, *, behind: bool = False) -> None:
    async def ready() -> bool:
        return True

    async def mutations_behind() -> bool:
        return behind

    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", mutations_behind)


async def test_a_decision_kept_by_its_row_stored_apart_loses_what_a_removal_gave_its_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled write stored the decision in the derived shadow, where it is pinned, and
    a privacy removal took a.md, the one source of v1. The pin keeps the key
    (`judged_whole`), and its records and memory versions, which stay under the
    namespace's name where `memory.history` serves them, take the plan's steps that leave
    the row, under the lease the keep holds: the settle, which moves no row, then v1's
    purge, then the kept edge. While the purge waits for the mutation tables, the edge is
    left in its state, emptied of its words, so the candidates select the key again, which
    they do not once it is `kept` under the privacy cause, and the key is counted as a purge
    that waits. Fails when the keep writes its edges alone, which leaves v1's record and
    words served, or writes them `kept` before the purge, which leaves the key unselected
    with v1's words left, or when the wait is left unmeasured."""
    head = _row(SHADOW, pinned=True, tags=["decision", "decision:owner:pk-dana"])
    world = _World(monkeypatch, head, STATED)
    plans: list[Any] = []

    async def settle(org: str, key: Any, plan: Any, *, row: Any = None) -> None:
        world.calls.append(("settle_versions", (plan.purged, plan.current)))
        plans.append((key, plan.move_row, plan.stale_tags, row))

    await _open_gates(monkeypatch)
    monkeypatch.setattr(acts.decision_purge, "settle_versions", settle)
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    assert [call for call, _ in world.calls] == [
        "holding",
        "links",
        "settle_versions",
        "purge_versions",
        "set_edge_state",
        "edge_write",
        "links",
    ]
    ((written, kw),) = world.named("edge_write")
    assert written == ["a.md"] and (kw["state"], kw["kept_by"]) == ("kept", "pinned")
    # Under the namespace's name, the row left as it is, and no tag taken off it, not even
    # the owner tag the version left does not hold.
    assert plans == [(MKEY, False, (), head)]
    assert world.named("settle_versions") == [(("v1",), "v2")]
    assert world.named("purge_versions") == [("v1",)]
    assert world.named("lease") == [] and res.left == 0
    assert batch.counts["versions_purged"] == 1
    assert [s["action"] for s in batch.subjects] == ["versions", "kept"]

    # While the mutation tables are behind, the settle runs and the purge waits: the edge
    # at a.md keeps its state and loses its words.
    world = _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch, behind=True)
    worded = [_edge("a.md", "states", ("v1",), speaker="speaker-1"), EDGES[1]]
    batch = _batch(head, worded, gone={"a.md": "retention"})
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    assert world.named("settle_versions") == [(("v1",), "v2")]
    assert world.named("purge_versions") == [] and res.left == 1
    # A purge that waits, as a plan's does: the wait lowers `purge_waiting_since`.
    assert batch.purge_waits == {KEY} and res.purge_waiting_since is not None
    ((written, kw),) = world.named("edge_write")
    assert written == ["a.md"] and (kw["state"], kw["cause"], kw["scrub_text"]) == (
        "live",
        "",
        True,
    )
    assert batch.subjects == [] and batch.counts["kept"] == 0


@pytest.mark.parametrize("case", ["gate closed", "lease busy", "lease taken"])
async def test_a_decision_kept_by_its_row_stored_apart_settles_under_its_own_lease(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The keep of a decision stored apart with no lineage link gates open holds no lease
    through its act, so its settle takes the decision's review lease, never waited for. A
    busy lease leaves the key, its edge not yet `kept`, for a later pass; before the version
    gate opens no plan runs, and the keep alone settles the key. Fails when the settle
    runs without the lease, waits for it, or runs before every live server keeps one
    record per mined decision."""
    head = _row(SHADOW, pinned=True)
    world = _World(monkeypatch, head, STATED)
    world.links_open = False
    world.busy = case == "lease busy"
    await _open_gates(monkeypatch)
    if case == "gate closed":

        async def closed() -> bool:
            return False

        monkeypatch.setattr(dc.decision_gates, "versions_ready", closed)
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    if case == "lease busy":
        assert world.named("edge_write") == []
    else:
        ((written, kw),) = world.named("edge_write")
        assert written == ["a.md"] and (kw["state"], kw["kept_by"]) == ("kept", "pinned")
    settled, purged = world.named("settle_versions"), world.named("purge_versions")
    if case == "lease taken":
        assert world.named("lease") == [0] and res.left == 0
        assert settled == [(("v1",), "v2")] and purged == [("v1",)]
    elif case == "lease busy":
        assert settled == [] and purged == [] and res.left == 1
    else:
        assert world.named("lease") == [] and res.left == 0
        assert settled == [] and purged == []


async def test_a_settle_that_fails_leaves_no_removed_words_on_the_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step of the settle of a decision kept by its row stored apart raises (a
    ClickHouse failure, say), which no wait of the settle catches. The edges the keep would
    write `kept` lose their words in their state before the error goes up, and the key is
    left for a later pass. Fails when only a settle that answers False empties them, which
    leaves the removed document's quotes, check flags and speaker on the live edges of a
    served decision while the error lasts."""
    head = _row(SHADOW, pinned=True)
    world = _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch)

    async def broken(org: str, key: Any, plan: Any, *, row: Any = None) -> None:
        raise RuntimeError("the settle failed")

    monkeypatch.setattr(acts.decision_purge, "settle_versions", broken)
    worded = [_edge("a.md", "states", ("v1",), speaker="speaker-1"), EDGES[1]]
    batch = _batch(head, worded, gone={"a.md": "retention"})
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    ((written, kw),) = world.named("edge_write")
    assert written == ["a.md"] and (kw["state"], kw["cause"], kw["scrub_text"]) == (
        "live",
        "",
        True,
    )
    assert res.left == 1 and batch.subjects == [] and world.named("purge_versions") == []


# The row beside the namespace's: no one behind it, stating the version the plan takes,
# decided or proposed; stating the one it keeps; pinned; with its purge waiting for the
# mutation tables, or not confirmed. Each with whether it is tombstoned, whether its purge
# is sent, and whether it is confirmed.
BESIDE: dict[str, tuple[Any, bool, bool, bool]] = {
    "taken": (_row(SHADOW), False, True, True),
    "proposed form": (
        _row(SHADOW, value="Proposed v2.", content_sha256=_text("v2", "Proposed")),
        False,
        True,
        True,
    ),
    "kept version": (_row(SHADOW, states="v1"), False, False, False),
    "pinned": (_row(SHADOW, pinned=True), False, False, False),
    "behind": (_row(SHADOW), True, True, False),
    "unconfirmed": (_row(SHADOW), False, True, False),
}


@pytest.mark.parametrize("case", sorted(BESIDE))
async def test_a_plan_that_takes_the_version_the_row_beside_states_takes_that_row(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Both names serve the decision (a supersede that failed), no one stands behind the
    namespace's row, and a privacy removal took m.md, the one source of v2, which the plan
    purges. The shadow's row stating v2, in either stage form (a proposal's copy beside
    the decided row), leaves every read by the cascade's tombstone before the plan's
    settle and is purged under the shadow's name alone, before the plan's purge; while its
    purge waits, the plan's purge and edges wait too, so the key is selected again. A row
    beside stating the kept v1, or pinned, stays. A delete of the key after a take
    tombstones the head alone. Fails when the plan leaves the shadow's row serving the
    version it purged."""
    beside, behind, tombstoned, confirmed = BESIDE[case]
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)

    async def tombstone(row: Any, trace: str, *, keep_runs: bool = False) -> int:
        world.calls.append(("tombstone", (row.namespace, trace)))
        return int(row.version) + 1

    async def purge_other_name(org: str, keys: Any, **kw: Any) -> list[Any]:
        world.calls.append(("purge_other_name", (list(keys), kw["vectors"])))
        return list(keys) if confirmed else []

    monkeypatch.setattr(acts, "_tombstone", tombstone)
    monkeypatch.setattr(acts.decision_purge, "purge_other_name", purge_other_name)
    batch = _batch(head, EDGES, gone={"m.md": "retention"})
    batch.beside, batch.beside_authors = {KEY: beside}, {KEY: EXTRACTOR_WRITER}
    whole = Verdict("delete", "retention")
    removed = dc._privately_removed(batch, KEY, whole)
    got = await acts.act_versions(batch, KEY, whole, "", T0, behind=behind, removed=removed)
    calls = [call for call, _ in world.calls]
    assert world.named("settle_versions") == [(("v2",), "v1")]
    if not tombstoned:
        assert got == Verdict("none") and batch.taken == set()
        assert "tombstone" not in calls and "purge_other_name" not in calls
        assert world.named("purge_versions") == [("v2",)]
        return
    assert world.named("tombstone") == [(SHADOW, "decision_cascade:privacy:retention")]
    assert calls.index("tombstone") < calls.index("settle_versions")
    assert batch.taken == {KEY}
    if behind:
        assert world.named("purge_other_name") == []
    else:
        assert world.named("purge_other_name") == [([MKEY], "window")]
        assert calls.index("purge_other_name") < calls.index("settle_versions")
    if confirmed:
        assert got == Verdict("none") and batch.purge_waits == set()
        assert world.named("purge_versions") == [("v2",)]
    else:
        assert got is None and batch.purge_waits == {KEY}
        assert world.named("purge_versions") == [] and world.named("drop_edges") == []
    # A delete of the key, which the row's refusal of the version left would hand it,
    # tombstones the head alone: the row beside is out of every read already.
    world.calls.clear()
    assert await acts.retire_for_privacy(batch, [(KEY, whole)]) == {KEY}
    assert world.named("tombstone") == [(NS, "decision_cascade:privacy:retention")]


# The row beside the namespace's when the first pass starts: served, stating the version
# the plan takes, or the cascade's tombstone an earlier pass left.
COPIES: dict[str, Any] = {
    "served copy": _row(SHADOW),
    "cascade tombstone": _row(
        SHADOW, tombstoned_at=T0, source_trace=acts.cascade_privacy_trace("retention")
    ),
}


@pytest.mark.parametrize("case", sorted(COPIES))
async def test_the_other_name_s_history_holds_the_plan_until_its_purge_confirms(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A privacy removal took m.md, the one source of v2, and the shadow holds a row of
    the key with no one behind it. The first pass's purge there deletes the row and leaves
    its memory versions, whose delete it skips (a writer's mutation running), so v2's text
    stays in the shadow's history; the next pass reads no row there. Each pass purges the
    other name again and holds the plan's purge and edges until its residue check reads
    clean. Fails when a pass that reads no row there settles the key, leaving v2's text in
    the shadow's history for good."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    world.other_left = True
    tombstones: list[Any] = []

    async def tombstone(row: Any, trace: str, *, keep_runs: bool = False) -> int:
        tombstones.append((row.namespace, trace))
        return int(row.version) + 1

    monkeypatch.setattr(acts, "_tombstone", tombstone)
    whole = Verdict("delete", "retention")

    async def one_pass(beside: Any) -> Any:
        batch = _batch(head, EDGES, gone={"m.md": "retention"})
        if beside is not None:
            batch.beside, batch.beside_authors = {KEY: beside}, {KEY: EXTRACTOR_WRITER}
        removed = dc._privately_removed(batch, KEY, whole)
        got = await acts.act_versions(batch, KEY, whole, "", T0, removed=removed)
        return got, batch

    got, batch = await one_pass(COPIES[case])
    assert got is None and batch.purge_waits == {KEY}
    assert world.other_purges == [[MKEY]]
    assert tombstones == (
        [(SHADOW, "decision_cascade:privacy:retention")] if case == "served copy" else []
    )
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []

    # The row there is gone; its history is not.
    got, batch = await one_pass(None)
    assert got is None and batch.purge_waits == {KEY}
    assert world.other_purges == [[MKEY], [MKEY]]
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []

    # Its history's delete landed: the residue check reads clean, and the plan completes.
    world.other_left = False
    got, batch = await one_pass(None)
    assert got == Verdict("none") and batch.purge_waits == set()
    assert world.other_purges == [[MKEY], [MKEY], [MKEY]]
    assert world.named("purge_versions") == [("v2",)]
    assert [uris for uris, _kw in world.named("drop_edges")] == [["m.md"]]
    assert len(tombstones) == (1 if case == "served copy" else 0)


class _Shadow:
    """The key under the shadow's name as the cascade reads and redacts it: its newest
    row there, each memory version's content hash there and whether a redaction took it,
    the namespace's memory versions by number (1 and 2 hold v1's and v2's texts), the
    version of a live head there, which a redaction refuses, whether a redaction's
    mutation lands before its call returns (`mutations_sync`), and the versions whose
    write has not reached ClickHouse's history, which no read finds and a redaction cannot
    name (under the Postgres authority, a commit's publication the lanes finish later). A
    tombstone there copies the row's text to a new version, published at once unless
    `publishes` is False; a tombstone under the namespace's name is recorded alone. A
    redaction raises `failing` when it is set. Each
    redaction records the versions it was given that no redaction took yet: one already
    redacted is left as it is (`_redact_versions`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, row: Any, history: dict[int, str]):
        self.row = row
        self.history = {v: [sha, False] for v, sha in history.items()}
        self.namespace = {1: _text("v1"), 2: _text("v2")}
        self.live_head: int | None = None if row.tombstoned_at is not None else int(row.version)
        self.lands = True
        self.failing: Exception | None = None
        self.publishes = True
        self.unpublished: set[int] = set()
        self.redacted: list[list[int]] = []
        self.tombstones: list[tuple[str, str]] = []
        self.failures: list[str] = []
        self.logged: list[str] = []

        async def rows_by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
            return {i: self.row for i in idents if i[1] == SHADOW}

        async def versions_stating(
            org: str,
            key: Any,
            texts: Any,
            *,
            scrubbed: Any = (),
            scrubbed_in: str = "",
            keeping: Any = (),
            **kw: Any,
        ) -> dict[int, str]:
            assert key == (SHADOW, *MKEY[1:]) and (not scrubbed or scrubbed_in == NS)
            wanted = ({*texts} | {self.namespace[v] for v in scrubbed}) - {*keeping}
            return {
                v: sha
                for v, (sha, gone) in sorted(self.history.items())
                if sha in wanted and not gone and v not in self.unpublished
            }

        async def redact(org: str, key: Any, versions: Any, **kw: Any) -> Any:
            assert key == (SHADOW, *MKEY[1:])
            if self.failing is not None:
                raise self.failing
            versions = [
                v for v in sorted(versions) if not (v in self.history and self.history[v][1])
            ]
            if versions:
                self.redacted.append(versions)
            named = [v for v in versions if v not in self.unpublished]
            refused = [v for v in named if v == self.live_head]
            for v in named:
                if self.lands and v not in refused:
                    self.history[v][1] = True
            return dc.decision_purge._Redacted(len(refused), len(versions) - len(named))

        async def tombstone(row: Any, trace: str, *, keep_runs: bool = False) -> int:
            self.tombstones.append((row.namespace, trace))
            if row.namespace != SHADOW:
                return int(row.version) + 1
            version = max(self.history) + 1
            self.history[version] = [row.content_sha256, False]
            if not self.publishes:
                self.unpublished.add(version)
            self.row = _row(SHADOW, tombstoned_at=T0, source_trace=trace, version=version)
            self.live_head = None
            return version

        def note_failure(exc: BaseException, what: str = "") -> None:
            self.failures.append(f"{what}:{exc}")

        def warning(msg: str, *args: Any) -> None:
            self.logged.append(msg % args)

        monkeypatch.setattr(dc.decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
        monkeypatch.setattr(dc.decision_purge.store, "versions_stating", versions_stating)
        monkeypatch.setattr(dc.decision_purge, "_redact_versions", redact)
        monkeypatch.setattr(acts, "_tombstone", tombstone)
        monkeypatch.setattr(acts.pass_context, "note_failure", note_failure)
        monkeypatch.setattr(acts.log, "warning", warning)

    async def batch(
        self, head: Any, edges: list[LineageEdge] = EDGES, *, gone: tuple[str, ...] = ("m.md",)
    ) -> acts.Batch:
        """A batch of the key as the cascade reads it, `gone` removed for privacy, with
        the row under the shadow's name beside the head or no verdict judging it, as
        `_where_stored` reads it."""
        ident = ("acme", *MKEY)
        stored = await dc._where_stored([ident], {ident: head})
        assert {**stored.beside, **stored.unjudged} == {ident: self.row}
        batch = _batch(head, edges, gone=dict.fromkeys(gone, "retention"))
        batch.beside = {k[5]: row for k, row in stored.beside.items()}
        batch.beside_authors = {k[5]: EXTRACTOR_WRITER for k in stored.beside}
        batch.unjudged_there = {k[5]: row for k, row in stored.unjudged.items()}
        return batch

    def left(self) -> list[int]:
        """The versions there no redaction took: what the shadow's history still serves."""
        return [v for v, (_sha, gone) in sorted(self.history.items()) if not gone]


WHOLE = Verdict("delete", "retention")


async def _versions_pass(batch: acts.Batch, *, behind: bool = False) -> Verdict | None:
    removed = dc._privately_removed(batch, KEY, WHOLE)
    return await acts.act_versions(batch, KEY, WHOLE, "", T0, behind=behind, removed=removed)


# The newest row of the key under the shadow's name, one no verdict judges beside the
# namespace's served row: the tombstone a move back to the namespace's name left, or a
# person's delete of the copy they kept there.
UNJUDGED: dict[str, Any] = {
    "move back": _row(SHADOW, tombstoned_at=T0, source_trace=SUPERSEDED_TRACE),
    "another hand's tombstone": _row(SHADOW, tombstoned_at=T0, source_trace="memory.delete"),
}


@pytest.mark.parametrize("case", sorted(UNJUDGED))
async def test_a_row_no_verdict_judged_under_the_other_name_loses_only_the_purged_text(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A privacy removal took m.md, the one source of v2, which the plan purges, and the
    shadow's newest row of the key is one no verdict judges, with the history of the time
    the decision lived there: v1's text, a person's edit, v2's text as proposed and as
    decided, and the tombstone, which still states v2. Only the memory versions there
    stating v2, in either form, are redacted; the row, v1's text and the edit stay. The
    redaction's mutations finish before its call returns, so the read after it finds none
    left and the plan completes in the same pass. While a mutation runs past its call,
    the plan's purge and edges wait, and the next pass, which finds the versions
    redacted, completes it with no redaction again. Fails when the purge there takes the
    key's rows whole, the kept version's history and the person's edit with them, or
    matches v2 in the form the namespace's row states alone."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    history = {3: _text("v1"), 4: "sha-edit", 5: _text("v2", "Proposed"), 6: _text("v2")}
    shadow = _Shadow(monkeypatch, UNJUDGED[case], {**history, 9: _text("v2")})
    got = await _versions_pass(await shadow.batch(head))
    assert got == Verdict("none")
    assert shadow.redacted == [[5, 6, 9]] and shadow.left() == [3, 4]
    assert world.other_purges == [] and shadow.tombstones == []
    assert world.named("purge_versions") == [("v2",)]
    assert [uris for uris, _kw in world.named("drop_edges")] == [["m.md"]]

    world = _World(monkeypatch, head, STATED)
    shadow = _Shadow(monkeypatch, UNJUDGED[case], {**history, 9: _text("v2")})
    shadow.lands = False
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) is None and batch.purge_waits == {KEY}
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []
    for v in shadow.redacted[0]:
        shadow.history[v][1] = True  # the mutation finished
    assert await _versions_pass(await shadow.batch(head)) == Verdict("none")
    assert shadow.redacted == [[5, 6, 9]] and shadow.left() == [3, 4]
    assert world.named("purge_versions") == [("v2",)]


async def test_an_act_on_the_namespace_s_row_alone_is_served_to_its_plain_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace serves the decision, and a move back to the namespace's name left a
    tombstone in the shadow, a row no verdict judges, labelled as every row there is. With
    a.md gone and no privacy cause, a person's pin keeps the namespace's row (R8), an act
    on that row alone: its audit subject carries no label of the shadow's row, so a reader
    of the namespace who is served the decision and reads no label set there is served
    it. A privacy plan that redacts v2's text from the shadow's history reaches that row,
    and its subject carries the row's label; one whose redaction there finds nothing to
    redact, and a whole delete under a row a person keeps beside whose history there states
    no text it takes, write nothing there, and their subjects are served to that reader.
    Fails when a subject of the key takes the label of the row under the other name though
    nothing there was written, which hides the namespace row's audit rows from its plain
    readers by a row they cannot read."""
    head = _row(NS, pinned=True)
    _World(monkeypatch, head, STATED)
    batch = _batch(head, EDGES, gone={"a.md": "deleted"})
    batch.unjudged_there = {KEY: UNJUDGED["move back"]}
    assert await acts.act(batch, KEY, Verdict("keep", "deleted", "pinned"))
    (kept,) = batch.subjects
    assert kept["action"] == "kept" and batch.acted_there == set()
    assert await served_plain(monkeypatch, "decision.cascade", "acme", NS, kept)

    head = _row(NS)
    _World(monkeypatch, head, STATED)
    history = {3: _text("v1"), 5: _text("v2"), 9: _text("v2")}
    shadow = _Shadow(monkeypatch, UNJUDGED["move back"], history)
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) == Verdict("none") and shadow.redacted == [[5, 9]]
    (versions,) = batch.subjects
    assert versions["action"] == "versions" and batch.acted_there == {KEY}
    assert not await served_plain(monkeypatch, "decision.cascade", "acme", NS, versions)

    # The same plan over a shadow whose history states v1 alone: its redaction there finds
    # nothing and writes nothing there, so its subject takes no label of the row there.
    _World(monkeypatch, head, STATED)
    moved_back = _row(SHADOW, states="v1", tombstoned_at=T0, source_trace=SUPERSEDED_TRACE)
    shadow = _Shadow(monkeypatch, moved_back, {3: _text("v1")})
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) == Verdict("none") and shadow.redacted == []
    (versions,) = batch.subjects
    assert versions["action"] == "versions" and batch.acted_there == set()
    assert await served_plain(monkeypatch, "decision.cascade", "acme", NS, versions)

    # A whole delete under a row a person keeps beside, whose history there states only
    # its own text: the namespace's name alone is purged and nothing there is written.
    _World(monkeypatch, head, STATED)
    shadow = _kept_beside(monkeypatch, {9: _text("v2")})
    purges = _deleting(monkeypatch, [shadow])
    batch = await shadow.batch(head, gone=("a.md", "m.md"))
    assert await acts.act_deletes(batch, [(KEY, WHOLE)], T0) == []
    assert shadow.redacted == [] and purges == [([MKEY], [KEY])]
    (deleted,) = batch.subjects
    assert deleted["action"] == "deleted" and batch.acted_there == set()
    assert await served_plain(monkeypatch, "decision.cascade", "acme", NS, deleted)


@pytest.mark.parametrize("case", ["move back", "kept beside"])
async def test_a_text_a_plan_strips_leaves_the_other_name_after_a_pass_behind(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A privacy removal took m.md, which gave v2 its words, while c.md, which restates
    v2, may state it again: the plan strips v2 for c.md. The shadow's history holds v2's
    text as proposed and as decided, and its newest row is a move back's tombstone over
    it, or a row a person pinned there beside the namespace's, which states v2. The first
    pass finds the mutation tables behind: the settle strips v2, which states nothing
    after it, and the redaction waits. The next pass finds the shadow's versions holding
    v2's text by the namespace's memory versions the removal's first pass read as holding
    it, as decided and as proposed (`prior_scrub`): under the tombstone it redacts them,
    and under the pinned row none, the row's own text kept in either form. Fails when the
    shadow's texts come from the stripped version's statement alone, which leaves v2's
    text there for good, or when the pinned row's other form comes from that statement,
    which the strip emptied, and the proposed form of the words the person keeps is
    redacted."""
    head = _row(NS)
    versions = list(STATED)
    world = _World(monkeypatch, head, versions)
    edges = [*EDGES, _edge("c.md", "restates", ("v2",))]
    world.stored = edges
    again = (("docs", "c.md"),)
    q = decision_rederive.Queueing("rm-1", T0 + timedelta(hours=24), {"v2": again}, {})
    noted = _rederiving(monkeypatch, q)
    released: list[Any] = []

    async def after_purge(org: str, key: Any, got: Any, cause: str, now: Any, **kw: Any) -> None:
        released.append(sorted(got.sources))

    monkeypatch.setattr(acts.decision_rederive, "after_purge", after_purge)
    kept = case == "kept beside"
    row = _row(SHADOW, pinned=True, memory_id=MID_APART) if kept else UNJUDGED["move back"]
    history = {3: _text("v1"), 4: _text("v2", "Proposed"), 5: _text("v2"), 9: _text("v2")}
    shadow = _Shadow(monkeypatch, row, history)
    shadow.namespace[3] = _text("v2", "Proposed")  # the namespace's row once proposed v2
    batch = await shadow.batch(head, edges)
    assert await _versions_pass(batch, behind=True) is None and batch.purge_waits == {KEY}
    assert noted == [("queue", ["v2"])] and shadow.redacted == []
    assert world.named("purge_versions") == [] and released == []

    # The strip emptied v2, whose memory versions the removal's row names.
    versions[1] = dataclasses.replace(
        versions[1], statement="", statement_hashes=frozenset(), memory_versions=()
    )
    prior = {"v2": SimpleNamespace(scrub=(2, 3))}
    _rederiving(monkeypatch, dataclasses.replace(q, prior=prior))
    assert await _versions_pass(await shadow.batch(head, edges)) == Verdict("none")
    if kept:
        assert shadow.redacted == [] and shadow.left() == [3, 4, 5, 9]
    else:
        assert shadow.redacted == [[4, 5, 9]] and shadow.left() == [3]
    assert batch.counts["other_name_refused"] == 0 and shadow.failures == []
    assert world.named("purge_versions") == [()] and released == [["v2"]]


# A row under the shadow's name stating v2's earlier text, which none of v2's statement
# forms equals now and the namespace's memory version 2, which the plan scrubs, held:
# live in a status the cascade does not judge (a review rejected it), or served beside
# the namespace's row with no one behind it.
EARLIER: dict[str, Any] = {
    "rejected": _row(SHADOW, status="rejected", memory_id=MID_APART, states="v2 earlier"),
    "served beside": _row(SHADOW, memory_id=MID_APART, states="v2 earlier"),
}


@pytest.mark.parametrize("case", sorted(EARLIER))
async def test_a_row_stating_a_text_the_plan_scrubs_is_taken_as_one_its_versions_state(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A privacy removal took m.md, the one source of v2, which the plan purges. The
    namespace's memory version 2, written with v2 before its text changed, holds a text
    none of v2's statement forms equals now; the plan scrubs it. A row under the shadow's
    name states that text. It is taken as a row stating v2 is: a row a review rejected is
    tombstoned with the cascade's retire trace, counted and audited as a retire of that
    row, and its versions stating the text are redacted in the same pass, none refused; a
    served row beside with no one behind it is tombstoned with the cascade's privacy trace
    and the key is purged under the shadow's name. Fails when a take is judged by the
    versions' statements alone, which leaves the live row stating the removed text and
    reaches a refusal no head written since the read caused."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    row = EARLIER[case]
    earlier = _text("v2 earlier")
    shadow = _Shadow(monkeypatch, row, {3: _text("v1"), 5: earlier, 9: earlier})
    shadow.namespace[2] = earlier
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) == Verdict("none") and batch.purge_waits == set()
    assert world.named("purge_versions") == [("v2",)]
    assert batch.counts["other_name_refused"] == 0 and shadow.failures == []
    if case == "rejected":
        assert shadow.tombstones == [(SHADOW, acts.cascade_trace("retention"))]
        assert shadow.redacted == [[5, 9, 10]] and shadow.left() == [3]
        assert world.other_purges == [] and batch.counts["retired"] == 1
        retired = [s for s in batch.subjects if s["action"] == "retired"]
        assert [(s["memory_id"], s["reason"]) for s in retired] == [
            (MID_APART, "source_removed:retention")
        ]
        # The subject naming the shadow's row, and the plan's, carry that row's label, so
        # only a reader of it is served them.
        by_action = {s["action"]: s for s in batch.subjects}
        for action in ("retired", "versions"):
            stored = audit_label.stored_subject("acme", NS, by_action[action])
            assert SHADOW in [e["namespace"] for e in stored.get(audit_label.FIELD, [])]
    else:
        assert shadow.tombstones == [(SHADOW, "decision_cascade:privacy:retention")]
        assert world.other_purges == [[MKEY]] and shadow.redacted == []
        assert batch.taken == {KEY}


async def test_a_served_row_beside_stating_a_kept_version_loses_the_purged_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A privacy removal took m.md, the one source of v2, which the plan purges. The
    shadow's row beside the namespace's, with no one behind it, states the kept v1: an
    earlier build revised it there from v2. The row stays served and is not purged, and
    the memory versions of its history stating v2 are redacted, so the history it serves
    holds v1's text and the person's edit alone. Fails when a row beside stating a kept
    version leaves v2's text in its history."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    row = _row(SHADOW, states="v1")
    history = {3: _text("v2", "Proposed"), 4: _text("v2"), 5: "sha-edit", 9: _text("v1")}
    shadow = _Shadow(monkeypatch, row, history)
    batch = await shadow.batch(head)
    assert batch.beside == {KEY: row}
    assert await _versions_pass(batch) == Verdict("none")
    assert shadow.tombstones == [] and world.other_purges == [] and batch.taken == set()
    assert shadow.redacted == [[3, 4]] and shadow.left() == [5, 9]
    assert {shadow.history[v][0] for v in shadow.left()} == {"sha-edit", _text("v1")}
    assert world.named("purge_versions") == [("v2",)]


async def test_a_cascade_tombstone_beside_owes_its_purge_whatever_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier pass tombstoned the row beside the namespace's under a privacy cause,
    and its purge there is owed. This pass's plan retires v2 with no privacy cause, so it
    takes no text there, and still purges the key under the shadow's name. Fails when
    only a plan that takes a text sends that purge, which leaves the tombstoned row's
    history there."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    owed = _row(SHADOW, tombstoned_at=T0, source_trace=acts.cascade_privacy_trace("retention"))
    batch = _batch(head, EDGES, gone={"m.md": "deleted"})
    batch.beside, batch.beside_authors = {KEY: owed}, {KEY: EXTRACTOR_WRITER}
    got = await acts.act_versions(batch, KEY, Verdict("retire", "deleted"), "", T0)
    assert got == Verdict("none") and world.other_purges == [[MKEY]]
    assert world.named("purge_versions") == [()]


# A row under the shadow's name that a redaction of v2's text there refuses as its live
# head: one a review rejected, live and stating v2, and a head written there since the
# read, beside the tombstone of a person's delete.
REFUSING: dict[str, Any] = {
    "rejected": _row(SHADOW, status="rejected"),
    "head written since the read": _row(SHADOW, tombstoned_at=T0, source_trace="memory.delete"),
}


@pytest.mark.parametrize("case", sorted(REFUSING))
async def test_a_live_head_under_the_other_name_never_holds_the_plan_for_good(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A privacy removal took m.md, the one source of v2, which the plan purges. A live
    row under the shadow's name in a status the cascade does not judge (a review rejected
    it) states v2: no one stands behind it, so it is tombstoned with the cascade's retire
    trace before the redaction, which would refuse its live head, and stays a row no
    verdict judges; the plan completes in the same pass. A head written there since the
    read, which the redaction refuses, ends the wait: the plan completes, the refusal
    counted, logged with the key and noted a failure of the pass. Fails when a refused
    head holds the key on every pass, which leaves the namespace's v2 unredacted as
    well."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    shadow = _Shadow(monkeypatch, REFUSING[case], {3: _text("v1"), 5: _text("v2"), 9: _text("v2")})
    if case != "rejected":
        shadow.live_head, shadow.history[10] = 10, [_text("v2"), False]
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) == Verdict("none") and batch.purge_waits == set()
    assert world.named("purge_versions") == [("v2",)]
    assert [uris for uris, _kw in world.named("drop_edges")] == [["m.md"]]
    if case == "rejected":
        assert shadow.tombstones == [(SHADOW, acts.cascade_trace("retention"))]
        assert shadow.redacted == [[5, 9, 10]] and shadow.left() == [3]
        assert batch.counts["other_name_refused"] == 0 and shadow.failures == []
        ident = ("acme", *MKEY)
        stored = await dc._where_stored([ident], {ident: head})
        assert stored.beside == {} and stored.unjudged == {ident: shadow.row}
    else:
        assert shadow.tombstones == [] and shadow.left() == [3, 10]
        assert batch.counts["other_name_refused"] == 1
        assert shadow.failures == ["redact_other_name:HEAD_REFUSED"]
        assert shadow.logged == [
            f"decision_cascade: 1 version(s) of {KEY} in acme/{NS} refused under the other name"
        ]


async def test_a_tombstone_not_yet_in_clickhouse_holds_the_plan_until_it_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a write returns once its commit is in, and the
    commit's publication may reach ClickHouse later. A live `rejected` row under the
    shadow's name states v2, which the plan purges: the cascade tombstones it with its
    retire trace, and the tombstone's version, which states v2 too, has not reached
    ClickHouse's history when the redaction runs, so the redaction cannot name it. The
    plan's purge and edges wait, on the next pass too, which reads the tombstone under the
    shadow's name and retires nothing again, while the publication is pending. Once it
    lands, the next pass redacts that version and completes the plan. Fails when the plan
    completes over a version it could not redact, which leaves v2's text in the shadow's
    history."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    row = _row(SHADOW, status="rejected", memory_id=MID_APART)
    shadow = _Shadow(monkeypatch, row, {3: _text("v1"), 5: _text("v2"), 9: _text("v2")})
    shadow.publishes = False
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) is None and batch.purge_waits == {KEY}
    assert shadow.tombstones == [(SHADOW, acts.cascade_trace("retention"))]
    assert shadow.redacted == [[5, 9, 10]] and shadow.left() == [3, 10]
    assert batch.counts["retired"] == 1 and batch.counts["other_name_refused"] == 0
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []

    # The publication is still pending: no read under ClickHouse finds the version.
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) is None and batch.purge_waits == {KEY}
    assert shadow.redacted == [[5, 9, 10], [10]] and shadow.left() == [3, 10]
    assert len(shadow.tombstones) == 1 and batch.counts["retired"] == 0
    assert world.named("purge_versions") == [] and world.named("drop_edges") == []

    shadow.unpublished.clear()  # the publication landed
    batch = await shadow.batch(head)
    assert await _versions_pass(batch) == Verdict("none") and batch.purge_waits == set()
    assert shadow.redacted == [[5, 9, 10], [10], [10]] and shadow.left() == [3]
    assert len(shadow.tombstones) == 1 and batch.counts["retired"] == 0
    assert world.named("purge_versions") == [("v2",)]


async def test_a_row_a_person_keeps_beside_loses_the_taken_text_from_its_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both names serve the decision, and a person pinned the shadow's row, which an
    earlier build revised there from v1 to v2. A privacy removal took a.md, the one source
    of v1, which the plan purges. The pinned row stays served and is not purged, and the
    memory version of its history stating v1 is redacted; its own version, which states
    the kept v2, is never asked for, so no redaction is refused. Fails when a row a person
    keeps there leaves v1's text in the history `memory.history` serves."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    row = _row(SHADOW, pinned=True, memory_id=MID_APART)
    shadow = _Shadow(monkeypatch, row, {3: _text("v1"), 9: _text("v2")})
    batch = await shadow.batch(head, gone=("a.md",))
    assert batch.beside == {KEY: row}
    assert await _versions_pass(batch) == Verdict("none") and batch.purge_waits == set()
    assert shadow.tombstones == [] and world.other_purges == [] and batch.taken == set()
    assert shadow.redacted == [[3]] and shadow.left() == [9]
    assert batch.counts["other_name_refused"] == 0
    assert world.named("purge_versions") == [("v1",)]


async def test_a_row_a_person_keeps_beside_keeps_its_own_text_in_either_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both names serve the decision, and a person pinned the shadow's row, which states
    v2, over a history there of v2 as proposed and as decided. A privacy removal took m.md,
    the one source of v2, which the plan purges. The person stands behind those words in
    either form: no version of the row's history is redacted, and its live version is never
    asked for. Fails when only the row's exact hash is kept, which redacts the proposed
    form, or none of its forms, which asks for the live version and is refused."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    row = _row(SHADOW, pinned=True, memory_id=MID_APART)
    history = {4: _text("v2", "Proposed"), 5: _text("v2"), 9: _text("v2")}
    shadow = _Shadow(monkeypatch, row, history)
    batch = await shadow.batch(head)
    assert batch.beside == {KEY: row}
    assert await _versions_pass(batch) == Verdict("none") and batch.purge_waits == set()
    assert shadow.tombstones == [] and world.other_purges == [] and batch.taken == set()
    assert shadow.redacted == [] and shadow.left() == [4, 5, 9]
    assert batch.counts["other_name_refused"] == 0 and shadow.failures == []
    assert world.named("purge_versions") == [("v2",)]


async def test_a_decision_kept_by_its_row_stored_apart_loses_the_taken_text_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision is stored in the derived shadow, where a person pinned its row after
    an earlier build revised it there from v1 to v2, and a privacy removal took a.md, the
    one source of v1. The pin keeps the key, and the plan's steps that leave the row
    redact the memory version of its history there stating v1 before v1's purge; the
    row's own version, stating the kept v2, is never asked for. While that redaction's
    mutation runs past its call, v1's purge waits and the key is left for the next pass
    as a purge wait. Fails when the keep leaves v1's text in the history the row's
    `memory.history` serves, or leaves the key as a plain one while that history waits."""
    head = _row(SHADOW, pinned=True)
    world = _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch)
    shadow = _Shadow(monkeypatch, head, {3: _text("v1"), 9: _text("v2")})
    row = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    assert world.named("settle_versions") == [(("v1",), "v2")]
    assert shadow.redacted == [[3]] and shadow.left() == [9]
    assert world.named("purge_versions") == [("v1",)] and res.left == 0
    assert batch.counts["other_name_refused"] == 0

    world = _World(monkeypatch, head, STATED)
    shadow = _Shadow(monkeypatch, head, {3: _text("v1"), 9: _text("v2")})
    shadow.lands = False
    batch = _batch(head, EDGES, gone={"a.md": "retention"})
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    assert shadow.redacted == [[3]] and shadow.left() == [3, 9]
    assert world.named("purge_versions") == [] and res.left == 1
    # A purge that waits, as a plan's does: the wait lowers `purge_waiting_since`.
    assert batch.purge_waits == {KEY} and res.purge_waiting_since is not None


# What the decision stated under the namespace's name, which only its purge deletes: its
# records, any status, each stating one version, and its memory versions there, the first
# holding v1's text from before its record's words changed.
RECORDS = [
    KeyRecord("r1", 1, json.dumps({"outcome": "v1"}), False),
    KeyRecord("r2", 2, json.dumps({"outcome": "v2"}), False),
]
NS_HISTORY = [Version(1, _text("v1 earlier")), Version(2, _text("v2"))]


def _deleting(
    monkeypatch: pytest.MonkeyPatch,
    shadows: list[_Shadow],
    *,
    held: list[KeyRecord] = RECORDS,
    history: list[Version] = NS_HISTORY,
) -> list[Any]:
    """A whole delete's reads and purge, after `_World`: the version reader answers
    nothing once the namespace's head is tombstoned, since the tombstone of the delete's
    first phase closes the active record it reads; the decision's records (`held`) and its
    memory versions under the namespace's name (`history`) stay until the purge. Answers
    each purge's keys and those of them whose row there stays."""
    purges: list[Any] = []

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        purges.append((list(keys), list(kw["kept_there"])))
        return len(keys)

    async def versions(org: str, ns: str, keys: Any, **kw: Any) -> Any:
        closed = any(n == NS for shadow in shadows for n, _trace in shadow.tombstones)
        return {} if closed else {MKEY: STATED}

    async def record_ids(org: str, ns: str, schema: str, key: str, writer: Any) -> list[str]:
        assert (ns, key, writer) == (NS, KEY, MKEY[1:4])
        return [r.record_id for r in held]

    async def key_records(org: str, ns: str, key: str, value: str, ids: Any) -> list[KeyRecord]:
        return [r for r in held if r.record_id in ids]

    async def writer_versions(org: str, ns: str, writers: Any, **kw: Any) -> Any:
        assert ns == NS
        return {w: list(history) for w in writers}

    monkeypatch.setattr(acts.decision_purge, "purge_decisions", purge_decisions)
    monkeypatch.setattr(acts.decision_versions_read, "versions", versions)
    monkeypatch.setattr(acts.records, "writer_record_ids", record_ids)
    monkeypatch.setattr(acts.records, "key_records", key_records)
    monkeypatch.setattr(acts.records, "writer_versions", writer_versions)
    return purges


def _kept_beside(monkeypatch: pytest.MonkeyPatch, history: dict[int, str]) -> _Shadow:
    """A pinned row under the shadow's name, stating v2, beside the namespace's, over
    `history` there; version 1 under the namespace's name holds v1's earlier text."""
    shadow = _Shadow(monkeypatch, _row(SHADOW, pinned=True, memory_id=MID_APART), history)
    shadow.namespace[1] = _text("v1 earlier")
    return shadow


async def test_a_delete_under_a_row_a_person_keeps_beside_takes_the_decision_s_texts_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both names serve the decision, and a person pinned the shadow's row, which an earlier
    build revised there from v1 to v2. A privacy removal took a.md and m.md, the sources of
    both versions, so no version stays and the decision is deleted whole: the namespace's
    head is tombstoned, which closes the decision's active record, and its name purged
    alone, under the pinned row; the purge writes only a restore to the key's `deleted`
    edges, and no one restored this row. Before that purge the row's history there loses
    v1's text as decided, as proposed and as it read before its record changed, read from
    the records and memory versions the purge deletes, and keeps v2's, its own, in either
    form; while that redaction's mutation runs past its call, the purge waits and the key
    stays marked, and the next pass, which finds those versions redacted, purges it. Fails
    when the texts are read from the active records, which the tombstone closed, and the
    delete leaves v1's text in the history the pinned row's `memory.history` serves."""
    head = _row(NS)
    world = _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch)
    shadows: list[_Shadow] = []
    purges = _deleting(monkeypatch, shadows)
    history = {
        2: _text("v1 earlier"),
        3: _text("v1"),
        4: _text("v1", "Proposed"),
        5: _text("v2", "Proposed"),
        9: _text("v2"),
    }
    candidate = dc.Candidate(memory_key=KEY, memory_id=MID, edges=(), fresh=False)
    for lands in (True, False):
        purges.clear()
        shadow = _kept_beside(monkeypatch, history)
        shadows[:] = [shadow]
        shadow.lands = lands
        batch = await shadow.batch(head, gone=("a.md", "m.md"))
        res = dc.SweepResult()
        await dc._decide_batch(batch, [candidate], {KEY: EXTRACTOR_WRITER}, set(), res)
        assert shadow.tombstones == [(NS, "decision_cascade:privacy:retention")]
        assert shadow.redacted == [[2, 3, 4]] and batch.counts["other_name_refused"] == 0
        assert world.named("purge_versions") == []
        if lands:
            assert shadow.left() == [5, 9] and purges == [([MKEY], [KEY])]
            (subject,) = batch.subjects
            assert subject["action"] == "deleted" and res.left == 0
            stored = audit_label.stored_subject("acme", NS, subject)
            assert SHADOW in [e["namespace"] for e in stored.get(audit_label.FIELD, [])]
    assert shadow.left() == [2, 3, 4, 5, 9] and purges == [] and batch.subjects == []
    assert batch.counts["purge_pending"] == 1 and res.left == 1

    for v in (2, 3, 4):
        shadow.history[v][1] = True  # the mutation finished
    assert await acts.act_deletes(batch, [(KEY, WHOLE)], T0) == []
    assert shadow.redacted == [[2, 3, 4]] and purges == [([MKEY], [KEY])]


async def test_a_delete_after_a_strip_keeps_the_words_of_a_row_a_person_keeps_beside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A privacy removal's earlier pass stripped v2 for its remaining sources, so v2's
    record states nothing, while the namespace's memory versions hold v2's text as
    proposed and as decided. The decision is now deleted whole under the row a person
    pinned in the shadow beside the namespace's, which states v2 as decided over a history
    of v1 and of v2 in both forms: that history loses v1's text and keeps v2's in either
    form, and the purge takes the namespace's name alone. Fails when the row's other form
    is read from a record that states it, which the strip emptied, and the proposed form
    of the words the person keeps is redacted, or when the stripped record's empty
    statement counts as one the decision stated."""
    head = _row(NS)
    _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch)
    stripped = KeyRecord("r2", 2, json.dumps({"outcome": "", "category": "tooling"}), False)
    ns_history = [Version(1, _text("v1")), Version(2, _text("v2", "Proposed"))]
    ns_history.append(Version(3, _text("v2")))
    shadow = _kept_beside(monkeypatch, {3: _text("v1"), 5: _text("v2", "Proposed"), 9: _text("v2")})
    shadow.namespace.update({1: _text("v1"), 2: _text("v2", "Proposed"), 3: _text("v2")})
    purges = _deleting(monkeypatch, [shadow], held=[RECORDS[0], stripped], history=ns_history)
    stated = await dc.decision_purge.stated_by_key("acme", MKEY)
    assert stated.statements == [frozenset({_text("v1"), _text("v1", "Proposed")})]
    batch = await shadow.batch(head, gone=("a.md", "m.md"))
    assert await acts.act_deletes(batch, [(KEY, WHOLE)], T0) == []
    assert shadow.redacted == [[3]] and shadow.left() == [5, 9]
    assert purges == [([MKEY], [KEY])] and batch.counts["other_name_refused"] == 0


async def test_a_delete_whose_redaction_there_meets_a_live_head_purges_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole delete under the row a person pinned in the shadow beside the namespace's,
    and a row written there since the read states v1, the text the delete takes: its
    redaction is refused as the row's live head. That ends the wait, as in a plan's
    redaction: the refusal is counted, logged and noted a failure of the pass, and the
    purge of the namespace's name runs. Fails when a refused live head holds the purge for
    good, or lets it run unrecorded."""
    head = _row(NS)
    _World(monkeypatch, head, STATED)
    await _open_gates(monkeypatch)
    shadow = _kept_beside(monkeypatch, {3: _text("v1"), 9: _text("v2"), 10: _text("v1")})
    shadow.live_head = 10  # written there since the batch read the row
    purges = _deleting(monkeypatch, [shadow])
    batch = await shadow.batch(head, gone=("a.md", "m.md"))
    assert await acts.act_deletes(batch, [(KEY, WHOLE)], T0) == []
    assert shadow.redacted == [[3, 10]] and shadow.left() == [9, 10]
    assert purges == [([MKEY], [KEY])] and batch.counts["other_name_refused"] == 1
    assert shadow.failures == ["redact_other_name:HEAD_REFUSED"] and len(shadow.logged) == 1


@pytest.mark.parametrize("failing", ["read", "redaction"])
async def test_a_delete_under_a_row_a_person_keeps_beside_waits_while_its_redaction_fails(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A whole delete under a pinned row beside the head, whose history there states v1,
    and the read of what the decision stated, or the redaction there, fails. The key is
    not purged and stays pending with its mark, and the failure is logged and noted, so a
    later pass redacts and purges it. Fails when a failure lets the namespace's purge run,
    which writes every edge of the key `deleted` and leaves v1's text in that row's
    history for good."""
    head = _row(NS)
    _World(monkeypatch, head, STATED)
    shadow = _kept_beside(monkeypatch, {3: _text("v1"), 9: _text("v2")})
    purges = _deleting(monkeypatch, [shadow])
    error = RuntimeError(f"the {failing} failed")
    if failing == "read":

        async def broken(*_a: Any, **_kw: Any) -> list[str]:
            raise error

        monkeypatch.setattr(acts.records, "writer_record_ids", broken)
    else:
        shadow.failing = error
    batch = await shadow.batch(head, gone=("a.md", "m.md"))
    assert await acts.act_deletes(batch, [(KEY, WHOLE)], T0) == [KEY]
    assert purges == [] and batch.subjects == [] and shadow.left() == [3, 9]
    assert shadow.failures == [f"redact_other_name:the {failing} failed"]
    assert shadow.logged == [
        f"decision_cascade: redaction of {KEY} under the other name failed: the {failing} failed"
    ]

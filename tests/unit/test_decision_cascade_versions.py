"""The decision cascade judging a served decision version by version
(`server.memory.app.decision_cascade_acts.by_version`, `act_versions`), over fakes of the
lease, the version reader, the review records, the purge and the edge store: which keys
are judged so, a removal that leaves a version applies the plan under the decision's lease
with its edges written last and the links sent with `erase`, one that leaves none, or
whose version left the row cannot state, hands the whole key to the delete, a lock read
before any write holds the row, a version a standing review names stays, the purge waits
while the mutation tables are behind while the row still moves off what goes, the writes
run past the protection rule, a busy lease or a head moved since the read leaves the key,
an edge the whole decision's release turns live unmarks its versions under the lease, and
before the version gate the whole decision is judged as before."""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import OverloadedError
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.domain import protection
from server.memory.domain.decision_people import People
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER, LineageEdge, Verdict
from server.memory.domain.redaction_lineage import Version
from server.memory.domain.review_state import ReviewRecord
from server.memory.store.decision_reviews import RecordsRead
from server.memory.store.records import KindRecord

pytestmark = pytest.mark.asyncio

NS = "eng"
KEY = "decision:k1"
MKEY = (NS, EXTRACTOR_AGENT, "-", "-", KEY)
MID = "00000000-0000-0000-0000-0000000000b2"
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


def _record(rid: str, hours: int, status: str) -> KindRecord:
    at = T0 + timedelta(hours=hours)
    return KindRecord(
        KEY, EXTRACTOR_WRITER, rid, json.dumps({"outcome": rid}), at, status, at, None, 5
    )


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
        self.head = head
        self.busy = False
        self.stored = list(EDGES)
        self.reviews: list[ReviewRecord] = []
        # What the purge raises: a refusal of the row's move to the version left.
        self.refusal: HTTPException | None = None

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

        async def held(org: str, ns: str, key: str) -> list[KindRecord]:
            return [_record(v.version_id, 1, v.status) for v in versions if not v.proposal]

        async def records_of(org: str, pairs: Any, **kw: Any) -> RecordsRead:
            return RecordsRead({MID: list(self.reviews)}, frozenset())

        async def writer_versions(org: str, ns: str, writers: Any, **kw: Any) -> Any:
            return {w: [Version(1, "sha-v1"), Version(2, "sha-v2")] for w in writers}

        async def settle_versions(org: str, key: Any, plan: Any) -> str:
            self.calls.append(("settle_versions", (plan.purged, plan.current)))
            self.calls.append(("exempt", protection.exempt_now()))
            if self.refusal is not None:
                raise self.refusal
            return str(plan.current)

        async def purge_versions(org: str, key: Any, plan: Any) -> None:
            self.calls.append(("purge_versions", plan.purged))

        async def unmark(org: str, ns: str, key: str, edges: Any) -> bool:
            self.calls.append(("unmark", [e.source_uri for e in edges]))
            return True

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            self.calls.append(("set_edge_state", [e.source_uri for e in edges]))
            self.calls.append(("edge_write", ([e.source_uri for e in edges], kw)))
            return len(edges)

        async def drop_edges(org: str, edges: Any, **kw: Any) -> None:
            self.calls.append(("drop_edges", ([e.source_uri for e in edges], kw)))

        async def assert_set(org: str, ns: str, key: str, *, erase: bool) -> None:
            self.calls.append(("links", erase))

        monkeypatch.setattr(acts, "review_lease", lease)
        monkeypatch.setattr(acts, "memory_rows_by_identity_keys", heads)
        monkeypatch.setattr(acts.decision_current, "key_edges", key_edges)
        monkeypatch.setattr(acts.decision_current, "held_versions", held)
        monkeypatch.setattr(acts.decision_versions_read, "versions", read)
        monkeypatch.setattr(acts.decision_reviews, "records_of", records_of)
        monkeypatch.setattr(acts.records, "writer_versions", writer_versions)
        monkeypatch.setattr(acts.decision_current, "unmark_source_gone", unmark)
        monkeypatch.setattr(acts.decision_purge, "settle_versions", settle_versions)
        monkeypatch.setattr(acts.decision_purge, "purge_versions", purge_versions)
        monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
        monkeypatch.setattr(acts.store, "drop_edges", drop_edges)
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
    verdict = await acts.act_versions(batch, KEY, Verdict("delete", "retention"), "", T0)
    assert verdict == Verdict("none")
    assert [call for call, _ in world.calls] == [
        "lease",
        "settle_versions",
        "exempt",
        "purge_versions",
        "drop_edges",
        "links",
    ]
    assert world.named("lease") == [0]
    assert world.named("settle_versions") == [(("v2",), "v1")]
    assert world.named("purge_versions") == [("v2",)]
    ((dropped, kw),) = world.named("drop_edges")
    assert dropped == ["m.md"] and kw == {"wait": True, "removed": True}
    assert world.named("links") == [True]
    assert batch.counts == Counter(versions_purged=1)
    (subject,) = batch.subjects
    assert (subject["action"], subject["cause"], subject["versions_purged"]) == (
        "versions",
        "retention",
        1,
    )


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
    assert [call for call, _ in world.calls] == ["lease"]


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


async def test_a_lock_read_before_any_write_holds_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan whose row would move off a version a `read_only` lock holds
    settles the records before the row's move is refused, leaving the records and the row
    stating different versions for as long as the lock holds: a privacy removal goes to
    the whole delete, another waits, and a `no_delete` lock lets the row move."""
    until = datetime(2099, 1, 1)
    for mode, cause, left in (
        ("read_only", "retention", Verdict("delete", "retention")),
        ("read_only", "deleted", None),
        ("no_delete", "retention", Verdict("none")),
    ):
        head = _head(lock_mode=mode, lock_until=until)
        world = _World(monkeypatch, head, VERSIONS)
        batch = _batch(head, EDGES, gone={"m.md": cause})
        assert await acts.act_versions(batch, KEY, Verdict("delete", cause), "", T0) == left
        assert len(world.named("settle_versions")) == (left == Verdict("none"))


@pytest.mark.parametrize(
    ("code", "status", "cause", "left"),
    [
        ("BLACKLISTED", 422, "retention", Verdict("delete", "retention")),
        ("BLACKLISTED", 422, "deleted", Verdict("retire", "deleted")),
        ("LOCKED", 423, "retention", Verdict("delete", "retention")),
        ("LOCKED", 423, "deleted", None),
        ("PINNED_CONFLICT", 409, "retention", None),
    ],
)
async def test_a_row_that_cannot_state_the_version_left_goes_whole(
    monkeypatch: pytest.MonkeyPatch, code: str, status: int, cause: str, left: Verdict | None
) -> None:
    """Fails when the move of the row to the version left, refused because the blacklist
    refuses its text or a lock its change, leaves the key for a next pass that meets the
    same refusal: the decision goes whole, but a lock holds it against a removal with no
    privacy cause; another refusal leaves the key."""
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
    assert world.named("lease") == [] and world.named("settle_versions") == []
    assert world.named("purge_versions") == []

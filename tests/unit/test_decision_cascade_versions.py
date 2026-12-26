"""The decision cascade judging a served decision version by version
(`server.memory.app.decision_cascade_acts.by_version`, `act_versions`), over fakes of the
lease, the version reader, the purge and the edge store: which keys are judged so, a
removal that leaves a version applies the plan under the decision's lease with its edges
written last and the links sent with `erase`, one that leaves none hands the whole key to
the delete, and a busy lease or a head moved since the read leaves the key."""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.memory.app import decision_cascade_acts as acts
from server.memory.domain.decision_people import People
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER, LineageEdge, Verdict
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


def _version(rid: str, hours: int, status: str) -> VersionRead:
    at = T0 + timedelta(hours=hours)
    return VersionRead(rid, at, at, status, status == "active", {}, People(), (), ())


def _record(rid: str, hours: int, status: str) -> KindRecord:
    at = T0 + timedelta(hours=hours)
    return KindRecord(
        KEY, EXTRACTOR_WRITER, rid, json.dumps({"outcome": rid}), at, status, at, None, 5
    )


# v1 stated in a.md, the current v2 changed in m.md alone.
EDGES = [_edge("a.md", "states", ("v1",)), _edge("m.md", "changes", ("v2",))]
VERSIONS = [_version("v1", 1, "superseded"), _version("v2", 2, "active")]


class _World:
    """The lease, the reads and every write `act_versions` makes, recorded in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, head: Any, versions: list[Any]) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.head = head
        self.busy = False
        self.stored = list(EDGES)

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

        async def purge_versions(org: str, key: Any, plan: Any) -> str:
            self.calls.append(("purge_versions", (plan.purged, plan.current)))
            return str(plan.current)

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            self.calls.append(("set_edge_state", [e.source_uri for e in edges]))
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
    assert [call for call, _ in world.calls] == ["lease", "purge_versions", "drop_edges", "links"]
    assert world.named("lease") == [0]
    assert world.named("purge_versions") == [(("v2",), "v1")]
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
    assert world.named("purge_versions") == [((), "v2")]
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
    assert world.named("purge_versions") == [] and batch.subjects == []

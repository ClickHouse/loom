"""The placement of a mined decision among the extractor's decisions of its scope
(`server.memory.app.decision_lineage_write`), over in-memory planes: what is a target,
when the model is asked, and what a restatement, a change and a proposal write, each on
the target read again under its lease."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_lineage
from server.memory.app import decision_lineage_write as placing
from server.memory.app import decisions as svc
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_scope import scope_of
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.store import WriterRecord
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord

T0 = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
PASSAGE = "We will spill the hash table to disk once it passes the memory limit."
ME = (EXTRACTOR_AGENT, "-", "-")


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _inp(outcome: str = "Spill the hash table to disk") -> DecisionRecordInput:
    return DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome=outcome,
        reasoning="It runs out of memory",
    )


def _quotes(said: float = 5) -> tuple[Quote, ...]:
    return (Quote(PASSAGE, 1, "Ana", None, None, _at(said), ""),)


class _Planes:
    """The extractor's decisions, their edges and proposals, and what the placement wrote."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.ready = True
        # key -> (writer identity, record, said hours, record id, row)
        self.decisions: dict[str, dict[str, Any]] = {}
        self.hits: list[tuple[str, float]] = []
        self.replies: list[str | None] = []
        self.calls: list[str] = []
        self.edges: dict[str, list[LineageEdge]] = {}
        self.mined: list[LineageEdge] = []
        self.folded: list[LineageEdge] = []
        self.pinned: list[tuple[list[LineageEdge], str]] = []
        self.pending: dict[str, list[Proposal]] = {}
        self.inserted: list[Proposal] = []
        self.states: list[tuple[str, str]] = []
        self.writes: list[tuple[str, bool, datetime]] = []
        self.write_errors: list[Exception] = []
        self.leases: list[str] = []
        self.searches = 0
        # Keys whose row is gone by the time the lease is held.
        self.gone_under_lease: set[str] = set()
        self._patch(mp)

    def add(self, key: str, *, said: float = 1, identity: tuple[str, str, str] = ME, **row: Any):
        record = {
            "category": "design:joins",
            "scenario": "Hash join memory",
            "outcome": "Spill the hash table to disk",
            "reasoning": "It runs out of memory",
        } | row.pop("record", {})
        self.decisions[key] = dict(
            identity=identity,
            record=record,
            said=said,
            rid=f"rid-{key}",
            row=SimpleNamespace(
                org="o",
                namespace="ns",
                agent=identity[0],
                user_id=identity[1],
                session_id=identity[2],
                memory_key=key,
                memory_id=f"id-{key}",
                pinned=row.pop("pinned", False),
                tags=["decision"],
                files=[],
                verified_by="",
                verified_sha256="",
                content_sha256="sha-1",
                value="Decided spill.",
                version=7,
                source_resource_id="knowledge:docs/other.md#",
                status="active",
                memory_type="decision",
                **row,
            ),
        )
        self.hits.append((key, 0.9))

    def _patch(self, mp: pytest.MonkeyPatch) -> None:
        from server.memory.app import decision, decision_gates, decision_review, search
        from server.memory.store import decision_proposals, decision_sources

        planes = self

        async def ready() -> bool:
            return planes.ready

        async def memory_search(inp: Any) -> Any:
            planes.searches += 1
            return SimpleNamespace(
                results=[SimpleNamespace(memory_key=k, similarity=s) for k, s in planes.hits]
            )

        def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
            return [
                DecisionRecord(
                    k,
                    json.dumps(d["record"]),
                    _at(d["said"]),
                    False,
                    d["rid"],
                    d["identity"],
                    _at(d["said"]),
                )
                for k in keys
                if (d := planes.decisions.get(k)) is not None
            ]

        async def active_records(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            return active(org, ns, keys)

        async def rows(idents: list[tuple[str, ...]], **kw: Any) -> dict[Any, Any]:
            return {
                i: planes.decisions[i[5]]["row"]
                for i in idents
                if i[5] in planes.decisions and planes.decisions[i[5]]["identity"] == i[2:5]
            }

        async def writer(org: str, ns: str, key: str, **kw: Any) -> WriterRecord | None:
            d = planes.decisions.get(key)
            if d is None or key in planes.gone_under_lease:
                return None
            return WriterRecord(*d["identity"], json.dumps(d["record"]), _at(d["said"]))

        async def get_by_key(ident: Any, key: str, **kw: Any) -> Any:
            d = planes.decisions.get(key)
            return None if d is None else d["row"]

        async def edges_of(org: str, keys: list[Any], **kw: Any) -> dict[Any, Any]:
            return {k: list(planes.edges.get(k[4], [])) for k in keys}

        async def authors(org: str, ns: str, pairs: list[tuple[str, str]], **kw: Any) -> Any:
            return {k: "" for k, _sha in pairs}

        async def pin(org: str, edges: list[LineageEdge], rid: str, **kw: Any) -> int:
            planes.pinned.append((list(edges), rid))
            return len(edges)

        async def fold(org: str, edges: list[LineageEdge], **kw: Any) -> list[LineageEdge]:
            planes.folded += edges
            return list(edges)

        async def mined(org: str, pairs: list[tuple[Any, LineageEdge]]) -> list[LineageEdge]:
            for _row, edge in pairs:
                planes.mined.append(edge)
                planes.edges.setdefault(edge.key[4], []).append(replace(edge, version=1))
            return []

        async def pending_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            return {k: list(planes.pending.get(k, [])) for k in keys}

        async def insert(org: str, p: Proposal, **kw: Any) -> None:
            planes.inserted.append(p)
            if p.state == "pending":
                planes.pending.setdefault(p.key[4], []).append(p)

        async def set_state(org: str, p: Proposal, state: str, **kw: Any) -> bool:
            planes.states.append((p.proposal_id, state))
            planes.pending[p.key[4]] = [
                q for q in planes.pending.get(p.key[4], []) if q.proposal_id != p.proposal_id
            ]
            return True

        async def write_version(row: Any, w: Any, inp: Any, people: Any, **kw: Any) -> str:
            planes.writes.append((row.memory_key, kw["history"], kw["said_at"]))
            if planes.write_errors:
                raise planes.write_errors.pop(0)
            return f"new-{len(planes.writes)}"

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> Any:
            planes.leases.append(memory_id)
            yield

        mp.setattr(decision_gates, "versions_ready", ready)
        mp.setattr(search, "handle_memory_search", memory_search)
        mp.setattr(placing, "active_decision_records", active_records)
        mp.setattr(placing, "memory_rows_by_identity_keys", rows)
        mp.setattr(placing, "live_writer_record", writer)
        mp.setattr(placing, "get_by_key", get_by_key)
        mp.setattr(decision_sources, "edges_of_decisions", edges_of)
        mp.setattr(decision_sources, "content_authors", authors)
        mp.setattr(decision_sources, "pin_edges", pin)
        mp.setattr(decision_sources, "fold_edges", fold)
        mp.setattr(decision_lineage, "record_mined", mined)
        mp.setattr(decision_proposals, "pending_of", pending_of)
        mp.setattr(decision_proposals, "insert", insert)
        mp.setattr(decision_proposals, "set_state", set_state)
        mp.setattr(decision, "write_version", write_version)
        mp.setattr(decision_review, "review_lease", lease)

    def ctx(self, *, cited: tuple[str, ...] = (), texts: tuple[str, ...] = (PASSAGE,)):
        planes = self

        async def classify(system: str, user: str) -> str | None:
            assert system == dx.LINEAGE_SYSTEM
            planes.calls.append(user)
            if planes.replies:
                return planes.replies.pop(0)
            found = json.loads(user)["recorded"]
            return json.dumps(
                {"verdicts": [{"id": f["id"], "verdict": "same", "quotes": [PASSAGE]} for f in found]}
            )

        return placing.PlaceContext(
            org="o",
            scope=scope_of("ns"),
            doc_namespace="docs",
            source_uri="thread.md",
            section="",
            doc_revision=3,
            doc_metadata={"source_kind": "slack", "source_item_type": "slack_thread"},
            doc_user_id="u1",
            item_time=_at(5),
            texts=texts,
            cited=frozenset(cited),
            classify=classify,
            widened=True,
        )


def _verdict(key: str, verdict: str, quotes: list[str] | None = None) -> str:
    return json.dumps(
        {"verdicts": [{"id": key, "verdict": verdict, "quotes": quotes or [PASSAGE]}]}
    )


@pytest.fixture
def planes(monkeypatch: pytest.MonkeyPatch) -> _Planes:
    return _Planes(monkeypatch)


def _key() -> str:
    return svc.decision_key("design:joins", "Hash join memory")


async def test_a_restatement_adds_an_edge_on_the_current_version(planes: _Planes) -> None:
    planes.add("decision:other")
    placed = await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    (edge,) = planes.mined
    assert (edge.stance, edge.record_ids, edge.source_uri) == ("restates", ("rid-decision:other",), "thread.md")
    assert edge.said_at == _at(5) and edge.speaker == "Ana" and edge.doc_user_id == "u1"
    assert {q.record_id for q in edge.quotes} == {"rid-decision:other"}
    assert planes.leases == ["id-decision:other"] and len(planes.calls) == 1


async def test_with_the_gate_off_every_candidate_is_new_and_nothing_is_read(planes: _Planes) -> None:
    planes.ready = False
    planes.add("decision:other")
    assert await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None) == placing.Placed("new")
    assert planes.searches == 0 and planes.calls == []


async def test_an_unverified_same_reads_different(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [_verdict("decision:other", "same", ["words the thread never said"])]
    assert await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None) == placing.Placed("new")
    assert planes.mined == [] and planes.leases == []


async def test_a_decision_this_document_holds_an_edge_on_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:other")
    ctx = planes.ctx(cited=("decision:other",))
    assert await placing.place_candidate(ctx, _inp(), _quotes(), None) == placing.Placed("new")
    assert planes.calls == [] and planes.mined == []


async def test_another_writers_decision_is_no_target_and_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:theirs", identity=("claude-code", "-", "-"))
    assert await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None) == placing.Placed("new")
    assert planes.calls == []


async def test_another_scope_is_no_target(planes: _Planes) -> None:
    planes.add("decision:listed", record={"scope": "list-1"})
    assert await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None) == placing.Placed("new")
    assert planes.calls == []


async def test_a_target_gone_since_the_search_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.gone_under_lease.add("decision:other")
    placed = await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other")
    assert planes.mined == []


async def test_a_lost_call_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [None]
    placed = await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None)
    assert placed.kind == "deferred" and planes.leases == []


async def test_a_later_change_is_the_current_version_and_pins_the_old_edges(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    planes.edges["decision:other"] = [_author_edge()]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await placing.place_candidate(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("current", "decision:other")
    assert planes.writes == [("decision:other", False, _at(5))]
    ((pinned, rid),) = planes.pinned
    assert rid == "rid-decision:other" and pinned[0].source_uri == "a.md"
    edge = planes.mined[-1]
    assert (edge.stance, edge.record_ids) == ("changes", ("new-1",))


async def test_an_earlier_change_goes_to_history_and_pins_nothing(planes: _Planes) -> None:
    planes.add("decision:other", said=8)
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await placing.place_candidate(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("history", "decision:other")
    assert planes.writes == [("decision:other", True, _at(5))] and planes.pinned == []


async def test_a_moved_decision_is_placed_again_once_then_deferred(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    conflict = HTTPException(status_code=409, detail={"code": "PRECONDITION_FAILED"})
    planes.write_errors = [conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await placing.place_candidate(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed.kind == "current" and len(planes.writes) == 2
    planes.writes.clear()
    planes.write_errors = [conflict, conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await placing.place_candidate(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other") and len(planes.writes) == 2


@pytest.mark.parametrize("order", ["newest_first", "oldest_first"])
async def test_proposals_on_a_frozen_decision_keep_the_latest_said_pending(
    planes: _Planes, order: str
) -> None:
    planes.add("decision:other", said=1, pinned=True)
    saids = [9, 6] if order == "newest_first" else [6, 9]
    for said in saids:
        planes.replies = [_verdict("decision:other", "changes")]
        placed = await placing.place_candidate(
            planes.ctx(), _inp(f"Spill at {said}"), _quotes(said), None
        )
        assert placed == placing.Placed("proposal", "decision:other")
    assert planes.writes == []
    (pending,) = planes.pending["decision:other"]
    assert pending.said_at == _at(9) and pending.base_record_id == "rid-decision:other"
    others = [p for p in planes.inserted if p.proposal_id != pending.proposal_id]
    superseded = {pid for pid, state in planes.states if state == "superseded"}
    assert all(p.state == "superseded" or p.proposal_id in superseded for p in others)
    assert {e.record_ids[0] for e in planes.mined} == {p.proposal_id for p in planes.inserted}


async def test_past_the_cap_the_new_source_folds_the_earliest_restatement(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_decision_lineage_max_sources", 2)
    planes.add("decision:other")
    planes.edges["decision:other"] = [
        _author_edge(),
        replace(_author_edge("b.md", 2), stance="restates", record_ids=("rid-decision:other",)),
    ]
    await placing.place_candidate(planes.ctx(), _inp(), _quotes(5), None)
    assert [e.source_uri for e in planes.folded] == ["b.md"]


def _author_edge(uri: str = "a.md", said: float = 1) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=("ns", *ME, "decision:other"),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="id-decision:other",
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        version=4,
        said_at=_at(said),
        stance="states",
    )


async def test_the_candidates_own_key_is_a_target_the_search_did_not_return(
    planes: _Planes,
) -> None:
    planes.add(_key())
    planes.hits.clear()
    placed = await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", _key())
    assert json.loads(planes.calls[0])["recorded"][0]["id"] == _key()

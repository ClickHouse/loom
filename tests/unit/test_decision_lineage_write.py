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

from server.core import audit_label, label_scope
from server.core.errors import OverloadedError
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_lineage
from server.memory.app import decision_lineage_write as placing
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_scope import decision_key, scope_of
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.store import WriterRecord
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord
from tests.unit._audit_served import served_with_and_without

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
        # key -> (writer identity, record, said hours, record id, row)
        self.decisions: dict[str, dict[str, Any]] = {}
        # (key, similarity[, writer identity]) of each search hit, the key's writer's when
        # none is given; and the `agent` each search was made for.
        self.hits: list[tuple[Any, ...]] = []
        self.search_agents: list[str] = []
        self.replies: list[str | None] = []
        self.calls: list[str] = []
        self.edges: dict[str, list[LineageEdge]] = {}
        self.mined: list[LineageEdge] = []
        self.forms: list[str] = []  # each edge write's rewrite form
        # (key, record id, said time) of each said time given a version that stored none.
        self.stamped: list[tuple[str, str, datetime]] = []
        # The decision's row each said time's audit row takes its label from.
        self.stamped_rows: list[Any] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.folded: list[LineageEdge] = []
        self.pinned: list[tuple[list[LineageEdge], str]] = []
        self.pending: dict[str, list[Proposal]] = {}
        self.inserted: list[Proposal] = []
        self.states: list[tuple[str, str]] = []
        self.writes: list[tuple[str, bool, datetime]] = []
        self.write_errors: list[Exception] = []
        self.leases: list[str] = []
        self.searches = 0
        # How many proposal state rewrites to come miss: another writer moved the
        # proposal since its read, so it stays pending, one version on.
        self.state_misses = 0
        # Keys whose row is gone by the time the lease is held.
        self.gone_under_lease: set[str] = set()
        # Keys whose active record another writer replaced once the lease is held.
        self.rewritten_under_lease: set[str] = set()
        # Keys whose row a person marked wrong once the lease is held.
        self.rejected_under_lease: set[str] = set()
        # Words the blacklist refuses in a record's fields.
        self.blacklisted: set[str] = set()
        # Whether the lease is busy: taking it answers 503 OVERLOADED.
        self.lease_busy = False
        # Whether this document's stored edge moves before its rewrite lands.
        self.edge_moved = False
        # The section each placement call was made for.
        self.sections: list[str] = []
        # The namespaces of the sources of each label derived; the namespaces whose
        # readers are not all readers of the decisions' (a derived label names them);
        # the removal each namespace every reader of theirs reads passes on; the rule a
        # removal's holder takes now; what a derivation raises, and the namespaces whose
        # label state cannot be read; and whether every build keeps removals on a record.
        self.derived: list[tuple[str, ...]] = []
        self.apart: set[str] = set()
        self.passes: dict[str, str] = {}
        self.rules: dict[str, str] = {}
        self.derive_error: Exception | None = None
        self.unread: set[str] = set()
        self.removals_ready = True
        # Keys whose remaining sources are stating a version again after a privacy removal.
        self.rederiving: set[str] = set()
        self._patch(mp)

    def add(
        self,
        key: str,
        *,
        said: float | None = 1,
        ingested: float | None = None,
        identity: tuple[str, str, str] = ME,
        **row: Any,
    ):
        """A decision whose active record was said `said` hours in (None: it stores no said
        time) and written `ingested` hours in (its said time when None)."""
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
            ingested=said if ingested is None else ingested,
            rid=f"rid-{key}",
            row=SimpleNamespace(
                org="o",
                namespace=row.pop("namespace", "ns"),
                agent=identity[0],
                user_id=identity[1],
                session_id=identity[2],
                memory_key=key,
                memory_id=f"id-{key}",
                pinned=row.pop("pinned", False),
                status=row.pop("status", "active"),
                tombstoned_at=row.pop("tombstoned_at", None),
                reach_removed=row.pop("reach_removed", []),
                tags=["decision"],
                files=[],
                verified_by="",
                verified_sha256="",
                content_sha256="sha-1",
                value="Decided spill.",
                version=7,
                source_resource_id="knowledge:docs/other.md#",
                memory_type="decision",
                **row,
            ),
        )
        self.hits.append((key, 0.9))

    def _patch(self, mp: pytest.MonkeyPatch) -> None:
        from server.memory.app import (
            blacklist_guard,
            decision,
            decision_current,
            decision_gates,
            decision_review,
            labels,
            search,
        )
        from server.memory.store import decision_proposals, decision_rederivations, decision_sources
        from server.observability import audit

        planes = self

        async def memory_search(inp: Any) -> Any:
            planes.searches += 1
            planes.search_agents.append(inp.agent)
            results = []
            for key, similarity, *writer in planes.hits:
                d = planes.decisions.get(key)
                identity = writer[0] if writer else d["identity"] if d else ME
                if inp.agent in ("*", identity[0]):
                    hit = SimpleNamespace(memory_key=key, similarity=similarity)
                    hit._row_identity = identity  # the writer as the search's leg reads it
                    results.append(hit)
            return SimpleNamespace(results=results[: inp.top_k])

        def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
            return [
                DecisionRecord(
                    k,
                    json.dumps(d["record"]),
                    _at(d["ingested"]),
                    False,
                    d["rid"],
                    d["identity"],
                    None if d["said"] is None else _at(d["said"]),
                )
                for k in keys
                if (d := planes.decisions.get(k)) is not None
            ]

        async def active_records(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            if planes.leases:
                for k in planes.rewritten_under_lease & set(keys):
                    planes.decisions[k]["rid"] = f"rid-{k}-rewritten"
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
            return WriterRecord(
                *d["identity"], json.dumps(d["record"]), _at(d["ingested"]), "derived", d["rid"], 1
            )

        async def get_by_key(ident: Any, key: str, **kw: Any) -> Any:
            d = planes.decisions.get(key)
            if d is None:
                return None
            if planes.leases and key in planes.rejected_under_lease:
                return SimpleNamespace(**{**vars(d["row"]), "status": "rejected"})
            return d["row"]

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

        async def mined(
            org: str, pairs: list[tuple[Any, LineageEdge]], *, form: str = "plain"
        ) -> list[LineageEdge]:
            planes.forms.append(form)
            if planes.edge_moved:
                return [edge for _row, edge in pairs]
            for row, edge in pairs:
                planes.mined.append(edge)
                # As the store: the edge at the document's address is replaced where
                # `edge_wanted` replaces it, and else stays with nothing answered.
                stored = planes.edges.setdefault(edge.key[4], [])
                at = decision_lineage.stored_at(stored, edge.address)
                restored = decision_lineage.restore_marked_by(row, stored)
                if at is not None and not decision_lineage.edge_wanted(
                    at, row, edge, restored=restored, placed=form == "placed"
                ):
                    continue
                stored[:] = [e for e in stored if e is not at] + [replace(edge, version=1)]
            return []

        async def pending_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            return {k: list(planes.pending.get(k, [])) for k in keys}

        async def insert(org: str, p: Proposal, **kw: Any) -> None:
            planes.inserted.append(p)
            if p.state == "pending":
                planes.pending.setdefault(p.key[4], []).append(p)

        async def set_state(org: str, p: Proposal, state: str, **kw: Any) -> bool:
            planes.states.append((p.proposal_id, state))
            pending = planes.pending.get(p.key[4], [])
            if planes.state_misses:
                planes.state_misses -= 1
                planes.pending[p.key[4]] = [
                    replace(q, version=q.version + 1) if q.proposal_id == p.proposal_id else q
                    for q in pending
                ]
                return False
            planes.pending[p.key[4]] = [q for q in pending if q.proposal_id != p.proposal_id]
            return True

        async def write_version(row: Any, w: Any, inp: Any, people: Any, **kw: Any) -> str:
            planes.writes.append((row.memory_key, kw["history"], kw["said_at"]))
            if planes.write_errors:
                raise planes.write_errors.pop(0)
            return f"new-{len(planes.writes)}"

        async def stamp_said(
            org: str, ns: str, key: str, rid: str, said: datetime, *, row: Any = None
        ) -> datetime:
            planes.stamped.append((key, rid, said))
            planes.stamped_rows.append(row)
            planes.decisions[key]["said"] = (said - T0).total_seconds() / 3600
            return said

        async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
            planes.audits.append((event_type, subject or {}))
            return "h"

        async def no_policy(org: str) -> dict[Any, int]:
            return {}

        async def enforce(*, org: str, namespace: str, value: str, policy: Any = None) -> None:
            if any(word in value for word in planes.blacklisted):
                raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> Any:
            if planes.lease_busy:
                raise OverloadedError("the decision is being reviewed", retry_after_s=1)
            planes.leases.append(memory_id)
            yield

        def now(removal: str) -> str:
            holder = removal.rpartition(":")[0]
            return f"{holder}:{planes.rules[holder]}" if holder in planes.rules else removal

        async def derive(org: str, target: str, sources: Any) -> LabelSet:
            # As the computation: each source passes on its namespace, its removals under
            # the rule each takes now, and a namespace's own removal where every reader of
            # the target reads it; the target itself drops out.
            from server.core.errors import DerivationPendingError

            namespaces = tuple(str(s.namespace) for s in sources)
            planes.derived.append(namespaces)
            if planes.derive_error is not None:
                raise planes.derive_error
            if planes.unread & set(namespaces):
                raise DerivationPendingError("unread")
            removed = {
                now(str(r))
                for s in sources
                for r in s.reach_removed
                if label_scope.removal_parts(str(r))[0] != target
            }
            removed |= {planes.passes[n] for n in namespaces if n in planes.passes}
            entries = tuple(sorted(planes.apart & set(namespaces)))
            return LabelSet(entries, tuple(sorted(removed)), "bot", "")

        async def removals_ready() -> bool:
            return planes.removals_ready

        async def rederiving(org: str, keys: Any, **kw: Any) -> dict[Any, set[str]]:
            return {k: {f"rid-{k[4]}"} for k in keys if k[4] in planes.rederiving}

        mp.setattr(labels, "derive_label", derive)
        mp.setattr(decision_rederivations, "pending_of", rederiving)
        mp.setattr(decision_gates, "removals_ready", removals_ready)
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
        mp.setattr(decision_current, "stamp_said", stamp_said)
        mp.setattr(audit, "emit", emit)
        mp.setattr(blacklist_guard, "capture_policy", no_policy)
        mp.setattr(blacklist_guard, "enforce_on_insert", enforce)

    def ctx(
        self,
        *,
        cited: tuple[str, ...] = (),
        texts: tuple[str, ...] = (PASSAGE,),
        widened: bool = True,
        **over: Any,
    ) -> placing.PlaceContext:
        planes = self

        async def classify(system: str, user: str, section: str) -> str | None:
            assert system == dx.LINEAGE_SYSTEM
            planes.calls.append(user)
            planes.sections.append(section)
            if planes.replies:
                return planes.replies.pop(0)
            found = json.loads(user)["recorded"]
            return json.dumps(
                {
                    "verdicts": [
                        {"id": f["id"], "verdict": "same", "quotes": [PASSAGE]} for f in found
                    ]
                }
            )

        ctx = placing.PlaceContext(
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
            widened=widened,
        )
        # The document's served row, which carries the removals its decisions carry.
        head = _doc_row("docs", over.get("removals", ()))
        return replace(ctx, **{"head": head, **over})


def _doc_row(namespace: str, removals: Any = ()) -> SimpleNamespace:
    return SimpleNamespace(
        namespace=namespace, input_namespaces=[], reach_removed=sorted(removals), label_set_id=0
    )


def _reads(ctx: placing.PlaceContext) -> placing.CandidateReads:
    """What a candidate has read before its placement: its document, labelled as the
    extractor labels it, with the removals its decisions carry."""
    removed = tuple(sorted(ctx.removals))
    return placing.CandidateReads(LabelSet((), removed, "bot", "") if removed else None)


async def _placed(
    ctx: placing.PlaceContext,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: Any,
    names: tuple[str, ...] = (),
    reads: placing.CandidateReads | None = None,
) -> placing.Placed | None:
    """The candidate placed with its own search, as the extractor places one."""
    hits = placing.CandidateHits(ctx.org, ctx.scope.store, inp, top_k=20, rolling=False)
    reads = reads or _reads(ctx)
    key = ctx.scope.key(inp.category, inp.scenario)
    return await placing.place_candidate(
        ctx, inp, quotes, people, hits, reads, key=key, names=names
    )


def _verdict(key: str, verdict: str, quotes: list[str] | None = None) -> str:
    return json.dumps(
        {"verdicts": [{"id": key, "verdict": verdict, "quotes": quotes or [PASSAGE]}]}
    )


@pytest.fixture
def planes(monkeypatch: pytest.MonkeyPatch) -> _Planes:
    return _Planes(monkeypatch)


def _key() -> str:
    return decision_key("design:joins", "Hash join memory")


async def test_a_restatement_adds_an_edge_on_the_current_version(planes: _Planes) -> None:
    planes.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    (edge,) = planes.mined
    assert (edge.stance, edge.record_ids, edge.source_uri) == (
        "restates",
        ("rid-decision:other",),
        "thread.md",
    )
    assert edge.said_at == _at(5) and edge.speaker == "Ana" and edge.doc_user_id == "u1"
    assert edge.speaker_keys == ()
    assert {q.record_id for q in edge.quotes} == {"rid-decision:other"}
    assert planes.leases == ["id-decision:other"] and len(planes.calls) == 1


async def test_a_placed_edge_keys_its_speaker_as_the_turn_map_names_them(
    planes: _Planes,
) -> None:
    """Fails when a placed edge names its outcome quote's speaker by label alone: a person
    erasure then never matches the speaker of a placed quote by their person keys."""
    planes.add("decision:other")
    turn = Turn(1, "Ana", 0, None, None, _at(5), 0, len(PASSAGE), "", None)
    ana = Participant("Ana", "ana@example.com", "U1", person_keys=("k-ana",))
    turn_map = TurnMap(
        "chat", "slack_thread", _at(5), "turn", None, "", "", (ana,), (turn,), (), False
    )
    await _placed(planes.ctx(turn_map=turn_map), _inp(), _quotes(), None)
    (edge,) = planes.mined
    assert (edge.speaker, edge.speaker_keys) == ("Ana", ("k-ana",))


@pytest.mark.parametrize("marked", [True, False])
async def test_a_restatement_takes_the_source_gone_mark_off_the_version_it_supports(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """Fails when a document that restates a decision whose current version is marked
    `source_gone` leaves the mark: the version's history would read "source removed"
    while this document is a live source of it."""
    from server.memory.app import decision_current

    unmarked: list[tuple[str, list[str]]] = []

    async def unmark(org: str, ns: str, key: str, edges: list[LineageEdge]) -> bool:
        unmarked.append((key, [e.source_uri for e in edges]))
        return True

    monkeypatch.setattr(decision_current, "unmark_source_gone", unmark)
    planes.add("decision:other", record={"source_gone": True} if marked else {})
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    assert unmarked == ([("decision:other", ["thread.md"])] if marked else [])


async def test_with_the_gate_off_every_candidate_is_new_and_nothing_is_read(
    planes: _Planes,
) -> None:
    planes.add("decision:other")
    ctx = planes.ctx(widened=False)
    assert await _placed(ctx, _inp(), _quotes(), None) is None
    assert planes.searches == 0 and planes.calls == []


async def test_an_unverified_same_reads_different(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [_verdict("decision:other", "same", ["words the thread never said"])]
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.mined == [] and planes.leases == []


async def test_a_decision_this_document_holds_an_edge_on_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:other")
    ctx = planes.ctx(cited=("decision:other",))
    assert await _placed(ctx, _inp(), _quotes(), None) is None
    assert planes.calls == [] and planes.mined == []


async def test_another_writers_decision_is_no_target_and_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:theirs", identity=("claude-code", "-", "-"))
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.calls == []


async def test_the_extractors_decisions_are_targets_past_closer_ones_of_other_writers(
    planes: _Planes,
) -> None:
    """Fails when the placement compares the candidate with the first keys of the every-
    writer search rather than with the extractor's decisions among them: a namespace
    whose people write decisions close to the candidate would hide the extractor's."""
    for n in range(placing.LINEAGE_CANDIDATES + 1):
        planes.add(f"decision:theirs{n}", identity=("alice-agent", "-", "-"))
    planes.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    (call,) = planes.calls
    assert [f["id"] for f in json.loads(call)["recorded"]] == ["decision:other"]
    assert planes.searches == 1


async def test_an_extractors_decision_other_writers_crowd_out_is_found_by_its_own_search(
    planes: _Planes,
) -> None:
    """Fails when the placement looks for the extractor's decisions only among the rows
    of a search other writers' decisions filled: the candidate would be written again
    under its own key beside the decision it restates."""
    from server.memory.app.search.scoring import per_key_fetch

    for n in range(per_key_fetch(placing.LINEAGE_CANDIDATES)):
        planes.add(f"decision:theirs{n}", identity=("alice-agent", "-", "-"))
    planes.add("decision:other")
    hits = placing.CandidateHits("o", "ns", _inp(), top_k=1, rolling=False)
    ctx = planes.ctx()
    inp = _inp()
    key = ctx.scope.key(inp.category, inp.scenario)
    placed = await placing.place_candidate(ctx, inp, _quotes(), None, hits, _reads(ctx), key=key)
    assert placed == placing.Placed("restated", "decision:other")
    assert planes.search_agents == ["*", EXTRACTOR_AGENT]


async def test_a_key_another_writer_also_holds_ranks_at_the_extractors_own_row(
    planes: _Planes,
) -> None:
    """Fails when a decision is ranked by another writer's row under its key rather than
    by the extractor's own row: the model's verdicts would go to the wrong target first."""
    planes.add("decision:near")
    planes.add("decision:shared")
    planes.hits = [
        ("decision:shared", 0.99, ("alice-agent", "-", "-")),
        ("decision:near", 0.8),
        ("decision:shared", 0.5),
    ]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:near")
    (call,) = planes.calls
    assert [f["id"] for f in json.loads(call)["recorded"]] == ["decision:near", "decision:shared"]


async def test_another_scope_is_no_target(planes: _Planes) -> None:
    planes.add("decision:listed", record={"scope": "list-1"})
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.calls == []


async def test_a_target_gone_since_the_search_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.gone_under_lease.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == []


async def test_a_lost_call_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [None]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    # The lost call is reported by the call itself.
    assert placed == placing.Placed("deferred") and planes.leases == []


async def test_a_later_change_is_the_current_version_and_pins_the_old_edges(
    planes: _Planes,
) -> None:
    planes.add("decision:other", said=1)
    planes.edges["decision:other"] = [_author_edge()]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.writes == [("decision:other", False, _at(5))]
    ((pinned, rid),) = planes.pinned
    assert rid == "rid-decision:other" and pinned[0].source_uri == "a.md"
    edge = planes.mined[-1]
    assert (edge.stance, edge.record_ids) == ("changes", ("new-1",))


async def test_an_earlier_change_goes_to_history(planes: _Planes) -> None:
    planes.add("decision:other", said=8)
    planes.edges["decision:other"] = [_author_edge(said=8)]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("history", "decision:other")
    assert planes.writes == [("decision:other", True, _at(5))]
    ((pinned, rid),) = planes.pinned
    assert rid == "rid-decision:other" and [e.source_uri for e in pinned] == ["a.md"]


async def test_a_moved_decision_is_placed_again_once_then_deferred(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    conflict = HTTPException(status_code=409, detail={"code": "PRECONDITION_FAILED"})
    planes.write_errors = [conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed.kind == "version" and len(planes.writes) == 2
    planes.writes.clear()
    planes.write_errors = [conflict, conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert (
        placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
        and len(planes.writes) == 2
    )


@pytest.mark.parametrize("order", ["newest_first", "oldest_first"])
async def test_proposals_on_a_frozen_decision_keep_the_latest_said_pending(
    planes: _Planes, order: str
) -> None:
    planes.add("decision:other", said=1, pinned=True)
    saids = [9, 6] if order == "newest_first" else [6, 9]
    for said in saids:
        planes.replies = [_verdict("decision:other", "changes")]
        placed = await _placed(planes.ctx(), _inp(f"Spill at {said}"), _quotes(said), None)
        assert placed == placing.Placed("proposal", "decision:other")
    assert planes.writes == []
    (pending,) = planes.pending["decision:other"]
    assert pending.said_at == _at(9) and pending.base_record_id == "rid-decision:other"
    others = [p for p in planes.inserted if p.proposal_id != pending.proposal_id]
    superseded = {pid for pid, state in planes.states if state == "superseded"}
    assert all(p.state == "superseded" or p.proposal_id in superseded for p in others)
    assert {e.record_ids[0] for e in planes.mined} == {p.proposal_id for p in planes.inserted}


@pytest.mark.parametrize(("misses", "kind"), [(1, "proposal"), (2, "deferred")])
async def test_a_pending_proposal_that_moved_since_its_read_is_read_again_once(
    planes: _Planes, misses: int, kind: str
) -> None:
    """Fails when a new proposal is stored though the supersede of the pending one did not
    land (it moved since its read): the key would hold two pending proposals; or when a
    supersede that keeps missing does not defer the placement."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at 6"), _quotes(6), None)
    (first,) = planes.inserted
    planes.state_misses = misses
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at 9"), _quotes(9), None)
    assert placed.kind == kind and planes.states == [(first.proposal_id, "superseded")] * 2
    (pending,) = planes.pending["decision:other"]
    assert pending.said_at == (_at(9) if kind == "proposal" else _at(6))
    assert len(planes.inserted) == (2 if kind == "proposal" else 1)


@pytest.mark.parametrize("misses", [1, 2])
async def test_a_deleted_decisions_pending_proposals_are_superseded(
    planes: _Planes, misses: int
) -> None:
    """Fails when a proposal stays pending on a decision the retire step deleted: a later
    decision under the key would show it as its own; or when a supersede that keeps
    missing is not reported."""
    from server.core.errors import PreconditionFailedError

    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at 6"), _quotes(6), None)
    (proposal,) = planes.inserted
    planes.state_misses = misses
    if misses == 2:
        with pytest.raises(PreconditionFailedError):
            await placing.supersede_pending("o", proposal.key)
    else:
        await placing.supersede_pending("o", proposal.key)
        assert planes.pending["decision:other"] == []
    assert planes.states == [(proposal.proposal_id, "superseded")] * 2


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
    await _placed(planes.ctx(), _inp(), _quotes(5), None)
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
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", _key())
    assert json.loads(planes.calls[0])["recorded"][0]["id"] == _key()


async def test_a_restatement_pins_the_authors_edge_to_the_version_it_states(
    planes: _Planes,
) -> None:
    """Fails when the edge of the document that first stated a decision still names no
    version once another document restates it: its own run would then read it as the
    decision's only source and revise the decision in place."""
    planes.add("decision:other")
    planes.edges["decision:other"] = [replace(_author_edge(), stance="")]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    ((pinned, rid),) = planes.pinned
    assert [e.source_uri for e in pinned] == ["a.md"] and rid == "rid-decision:other"


async def test_an_edge_that_moves_before_its_pin_defers_the_candidate(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import decision_sources

    async def moved(org: str, edges: list[LineageEdge], rid: str, **kw: Any) -> int:
        planes.pinned.append((list(edges), rid))
        return 0

    monkeypatch.setattr(decision_sources, "pin_edges", moved)
    planes.add("decision:other")
    planes.edges["decision:other"] = [_author_edge()]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert len(planes.pinned) == 2 and planes.mined == []


async def test_a_target_holding_another_record_than_the_one_judged_defers(
    planes: _Planes,
) -> None:
    """Fails when a verdict the model gave on one version is applied to the version another
    writer put in its place since: a restating edge would name a version the document
    never stated, or a change would be written over it."""
    planes.add("decision:other")
    planes.rewritten_under_lease.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == [] and planes.writes == []


async def test_a_busy_lease_defers_the_candidate(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.lease_busy = True
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "its review lease was busy")
    assert planes.mined == []


async def test_a_decision_being_stated_again_defers_the_candidate_as_a_wait(
    planes: _Planes,
) -> None:
    """Fails when a candidate found onto a decision whose remaining sources are stating it
    again after a privacy removal is shown to the model, which would compare it with no
    text, or is deferred as a failed try: the re-derivation may last until the removal's
    deadline, and three such tries would give the document up."""
    planes.add("decision:other")
    planes.rederiving = {"decision:other"}
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", rederiving=True)
    assert placed is not None and placed.retry == ""
    assert planes.calls == [] and planes.mined == [] and planes.writes == []


async def test_a_change_onto_a_decision_being_stated_again_waits_without_its_lease(
    planes: _Planes,
) -> None:
    """Fails when a change from one of a decision's sources is placed while its remaining
    sources state it again, or asks for its review lease, which the re-derivation's model
    call may hold: a busy lease would count a failed try."""
    planes.add("decision:other", said=1)
    planes.rederiving = {"decision:other"}
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", rederiving=True)
    assert planes.leases == [] and planes.writes == [] and planes.calls == []


async def test_the_placement_call_names_the_candidates_section(planes: _Planes) -> None:
    planes.add("decision:other")
    await _placed(planes.ctx(section="Storage > Retries"), _inp(), _quotes(), None)
    assert planes.sections == ["Storage > Retries"]


async def test_a_change_is_said_when_its_outcome_was_said(planes: _Planes) -> None:
    """Fails when a version is ordered by a later reasoning quote's time while the key's
    first version took its outcome quote's: one candidate would read two times."""
    planes.add("decision:other", said=1)
    planes.replies = [_verdict("decision:other", "changes")]
    quotes = (*_quotes(5), Quote(PASSAGE, 2, "Ben", None, None, _at(7), ""))
    placed = await _placed(planes.ctx(), _inp("Spill at half"), quotes, None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.writes == [("decision:other", False, _at(5))]
    assert planes.mined[-1].said_at == _at(5)


async def test_a_change_from_one_of_its_sources_is_placed_with_no_search_or_call(
    planes: _Planes,
) -> None:
    """Fails when a document that is a source of a decision and now states it otherwise
    has its change placed by a search or a model call, or when its stored edge is not
    rewritten to name the change alone, stance `changes`: the edge would keep naming the
    version it no longer states."""
    planes.add("decision:other", said=1)
    planes.edges["decision:other"] = [
        replace(_author_edge("thread.md"), record_ids=("rid-decision:other",), stance="restates")
    ]
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.searches == 0 and planes.calls == []
    assert planes.writes == [("decision:other", False, _at(5))]
    edge = planes.mined[-1]
    assert (edge.stance, edge.record_ids, edge.source_uri) == ("changes", ("new-1",), "thread.md")
    assert {q.record_id for q in edge.quotes} == {"new-1"} and planes.forms == ["placed"]


@pytest.mark.parametrize(
    ("stored", "retry"),
    [
        ({"cause": "erasure"}, ""),
        ({"state": "refused"}, ""),
        ({"state": "kept", "kept_by": "pinned"}, ""),
        ({"state": "retired", "cause": "deleted"}, placing._RESTORING),
    ],
)
async def test_a_change_onto_an_edge_the_write_may_not_replace_defers_before_any_write(
    planes: _Planes, stored: dict[str, str], retry: str
) -> None:
    """Fails when a placement writes a version onto a decision whose edge of this document
    a fresh edge never replaces (erasure-stamped, refused or kept), or is `retired` on the
    served row as its only own edge, which marks a person's restore: no edge of the
    document would name the version, so its next mining would judge the old statement
    again and write yet another version from a source an erasure stamped or a person
    kept or restored. Fails too when a deferral at an edge that stays asks for a mining
    of the same revision, which finds the same edge, or one at a restore the cascade's
    next pass keeps on the edges asks for none."""
    planes.add("decision:other", said=1)
    authored = replace(_author_edge("thread.md"), record_ids=("rid-decision:other",))
    planes.edges["decision:other"] = [replace(authored, stance="restates", **stored)]
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", retry)
    assert planes.writes == [] and planes.inserted == [] and planes.mined == []
    assert planes.pinned == [] and planes.audits == []


@pytest.mark.parametrize(
    "own",
    [
        [{"source_uri": "a.md", "state": "retired", "cause": "deleted"}],
        [
            {"source_uri": "a.md", "state": "kept", "cause": "deleted", "kept_by": "restored"},
            {"source_uri": "thread.md", "state": "retired", "cause": "deleted"},
        ],
    ],
)
async def test_a_change_onto_a_decision_a_person_restored_waits_for_the_next_pass(
    planes: _Planes, own: list[dict[str, str]]
) -> None:
    """A person restored a decision while a.md is gone, and this document states it too.
    Fails when the placement writes before the cascade's next pass keeps the restore on
    the edges: with every own edge `retired` the row reads as unfrozen, so a change writes
    a version over the text the person restored, and the `live` edge it adds at this
    document leaves the own edges marking no restore, so a later pass retires or purges
    the row; this document's own `retired` edge, which the pass turns live, would stay
    `retired` under the version. Fails too when the deferral asks for no mining of the
    same revision, which places it once the pass has run."""
    planes.add("decision:other", said=1)
    authored = replace(_author_edge(), record_ids=("rid-decision:other",), stance="restates")
    planes.edges["decision:other"] = [replace(authored, **e) for e in own]
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", placing._RESTORING)
    assert planes.writes == [] and planes.inserted == [] and planes.mined == []
    assert planes.pinned == [] and planes.audits == []


async def test_a_version_or_a_proposal_leaves_its_audit_row(planes: _Planes) -> None:
    """Fails when a version or a proposal the placement writes leaves no audit row, or one
    that holds the decision's text or its document's address, which outlives the
    document's erasure."""
    planes.add("decision:other", said=1)
    planes.add("decision:pinned", said=1, pinned=True)
    for key in ("decision:other", "decision:pinned"):
        planes.hits = [(key, 0.9)]
        planes.replies = [_verdict(key, "changes")]
        await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    (proposal,) = planes.inserted
    assert [(e, s["action"], s["memory_key"], s["record_id"]) for e, s in planes.audits] == [
        ("decision.version", "version", "decision:other", "new-1"),
        ("decision.version", "proposal", "decision:pinned", proposal.proposal_id),
    ]
    hashed = address_sha256("thread.md")
    assert all(s["address_sha256"] == hashed and s["edge_landed"] for _e, s in planes.audits)
    stored = json.dumps([s for _e, s in planes.audits])
    assert "Spill at half" not in stored and "thread.md" not in stored


async def test_a_version_or_a_proposal_on_a_decision_with_a_removal_carries_its_label(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose decisions carry a removal entry, placed as a change onto a decision
    whose row carries it, once as a version and once as a proposal. Fails when either audit
    row holds no label: it names the decision and the document's namespace and address
    hash, and with no note of the decision's row in the run (`loom decisions extract`
    notes none) every reader of the namespace would be served it, a reader the removal
    hides both from included. A reader that holds the entry is served each."""
    removal = "h#1:hr"
    planes.add("decision:other", said=1, reach_removed=[removal])
    planes.add("decision:pinned", said=1, pinned=True, reach_removed=[removal])
    for key in ("decision:other", "decision:pinned"):
        planes.hits = [(key, 0.9)]
        planes.replies = [_verdict(key, "changes")]
        ctx = planes.ctx(removals=frozenset({removal}))
        await _placed(ctx, _inp("Spill at half"), _quotes(5), None)
    assert [s["action"] for _e, s in planes.audits] == ["version", "proposal"]
    label = {"namespace": "ns", "input_namespaces": [], "label_set_id": 0}
    labels = [s[audit_label.FIELD] for _e, s in planes.audits]
    assert labels == [[{**label, "reach_removed": [removal]}]] * 2
    for event, subject in planes.audits:
        served = await served_with_and_without(monkeypatch, event, "o", "ns", subject, removal)
        assert served == [True, False]


@pytest.mark.parametrize(("verdict", "audited"), [("same", []), ("changes", [False])])
async def test_an_edge_that_does_not_land_defers_the_placement(
    planes: _Planes, verdict: str, audited: list[bool]
) -> None:
    """Fails when a placement whose edge did not land (this document's stored edge moved
    since its read) is reported or folds the lineage: the extractor would count the
    document as a source of a version no edge of it supports, and the retire step would
    keep the change it placed apart from the edge that names it; or when the version a
    change wrote before it leaves no audit row saying its edge did not land."""
    planes.add("decision:other", said=1)
    planes.edge_moved = True
    planes.replies = [_verdict("decision:other", verdict)]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    edge_moved = "this document's edge on it moved since it was read"
    assert placed == placing.Placed("deferred", "decision:other", edge_moved)
    assert planes.forms == ["placed"] and planes.folded == []
    assert [s["edge_landed"] for _e, s in planes.audits] == audited


async def test_a_version_that_stores_no_said_time_takes_its_author_edges_before_a_change(
    planes: _Planes,
) -> None:
    """Fails when a change is placed against the ingest time of a decision mined before
    versions were kept rather than when its document said it: a change said between the
    two would go to history, and the older version would stay current. The said time's
    audit row takes its label from the decision's row the placement read."""
    planes.add("decision:other", said=None, ingested=9)
    planes.edges["decision:other"] = [replace(_author_edge(), said_at=None, item_time=_at(1))]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.stamped == [("decision:other", "rid-decision:other", _at(1))]
    assert [r.memory_key for r in planes.stamped_rows] == ["decision:other"]
    assert planes.writes == [("decision:other", False, _at(5))]


async def test_a_restatement_gives_no_version_a_said_time(planes: _Planes) -> None:
    planes.add("decision:other", said=None, ingested=9)
    planes.edges["decision:other"] = [replace(_author_edge(), said_at=None, item_time=_at(1))]
    placed = await _placed(planes.ctx(), _inp(), _quotes(5), None)
    assert placed == placing.Placed("restated", "decision:other")
    assert planes.stamped == [] and planes.audits == []


async def test_a_change_from_one_of_its_sources_waits_before_the_gate(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    row = planes.decisions["decision:other"]["row"]
    ctx = planes.ctx(widened=False)
    placed = await placing.place_change(ctx, row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other")
    assert planes.leases == [] and planes.writes == []


async def test_a_meeting_a_chat_and_an_issue_thread_are_one_decisions_sources_by_said_time(
    planes: _Planes,
) -> None:
    """Fails when a decision stated in a meeting, then a chat thread, then an issue thread
    of one namespace is not one decision with three sources ordered by said time, or when
    the issue thread's edge does not read `issue` once every server serves it."""
    planes.add("decision:other")
    planes.edges["decision:other"] = [
        replace(_author_edge("meeting.vtt"), origin="meeting", item_type="meeting_transcript")
    ]
    chat = planes.ctx(item_time=_at(2))
    issue = planes.ctx(
        source_uri="issue-12",
        item_time=_at(3),
        doc_metadata={"source_kind": "tracker", "source_item_type": "issue_thread"},
    )
    for ctx, said in ((issue, 3), (chat, 2)):
        placed = await _placed(ctx, _inp(), _quotes(said), None)
        assert placed == placing.Placed("restated", "decision:other")
    edges = sorted(planes.edges["decision:other"], key=lambda e: e.said_at or T0)
    assert [(e.source_uri, e.origin) for e in edges] == [
        ("meeting.vtt", "meeting"),
        ("thread.md", "chat"),
        ("issue-12", "issue"),
    ]
    assert [e.stance for e in edges] == ["states", "restates", "restates"]


def _people() -> Any:
    from server.memory.domain.decision_people import People, PersonRef

    return People(
        decision_maker=PersonRef("Ana Ruiz", ("pk-ana",)),
        decision_maker_basis="stated",
        owner=PersonRef("Ben Ode", ("pk-ben",)),
        owner_basis="stated",
    )


@pytest.mark.parametrize(("current", "history"), [(1, False), (8, True)])
async def test_a_version_carries_the_people_and_names_the_extractor_checked(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch, current: float, history: bool
) -> None:
    """Fails when a version reaches its write without the people or the entity names of
    the candidate: a current version's row would lose them."""
    from server.memory.app import decision

    people = _people()
    seen: list[Any] = []

    async def write_version(row: Any, w: Any, inp: Any, got: Any, **kw: Any) -> str:
        seen.append((got, kw["history"], kw["names"]))
        return "new-1"

    monkeypatch.setattr(decision, "write_version", write_version)
    planes.add("decision:other", said=current)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), people, ("hash join",))
    assert seen == [(people, history, ("hash join",))]


async def test_a_proposal_holds_the_people_the_extractor_checked(planes: _Planes) -> None:
    from server.memory.domain.decision_people import read_people, to_record

    people = _people()
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), people)
    assert placed.kind == "proposal"
    (proposal,) = planes.inserted
    record = json.loads(proposal.record_json)
    assert {k: record[k] for k in to_record(people)} == to_record(people)
    assert read_people(record, writer_agent=EXTRACTOR_AGENT) == people


@pytest.mark.parametrize("declared", ["external", "derived", "imported", None])
async def test_a_proposal_stores_the_class_its_statement_declares(
    planes: _Planes, declared: str | None
) -> None:
    """Fails when a proposal stores another class than the one its statement declares,
    the class a version of the same statement would be written with, which an accept
    reads from the proposal. A statement that declares none stores ''."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    inp = _inp("Spill at half").model_copy(update={"source_class": declared})
    placed = await _placed(planes.ctx(), inp, _quotes(5), None)
    assert placed == placing.Placed("proposal", "decision:other")
    (proposal,) = planes.inserted
    assert proposal.source_class == (declared or "")


async def test_an_unreadable_reply_defers_for_a_mining_of_the_same_revision(
    planes: _Planes,
) -> None:
    """Fails when a reply the placement cannot read defers the candidate with no reason to
    mine the same revision again: nothing would report it, the source's sync would settle
    the document, and a transcript or a closed thread, whose revision never changes,
    would lose the decision."""
    planes.add("decision:other")
    planes.replies = ['{"verdicts": [{"id": "decision:other", "verd']
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "", "the model's placement reply could not be read")
    assert planes.leases == [] and planes.mined == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_decision_a_person_marked_wrong_is_no_target(planes: _Planes, verdict: str) -> None:
    """Fails when a decision a person marked wrong is a target: a restatement would add a
    source to it, and a change would write it back as active, reversing the person's
    Contract."""
    planes.add(_key(), status="rejected")
    planes.replies = [_verdict(_key(), verdict)]
    assert await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None) is None
    assert planes.calls == [] and planes.leases == []
    assert planes.mined == [] and planes.writes == [] and planes.inserted == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_decision_marked_wrong_since_the_search_defers(
    planes: _Planes, verdict: str
) -> None:
    planes.add("decision:other")
    planes.rejected_under_lease.add("decision:other")
    planes.replies = [_verdict("decision:other", verdict)]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == [] and planes.writes == [] and planes.inserted == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_source_whose_decisions_carry_removals_is_placed_only_onto_a_row_carrying_them(
    planes: _Planes, verdict: str
) -> None:
    """Fails when a document whose decisions carry a removal is placed onto a decision whose
    row lacks it: its edge's quotes, or the version it writes, would reach the readers the
    removal leaves out through that decision."""
    planes.add("decision:plain")
    planes.add("decision:held", reach_removed=["h#1:hr", "h#2:ops"])
    planes.replies = [_verdict("decision:held", verdict)]
    ctx = planes.ctx(removals=frozenset({"h#1:hr"}))
    placed = await _placed(ctx, _inp("Spill at half"), _quotes(5), None)
    assert placed is not None and placed.key == "decision:held"
    assert "decision:plain" not in planes.calls[0]


async def test_a_source_whose_decisions_carry_removals_writes_its_own_decision_beside_others(
    planes: _Planes,
) -> None:
    """Fails when a decision whose row lacks the source's removal is a target, or costs a
    model call: the placement finds none, so the run reconciles the candidate under its own
    key as a new one."""
    planes.add("decision:plain")
    planes.add(_key(), reach_removed=["h#2:ops"])
    ctx = planes.ctx(removals=frozenset({"h#1:hr"}))
    assert await _placed(ctx, _inp(), _quotes(), None) is None
    assert planes.calls == [] and planes.leases == [] and planes.mined == []


async def test_a_change_from_a_source_onto_a_row_short_of_its_removals_defers(
    planes: _Planes,
) -> None:
    """Fails when a source's change is written onto a decision whose row lacks one of the
    source's removals, read under the lease."""
    planes.add("decision:other", said=1)
    row = planes.decisions["decision:other"]["row"]
    ctx = planes.ctx(removals=frozenset({"h#1:hr"}))
    placed = await placing.place_change(ctx, row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.writes == [] and planes.inserted == [] and planes.mined == []


async def _matched(ctx: placing.PlaceContext, *args: Any, **kw: Any) -> Any:
    """What `scope_match` answers for the candidate, the decisions it could not be shown
    aside."""
    return (await placing.scope_match(ctx, *args, **kw)).match


async def test_a_source_whose_decisions_carry_removals_is_linked_to_no_other_scope(
    planes: _Planes,
) -> None:
    """Fails when a decision that carries removals is compared with, or linked to, a
    decision of another scope, whose readers its label does not bound."""
    planes.add("decision:other", said=1)
    ctx = planes.ctx(removals=frozenset({"h#1:hr"}))
    reads = _reads(ctx)
    assert await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads) is None
    assert planes.searches == 0 and planes.calls == []


async def test_a_decision_shown_to_the_model_passes_its_removals_to_the_candidate(
    planes: _Planes,
) -> None:
    """Fails when a candidate the model compared with a decision read under a removal is
    written without that removal: the readers the removal leaves out would read, in the
    new decision, what the model was shown."""
    planes.add("decision:held", reach_removed=["h#2:ops"])
    planes.replies = [_verdict("decision:held", "different")]
    reads = _reads(planes.ctx())
    assert await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads) is None
    assert len(planes.calls) == 1 and reads.removals == {"h#2:ops"}
    assert planes.derived == [("docs", "ns")]


def _shown(planes: _Planes) -> list[list[str]]:
    """The decisions each placement call showed the model, by the id it names them."""
    return [[r["id"] for r in json.loads(user)["recorded"]] for user in planes.calls]


async def test_a_candidate_is_placed_onto_no_decision_lacking_a_removal_another_one_shown_has(
    planes: _Planes,
) -> None:
    """Fails when a candidate is placed onto a decision that lacks a removal of a closer
    decision the model was shown beside it: its edge would bring what it read past that
    removal to every reader of the farther one."""
    planes.add("decision:held", reach_removed=["h#2:ops"])
    planes.add("decision:plain")
    planes.replies = [
        json.dumps(
            {
                "verdicts": [
                    {"id": "decision:held", "verdict": "different", "quotes": []},
                    {"id": "decision:plain", "verdict": "same", "quotes": [PASSAGE]},
                ]
            }
        )
    ]
    reads = _reads(planes.ctx())
    assert await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads) is None
    assert _shown(planes) == [["decision:held", "decision:plain"]]
    assert reads.removals == {"h#2:ops"} and planes.leases == []


async def test_a_farther_decision_that_adds_a_removal_keeps_the_candidate_off_no_closer_one(
    planes: _Planes,
) -> None:
    """Fails when a farther decision that carries a removal the decision under the
    candidate's own key lacks is shown beside it: its removal would keep the candidate
    off its own key's decision, which another document wrote, so the run would leave that
    decision with no edge from this document and settle it."""
    planes.add(_key())
    planes.add("decision:held", reach_removed=["h#2:ops"])
    reads = _reads(planes.ctx())
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads)
    assert placed == placing.Placed("restated", _key())
    assert _shown(planes) == [[_key()]]
    assert reads.label is None and planes.leases == [f"id-{_key()}"]


@pytest.mark.parametrize("verdict", ["same", "different"])
async def test_a_farther_decision_left_out_is_shown_once_no_closer_one_is_the_target(
    planes: _Planes, verdict: str
) -> None:
    """Fails when a candidate that restates a farther decision carrying a removal the
    closer one lacks is never shown it: the first call leaves it out, so without a second
    one the candidate would be written new beside it. Its label takes that decision's
    removal either way, since the model read it."""
    planes.add(_key())
    planes.add("decision:held", reach_removed=["h#2:ops"])
    planes.replies = [_verdict(_key(), "different"), _verdict("decision:held", verdict)]
    reads = _reads(planes.ctx())
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads)
    if verdict == "same":
        assert placed == placing.Placed("restated", "decision:held")
        assert planes.leases == ["id-decision:held"]
    else:
        assert placed is None and planes.leases == []
    assert _shown(planes) == [[_key()], ["decision:held"]]
    assert reads.removals == {"h#2:ops"}


async def test_decisions_that_cannot_be_targets_take_no_place_among_the_closest(
    planes: _Planes,
) -> None:
    """Fails when decisions that lack the document's removal fill the closest places
    before they are left out: in a namespace whose label gained a removal after most of
    its decisions were mined, a decision that carries it past them would never be found,
    and the candidate would be written new beside it."""
    for n in range(placing.LINEAGE_CANDIDATES):
        planes.add(f"decision:old{n}")
    planes.add("decision:labelled", reach_removed=["h#1:hr"])
    ctx = planes.ctx(removals=frozenset({"h#1:hr"}))
    placed = await _placed(ctx, _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:labelled")
    assert _shown(planes) == [["decision:labelled"]]


async def test_a_decision_is_a_target_whatever_rule_its_own_removal_takes_now(
    planes: _Planes,
) -> None:
    """Fails when a decision is no target for a candidate whose label takes its removal
    under the rule that holds now, which the decision stored under another: the decision's
    own readers pass what it passes on, so the candidate would be written again beside it."""
    planes.add(_key(), reach_removed=["h#2:ops"])
    planes.rules = {"h#2": "hr"}
    reads = _reads(planes.ctx())
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads)
    assert placed == placing.Placed("restated", _key())
    assert reads.removals == {"h#2:hr"}


@pytest.mark.parametrize("case", ["label state unread", "removals not kept yet", "names one"])
async def test_decisions_whose_joined_label_cannot_be_stored_are_not_shown_to_the_model(
    planes: _Planes, case: str
) -> None:
    """Fails when the model is shown decisions whose label the candidate cannot take: one
    that cannot be derived or kept yet defers the candidate to a later mining, and one
    that names a namespace leaves it new, compared with none of them. A wait names the
    reason its label answered, which the mining worker waits out with no try counted."""
    from server.core.errors import DerivationPendingError

    planes.add("decision:held", reach_removed=["h#2:ops"])
    if case == "label state unread":
        planes.derive_error = DerivationPendingError("unread")
    elif case == "removals not kept yet":
        planes.removals_ready = False
    else:
        planes.apart = {"ns"}
    reads = _reads(planes.ctx())
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None, reads=reads)
    if case == "names one":
        assert placed is None
    else:
        wait = "derivation_pending" if case == "label state unread" else "rollout_incomplete"
        assert placed == placing.Placed("deferred", label_wait=wait)
    assert planes.calls == [] and reads.label is None and reads.rows == []


async def test_decisions_that_add_nothing_to_the_label_derive_none(planes: _Planes) -> None:
    """Fails when each placement derives a label though the decisions found pass on
    nothing their document does not: a mining would pay a label read per candidate."""
    planes.add("decision:other")
    ctx = planes.ctx(head=_doc_row("ns"))
    assert await _placed(ctx, _inp(), _quotes(), None) == placing.Placed(
        "restated", "decision:other"
    )
    assert planes.derived == []


@pytest.mark.parametrize("case", ["names a namespace", "carries a removal"])
async def test_another_scope_naming_a_namespace_or_carrying_a_removal_is_not_compared(
    planes: _Planes, case: str
) -> None:
    """Fails when a candidate is compared with, or linked to, a decision of another scope
    whose readers are not all the candidate's readers, or that carries a removal: the link
    would bring what the model read there to the candidate's readers."""
    if case == "names a namespace":
        planes.add("decision:other", said=1, namespace="payments")
        planes.apart = {"payments"}
    else:
        planes.add("decision:other", said=1, reach_removed=["h#2:ops"])
    ctx = planes.ctx()
    reads = _reads(ctx)
    assert await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads) is None
    assert planes.searches == 1 and planes.calls == [] and reads.label is None


async def test_a_decision_of_another_scope_every_reader_reaches_passes_its_removal_on(
    planes: _Planes,
) -> None:
    """Fails when a decision of another scope whose namespace every reader of the
    candidate's reads is not compared, so no link is ever written between two scopes, or
    when the candidate is written without the removal reading it passes on: once that
    namespace's grant goes, the candidate would still reach readers it does not."""
    planes.add("decision:other", said=1, namespace="payments")
    planes.passes = {"payments": "payments#0:default_label"}
    planes.replies = [_verdict("d1", "same")]
    ctx = planes.ctx()
    reads = _reads(ctx)
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads)
    to = decision_address("payments", "decision:other")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert reads.removals == {"payments#0:default_label"}


@pytest.mark.parametrize("case", ["label state unread", "removals not kept yet"])
async def test_a_scope_comparison_whose_label_cannot_be_derived_yet_is_a_label_wait(
    planes: _Planes, case: str
) -> None:
    """Fails when a comparison with another scope's decisions whose joined label cannot be
    derived or kept yet answers as if there were none: the caller would send the
    candidate's set, and no later mining would compare it again."""
    from server.core.errors import DerivationPendingError

    planes.add("decision:other", said=1, namespace="payments")
    planes.passes = {"payments": "payments#0:default_label"}
    if case == "label state unread":
        planes.derive_error = DerivationPendingError("unread")
    else:
        planes.removals_ready = False
    ctx = planes.ctx()
    reads = _reads(ctx)
    wait = placing.LabelWait(
        "derivation_pending" if case == "label state unread" else "rollout_incomplete"
    )
    assert await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads) == wait
    assert planes.calls == [] and reads.label is None and reads.rows == []


async def test_a_scope_some_reader_does_not_read_keeps_the_candidate_off_no_other_scope(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision of a namespace that some reader of the candidate's does not
    read keeps the model from a decision of a namespace every one of them reads: one
    narrow link scope would leave every candidate unlinked."""

    async def decision_hits(org: str, namespace: str, inp: Any, **kw: Any) -> list[Any]:
        found = {"hr": ("decision:narrow", 0.9), "payments": ("decision:wide", 0.5)}
        key, similarity = found[namespace]
        return [SimpleNamespace(memory_key=key, similarity=similarity)]

    monkeypatch.setattr(placing, "_decision_hits", decision_hits)
    planes.add("decision:narrow", said=1, namespace="hr")
    planes.add("decision:wide", said=1, namespace="payments")
    planes.apart = {"hr"}
    planes.passes = {"payments": "payments#0:default_label"}
    planes.replies = [_verdict("d1", "same")]
    ctx = planes.ctx()
    reads = _reads(ctx)
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["hr", "payments"], reads)
    to = decision_address("payments", "decision:wide")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert [f["id"] for f in json.loads(planes.calls[0])["recorded"]] == ["d1"]
    assert reads.removals == {"payments#0:default_label"}
    # One label derived for each namespace, none again for the one shown.
    assert sorted(planes.derived) == [("docs", "hr"), ("docs", "payments")]


PAYMENTS_REMOVED = "payments#0:default_label"


async def test_a_candidate_holding_a_link_scopes_removal_is_compared_with_it_again(
    planes: _Planes,
) -> None:
    """Fails when a candidate whose label took a link scope's removal, from a decision of
    its namespace that was compared with that scope, is compared with none of the scope's
    decisions: once both namespaces hold decisions, no link would form. A removal no link
    scope holds still keeps it from every one."""
    planes.add("decision:other", said=1, namespace="payments")
    planes.passes = {"payments": PAYMENTS_REMOVED}
    ctx = planes.ctx()
    reads = placing.CandidateReads(LabelSet((), (PAYMENTS_REMOVED,), "bot", ""))
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads)
    to = decision_address("payments", "decision:other")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert reads.removals == {PAYMENTS_REMOVED} and len(planes.calls) == 1

    held = placing.CandidateReads(LabelSet((), (PAYMENTS_REMOVED, "h#2:ops"), "bot", ""))
    assert await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], held) is None
    assert planes.searches == 1 and len(planes.calls) == 1


async def test_a_scope_decision_holding_the_candidates_namespace_removal_is_compared(
    planes: _Planes,
) -> None:
    """Fails when a decision of another scope that carries only the removal of the
    candidate's own namespace, which it took from a comparison with a decision there, is
    left out of the search: a decision once linked across would keep every later candidate
    of that namespace from it. The removal passes nothing on to a row of that namespace."""
    planes.add("decision:other", said=1, namespace="payments", reach_removed=["ns#0:everyone"])
    planes.passes = {"payments": PAYMENTS_REMOVED}
    ctx = planes.ctx()
    reads = _reads(ctx)
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], reads)
    to = decision_address("payments", "decision:other")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert reads.removals == {PAYMENTS_REMOVED}


@pytest.mark.parametrize("case", ["lacks it", "carries it", "label state unread"])
async def test_a_decision_left_as_it_is_is_compared_only_when_it_carries_the_joined_label(
    planes: _Planes, case: str
) -> None:
    """Fails when a decision the run leaves as it is costs a model call it can only throw
    away, since it never takes the removal the comparison passes on; when one that carries
    the removal already is not compared; or when a label that cannot be read yet answers
    as if there were no decision to compare: its set would be sent, and no later mining
    would compare it again."""
    planes.add("decision:other", said=1, namespace="payments")
    planes.passes = {"payments": PAYMENTS_REMOVED}
    if case == "label state unread":
        planes.unread = {"payments"}
    fixed = [PAYMENTS_REMOVED] if case == "carries it" else []
    ctx = planes.ctx()
    reads = _reads(ctx)
    match = await _matched(
        ctx, _key(), _inp(), _quotes(5), ["payments"], reads, fixed_removals=fixed
    )
    if case == "carries it":
        assert match is not None and reads.removals == {PAYMENTS_REMOVED}
        assert len(planes.calls) == 1
    else:
        wait = placing.LabelWait("derivation_pending")
        assert match == (wait if case == "label state unread" else None)
        assert planes.calls == [] and reads.label is None


async def test_a_decision_left_as_it_is_is_shown_the_scopes_whose_removal_it_carries(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the closest decision of a scope whose removal a decision the run leaves
    as it is lacks keeps it from the decisions of a scope whose removal it carries: it would
    never be linked to its restatement there."""

    async def decision_hits(org: str, namespace: str, inp: Any, **kw: Any) -> list[Any]:
        found = {"hr": ("decision:narrow", 0.9), "payments": ("decision:wide", 0.5)}
        key, similarity = found[namespace]
        return [SimpleNamespace(memory_key=key, similarity=similarity)]

    monkeypatch.setattr(placing, "_decision_hits", decision_hits)
    planes.add("decision:narrow", said=1, namespace="hr")
    planes.add("decision:wide", said=1, namespace="payments")
    planes.passes = {"hr": "hr#0:default_label", "payments": PAYMENTS_REMOVED}
    planes.replies = [_verdict("d1", "same")]
    ctx = planes.ctx()
    reads = _reads(ctx)
    match = await _matched(
        ctx,
        _key(),
        _inp(),
        _quotes(5),
        ["hr", "payments"],
        reads,
        fixed_removals=[PAYMENTS_REMOVED],
    )
    to = decision_address("payments", "decision:wide")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert _shown(planes) == [["d1"]] and reads.removals == {PAYMENTS_REMOVED}


async def test_scope_decisions_that_cannot_be_linked_take_no_place_among_the_closest(
    planes: _Planes,
) -> None:
    """Fails when decisions of another scope that carry a removal of a third namespace fill
    the closest places before they are left out: a decision there past them would never be
    compared, and no link would form."""
    for n in range(placing.LINEAGE_CANDIDATES):
        planes.add(f"decision:held{n}", said=1, namespace="payments", reach_removed=["h#2:ops"])
    planes.add("decision:other", said=1, namespace="payments")
    planes.passes = {"payments": PAYMENTS_REMOVED}
    ctx = planes.ctx()
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], _reads(ctx))
    to = decision_address("payments", "decision:other")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink("restates", to))
    assert _shown(planes) == [["d1"]]


async def test_no_label_is_derived_for_a_scope_decision_past_the_ones_shown(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the comparison derives a label for each link scope with a decision found,
    though at most `LINEAGE_CANDIDATES` decisions are shown: each costs a label read, and
    one whose label state cannot be read would hold up the comparison with the others."""
    scopes = [f"scope{n}" for n in range(placing.LINEAGE_CANDIDATES + 1)]

    async def decision_hits(org: str, namespace: str, inp: Any, **kw: Any) -> list[Any]:
        n = scopes.index(namespace)
        return [SimpleNamespace(memory_key=f"decision:{namespace}", similarity=0.9 - n / 100)]

    monkeypatch.setattr(placing, "_decision_hits", decision_hits)
    for namespace in scopes:
        planes.add(f"decision:{namespace}", said=1, namespace=namespace)
    planes.unread = {scopes[-1]}
    planes.replies = [_verdict("d1", "same")]
    ctx = planes.ctx()
    match = await _matched(ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx))
    assert match is not None
    assert _shown(planes) == [[f"d{n}" for n in range(1, placing.LINEAGE_CANDIDATES + 1)]]
    assert scopes[-1] not in {n for derived in planes.derived for n in derived}


async def test_a_proposal_the_blacklist_refuses_writes_nothing(planes: _Planes) -> None:
    """Fails when a proposal stores mined text the blacklist refuses on memory.set: the
    refusal would land as a pending change a reviewer is offered."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    planes.blacklisted = {"forbidden"}
    with pytest.raises(HTTPException) as refused:
        await _placed(planes.ctx(), _inp("Spill the forbidden table"), _quotes(5), None)
    assert refused.value.status_code == 422
    assert planes.inserted == [] and planes.states == [] and planes.mined == []


@pytest.mark.parametrize(
    ("over", "field"),
    [
        pytest.param({"confidence": float("inf")}, "confidence", id="number"),
        pytest.param({"reasoning": "It runs out\ud800 of memory"}, "reasoning", id="text"),
    ],
)
async def test_a_proposal_whose_record_holds_a_value_a_field_refuses_writes_nothing(
    planes: _Planes, over: dict[str, Any], field: str
) -> None:
    """Fails when a proposal stores a value its statement sets that a decision field
    refuses: no version could be written from the proposal an accept reads. The placement
    answers the record write's refusal, naming the field, and no proposal is stored or
    superseded and no edge written."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    stated = _inp("Spill at half").model_copy(update=over)
    with pytest.raises(HTTPException) as refused:
        await _placed(planes.ctx(), stated, _quotes(5), None)
    assert refused.value.status_code == 400
    assert (refused.value.detail["code"], refused.value.detail["field"]) == (
        "BAD_FIELD_VALUE",
        field,
    )
    assert planes.inserted == [] and planes.states == [] and planes.mined == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_placed_edge_carries_the_check_flags_of_the_version_it_supports(
    planes: _Planes, verdict: str
) -> None:
    """Fails when an edge a placement writes from a meeting carries no check flags: a
    transcript is not mined again, so its words to check against the recording would
    never be found; or when its flags are found in another version's words than the one
    it supports."""
    from server.memory.domain.lineage import CheckFlag

    seen: list[tuple[str, tuple[Quote, ...]]] = []

    async def flags(fields: Any, quotes: tuple[Quote, ...]) -> tuple[CheckFlag, ...]:
        seen.append((fields["outcome"], quotes))
        return (CheckFlag("number", "half", "outcome", None, 9, 13, None, None, ""),)

    planes.add("decision:other", said=1)
    planes.replies = [_verdict("decision:other", verdict)]
    await _placed(planes.ctx(check_flags=flags), _inp("Spill at half"), _quotes(5), None)
    edge = planes.mined[-1]
    assert [f.text for f in edge.check_flags] == ["half"]
    ((outcome, quotes),) = seen
    stated = "Spill the hash table to disk" if verdict == "same" else "Spill at half"
    assert outcome == stated and quotes == edge.quotes


# --- a decision of another link scope -------------------------------------------------


def _defaults(monkeypatch: pytest.MonkeyPatch, sets: dict[str, list[str]]) -> list[str]:
    """Each namespace's stored default answer set, `sets`; the reads made, one entry per
    namespace read."""
    from server.identity.app import answer_defaults

    reads: list[str] = []

    async def stored(org: str, namespace: str) -> list[str]:
        reads.append(namespace)
        return sets.get(namespace, [])

    async def stored_sets(org: str, namespaces: list[str]) -> dict[str, list[str]]:
        reads.extend(namespaces)
        return {ns: sets[ns] for ns in namespaces if ns in sets}

    monkeypatch.setattr(answer_defaults, "stored", stored)
    monkeypatch.setattr(answer_defaults, "stored_sets", stored_sets)
    return reads


async def test_a_link_scope_is_a_namespace_whose_set_and_the_collections_list_each_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace the collection's set lists is a link scope though its own
    set does not list the collection back: an admin of one namespace would bring another's
    decisions into its mining, and write links into it, by naming it alone."""
    reads = _defaults(
        monkeypatch,
        {"ns": ["ns", "payments", "billing", "unset"], "payments": ["ns"], "billing": ["ops"]},
    )
    assert await placing.link_scopes("o", scope_of("ns")) == ["payments"]
    assert reads == ["ns", "payments", "billing", "unset"]


async def test_link_scopes_that_cannot_be_read_are_told_apart_from_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when unread link scopes read as none: the run would write its candidates
    with no comparison, and no later mining would compare them."""
    from server.identity.app import answer_defaults

    async def unread(org: str, namespace: str) -> list[str]:
        raise RuntimeError("store down")

    monkeypatch.setattr(answer_defaults, "stored", unread)
    assert await placing.link_scopes("o", scope_of("ns")) is None
    _defaults(monkeypatch, {"ns": ["ns"]})
    assert await placing.link_scopes("o", scope_of("ns")) == []


@pytest.mark.parametrize(("verdict", "relation"), [("same", "restates"), ("changes", "revises")])
async def test_a_decision_said_before_in_another_scope_is_linked_from_the_candidate(
    planes: _Planes, verdict: str, relation: str
) -> None:
    """Fails when a candidate that states again or changes a decision of another scope is
    placed onto it, keeps its words in that scope's search trace, or does not own the link
    though it was said later."""
    planes.add("decision:other", said=1)
    planes.replies = [_verdict("d1", verdict)]

    ctx = planes.ctx()
    match = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], _reads(ctx))

    to = decision_address("payments", "decision:other")
    assert match == placing.ScopeMatch("ns", _key(), ScopeLink(relation, to))
    assert planes.search_agents == [EXTRACTOR_AGENT]
    assert [f["id"] for f in json.loads(planes.calls[0])["recorded"]] == ["d1"]
    assert planes.mined == [] and planes.writes == [] and planes.leases == []


async def test_a_decision_said_later_in_another_scope_owns_the_link(planes: _Planes) -> None:
    """Fails when the link names another key than the one the candidate is written under."""
    planes.add("decision:other", said=9)
    ctx = planes.ctx()
    match = await _matched(ctx, "decision:written", _inp(), _quotes(5), ["payments"], _reads(ctx))
    assert match == placing.ScopeMatch(
        "payments",
        "decision:other",
        ScopeLink("restates", decision_address("ns", "decision:written")),
    )


@pytest.mark.parametrize("case", ["no link scope", "gate off", "different", "marked wrong"])
async def test_no_scope_link_without_a_decision_of_another_scope_it_states(
    planes: _Planes, case: str
) -> None:
    planes.add("decision:other", said=1, status="rejected" if case == "marked wrong" else "active")
    if case == "different":
        planes.replies = [_verdict("d1", "different")]
    scopes = [] if case == "no link scope" else ["payments"]
    ctx = planes.ctx(widened=case != "gate off")
    assert await _matched(ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx)) is None
    assert planes.mined == [] and planes.writes == []
    if case != "different":
        assert planes.calls == []


async def test_a_decision_compared_again_owns_the_link_by_its_active_versions_said_time(
    planes: _Planes,
) -> None:
    """Fails when a decision compared again takes its said time from this document's
    quotes rather than its active version's (`said_at`): said after the other scope's
    decision, it owns the link, though this document said it before."""
    planes.add("decision:other", said=9)
    ctx, scopes = planes.ctx(), ["payments"]
    to = ScopeLink("restates", decision_address("payments", "decision:other"))

    match = await _matched(ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx), said_at=_at(12))

    assert match == placing.ScopeMatch("ns", _key(), to)
    by_quotes = await _matched(ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx))
    assert isinstance(by_quotes, placing.ScopeMatch) and by_quotes.owner_key == "decision:other"


@pytest.mark.parametrize(
    ("reply", "why"),
    [(None, ""), ("not a verdict", placing._UNREADABLE)],
    ids=["lost call", "unreadable reply"],
)
async def test_a_scope_comparison_whose_call_was_lost_or_unread_is_deferred(
    planes: _Planes, reply: str | None, why: str
) -> None:
    """Fails when a lost call or an unreadable reply reads as no match: the candidate
    would be written with no comparison, and no later mining would compare it."""
    planes.add("decision:other", said=1)
    planes.replies = [reply]
    ctx = planes.ctx()
    got = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments"], _reads(ctx))
    assert got == why and len(planes.calls) == 1
    assert planes.mined == [] and planes.writes == []


async def test_a_scope_comparison_with_a_scope_that_could_not_be_searched_is_deferred(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link scope that could not be searched is left out: its decision could
    be the one the candidate states, and the comparison would never be made again."""
    from server.memory.app import search

    planes.add("decision:other", said=1)
    searched = search.handle_memory_search

    async def memory_search(inp: Any) -> Any:
        if inp.namespace == "billing":
            raise RuntimeError("store down")
        return await searched(inp)

    monkeypatch.setattr(search, "handle_memory_search", memory_search)
    ctx = planes.ctx()
    got = await _matched(ctx, _key(), _inp(), _quotes(5), ["payments", "billing"], _reads(ctx))
    assert got == placing._UNSEARCHED and planes.calls == []


async def test_the_decisions_of_a_scope_the_candidate_cannot_be_shown_are_handed_back(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the decisions found in a link scope the candidate cannot be shown (not
    every reader of its namespace reads that one) are not handed back, most similar first,
    to ask their own mining to compare them again, so a decision there mined first stays
    unlinked; or when a decision of a scope it was shown, or of one left out only for a
    removal a decision left as it is lacks, is."""

    async def decision_hits(org: str, namespace: str, inp: Any, **kw: Any) -> list[Any]:
        found = {
            "hr": [("decision:h1", 0.9), ("decision:h2", 0.8), ("decision:h3", 0.7)],
            "payments": [("decision:wide", 0.5)],
        }
        return [SimpleNamespace(memory_key=k, similarity=s) for k, s in found[namespace]]

    monkeypatch.setattr(placing, "_decision_hits", decision_hits)
    for key in ("decision:h1", "decision:h2", "decision:h3"):
        planes.add(key, said=1, namespace="hr")
    planes.add("decision:wide", said=1, namespace="payments")
    planes.apart = {"hr"}
    planes.passes = {"payments": PAYMENTS_REMOVED}
    planes.replies = [_verdict("d1", "different")]
    ctx = planes.ctx()
    scopes = ["hr", "payments"]
    got = await placing.scope_match(ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx))
    assert got.match is None and _shown(planes) == [["d1"]]
    hr = [("hr", f"decision:h{n}") for n in (1, 2, 3)]
    assert [(r.namespace, r.memory_key) for r in got.unseen] == hr
    # A decision left as it is that lacks the removal of payments is shown neither scope.
    kept = await placing.scope_match(
        ctx, _key(), _inp(), _quotes(5), scopes, _reads(ctx), fixed_removals=()
    )
    assert kept.match is None and len(planes.calls) == 1
    assert [(r.namespace, r.memory_key) for r in kept.unseen] == hr


def _scope_edge(namespace: str, key: str, uri: str, **over: Any) -> LineageEdge:
    """A live edge from the document `uri` on the decision `key` of `namespace`."""
    edge = replace(_author_edge(uri), key=(namespace, *ME, key), memory_id=f"id-{key}")
    return replace(edge, **over)


async def test_an_ask_reaches_the_one_source_of_each_decision_that_may_be_shown_the_written_one(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the written decision's asks miss the document that is the one source of
    a decision of another scope whose mining may be shown it, so the two stay unlinked;
    reach the document of a decision that mining leaves as it is (one with several
    sources, a frozen one, one whose other edge records a restore, one whose author was
    not read: a comparison made again takes no removal there), of an earlier incarnation
    of it or no longer live, or the documents of a scope that may not be shown the written
    decision or refuses its label, or whose search leaves it out, as it carries a removal
    another namespace holds (no label is derived there); name more than `COMPARE_ASKS`
    decisions for one written decision, those that may be asked counted first; or when an
    ask is sent before every live process keeps it, for a written decision that cannot be
    read, or past a label that cannot be derived yet, which must go up for the run to wait
    and ask again."""
    from server.core import instances
    from server.core.errors import DerivationPendingError, ValidationError
    from server.knowledge.app import decision_mining
    from server.memory.store import decision_sources

    asked: list[tuple[str, list[tuple[str, str, str]]]] = []
    derived: list[tuple[str, tuple[str, ...]]] = []
    fleet = {"ready": True}

    async def ask(org: str, namespace: str, asks: Any) -> None:
        asked.append((namespace, list(asks)))

    async def fleet_at(migration: int) -> bool:
        return fleet["ready"]

    async def label(org: str, target: str, sources: Any) -> LabelSet | None:
        derived.append((target, tuple(s.namespace for s in sources)))
        if target == "ops":
            raise ValidationError("refused")
        if target == "audit":
            raise DerivationPendingError("unread")
        return LabelSet(("ns",), (), "bot", "") if target == "legal" else None

    async def authors(org: str, ns: str, pairs: list[tuple[str, str]], **kw: Any) -> Any:
        # A person wrote the edited decision's content; the unknown one's author is unread.
        by = {"decision:edited": "user:ana"}
        return {k: by.get(k, "") for k, _sha in pairs if k != "decision:unknown"}

    monkeypatch.setattr(decision_mining, "ask_compare", ask)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)
    monkeypatch.setattr(placing, "decision_label", label)
    monkeypatch.setattr(decision_sources, "content_authors", authors)
    planes.add(_key())
    hr = ("one", "pinned", "third", "several", "gone", "edited", "unknown", "restored")
    for name in hr:
        planes.add(f"decision:{name}", namespace="hr", pinned=name == "pinned")
    planes.add("decision:far", namespace="legal")
    planes.add("decision:unread", namespace="ops")
    planes.add("decision:waits", namespace="audit")
    planes.edges = {
        f"decision:{name}": [_scope_edge("hr", f"decision:{name}", f"{name}.md")] for name in hr
    }
    planes.edges["decision:one"].append(
        _scope_edge("hr", "decision:one", "old.md", memory_id="id-earlier")
    )
    planes.edges["decision:several"] = [
        _scope_edge("hr", "decision:several", u, record_ids=("rid-1",)) for u in "ab"
    ]
    planes.edges["decision:gone"] = [_scope_edge("hr", "decision:gone", "gone.md", state="deleted")]
    # A person restored it while away.md is gone: its edge there records the restore.
    planes.edges["decision:restored"].append(
        _scope_edge(
            "hr", "decision:restored", "away.md", state="kept", cause="deleted", kept_by="restored"
        )
    )
    planes.edges["decision:far"] = [_scope_edge("legal", "decision:far", "far.md")]
    planes.edges["decision:unread"] = [_scope_edge("ops", "decision:unread", "ops.md")]

    def rows(*keys: str) -> list[Any]:
        return [planes.decisions[f"decision:{k}"]["row"] for k in keys]

    await placing.ask_compare("o", "ns", {_key(): rows("far", "unread", "one", "pinned", "third")})
    assert asked == [("hr", [("docs", "one.md", "decision:one")])]
    # One label for each namespace asked of, derived from the written decision's row.
    assert derived == [("hr", ("ns",)), ("legal", ("ns",)), ("ops", ("ns",))]

    asked.clear()
    monkeypatch.setattr(placing, "COMPARE_ASKS", 4)
    await placing.ask_compare("o", "ns", {_key(): rows("several", "gone", "edited", "unknown")})
    await placing.ask_compare("o", "ns", {_key(): rows("restored")})
    with pytest.raises(DerivationPendingError):
        await placing.ask_compare("o", "ns", {_key(): rows("waits", "third")})
    await placing.ask_compare("o", "ns", {"decision:unwritten": rows("one")})
    fleet["ready"] = False
    await placing.ask_compare("o", "ns", {_key(): rows("one")})
    assert asked == []

    fleet["ready"] = True
    derived.clear()
    written = planes.decisions[_key()]["row"]
    written.reach_removed = ["legal#0:everyone"]
    await placing.ask_compare("o", "ns", {_key(): rows("one")})
    assert (asked, derived) == ([], [])
    written.reach_removed = ["hr#0:everyone"]
    await placing.ask_compare("o", "ns", {_key(): rows("one")})
    assert asked == [("hr", [("docs", "one.md", "decision:one")])]

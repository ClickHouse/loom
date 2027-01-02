"""What the decision cascade does once a key has its verdict
(`server.memory.app.decision_cascade_acts`), over fakes of the edge store, the tombstone
write and the purge: a retire tombstones exactly with no content refusal and writes own
edges only; a contended edge write leaves the key, and a retire or drop that an erasure
scrub overtook leaves the stamp for the purge; a keep under a privacy cause empties the
quotes and marks the earlier edges; a keep under a pin after a person's restore leaves the
restore on the edges, so the row stays once unpinned, and a restore one own edge records
is read whichever edge comes first, a person's restore holds once one of its documents is
back, mined again before or after the next pass or restored, and deleted again, while a
row a document's restore brought back is purged under an earlier mark; a judge records the
version judged; a drop names own edges only and leaves a PR's edge after another hand's
delete; a PR's address reads live; a privacy delete's first phase stamps and tombstones
with no audit row, its second purges by the record's deadline and leaves an unconfirmed
key; a tombstoned head that holds a procedure loses its run ledger inside the cascade's
journal path; a pass over a mirror purges a pinned decision the rolling leg stamped and
hands none on; a decision a labelled write stored in the derived shadow is judged by its
row there, whole, and a row there beside the namespace's is judged apart from it; a
provider's terms purge the rows derived from a decision under the namespace's name and its
derived shadow's, each name's in a call of its own; the public counts (the kill switch:
tests/unit/test_decision_cascade_backfill.py)."""

from __future__ import annotations

import contextlib
import itertools
import json
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import audit_label, governance_journal
from server.core.naming import key_names, shadow_of
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import Removal
from server.memory.api.models_crud import MemoryRestoreOutput
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.app import decision_governing, decision_purge
from server.memory.app.decision_purge import DerivedPurge
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG, window_tag
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import CASCADE_ACTOR, EXTRACTOR_AGENT, LineageEdge, Verdict
from server.memory.domain.provenance import pipeline_actor_var
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.upstream import Edge
from server.memory.store import DecisionRecord, decision_sources, rows
from server.memory.store.decision_purge import Held
from server.memory.store.decision_sources import Candidate
from server.observability import audit
from server.workers.status import PUBLIC_COUNTS
from tests.unit._audit_served import served_with_and_without
from tests.unit.ch_fake import RecordingCH

NS = "eng"
KEY = "decision:k1"
M2, M1 = "00000000-0000-0000-0000-0000000000b2", "00000000-0000-0000-0000-0000000000b1"
T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
NOW = T0 + timedelta(hours=1)


def _head(**over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="acme",
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=KEY,
        memory_id=M2,
        version=9,
        status="active",
        tombstoned_at=None,
        source_trace="",
        tags=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


def _edge(uri: str, memory_id: str = M2, **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="acme",
        key=(NS, EXTRACTOR_AGENT, "-", "-", KEY),
        doc_namespace="docs",
        source_uri=uri,
        memory_id=memory_id,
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
    )
    base.update(over)
    return LineageEdge(**base)


class _Store:
    """The edge writes and the tombstone, recorded; `short` makes the next edge write
    answer one edge fewer than it was given, and `lose_live` makes every write of `live`
    edges land none (recorded as `set_edge_state_lost`). The decision stated nothing under the
    namespace's name (`stated_by_key`), so a delete under a row kept beside the head redacts
    nothing there."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.short = False
        self.lose_live = False
        self.confirmed: int | None = None
        self.stored: dict[Any, list[LineageEdge]] = {}
        # The pipeline actor each purge ran under: the one its lineage link sends carry.
        self.purge_actors: list[str] = []
        # The namespace of each head tombstoned that names one.
        self.tombstoned: list[str] = []

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            if self.lose_live and kw["state"] == "live":
                self.calls.append(("set_edge_state_lost", ([e.source_uri for e in edges], kw)))
                return 0
            self.calls.append(("set_edge_state", ([e.source_uri for e in edges], kw)))
            if self.short:
                self.short = False
                return len(edges) - 1
            return len(edges)

        async def drop_edges(org: str, edges: Any, **kw: Any) -> None:
            self.calls.append(("drop_edges", [e.source_uri for e in edges]))

        async def tombstone(head: Any, **kw: Any) -> None:
            self.calls.append(("tombstone", kw))
            if (ns := getattr(head, "namespace", None)) is not None:
                self.tombstoned.append(ns)

        async def retire_derived(head: Any, **kw: Any) -> None:
            self.calls.append(("retire_derived", kw))

        async def announce(events: Any) -> None:
            self.calls.append(("announce", [name for name, _ in events]))

        async def purge(org: str, keys: Any, **kw: Any) -> int:
            self.calls.append(("purge_decisions", (list(keys), kw)))
            self.purge_actors.append(pipeline_actor_var.get())
            return len(keys) if self.confirmed is None else self.confirmed

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: self.stored.get(k, []) for k in keys}

        async def unmarked(org: str, ns: str, key: str, edges: Any) -> bool:
            return True

        async def stated(org: str, key: Any) -> decision_purge.Stated:
            return decision_purge.Stated([], [])

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
            yield

        from server.memory.app import handlers

        monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
        monkeypatch.setattr(acts.store, "drop_edges", drop_edges)
        monkeypatch.setattr(acts.store, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(acts.decision_current, "unmark_source_gone", unmarked)
        monkeypatch.setattr(acts.decision_purge, "stated_by_key", stated)
        monkeypatch.setattr(acts, "review_lease", lease)
        monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
        monkeypatch.setattr(handlers, "_retire_derived", retire_derived)
        monkeypatch.setattr(acts.webhooks, "announce", announce)
        monkeypatch.setattr(acts, "memory_change", lambda head, version: {})
        monkeypatch.setattr(acts, "version_over", lambda head: int(head.version) + 1)
        monkeypatch.setattr(acts.decision_purge, "purge_decisions", purge)

    def named(self, name: str) -> list[Any]:
        return [args for call, args in self.calls if call == name]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Store:
    return _Store(monkeypatch)


def _batch(
    head: Any, edges: list[LineageEdge], *, gone: set[str], causes: dict[str, Any] | None = None
) -> acts.Batch:
    return acts.Batch(
        org="acme",
        namespace=NS,
        pass_id="p1",
        heads={KEY: head} if head is not None else {},
        edges={KEY: edges},
        live=lambda ref: ref[1] not in gone,
        causes={(KEY, "docs", uri): c for uri, c in (causes or {}).items()},
        counts=Counter(),
    )


def test_the_public_counts_are_the_workers() -> None:
    assert dc.PUBLIC == PUBLIC_COUNTS["decision_cascade"]


@pytest.mark.asyncio
async def test_a_retire_tombstones_exactly_with_no_refusal_and_writes_own_edges(
    fake: _Store,
) -> None:
    """Fails when the tombstone refuses the content (a restored document could never be
    mined again), is not exact over the head read, or when an earlier incarnation's edge
    is rewritten with the head's state."""
    edges = [_edge("a.md"), _edge("b.md"), _edge("old.md", M1, state="retired")]
    batch = _batch(_head(), edges, gone={"a.md", "b.md", "old.md"})
    assert await acts.act(batch, KEY, Verdict("retire", "deleted"))
    (tomb,) = fake.named("tombstone")
    assert tomb == {
        "version": 10,
        "trace": "decision_cascade:deleted",
        "refuse_value": False,
        "exact": True,
    }
    assert fake.named("retire_derived") == [
        {"version": 10, "op": "decision.cascade", "keep_runs": False}
    ]
    assert fake.named("announce") == [["memory.tombstoned"]]
    (write,) = fake.named("set_edge_state")
    assert write == (
        ["a.md", "b.md"],
        {"state": "retired", "cause": "deleted", "pass_id": "p1", "judged_version": 10},
    )
    assert batch.counts == Counter(retired=1)
    (subject,) = batch.subjects
    assert (subject["action"], subject["reason"], subject["memory_id"]) == (
        "retired",
        "source_removed:deleted",
        M2,
    )


@pytest.mark.asyncio
async def test_a_contended_edge_write_leaves_the_key_uncounted(fake: _Store) -> None:
    fake.short = True
    batch = _batch(_head(), [_edge("a.md"), _edge("b.md")], gone={"a.md", "b.md"})
    assert not await acts.act(batch, KEY, Verdict("retire", "deleted"))
    assert batch.counts == Counter() and batch.subjects == []


@pytest.mark.asyncio
async def test_a_retire_the_tombstone_already_holds_writes_only_the_edges(fake: _Store) -> None:
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    batch = _batch(head, [_edge("a.md")], gone={"a.md"})
    assert await acts.act(batch, KEY, Verdict("retire", "deleted", memory_write=False))
    assert fake.named("tombstone") == []
    assert fake.named("set_edge_state")[0][1]["judged_version"] == 9


@pytest.mark.parametrize(
    ("cause", "scrub"), [("retention", True), ("deleted", False)], ids=["privacy", "restorable"]
)
@pytest.mark.asyncio
async def test_a_keep_empties_the_quotes_only_under_a_privacy_cause(
    fake: _Store, cause: str, scrub: bool
) -> None:
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"})
    assert await acts.act(batch, KEY, Verdict("keep", cause, kept_by="pinned"))
    (write,) = fake.named("set_edge_state")
    assert write[1]["state"] == "kept" and write[1]["kept_by"] == "pinned"
    assert write[1]["scrub_text"] is scrub and write[1]["judged_version"] == 9
    assert batch.counts == Counter(kept=1)
    assert batch.subjects[0]["action"] == "kept"


@pytest.mark.asyncio
async def test_a_keep_marks_an_earlier_edge_its_document_s_privacy_removal_gives(
    fake: _Store,
) -> None:
    """Fails when a pinned row keeps the quotes of an earlier incarnation's document
    removed for privacy."""
    edges = [_edge("a.md"), _edge("old.md", M1, state="retired", cause="deleted")]
    batch = _batch(_head(), edges, gone={"a.md", "old.md"}, causes={"old.md": ("retention", T0)})
    assert await acts.act(batch, KEY, Verdict("keep", "deleted", kept_by="pinned"))
    writes = {tuple(uris): kw for uris, kw in fake.named("set_edge_state")}
    assert writes[("old.md",)] == {
        "state": "kept",
        "cause": "retention",
        "kept_by": "pinned",
        "pass_id": "p1",
        "judged_version": 9,
        "scrub_text": True,
    }
    assert writes[("a.md",)]["scrub_text"] is False


@pytest.mark.asyncio
async def test_a_judge_records_the_version_on_each_own_edge_state_group(fake: _Store) -> None:
    edges = [
        _edge("a.md", judged_version=0),
        _edge("b.md", judged_version=0),
        _edge("c.md", state="kept", cause="deleted", kept_by="pinned", judged_version=0),
        _edge("old.md", M1, judged_version=0),
    ]
    batch = _batch(_head(), edges, gone=set())
    assert await acts.act(batch, KEY, Verdict("judge", ""))
    assert sorted(fake.named("set_edge_state")) == [
        (
            ["a.md", "b.md"],
            {"state": "live", "cause": "", "kept_by": "", "pass_id": "p1", "judged_version": 9},
        ),
        (
            ["c.md"],
            {
                "state": "kept",
                "cause": "deleted",
                "kept_by": "pinned",
                "pass_id": "p1",
                "judged_version": 9,
            },
        ),
    ]
    assert batch.counts == Counter(judged=1) and batch.subjects == []


@pytest.mark.asyncio
async def test_a_drop_names_own_edges_only(fake: _Store) -> None:
    head = _head(tombstoned_at=T0, source_trace="")
    edges = [_edge("a.md"), _edge("old.md", M1)]
    assert await acts.act(_batch(head, edges, gone=set()), KEY, Verdict("drop", ""))
    assert fake.named("drop_edges") == [["a.md"]]


def test_a_pr_address_reads_live_with_no_document() -> None:
    """A document with no head, or a deleted one, is gone. A PR's address with no
    document row and no privacy record is live; a document stored at one reads as the
    document, and so does one a privacy removal purged."""
    pr, stored, purged = (("code", f"pr:github.com/acme/shop#{n}") for n in (7, 8, 9))
    deleted = HeadFacts(2, True, T0, "-", "d1", 1, {}, ())
    facts = {("docs", "b.md"): deleted, stored: deleted}
    record = Removal("r1", "privacy", "retention", "purged", "", "", None, (), "")
    records = {pr: [replace(record, kind="restorable")], purged: [record]}
    assert dc._doc_live(facts, records, pr)
    assert not dc._doc_live(facts, records, ("docs", "a.md"))
    assert not dc._doc_live(facts, records, ("docs", "b.md"))
    assert not dc._doc_live(facts, records, stored)
    assert not dc._doc_live(facts, records, purged)
    assert dc._doc_live({stored: deleted._replace(deleted=False, superseded_at=None)}, {}, stored)


@pytest.mark.asyncio
async def test_a_drop_after_another_hands_delete_leaves_a_pr_edge(fake: _Store) -> None:
    """R4 keeps a PR's edge, by which read-back tells a person's delete; R2, with no row
    left, drops it with the rest. A gone document at a PR's address is dropped under R4
    too, or its live edge would select the key again every pass."""
    pr = "pr:github.com/acme/shop#7"
    edges = [_edge("a.md"), _edge(pr)]
    head = _head(tombstoned_at=T0, source_trace="")
    assert await acts.act(_batch(head, edges, gone={"a.md"}), KEY, Verdict("drop", ""))
    assert await acts.act(_batch(None, edges, gone={"a.md"}), KEY, Verdict("drop", ""))
    assert await acts.act(_batch(head, edges, gone={"a.md", pr}), KEY, Verdict("drop", ""))
    assert fake.named("drop_edges") == [["a.md"], ["a.md", pr], ["a.md", pr]]


def test_another_hands_delete_of_a_decision_on_a_rolling_copy_keeps_its_edges() -> None:
    """R4w reads the row's window tag: a person's delete of a decision resting on a
    rolling copy retires its own live edges with no memory write, whether or not its
    document is gone, for the rolling leg to stamp, where any other row's are dropped
    (R4)."""
    edges = [_edge("a.md")]
    causes = {"a.md": ("deleted", T0)}

    def verdict(**over: Any) -> Verdict | None:
        head = _head(tombstoned_at=T0, source_trace="", **over)
        batch = _batch(head, edges, gone={"a.md"}, causes=causes)
        return acts.verdict_of(batch, KEY, {}, set(), NOW)[0]

    assert verdict() == Verdict("drop")
    assert verdict(tags=[window_tag(T0)]) == Verdict("retire", "deleted", memory_write=False)


@pytest.mark.parametrize(
    ("trace", "reason"),
    [("", acts.WINDOW_DELETE), ("decision_cascade:deleted", "source_removed:deleted")],
    ids=["R4w", "R5"],
)
@pytest.mark.asyncio
async def test_a_retire_after_another_hands_delete_is_audited_as_that_delete(
    fake: _Store, trace: str, reason: str
) -> None:
    """Fails when R4w's retire, which follows a person's delete of a row resting on a
    rolling copy whether or not a source of it is gone, is audited as a source removal:
    with every document live its cause is empty. R5's, which finishes the cascade's own
    retire, still names the removal."""
    head = _head(tombstoned_at=T0, source_trace=trace, tags=[window_tag(T0)])
    gone = {"a.md"} if trace else set()
    batch = _batch(head, [_edge("a.md")], gone=gone, causes={"a.md": ("deleted", T0)})
    cause = "deleted" if trace else ""
    assert await acts.act(batch, KEY, Verdict("retire", cause, memory_write=False))
    assert fake.named("tombstone") == []
    assert [s["reason"] for s in batch.subjects] == [reason]


@pytest.mark.asyncio
async def test_a_failed_act_is_noted_and_leaves_the_key(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures: list[str] = []
    monkeypatch.setattr(acts.pass_context, "note_failure", lambda e, what: failures.append(what))

    async def down(*_: Any, **__: Any) -> int:
        raise RuntimeError("store down")

    monkeypatch.setattr(acts.store, "set_edge_state", down)
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"})
    assert not await acts.act(batch, KEY, Verdict("retire", "deleted"))
    assert failures == ["retire"]


@pytest.mark.asyncio
async def test_privacy_phase_one_stamps_every_unmarked_edge_and_tombstones_without_audit(
    fake: _Store,
) -> None:
    edges = [
        _edge("a.md"),
        _edge("old.md", M1, state="retired", cause="deleted"),
        _edge("x.md", state="kept", kept_by="pinned"),
        _edge("e.md", cause="erasure"),
    ]
    batch = _batch(_head(), edges, gone={"a.md", "old.md"})
    done = await acts.retire_for_privacy(batch, [(KEY, Verdict("delete", "retention"))])
    assert done == {KEY}
    writes = fake.named("set_edge_state")
    assert sorted(writes) == [
        (["a.md"], {"state": "live", "cause": "retention", "kept_by": "", "pass_id": "p1"}),
        (["old.md"], {"state": "retired", "cause": "retention", "kept_by": "", "pass_id": "p1"}),
    ]
    assert fake.named("tombstone")[0]["trace"] == "decision_cascade:privacy:retention"
    assert fake.named("tombstone")[0]["refuse_value"] is False
    assert batch.subjects == [] and batch.counts == Counter(privacy_retired=1)


@pytest.mark.parametrize("route", ["retire", "privacy delete"])
@pytest.mark.asyncio
async def test_a_tombstoned_procedure_loses_its_run_ledger_inside_the_cascades_journal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None], route: str
) -> None:
    """A head of the cascade can hold a procedure: `memory.set` under the extractor's
    identity keeps the key's memory id, so its edges stay the row's own, and stores the
    caller's type, and the cascade reads heads by identity with no type filter. Either
    tombstone of such a head, a retire's or a privacy delete's first phase, deletes the
    procedure's run ledger inside the cascade's journal path."""
    from server.memory.app import handlers

    store = RecordingCH(strict=False).on("FROM loom.procedure_runs", [{"n": 3}])
    store.install(monkeypatch, "server.memory.app.handlers")
    at_delete: list[frozenset[str]] = []
    send = store.execute

    async def execute(sql: str, *args: Any, **kw: Any) -> None:
        if "loom.procedure_runs" in sql:
            at_delete.append(governance_journal.scope_tables())
        await send(sql, *args, **kw)

    monkeypatch.setattr(store, "execute", execute)
    census_guard(store)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def every_edge(edges: Any, **_: Any) -> int:
        return len(edges)

    monkeypatch.setattr(handlers, "_write_tombstone_row", nothing)
    monkeypatch.setattr(acts.webhooks, "announce", nothing)
    monkeypatch.setattr(acts.store, "set_edge_state", every_edge)
    monkeypatch.setattr(acts, "memory_change", lambda head, version: {})
    monkeypatch.setattr(acts, "version_over", lambda head: int(head.version) + 1)
    procedure = rows.MemoryRow(
        org="acme",
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=KEY,
        memory_type="procedural",
        value="{}",
        confidence=1.0,
        version=9,
        created_at=T0.replace(tzinfo=None),
        memory_id=M2,
        pinned=False,
        expires_at=None,
    )
    batch = _batch(procedure, [_edge("a.md")], gone={"a.md"})
    if route == "retire":
        assert await acts.act(batch, KEY, Verdict("retire", "deleted"))
    else:
        assert await acts.retire_for_privacy(batch, [(KEY, Verdict("delete", "retention"))]) == {
            KEY
        }

    assert governance_journal.bypasses() == []
    assert at_delete == [governance_journal.REMOVAL_PATHS["decision.cascade"].tables]
    (sent,) = store.statements("ALTER TABLE loom.procedure_runs DELETE", kind="execute")
    assert sent.params == {"org": "acme", "ns": NS, "key": KEY}
    # Outside the cascade's path the guard refuses the same delete.
    with pytest.raises(governance_journal.GovernanceBypass, match="loom.procedure_runs"):
        await memory_repo.delete_procedure_runs_by_key("acme", NS, KEY)


@pytest.mark.asyncio
async def test_a_key_waiting_on_its_purge_is_done_again_without_counting_a_phase_one(
    fake: _Store,
) -> None:
    """Every edge already carries the privacy cause and the head is tombstoned: the key is
    ready for its purge, and nothing was written, so `privacy_retired` stays 0. Fails when
    each pass that waits on the mutations counts the key again."""
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:privacy:retention")
    batch = _batch(head, [_edge("a.md", cause="retention")], gone={"a.md"})
    done = await acts.retire_for_privacy(batch, [(KEY, Verdict("delete", "retention"))])
    assert done == {KEY}
    assert fake.calls == [] and batch.counts == Counter()


@pytest.mark.asyncio
async def test_a_privacy_mark_that_lands_short_leaves_the_key_uncounted(fake: _Store) -> None:
    fake.short = True
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"})
    assert await acts.retire_for_privacy(batch, [(KEY, Verdict("delete", "retention"))]) == set()
    assert fake.named("tombstone") == [] and batch.counts == Counter()


def test_the_purge_is_due_by_the_record_s_deadline_else_the_tombstone_s() -> None:
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"}, causes={"a.md": ("retention", T0)})
    assert acts.due_by(batch, [KEY], NOW) == T0 + PURGE_DUE_BY
    marked = _head(
        tombstoned_at=T0 - timedelta(hours=2), source_trace=acts.cascade_privacy_trace("erasure")
    )
    batch = _batch(marked, [_edge("a.md", cause="erasure")], gone=set())
    assert acts.due_by(batch, [KEY], NOW) == T0 - timedelta(hours=2) + PURGE_DUE_BY
    batch = _batch(_head(), [_edge("a.md", cause="erasure")], gone=set())
    assert acts.due_by(batch, [KEY], NOW) == NOW + PURGE_DUE_BY


@pytest.mark.asyncio
async def test_phase_two_purges_by_cause_in_the_window_and_leaves_the_unconfirmed(
    fake: _Store,
) -> None:
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"}, causes={"a.md": ("retention", T0)})
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", "retention"))], NOW) == []
    ((keys, kw),) = fake.named("purge_decisions")
    assert keys == [(NS, EXTRACTOR_AGENT, "-", "-", KEY)]
    assert kw == {
        "cause": "retention",
        "pass_id": "p1",
        "vectors": "window",
        "due_by": T0 + PURGE_DUE_BY,
        "kept_there": {},
    }
    assert fake.purge_actors == [CASCADE_ACTOR]
    assert batch.counts == Counter(deleted=1)
    assert batch.subjects[0]["reason"] == "source_removed:retention"

    fake.confirmed = 0
    fake.stored[(NS, EXTRACTOR_AGENT, "-", "-", KEY)] = [_edge("a.md", cause="retention")]
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"}, causes={"a.md": ("retention", T0)})
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", "retention"))], NOW) == [KEY]
    assert batch.counts == Counter() and batch.subjects == []


def _frozen_head(**over: Any) -> SimpleNamespace:
    """A served head with the fields the frozen rule reads; pinned unless `over` says."""
    base: dict[str, Any] = dict(
        pinned=True,
        verified_by="",
        verified_sha256="",
        content_sha256="sha",
        value="Decided.",
        tags=["decision"],
    )
    base.update(over)
    return _head(**base)


async def _keep_by_rule(batch: acts.Batch) -> Verdict:
    """The verdict `decide` gives the batch's key (the extractor wrote its text), run."""
    verdict, _frozen = acts.verdict_of(
        batch, KEY, {KEY: "worker:knowledge-source-sync"}, set(), NOW
    )
    assert verdict is not None and verdict.action == "keep", verdict
    assert await acts.act(batch, KEY, verdict)
    return verdict


@pytest.mark.asyncio
async def test_a_keep_under_an_earlier_mark_alone_writes_only_the_earlier_edge(
    fake: _Store,
) -> None:
    """A pinned m2 whose own document is live, kept (R8) because its earlier document
    was removed for privacy. Fails when the own edge is written `kept` under that cause
    with its quotes emptied: it would read "source gone" with its document live, and the
    kept arm would select the key every pass."""
    edges = [_edge("b.md", judged_version=2), _edge("a.md", M1, state="retired", cause="deleted")]
    batch = _batch(_frozen_head(), edges, gone={"a.md"}, causes={"a.md": ("retention", T0)})
    verdict = await _keep_by_rule(batch)
    assert (verdict.cause, verdict.kept_by) == ("retention", "pinned")
    assert fake.named("set_edge_state") == [
        (
            ["a.md"],
            {
                "state": "kept",
                "cause": "retention",
                "kept_by": "pinned",
                "pass_id": "p1",
                "judged_version": 9,
                "scrub_text": True,
            },
        )
    ]
    (subject,) = batch.subjects
    assert subject["action"] == "kept" and subject["address_sha256"] == acts.address_sha256("a.md")
    # As stored after the keep, the key decides to the same keep and writes nothing.
    fake.calls.clear()
    kept = replace(edges[1], state="kept", cause="retention", kept_by="pinned", judged_version=9)
    batch = _batch(
        _frozen_head(), [edges[0], kept], gone={"a.md"}, causes={"a.md": ("retention", T0)}
    )
    await _keep_by_rule(batch)
    assert fake.calls == [] and batch.subjects == []


@pytest.mark.asyncio
async def test_a_keep_releases_an_own_edge_whose_document_is_back(fake: _Store) -> None:
    """The own edge was kept while its document was gone; the document is back while an
    earlier mark still keeps the row (R8, not R11). Fails when the own edge stays `kept`
    at a live document, which the kept arm selects every pass."""
    edges = [
        _edge("b.md", state="kept", cause="deleted", kept_by="pinned"),
        _edge("a.md", M1, state="kept", cause="retention", kept_by="pinned", judged_version=9),
    ]
    batch = _batch(_frozen_head(), edges, gone={"a.md"}, causes={"a.md": ("retention", T0)})
    await _keep_by_rule(batch)
    assert fake.named("set_edge_state") == [
        (["b.md"], {"state": "live", "pass_id": "p1", "judged_version": 9})
    ]
    assert batch.subjects == []


@pytest.mark.asyncio
async def test_a_keep_by_a_restore_stamps_an_earlier_edge_removed_for_privacy(
    fake: _Store,
) -> None:
    """R8 whose frozen reason is a person's restore (an own `kept` edge, `restored`),
    every own document gone, and an earlier document removed for privacy. Fails when the
    earlier edge keeps its quotes of the removed document, which the privacy arm then
    selects every pass."""
    edges = [
        _edge("b.md", state="kept", cause="deleted", kept_by="restored", judged_version=9),
        _edge("a.md", M1, state="retired", cause="deleted"),
    ]
    batch = _batch(
        _frozen_head(pinned=False), edges, gone={"a.md", "b.md"}, causes={"a.md": ("retention", T0)}
    )
    verdict = await _keep_by_rule(batch)
    assert verdict.kept_by == "restored"
    # Both under the earlier document's privacy cause, so one write, quotes emptied.
    assert fake.named("set_edge_state") == [
        (
            ["b.md", "a.md"],
            {
                "state": "kept",
                "cause": "retention",
                "kept_by": "restored",
                "pass_id": "p1",
                "judged_version": 9,
                "scrub_text": True,
            },
        )
    ]
    assert batch.subjects[0]["action"] == "restored"


@pytest.mark.asyncio
async def test_a_restored_row_whose_document_is_back_under_an_earlier_mark_is_purged(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keep above, once the own document is restored: a person's restore froze the
    row only while that document was gone, so the earlier document's privacy removal
    purges it now (R9). Fails when the keep turns the own edge `live` and leaves the row
    served with the mark and no freeze, which no arm selects again until the row moves."""

    async def mutations_behind() -> bool:
        return False

    monkeypatch.setattr(dc.decision_purge, "mutations_behind", mutations_behind)
    edges = [
        _edge("b.md", state="kept", cause="retention", kept_by="restored", judged_version=9),
        _edge("a.md", M1, state="kept", cause="retention", kept_by="restored", judged_version=9),
    ]
    causes = {"a.md": ("retention", T0)}
    batch = _batch(_frozen_head(pinned=False), edges, gone={"a.md"}, causes=causes)
    row = dc.Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=False)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: "worker:knowledge-source-sync"}, set(), res)
    assert fake.named("tombstone")[0]["trace"] == "decision_cascade:privacy:retention"
    assert fake.named("set_edge_state") == []  # both edges carry the cause already
    ((keys, kw),) = fake.named("purge_decisions")
    assert keys == [(NS, EXTRACTOR_AGENT, "-", "-", KEY)] and kw["due_by"] == T0 + PURGE_DUE_BY
    assert [s["action"] for s in batch.subjects] == ["deleted"]
    assert res.left == 0


@pytest.mark.asyncio
async def test_a_row_a_document_restore_brought_back_is_purged_under_an_earlier_mark(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision mined from b.md and c.md, both deleted, so the cascade retired it (R10),
    every own edge `retired`. `knowledge.restore` of c.md brought the row back and turned
    c.md's edge live; b.md's stays `retired` while b.md is gone. An earlier row's document
    is then removed for privacy. No person restored the row with `memory.restore`, which
    leaves every own edge `retired`, and no one stands behind it, so R9 purges it. Fails
    when R8 reads b.md's `retired` edge as a person's restore and keeps the row, writing
    that edge `kept` for a restore no one made."""

    async def mutations_behind() -> bool:
        return False

    monkeypatch.setattr(dc.decision_purge, "mutations_behind", mutations_behind)
    edges = [
        _edge("b.md", state="retired", cause="deleted", judged_version=9),
        _edge("c.md", judged_version=9),
        _edge("a.md", M1, state="retired", cause="deleted"),
    ]
    causes = {"b.md": ("deleted", T0), "a.md": ("retention", T0)}
    batch = _batch(_frozen_head(pinned=False), edges, gone={"a.md", "b.md"}, causes=causes)
    authors = {KEY: "worker:knowledge-source-sync"}
    verdict, _frozen = acts.verdict_of(batch, KEY, authors, set(), NOW)
    assert verdict == Verdict("delete", "retention")
    row = dc.Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=False)
    await dc._decide_batch(batch, [row], authors, set(), dc.SweepResult())
    assert fake.named("tombstone")[0]["trace"] == "decision_cascade:privacy:retention"
    ((keys, _kw),) = fake.named("purge_decisions")
    assert keys == [(NS, EXTRACTOR_AGENT, "-", "-", KEY)]
    assert [s["action"] for s in batch.subjects] == ["deleted"]


def _as_written(edges: list[LineageEdge], writes: list[Any]) -> list[LineageEdge]:
    """`edges` as stored after the recorded edge writes, each at its next version: a write
    replaces the state, cause and `kept_by` (both '' when it names none), and the judged
    version when it names one."""
    for uris, kw in writes:
        fields = {
            "state": kw["state"],
            "cause": kw.get("cause", ""),
            "kept_by": kw.get("kept_by", ""),
        }
        if isinstance(kw.get("judged_version"), int):
            fields["judged_version"] = kw["judged_version"]
        edges = [
            replace(e, **fields, version=e.version + 1) if e.source_uri in uris else e
            for e in edges
        ]
    return edges


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edges", "gone", "cause"),
    [
        (
            [_edge("b.md", state="kept", cause="deleted", kept_by="restored", judged_version=9)],
            {"b.md"},
            "deleted",
        ),
        (
            [
                _edge(
                    "b.md", state="kept", cause="retention", kept_by="restored", judged_version=9
                ),
                _edge(
                    "a.md",
                    M1,
                    state="kept",
                    cause="retention",
                    kept_by="restored",
                    judged_version=9,
                ),
            ],
            {"a.md", "b.md"},
            "retention",
        ),
    ],
    ids=["removed", "privacy"],
)
async def test_a_restored_row_stays_after_a_pin_and_its_unpin(
    fake: _Store, edges: list[LineageEdge], gone: set[str], cause: str
) -> None:
    """A person restored the row while its document is gone (its own edge `kept`,
    `restored`, judged at version 9), then pinned it (version 10) and unpinned it
    (version 11). The pin keeps the restore on the edges, and the row stays after the
    unpin. Fails when the keep under the pin rewrites the edges `kept_by = pinned`: once
    unpinned nothing freezes the row, so R10 retires it, or, under the earlier document's
    privacy removal, R9 purges it."""
    causes = {uri: (cause, T0) for uri in gone}
    pinned = _batch(_frozen_head(version=10), edges, gone=gone, causes=causes)
    under_pin = await _keep_by_rule(pinned)
    stored = _as_written(edges, fake.named("set_edge_state"))
    fake.calls.clear()
    unpinned = _batch(_frozen_head(pinned=False, version=11), stored, gone=gone, causes=causes)
    assert (await _keep_by_rule(unpinned)).kept_by == "restored"
    assert fake.named("tombstone") == [] and fake.named("purge_decisions") == []
    # The pin kept the restore on the edges, and reported no new keep.
    assert under_pin.kept_by == "restored" and pinned.subjects == []
    assert {(e.kept_by, e.judged_version) for e in stored} == {("restored", 10)}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["m.md", "b.md"])
async def test_a_restore_an_own_edge_records_is_read_whichever_edge_comes_first(
    fake: _Store, first: str
) -> None:
    """A row a person restored while its documents are gone, one own edge kept for the
    restore and another kept for a version a person attested, is judged whole. Fails when
    the frozen rule reads the first `kept` own edge alone: with the other edge first it
    finds nothing frozen, and R10 retires the row a person restored."""
    edges = [
        _edge("m.md", state="kept", cause="deleted", kept_by="attested", judged_version=9),
        _edge("b.md", state="kept", cause="deleted", kept_by="restored", judged_version=9),
    ]
    edges.sort(key=lambda e: e.source_uri != first)
    causes = {uri: ("deleted", T0) for uri in ("m.md", "b.md")}
    batch = _batch(_frozen_head(pinned=False), edges, gone={"m.md", "b.md"}, causes=causes)
    assert (await _keep_by_rule(batch)).kept_by == "restored"
    assert fake.named("tombstone") == []


def _retired_twice() -> list[LineageEdge]:
    """The own edges of a decision mined from a.md and b.md, both deleted, which the
    cascade retired (R10)."""
    return [
        _edge("a.md", state="retired", cause="deleted", judged_version=8),
        _edge("b.md", state="retired", cause="deleted", judged_version=8),
    ]


CAUSES_TWICE = {uri: ("deleted", T0) for uri in ("a.md", "b.md")}


@pytest.mark.asyncio
async def test_a_restore_with_a_document_back_holds_once_it_is_mined_again_and_deleted(
    fake: _Store,
) -> None:
    """a.md is ingested again, and a person restores the decision with memory.restore,
    which writes no edge. The next pass keeps the restore on b.md's edge and turns a.md's
    live (R8); a.md is then mined again, which leaves a kept edge as it is, and deleted,
    and the row stays. Fails when R8 waits for a privacy mark: the pass answers `none`,
    the mining turns a.md's `retired` edge live, and once a.md is gone again R10 retires
    the row a person restored."""
    head = _frozen_head(pinned=False)
    edges = _retired_twice()
    back = _batch(head, edges, gone={"b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(back) == Verdict("keep", "deleted", "restored")
    stored = _as_written(edges, fake.named("set_edge_state"))
    assert [(e.source_uri, e.state, e.kept_by) for e in stored] == [
        ("a.md", "live", ""),
        ("b.md", "kept", "restored"),
    ]
    fake.calls.clear()
    fresh = {e.source_uri: replace(e, state="live", cause="", doc_revision=2) for e in stored}
    restored = acts.decision_lineage.restore_marked_by(head, stored)
    assert not acts.decision_lineage.edge_wanted(stored[1], head, fresh["b.md"], restored=restored)
    stored = [
        fresh[e.source_uri]
        if acts.decision_lineage.edge_wanted(e, head, fresh[e.source_uri], restored=restored)
        else e
        for e in stored[:1]
    ] + stored[1:]
    gone_again = _batch(head, stored, gone={"a.md", "b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(gone_again) == Verdict("keep", "deleted", "restored")
    assert fake.named("tombstone") == []


@pytest.mark.asyncio
async def test_a_restore_holds_when_a_document_back_is_mined_before_the_next_pass(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a.md is ingested again, and a person restores the decision with memory.restore,
    which writes no edge. a.md is mined before the cascade's next pass: the mining leaves
    its `retired` edge as it is, since the own edges mark the restore, so the pass keeps
    the restore on b.md's edge and turns a.md's live (R8), and once a.md is deleted again
    the row stays. Fails when the mining turns a.md's `retired` edge live: the edges then
    mark no restore, and R10 retires the row a person restored."""
    head = _frozen_head(pinned=False)
    edges = _retired_twice()
    fake.stored = {edges[0].key: edges}
    mined: list[LineageEdge] = []

    async def rewrite_edges(pairs: Any, **kw: Any) -> list[LineageEdge]:
        mined.extend(e for e, _version in pairs)
        return []

    async def write_edges(new: Any, **kw: Any) -> None:
        mined.extend(new)

    monkeypatch.setattr(acts.store, "rewrite_edges", rewrite_edges)
    monkeypatch.setattr(acts.store, "write_edges", write_edges)
    fresh = replace(edges[0], state="live", cause="", doc_revision=2)
    assert await acts.decision_lineage.record_mined("acme", [(head, fresh)]) == []
    assert mined == []
    back = _batch(head, edges, gone={"b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(back) == Verdict("keep", "deleted", "restored")
    stored = _as_written(edges, fake.named("set_edge_state"))
    fake.calls.clear()
    gone_again = _batch(head, stored, gone={"a.md", "b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(gone_again) == Verdict("keep", "deleted", "restored")
    assert fake.named("tombstone") == []


@pytest.mark.asyncio
async def test_a_restore_holds_when_a_document_restore_comes_before_the_next_pass(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person restores the decision with memory.restore, which writes no edge, and
    before the cascade's next pass `knowledge.restore` brings a.md back. The document
    restore finds the row served already and leaves it and its edges as they are, so the
    pass keeps the restore on b.md's edge (R8), and once a.md is deleted again the row
    stays. Fails when the document restore turns a.md's edge live: the edges then mark no
    restore, and R10 retires the row a person restored."""
    head = _frozen_head(pinned=False)
    edges = _retired_twice()
    fake.stored = {edges[0].key: edges}
    restored: list[str] = []

    async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
        return [e for e in edges if e.source_uri in uris]

    async def readable(org: str, namespaces: Any) -> set[str]:
        return set(namespaces)

    async def admitted(org: str, keys: Any, *, include_tombstoned: bool) -> Any:
        return dict.fromkeys(keys, head)

    async def restore_one(org: str, e: LineageEdge, versions: dict[Any, int], **kw: Any) -> str:
        restored.append(e.source_uri)
        versions[e.key] = 10
        return "restored"

    async def audited(org: str, edges: Any) -> None:
        return None

    lineage_app = acts.decision_lineage
    monkeypatch.setattr(lineage_app.store, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(lineage_app, "_readable", readable)
    monkeypatch.setattr(lineage_app, "_admitted_heads", admitted)
    monkeypatch.setattr(lineage_app, "_restore_one", restore_one)
    monkeypatch.setattr(lineage_app, "_audit_restored", audited)
    assert await lineage_app.restore_for_document("acme", "docs", "a.md") == (0, 0, 0)
    assert restored == []
    assert [uris for uris, _kw in fake.named("set_edge_state") if uris] == []
    back = _batch(head, edges, gone={"b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(back) == Verdict("keep", "deleted", "restored")
    stored = _as_written(edges, fake.named("set_edge_state"))
    fake.calls.clear()
    gone_again = _batch(head, stored, gone={"a.md", "b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(gone_again) == Verdict("keep", "deleted", "restored")
    assert fake.named("tombstone") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [None, MemoryRestoreOutput(restored=False, memory_id=M2, version=9, redacted=True)],
    ids=["refused", "redacted"],
)
async def test_a_revive_whose_text_was_refused_since_leaves_the_row(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, answer: MemoryRestoreOutput | None
) -> None:
    """A person blacklisted, deleted or redacted the decision's text after the cascade
    retired it: memory.restore refuses it, or answers that there is nothing to bring
    back. Fails when the answer leaves the key (behind every pass for 14 days), is noted
    as a failure, or the edges go `live` over a tombstone, or keep the stamp the revive
    wrote before the restore, which would read a person's later restore of the row as a
    document's."""
    failures: list[str] = []
    monkeypatch.setattr(acts.pass_context, "note_failure", lambda e, what: failures.append(what))

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput | None:
        return answer

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    batch = _batch(head, [_edge("a.md", state="retired", cause="deleted")], gone=set())
    assert await acts.act(batch, KEY, Verdict("revive", "deleted"))
    assert fake.named("set_edge_state") == [
        (["a.md"], {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}),
        (["a.md"], {"state": "retired", "cause": "deleted", "pass_id": ""}),
    ]
    assert failures == []
    assert batch.counts == Counter() and batch.subjects == []


@pytest.mark.asyncio
async def test_a_revive_stamps_its_edges_under_its_lease_before_the_row(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when R3 restores the row before its edges carry a document restore's stamp,
    or outside the decision's review lease: cut short between the row and the live write,
    the row's `retired` edges would read as a person's restore (R8)."""

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
        fake.calls.append(("lease", wait_s))
        yield
        fake.calls.append(("let_go", memory_id))

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        fake.calls.append(("restore_row", key))
        return MemoryRestoreOutput(restored=True, memory_id=M2, version=10)

    monkeypatch.setattr(acts, "review_lease", lease)
    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    batch = _batch(head, _retired_twice(), gone=set())
    assert await acts.act(batch, KEY, Verdict("revive", "deleted"))
    stamp = {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}
    live = {"state": "live", "pass_id": "p1", "judged_version": 10}
    assert fake.calls == [
        ("lease", 0),
        ("set_edge_state", (["a.md", "b.md"], stamp)),
        ("restore_row", KEY),
        ("set_edge_state", (["a.md", "b.md"], live)),
        ("let_go", M2),
    ]


async def _cut_short(path: str, fake: _Store, monkeypatch: pytest.MonkeyPatch) -> list[LineageEdge]:
    """A decision of a.md and b.md, both deleted and the row retired (R10), brought back
    while a.md is back by `knowledge.restore` of a.md (`document`) or by the cascade's
    revive (R3, `revive`), whose write that turns the edges live does not land: the edges
    as stored after it."""
    head = _frozen_head(pinned=False, tombstoned_at=T0, source_trace="decision_cascade:deleted")
    edges = _retired_twice()
    fake.lose_live = True
    lineage_app = acts.decision_lineage
    if path == "revive":

        async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
            return MemoryRestoreOutput(restored=True, memory_id=M2, version=10)

        monkeypatch.setattr(lineage_app, "restore_row", restore_row)
        assert not await acts.act(
            _batch(head, edges, gone=set()), KEY, Verdict("revive", "deleted")
        )
        return _as_written(edges, fake.named("set_edge_state"))
    from server.memory.app import decision_review

    async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
        return [e for e in edges if e.source_uri in uris]

    async def readable(org: str, namespaces: Any) -> set[str]:
        return set(namespaces)

    async def admitted(org: str, keys: Any, *, include_tombstoned: bool) -> Any:
        return dict.fromkeys(keys, head)

    async def no_other(org: str, ns: str, key: str) -> bool:
        return False

    async def restore_one(org: str, e: LineageEdge, versions: dict[Any, int], **kw: Any) -> str:
        versions[e.key] = 10
        return "restored"

    async def audited(org: str, edges: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, **kw: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(lineage_app.store, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(lineage_app, "_readable", readable)
    monkeypatch.setattr(lineage_app, "_admitted_heads", admitted)
    monkeypatch.setattr(lineage_app, "other_writer", no_other)
    monkeypatch.setattr(lineage_app, "_restore_one", restore_one)
    monkeypatch.setattr(lineage_app, "_audit_restored", audited)
    monkeypatch.setattr(decision_review, "review_lease", lease)
    assert await lineage_app.restore_for_document("acme", "docs", "a.md") == (1, 0, 0)
    return _as_written(edges, fake.named("set_edge_state"))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["document", "revive"])
async def test_a_document_restore_cut_short_answers_to_its_documents(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A row brought back by a document's restore or by the cascade's revive whose write
    that turns its edges live did not land, every own edge left `retired`, and b.md
    deleted (again) since. No person restored the row, so it answers to its documents: it
    stays while a.md is live, the pass purges it once an earlier row's document is removed
    for privacy (R9), and retires it once a.md is deleted again (R10). Fails when the
    `retired` edges read as a person's restore and R8 keeps the row, the privacy cause's
    text with it."""
    stored = await _cut_short(path, fake, monkeypatch)
    assert all(e.state == "retired" for e in stored)
    authors = {KEY: "worker:knowledge-source-sync"}
    served = _frozen_head(pinned=False)

    def verdict(edges: list[LineageEdge], gone: set[str], causes: dict[str, Any]) -> Any:
        batch = _batch(served, edges, gone=gone, causes=causes)
        return acts.verdict_of(batch, KEY, authors, set(), NOW)[0]

    assert verdict(stored, {"b.md"}, CAUSES_TWICE).action == "none"
    marked = [*stored, _edge("c.md", M1, state="retired", cause="deleted")]
    causes = {"b.md": ("deleted", T0), "c.md": ("retention", T0)}
    assert verdict(marked, {"b.md", "c.md"}, causes) == Verdict("delete", "retention")
    assert verdict(stored, {"a.md", "b.md"}, CAUSES_TWICE) == Verdict("retire", "deleted")
    stamped = {"a.md"} if path == "document" else {"a.md", "b.md"}
    assert {e.source_uri for e in stored if e.kept_by == "document"} == stamped


@pytest.mark.asyncio
@pytest.mark.parametrize("back", [False, True], ids=["tombstoned", "restored since"])
async def test_a_stamp_left_on_a_tombstoned_row_is_cleared_by_the_pass(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    """A document's restore stopped between its stamp on a.md's edge and the row's
    restore; b.md is still gone. The pass finds the stamp on the tombstoned row's edge and
    clears it, under the decision's review lease, so a person's `memory.restore` of the
    row then reads as one and R8 keeps it. Fails when the stamp stays and the person's
    restore reads as a document's, when the read and the clear run outside the lease, or
    when the pass clears the stamp of a row a restore brought back since its read, which
    then answers to its documents."""
    head = _frozen_head(pinned=False, tombstoned_at=T0, source_trace="decision_cascade:deleted")
    now = _frozen_head(pinned=False) if back else head

    async def rows_now(idents: Any, **kw: Any) -> Any:
        fake.calls.append(("read", None))
        return {ident: now for ident in idents}

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
        fake.calls.append(("lease", wait_s))
        yield
        fake.calls.append(("let_go", memory_id))

    monkeypatch.setattr(acts, "memory_rows_by_identity_keys", rows_now)
    monkeypatch.setattr(acts, "review_lease", lease)
    edges = [
        _edge("a.md", state="retired", cause="deleted", kept_by="document", judged_version=8),
        _edge("b.md", state="retired", cause="deleted", judged_version=8),
    ]
    batch = _batch(head, edges, gone={"b.md"}, causes=CAUSES_TWICE)
    authors = {KEY: "worker:knowledge-source-sync"}
    verdict, _frozen = acts.verdict_of(batch, KEY, authors, set(), NOW)
    assert verdict == Verdict("none")
    assert await acts.act(batch, KEY, verdict)
    clear = {"state": "retired", "cause": "deleted", "pass_id": ""}
    written = [] if back else [("set_edge_state", (["a.md"], clear))]
    assert fake.calls == [("lease", 0), ("read", None), *written, ("let_go", M2)]
    if back:
        return
    stored = _as_written(edges, fake.named("set_edge_state"))
    fake.calls.clear()
    restored = _batch(_frozen_head(pinned=False), stored, gone={"b.md"}, causes=CAUSES_TWICE)
    assert await _keep_by_rule(restored) == Verdict("keep", "deleted", "restored")


def _busy(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decision's review lease held elsewhere: taking it raises OverloadedError, and
    each try is recorded with its wait."""

    @contextlib.asynccontextmanager
    async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
        fake.calls.append(("lease", wait_s))
        raise acts.OverloadedError("busy", retry_after_s=1)
        yield  # an async generator, as the real lease is

    monkeypatch.setattr(acts, "review_lease", lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["revive", "none"])
async def test_a_busy_lease_leaves_the_key_with_nothing_written(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A review, a move or a document's restore holds the decision's review lease. The
    revive (R3) and the clear of a stamp a restore cut short left (`_nothing`) each try it
    once, without waiting, and leave the key for the next pass. Fails when either waits,
    writes a stamp, restores the row or clears a stamp outside the lease, or answers the
    key done."""
    restored: list[str] = []

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        restored.append(key)
        return MemoryRestoreOutput(restored=True, memory_id=M2, version=10)

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    _busy(fake, monkeypatch)
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    edges = _retired_twice()
    if action == "none":
        edges[0] = replace(edges[0], kept_by="document")
    batch = _batch(head, edges, gone=set() if action == "revive" else {"b.md"})
    assert not await acts.act(batch, KEY, Verdict(action, "deleted" if action == "revive" else ""))
    assert (fake.calls, restored) == ([("lease", 0)], [])
    assert batch.counts == Counter() and batch.subjects == []


@pytest.mark.asyncio
async def test_a_revive_whose_stamp_does_not_land_restores_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One of the own edges was rewritten since the pass read it, so the revive's stamp
    lands on one edge of two. Fails when the revive restores the row all the same, whose
    unstamped edge a cut-short live write would leave reading as a person's restore, or
    answers the key done: it is judged again at the next pass."""
    restored: list[str] = []

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        restored.append(key)
        return MemoryRestoreOutput(restored=True, memory_id=M2, version=10)

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    fake.short = True
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    batch = _batch(head, _retired_twice(), gone=set())
    assert not await acts.act(batch, KEY, Verdict("revive", "deleted"))
    stamp = {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}
    assert (fake.named("set_edge_state"), restored) == ([(["a.md", "b.md"], stamp)], [])
    assert batch.counts == Counter()


@pytest.mark.asyncio
@pytest.mark.parametrize("back", [False, True], ids=["still tombstoned", "written first"])
async def test_a_revive_whose_restore_raised_clears_its_stamp_only_off_a_served_row(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    """The revive stamped the row's edges and its memory.restore raised, before or after
    it wrote the row. Fails when the stamp stays on a row still tombstoned, which would
    read a person's later restore of it as a document's, or is cleared off a row the
    restore wrote before it failed, which must answer to its documents."""
    failures: list[str] = []
    monkeypatch.setattr(acts.pass_context, "note_failure", lambda e, what: failures.append(what))

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        raise RuntimeError("the restore's mirror write failed")

    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    now = _head() if back else head

    async def rows_now(idents: Any, **kw: Any) -> Any:
        return {ident: now for ident in idents}

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    monkeypatch.setattr(acts, "memory_rows_by_identity_keys", rows_now)
    batch = _batch(head, _retired_twice(), gone=set())
    assert not await acts.act(batch, KEY, Verdict("revive", "deleted"))
    stamp = {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}
    clear = {"state": "retired", "cause": "deleted", "pass_id": ""}
    cleared = [] if back else [(["a.md", "b.md"], clear)]
    assert fake.named("set_edge_state") == [(["a.md", "b.md"], stamp), *cleared]
    assert failures == ["revive"] and batch.counts == Counter()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["cleared", "clear failed"])
async def test_a_revive_that_finds_the_row_served_clears_its_stamp_strictly(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """A person restored the row between the pass's read and the revive's stamp, so the
    revive's memory.restore finds it served. Fails when the revive leaves its stamp, which
    reads the person's restore as a document's, or answers the key done, or when a clear
    that fails is dropped rather than noted as the pass's failure: no pass clears a stamp
    on a served row while one of its documents is gone."""
    failures: list[str] = []
    monkeypatch.setattr(acts.pass_context, "note_failure", lambda e, what: failures.append(what))

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        return MemoryRestoreOutput(restored=False, memory_id=M2, version=10)

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    if fails:
        writes = acts.store.set_edge_state

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            if "kept_by" not in kw:
                raise RuntimeError("the clear failed")
            return int(await writes(edges, **kw))

        monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    batch = _batch(head, _retired_twice(), gone=set())
    assert not await acts.act(batch, KEY, Verdict("revive", "deleted"))
    stamp = {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}
    clear = {"state": "retired", "cause": "deleted", "pass_id": ""}
    cleared = [] if fails else [(["a.md", "b.md"], clear)]
    assert fake.named("set_edge_state") == [(["a.md", "b.md"], stamp), *cleared]
    assert failures == (["revive"] if fails else [])
    assert batch.counts == Counter()


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [M2, M1], ids=["the row read", "a later row"])
async def test_a_revive_that_read_a_document_restores_stamp_finishes_the_row_found_served(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    """The pass read a.md's edge carrying a document restore's stamp, between that
    restore's stamp and its row; the restore then brought the row back and let the review
    lease go before its live write, and the revive stamped over the stamp and found the row
    served. Fails when the revive clears the stamps as for a person's restore: the document
    restore's live write then misses the version the revive moved, and the row reads as a
    person's restore no person made, which a removal before the next pass keeps (R8). It
    turns the own edges live, as that restore would have, and counts the row restored; a
    later row at the key, mined since, is no restore's to finish, and the stamps are
    cleared."""

    async def restore_row(org: str, ns: str, key: str) -> MemoryRestoreOutput:
        return MemoryRestoreOutput(restored=False, memory_id=found, version=10)

    monkeypatch.setattr(acts.decision_lineage, "restore_row", restore_row)
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    edges = _retired_twice()
    edges[0] = replace(edges[0], kept_by="document")
    batch = _batch(head, edges, gone=set())
    finished = found == M2
    assert await acts.act(batch, KEY, Verdict("revive", "deleted")) is finished
    stamp = {"state": "retired", "cause": "deleted", "kept_by": "document", "pass_id": ""}
    then = (
        {"state": "live", "pass_id": "p1", "judged_version": 10}
        if finished
        else {"state": "retired", "cause": "deleted", "pass_id": ""}
    )
    assert fake.named("set_edge_state") == [(["a.md", "b.md"], stamp), (["a.md", "b.md"], then)]
    assert batch.counts == (Counter(restored=1) if finished else Counter())


def test_only_a_key_r3_may_revive_is_checked_for_another_writer() -> None:
    """The other-writer read runs for the keys R3 may revive: a cascade tombstone, every
    own document live, an own edge retired within 14 days."""
    gone = {"tombstoned_at": T0, "source_trace": "decision_cascade:deleted"}
    heads = {
        "revive": _head(memory_key="revive", **gone),
        "old": _head(memory_key="old", **gone),
        "person": _head(memory_key="person", tombstoned_at=T0, source_trace=""),
        "served": _head(memory_key="served"),
        "doc_gone": _head(memory_key="doc_gone", **gone),
    }
    recent = dc.utc_now() - timedelta(days=2)
    edges = {
        "revive": [_edge("a.md", state="retired", changed_at=recent)],
        "old": [_edge("a.md", state="retired", changed_at=recent - timedelta(days=20))],
        "person": [_edge("a.md", state="retired", changed_at=recent)],
        "served": [_edge("a.md", state="retired", changed_at=recent)],
        "doc_gone": [_edge("g.md", state="retired", changed_at=recent)],
    }
    batch = acts.Batch(
        org="acme",
        namespace=NS,
        pass_id="p1",
        heads=heads,
        edges=edges,
        live=lambda ref: ref[1] != "g.md",
        causes={},
        counts=Counter(),
    )
    assert dc._revive_candidates(batch) == ["revive"]


@pytest.mark.asyncio
async def test_a_privacy_delete_tombstones_at_once_and_purges_once_the_mutations_drain(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass 1, the mutation tables behind: phase 1 stamps the live edge and tombstones the
    row with the privacy trace, no purge and no audit row, the key left with the purge's
    wait. Pass 2, drained: R2p purges it and audits `deleted`."""
    behind = [True]

    async def mutations_behind() -> bool:
        return behind[0]

    monkeypatch.setattr(dc.decision_purge, "mutations_behind", mutations_behind)
    row = dc.Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=True)
    authors = {KEY: "worker:knowledge-source-sync"}
    causes = {"a.md": ("retention", T0)}
    batch = _batch(_frozen_head(pinned=False), [_edge("a.md")], gone={"a.md"}, causes=causes)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], authors, set(), res)
    assert fake.named("tombstone")[0]["trace"] == "decision_cascade:privacy:retention"
    assert fake.named("set_edge_state")[0][1]["cause"] == "retention"
    assert fake.named("purge_decisions") == [] and batch.subjects == []
    assert batch.counts == Counter(privacy_retired=1, purge_deferred=1)
    assert res.left == 1 and res.purge_waiting_since is not None and not res.cut

    fake.calls.clear()
    behind[0] = False
    head = _frozen_head(
        pinned=False, tombstoned_at=T0, source_trace="decision_cascade:privacy:retention"
    )
    marked = _edge("a.md", cause="retention")
    batch = _batch(head, [marked], gone={"a.md"}, causes=causes)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], authors, set(), res)
    assert fake.named("tombstone") == [] and fake.named("set_edge_state") == []
    ((keys, kw),) = fake.named("purge_decisions")
    assert keys == [(NS, EXTRACTOR_AGENT, "-", "-", KEY)] and kw["due_by"] == T0 + PURGE_DUE_BY
    assert [s["action"] for s in batch.subjects] == ["deleted"]
    assert res.left == 0 and res.purge_waiting_since is None


def _verdict_as_stored(head: Any, edge: LineageEdge) -> Verdict | None:
    """The next pass's verdict once an erasure scrub stamped `edge` above the read."""
    scrubbed = replace(edge, cause="erasure", quotes=(), section="", version=edge.version + 1)
    return acts.verdict_of(_batch(head, [scrubbed], gone={"a.md"}), KEY, {}, set(), NOW)[0]


@pytest.mark.asyncio
async def test_a_stale_retire_after_a_scrub_leaves_the_key_for_the_purge(fake: _Store) -> None:
    """A scrub stamped the edge between the read and the retire: the edge write lands on
    none (the store's version rule, tests/unit/test_decision_sources_sql.py). Fails when
    the retire counts or audits the key, or the next pass does not purge it (R2p)."""
    edge = _edge("a.md", version=1)
    batch = _batch(_head(), [edge], gone={"a.md"}, causes={"a.md": ("deleted", T0)})
    fake.short = True  # answers 0 of 1
    assert not await acts.act(batch, KEY, Verdict("retire", "deleted"))
    assert fake.named("tombstone") and batch.counts == Counter() and batch.subjects == []
    head = _head(tombstoned_at=T0, source_trace="decision_cascade:deleted")
    assert _verdict_as_stored(head, edge) == Verdict("delete", "erasure")


@pytest.mark.asyncio
async def test_a_stale_drop_after_a_scrub_names_the_edge_as_read(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 on an edge read at v1 that a scrub stamped at v2: the drop passes the copy as
    read, so the store deletes versions up to v1 only and the stamp stays. Fails when the
    drop names a later version, or the next pass does not purge the key (R2p)."""
    dropped: list[LineageEdge] = []

    async def drop_edges(org: str, edges: Any, **kw: Any) -> None:
        dropped.extend(edges)

    monkeypatch.setattr(acts.store, "drop_edges", drop_edges)
    edge = _edge("a.md", version=1)
    head = _head(tombstoned_at=T0, source_trace="")
    batch = _batch(head, [edge], gone=set())
    assert await acts.act(batch, KEY, Verdict("drop", ""))
    assert dropped == [edge]
    assert _verdict_as_stored(head, edge) == Verdict("delete", "erasure")


# A provider's terms: the rows derived from a decision they delete go first, one hop.
TERMS = "rolling_expired"
CREATED = T0 - timedelta(days=2)
AGENT_ROW = ("acme", NS, "agent-x", "-", "-", "note:x")
PERSON_ROW = ("acme", NS, "agent-x", "u1", "s1", "note:p")
PROMOTED_ROW = ("acme", NS, SHARED_AGENT, "-", "-", "note:s")
DECISION_ROW = ("acme", NS, EXTRACTOR_AGENT, "-", "-", "decision:e")
SOURCE_ROW = ("acme", NS, "agent-y", "u2", "-", "note:s")
DERIVED = [AGENT_ROW, PERSON_ROW, PROMOTED_ROW, DECISION_ROW]
WRITERS = {i[2:5] for i in DERIVED}


def _into(from_key: str, *, at: datetime = T0, **over: Any) -> Edge:
    base: dict[str, Any] = dict(
        from_key=from_key, to_key=KEY, relation="derived_from", written_at=at, declared=at
    )
    base.update(over)
    return Edge(**base)


class _Terms:
    """The edges into the batch's keys and the derived purge, over `_Store`. The rows at
    the derived keys are two tables, as `decision_purge.derived_identities` reads them:
    `rows` the heads and `history` the versions, each row's write time in `written`. The
    purge deletes a row's head and confirms a row with no history left; it sends the
    history's mutation after its residue check, so that history is gone only by the next
    pass's read, and not while `held_back` (the mutation still runs). `left` holds rows
    the purge leaves whole. `shared_id` is the id the promoted row is found with. `moved`
    holds the identities whose head under their name is the tombstone a move left."""

    def __init__(self, fake: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake = fake
        self.edges: list[Edge] = [_into(i[5]) for i in DERIVED]
        self.rows: set[Any] = set(DERIVED)
        # A promoted row's history is lightweight-deleted with its group.
        self.history: set[Any] = set(DERIVED) - {PROMOTED_ROW}
        self.sent: set[Any] = set()
        self.written: dict[Any, datetime] = {}
        self.moved: set[Any] = set()
        self.left: set[Any] = set()
        self.held_back = False
        self.shared_id = ""
        # (name, rows, kept) of each purge call, and of each call of the key step.
        self.purged_under: list[tuple[str, list[Any], Any]] = []
        self.key_steps: list[tuple[str, list[Any], Any]] = []
        self.heads = {
            ident: SimpleNamespace(memory_id=f"m-{ident[5]}", version=4, tombstoned_at=None)
            for ident in (AGENT_ROW, PERSON_ROW, DECISION_ROW, SOURCE_ROW)
        }
        self.heads[PERSON_ROW].tombstoned_at = T0  # already out of every read
        self.promoted_from = "/".join(SOURCE_ROW)
        calls = fake.calls

        async def edges_into(org: str, ns: str, keys: Any) -> list[Edge]:
            calls.append(("edges_into", list(keys)))
            return [e for e in self.edges if e.to_key in keys]

        async def counted_edges(org: str, ns: str, keys: Any) -> list[Edge]:
            calls.append(("counted_edges", list(keys)))
            return [e for e in self.edges if e.from_key in keys and not e.tombstoned]

        async def identities_at(org: str, ns: str, keys: Any) -> dict[Any, Held]:
            calls.append(("derived_identities", list(keys)))
            if not self.held_back:  # the mutations sent before have finished
                self.history -= self.sent
                self.sent.clear()
            # Under both names of the namespace, as the statement binds them.
            return {
                i: Held(
                    self.written.get(i, T0),
                    self.shared_id if i[2] == SHARED_AGENT else f"m-{i[5]}",
                    i in self.moved,
                )
                for i in sorted(self.rows | self.history)
                if i[5] in keys and i[1] in key_names(ns)
            }

        async def rows_by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
            return {i: self.heads[i] for i in idents if i in self.heads}

        async def promotion_heads(org: str, ns: str, keys: Any) -> dict[str, Any]:
            calls.append(("promotion_heads", list(keys)))
            return {
                k: {"tombstoned_at": None, "promoted_from": [self.promoted_from]}
                for k in keys
                if ("acme", NS, SHARED_AGENT, "-", "-", k) in self.rows
            }

        async def demote(input: Any) -> None:
            calls.append(("demote", (input.memory_key, input.rationale, pipeline_actor_var.get())))

        async def purge_key_derived(org: str, ns: str, idents: Any, **kw: Any) -> None:
            calls.append(("purge_key_derived", list(idents)))
            self.key_steps.append((ns, sorted(idents), kw["kept"]))

        async def purge_derived(org: str, ns: str, idents: Any, **kw: Any) -> DerivedPurge:
            calls.append(("purge_derived", (list(idents), kw)))
            self.purged_under.append((ns, sorted(idents), kw["kept"]))
            purged = {i for i in idents if i not in self.left}
            self.rows -= purged
            for ident in purged:
                self.heads.pop(ident, None)
            confirmed = purged - self.history
            self.sent |= purged & self.history
            return DerivedPurge(purged, confirmed)

        monkeypatch.setattr(acts.operator_edges, "edges_into", edges_into)
        monkeypatch.setattr(acts.operator_edges, "counted_edges", counted_edges)
        monkeypatch.setattr(acts.decision_purge.store, "identities_at", identities_at)
        monkeypatch.setattr(acts.decision_purge.pg, "enabled", lambda: False)
        monkeypatch.setattr(acts.decision_purge, "purge_derived", purge_derived)
        monkeypatch.setattr(acts.decision_purge, "purge_key_derived", purge_key_derived)
        monkeypatch.setattr(acts, "memory_rows_by_identity_keys", rows_by_identity)
        monkeypatch.setattr(acts.shared_repo, "promotion_heads", promotion_heads)
        monkeypatch.setattr(acts.promote, "handle_memory_demote", demote)

    def batch(self, head: Any = "default") -> acts.Batch:
        if head == "default":
            head = _head(created_at=CREATED)
        causes = {"a.md": (TERMS, T0)}
        return _batch(head, [_edge("a.md")], gone={"a.md"}, causes=causes)

    def order(self) -> list[str]:
        return [name for name, _ in self.fake.calls]


@pytest.fixture
def terms(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _Terms:
    return _Terms(fake, monkeypatch)


def _deleted(batch: acts.Batch) -> Counter[str]:
    """The pass counts of what was purged."""
    return Counter({k: n for k, n in batch.counts.items() if k in ("derived_deleted", "deleted")})


@pytest.mark.asyncio
async def test_a_terms_delete_purges_every_row_derived_from_it_first(terms: _Terms) -> None:
    """Four rows derived from the decision, of four identities: the live heads are
    tombstoned and the promoted row demoted before the purge, which names each row's
    full identity and keeps no other row, and each gets its own audit subject on that
    pass. Their history's mutation goes after the purge's residue check, so the decision
    waits; the next pass finds none of the rows, audits none again and purges the
    decision alone, writing no edge of the derived decision, which is its own cascade's."""
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    order = terms.order()
    assert order.count("tombstone") == 2  # the person's row was out of every read
    assert max(i for i, n in enumerate(order) if n in ("tombstone", "demote")) < order.index(
        "purge_derived"
    )
    assert terms.fake.named("purge_decisions") == []
    ((_, (key, why, actor)),) = [c for c in terms.fake.calls if c[0] == "demote"]
    assert (key, why, actor) == ("note:s", f"derived_from:{TERMS}", CASCADE_ACTOR)
    ((idents, kw),) = terms.fake.named("purge_derived")
    assert sorted(idents) == sorted(DERIVED)
    assert terms.fake.named("promotion_heads") == [["note:s"]]
    assert kw == {
        "kept": set(),
        "cause": TERMS,
        "pass_id": "p1",
        "due_by": T0 + PURGE_DUE_BY,
    }
    derived = [s for s in batch.subjects if s["reason"] == f"derived_from:{TERMS}"]
    assert sorted(s["memory_id"] for s in derived) == sorted(
        ["m-note:x", "m-note:p", "m-decision:e", "m-note:s"]
    )
    assert all(s["cause"] == TERMS and s["doc_namespace"] == "docs" for s in derived)
    assert len(batch.subjects) == 4
    assert batch.counts == Counter(derived_deleted=4, derived_groups=4)

    terms.fake.calls.clear()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == []
    assert terms.fake.named("purge_derived") == []
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[batch.key(KEY)]]
    assert terms.fake.named("set_edge_state") == []
    assert [s["reason"] for s in batch.subjects] == [f"source_removed:{TERMS}"]
    assert batch.counts == Counter(deleted=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [True, False], ids=["moved", "served-here-too"])
async def test_a_row_a_labelled_write_stored_in_the_shadow_is_purged_under_its_name(
    terms: _Terms, moved: bool
) -> None:
    """A writer derived a row from the decision by a labelled write, which stored it in the
    namespace's derived shadow while its `derived_from` edge stays under the namespace's
    name, and the same writer's older row at that key under the namespace's name predates
    the decision. The shadow's row leaves reads by its tombstone and is purged by a call
    of its own under the shadow's name, gets its own audit subject and counts as its own
    group. Where the older row's head is the tombstone the move left, that row is the same
    memory's history: it keeps nothing and goes with the shadow's row, in the namespace's
    call, with no tombstone of its own (it has one), no audit subject and a group of its
    own, and the key's candidates and runs and the writer's suggestions and corrections
    go; the shadow's row, out of reads, waits until that history reads clean, and the
    next pass purges and audits it. Where the older row is served there too (a supersede
    that failed), it stays and each call hears it, as does the one step before them over
    the rows of both names, since some of what a row records beside itself goes under the
    namespace's name whichever name holds the row. The decision waits for the shadow's
    row as for any derived row. Fails when the derived purge reads or purges the
    namespace's name alone: the shadow's row keeps text a provider's terms removed once
    the decision is purged; or, for the moved case, when a move's tombstone counts as a
    row kept, stays with the purged memory's history under its id, or is audited."""
    shadow = shadow_of(NS)
    older = ("acme", NS, "agent-y", "u2", "-", "note:y")
    apart = ("acme", shadow, "agent-y", "u2", "-", "note:y")
    terms.rows |= {older, apart}
    terms.history |= {older, apart}
    terms.written = {older: CREATED - timedelta(days=1)}
    terms.moved = {older} if moved else set()
    kept = set() if moved else {older}
    here = sorted([*DERIVED, older]) if moved else sorted(DERIVED)
    terms.edges.append(_into("note:y"))
    terms.heads[apart] = SimpleNamespace(memory_id="m-note:y", version=2, tombstoned_at=None)
    if moved:
        terms.heads[older] = SimpleNamespace(memory_id="m-note:y", version=1, tombstoned_at=T0)
    batch = await _terms_pass(terms, [KEY])
    first = [(NS, here, kept)] if moved else [(NS, here, kept), (shadow, [apart], kept)]
    assert terms.purged_under == first
    assert terms.key_steps == [(NS, sorted({*here, apart}), kept)]
    assert terms.order().index("purge_key_derived") < terms.order().index("purge_derived")
    assert (apart in terms.rows) is moved and (older in terms.rows) is not moved
    assert terms.order().count("tombstone") == 3
    assert _audited(batch, "m-note:y") == (0 if moved else 1)
    groups = 6 if moved else 5
    assert batch.counts == Counter(derived_deleted=4 if moved else 5, derived_groups=groups)
    if moved:
        # The tombstone's history is gone: the next pass purges the shadow's row alone.
        batch = await _terms_pass(terms, [KEY])
        assert terms.purged_under == [(shadow, [apart], set())] and apart not in terms.rows
        assert _audited(batch, "m-note:y") == 1
        assert batch.counts == Counter(derived_deleted=1, derived_groups=1)
    # The next pass finds no derived row under either name and purges the decision.
    batch = await _terms_pass(terms, [])
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[batch.key(KEY)]]


async def _terms_pass(terms: _Terms, waiting: list[str]) -> acts.Batch:
    """One pass of the terms delete of `KEY` over `terms`, fresh calls recorded: answers
    its batch, once the keys it kept waiting are `waiting`."""
    terms.fake.calls.clear()
    terms.purged_under.clear()
    terms.key_steps.clear()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == waiting
    return batch


def _audited(batch: acts.Batch, memory_id: str) -> int:
    """How many derived-row audit subjects of the pass name `memory_id`."""
    subjects = [s for s in batch.subjects if s["reason"] == f"derived_from:{TERMS}"]
    return [s.get("memory_id") for s in subjects].count(memory_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["moved-since", "served-since", "moved-back", "moved-back-clean"])
async def test_a_memory_purged_under_both_names_is_audited_once(terms: _Terms, case: str) -> None:
    """One memory holds a row at a derived key under both names, with one id: the
    namespace's row with the tombstone a labelled write left when it moved the row into
    the shadow, both written since the decision (`moved-since`); both served, both
    written since (`served-since`, a supersede that failed); or the shadow's row with the
    tombstone a move back into the namespace's name left, the namespace's row written
    since (`moved-back`), that tombstone's history gone already where it reads clean
    after its call (`moved-back-clean`, one with no version left). Both rows go, and the
    memory gets one audit subject and counts once, by its served row: two served rows in
    one pass, the second call's not audited again; a move's tombstone with no subject,
    and its row, which waits until that history reads clean, on the same pass in a
    second round where it reads clean after its call, and on the next one otherwise.
    Fails when each row is audited and counted on its own, a move's tombstone included,
    or when a move's tombstone written before the decision stays with the memory's
    history under its id."""
    shadow = shadow_of(NS)
    here = ("acme", NS, "agent-y", "u2", "-", "note:y")
    there = ("acme", shadow, "agent-y", "u2", "-", "note:y")
    moved = here if case == "moved-since" else there if case.startswith("moved-back") else None
    served = there if moved == here else here
    one_pass = case in ("served-since", "moved-back-clean")
    terms.rows |= {here, there}
    terms.history |= {here} if case == "moved-back-clean" else {here, there}
    terms.moved = {moved} if moved else set()
    if moved == there:
        terms.written = {there: CREATED - timedelta(days=1)}
    terms.edges.append(_into("note:y"))
    for ident in (here, there):
        tombstoned = T0 if ident == moved else None
        terms.heads[ident] = SimpleNamespace(
            memory_id="m-note:y", version=2, tombstoned_at=tombstoned
        )
    batch = await _terms_pass(terms, [KEY])
    calls = {
        "served-since": [(NS, sorted([*DERIVED, here]), set()), (shadow, [there], set())],
        "moved-since": [(NS, sorted([*DERIVED, here]), set())],
        "moved-back": [(NS, sorted(DERIVED), set()), (shadow, [there], set())],
        "moved-back-clean": [
            (NS, sorted(DERIVED), set()),
            (shadow, [there], set()),
            (NS, [here], set()),
        ],
    }[case]
    assert terms.purged_under == calls
    assert terms.order().count("tombstone") == (4 if moved is None else 3)
    assert _audited(batch, "m-note:y") == (1 if one_pass else 0)
    assert batch.counts == Counter(derived_deleted=5 if one_pass else 4, derived_groups=6)
    if not one_pass:
        assert served in terms.rows
        batch = await _terms_pass(terms, [KEY])
        assert terms.purged_under == [(served[1], [served], set())]
        assert _audited(batch, "m-note:y") == 1
        assert batch.counts == Counter(derived_deleted=1, derived_groups=1)
    assert here not in terms.rows and there not in terms.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["held-back", "failed"])
async def test_a_row_waits_until_its_moves_tombstone_reads_clean(terms: _Terms, case: str) -> None:
    """A labelled write moved a row, written before the decision, into the shadow, where
    it was revised since: the history under the namespace's name, headed by the move's
    tombstone, is found only beside that derived row. The tombstone's purge fails on the
    first pass (`failed`), or its history's mutation is still held back on the second
    (`held-back`): while that history is found, the shadow's row stays out of reads and
    is not purged, and the history goes again; once it reads clean, the row goes, and
    the decision after it. Fails when the row goes while the history is still found, so
    that no later pass finds that history by a derived row and it stays under the purged
    memory's id."""
    shadow = shadow_of(NS)
    older = ("acme", NS, "agent-y", "u2", "-", "note:y")
    apart = ("acme", shadow, "agent-y", "u2", "-", "note:y")
    terms.rows |= {older, apart}
    terms.history |= {older, apart}
    terms.written = {older: CREATED - timedelta(days=1)}
    terms.moved = {older}
    terms.edges.append(_into("note:y"))
    terms.heads[apart] = SimpleNamespace(memory_id="m-note:y", version=2, tombstoned_at=None)
    terms.heads[older] = SimpleNamespace(memory_id="m-note:y", version=1, tombstoned_at=T0)
    if case == "failed":
        terms.left = {older}
    seen: list[tuple[bool, bool]] = []
    for held_back in (False, True, False):
        terms.held_back = held_back and case == "held-back"
        await _terms_pass(terms, [KEY])
        called = {i for _, rows, _ in terms.purged_under for i in rows}
        seen.append((older in called, apart in called))
        terms.left = set()
    assert seen == [(True, False), (True, False), (False, True)]
    assert older not in terms.rows | terms.history and apart not in terms.rows
    batch = await _terms_pass(terms, [])
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[batch.key(KEY)]]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["moved-back", "moved-into-shadow", "both-served"])
async def test_the_budget_takes_or_leaves_a_memorys_rows_under_both_names_together(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """One memory holds a row at a derived key under each name, and the budget's five
    groups end between the namespace's groups, counted first, and the shadow's: a row
    moved back into the namespace's name since the decision, whose move left a tombstone
    in the shadow (`moved-back`); a row a labelled write moved into the shadow since, whose
    move left a tombstone under the namespace's name (`moved-into-shadow`); or two served
    rows, both written since (`both-served`, a supersede that failed). The pass leaves
    both out: they stay served and kept, and the four other groups go. The next pass takes
    both: a tombstone first, its row after it once that history reads clean, or two served
    rows on one pass; the memory gets one audit subject, by its served row. Fails when
    the budget takes one of the two without the other: a tombstone's history would go
    while its row is served, a row would wait out of reads for a tombstone the budget
    left, or two served rows would be audited on two passes."""
    monkeypatch.setattr(acts, "DERIVED_GROUPS_PER_PASS", 5)
    shadow = shadow_of(NS)
    here = ("acme", NS, "agent-y", "u2", "-", "note:y")
    there = ("acme", shadow, "agent-y", "u2", "-", "note:y")
    moved = {"moved-back": there, "moved-into-shadow": here}.get(case)
    terms.rows |= {here, there}
    terms.history |= {here, there}
    terms.moved = {moved} if moved else set()
    if moved:
        terms.written = {moved: CREATED - timedelta(days=1)}
    terms.edges.append(_into("note:y"))
    for ident in (here, there):
        tombstoned = T0 if ident == moved else None
        terms.heads[ident] = SimpleNamespace(
            memory_id="m-note:y", version=2, tombstoned_at=tombstoned
        )
    batch = await _terms_pass(terms, [KEY])
    served = {here, there} - {moved}
    assert terms.purged_under == [(NS, sorted(DERIVED), served)]
    assert terms.order().count("tombstone") == 2 and {here, there} <= terms.rows
    assert batch.counts == Counter(derived_deleted=4, derived_groups=4)
    after = {
        "moved-back": [[(shadow, [there], set())], [(NS, [here], set())]],
        "moved-into-shadow": [[(NS, [here], set())], [(shadow, [there], set())]],
        "both-served": [[(NS, [here], set()), (shadow, [there], set())]],
    }[case]
    subjects = 0
    for calls in after:
        batch = await _terms_pass(terms, [KEY])
        assert terms.purged_under == calls
        subjects += _audited(batch, "m-note:y")
    assert subjects == 1 and not {here, there} & terms.rows
    batch = await _terms_pass(terms, [])
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[batch.key(KEY)]]


@pytest.mark.asyncio
async def test_a_promoted_row_and_its_source_derived_together_each_get_a_subject(
    terms: _Terms,
) -> None:
    """The row a promoted row was promoted from is derived too and goes in the same call:
    the promoted row's subject names the source's id, as the source's own does, and each
    gets its subject and counts. Fails when a memory id one call already audited keeps
    another row of that call from its subject."""
    terms.rows.add(SOURCE_ROW)
    terms.history.add(SOURCE_ROW)
    batch = await _terms_pass(terms, [KEY])
    assert terms.purged_under == [(NS, sorted([*DERIVED, SOURCE_ROW]), set())]
    assert _audited(batch, "m-note:s") == 2
    assert batch.counts == Counter(derived_deleted=5, derived_groups=5)


# The removal entry of the document a decision was mined from, which its row carries.
REMOVAL = "docs#2:default_label"
LABEL = {"namespace": NS, "input_namespaces": [], "label_set_id": 0, "reach_removed": [REMOVAL]}


async def _served(monkeypatch: pytest.MonkeyPatch, subject: dict[str, Any]) -> list[bool]:
    """Whether a reader that holds the removal entry, then one it hides, is served the
    `decision.cascade` row `subject` is stored as."""
    return await served_with_and_without(
        monkeypatch, "decision.cascade", "acme", NS, subject, REMOVAL
    )


@pytest.mark.parametrize(
    ("head", "verdict", "action"),
    [
        (_head(reach_removed=[REMOVAL]), Verdict("keep", "retention", kept_by="pinned"), "kept"),
        (
            _head(
                reach_removed=[REMOVAL], tombstoned_at=T0, source_trace="decision_cascade:deleted"
            ),
            Verdict("retire", "deleted", memory_write=False),
            "retired",
        ),
    ],
    ids=["keep", "retire_after_tombstone"],
)
@pytest.mark.asyncio
async def test_an_act_that_writes_no_row_files_its_subject_under_the_decisions_label(
    fake: _Store,
    monkeypatch: pytest.MonkeyPatch,
    head: Any,
    verdict: Verdict,
    action: str,
) -> None:
    """A decision whose row carries its document's removal entry, kept, or retired over the
    tombstone it already holds, once the document left every read. Fails when its
    `decision.cascade` subject holds no label: the act writes no memory row, so no note
    reaches the subject, and every reader of the namespace would be served a row naming
    the decision and its document's namespace and address hash, a reader the removal hides
    both from included. A reader that holds the entry is served it."""
    batch = _batch(head, [_edge("a.md")], gone={"a.md"})
    assert await acts.act(batch, KEY, verdict)
    (subject,) = batch.subjects
    assert (subject["action"], subject["memory_id"], subject["doc_namespace"]) == (
        action,
        M2,
        "docs",
    )
    assert audit_label.stored_subject("acme", NS, subject)[audit_label.FIELD] == [LABEL]
    assert await _served(monkeypatch, subject) == [True, False]


@pytest.mark.asyncio
async def test_the_subject_of_a_decision_whose_head_was_not_read_names_no_document(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A privacy delete's second phase over a key whose head the batch did not read (an
    earlier purge took it and left its edges). The decision's label is not known, so the
    subject leaves out the document's namespace and address hash, what the label would
    keep from a reader the removal hides, and carries no label: the purge's one record
    stays listed to every reader of the namespace. Fails when the subject names the
    document, or when it carries a label no reader is served."""
    batch = _batch(None, [_edge("a.md")], gone={"a.md"}, causes={"a.md": ("retention", T0)})
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", "retention"))], NOW) == []
    (subject,) = batch.subjects
    assert (subject["action"], subject["memory_id"]) == ("deleted", M2)
    assert not {"address_sha256", "doc_namespace", audit_label.FIELD} & subject.keys()
    assert await _served(monkeypatch, subject) == [True, True]


@pytest.mark.asyncio
async def test_a_derived_rows_subject_carries_the_label_of_the_decision_it_names(
    terms: _Terms,
) -> None:
    """Fails when the subject of a row a terms delete purged, which names the decision's
    first gone document by its namespace and address hash, holds no label of that
    decision: a reader the decision's removal hides would be served it."""
    batch = terms.batch(_head(created_at=CREATED, reach_removed=[REMOVAL]))
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    derived = [s for s in batch.subjects if s["reason"] == f"derived_from:{TERMS}"]
    assert len(derived) == 4
    assert all(s[audit_label.FIELD] == [LABEL] for s in derived)


MIRROR = "acl-0123456789abcdef01234567"  # a namespace's mirror (`naming.is_mirror_name`)


@pytest.mark.asyncio
async def test_a_pinned_decision_in_a_mirror_the_rolling_leg_stamped_is_purged_not_handed_on(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass over a mirror (`cascade_namespace`) of a per-item decision a person pinned,
    mined from a copy a rolling window now bounds: the rolling leg stamped its edge
    `rolling_expired`, state and keeper unchanged, and the copy is live again, derived
    since. Fails when the cascade keeps the pinned decision (R8), retires it, or leaves it
    to `decision_governing.reassign`, which would hand it to an item, or keep it with no
    reader, with its text: under a provider's terms it is deleted (R9) and purged, and its
    governing item, live, is not handed on."""
    terms.edges = []  # nothing was derived from it
    copy = "https://example.com/plan#id-drive"
    key = (MIRROR, EXTRACTOR_AGENT, "-", "-", KEY)
    head = _frozen_head(namespace=MIRROR)  # pinned
    edge = _edge(copy, key=key, doc_namespace=MIRROR, cause=TERMS, kept_by="pinned")
    terms.fake.stored = {key: [edge]}
    audited: list[tuple[str, list[dict[str, Any]]]] = []
    restamped: list[str] = []

    async def candidates(org: str, ns: str, dns: Any, limit: int, **kw: Any) -> list[Any]:
        assert (ns, list(dns)) == (MIRROR, [MIRROR])
        return [Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=False)]

    async def rows_by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
        return {i: head for i in idents if i == ("acme", *key)}

    async def head_facts(org: str, ns: str, uris: Any, **kw: Any) -> dict[str, HeadFacts]:
        live = HeadFacts(2, False, None, "-", "d1", 2, {}, ("source:drive",))
        return {u: live for u in uris if (ns, u) == (MIRROR, copy)}

    async def content_authors(org: str, ns: str, pairs: Any) -> dict[str, str]:
        return {k: "worker:knowledge-source-sync" for k, _sha in pairs}

    async def mutations_behind() -> bool:
        return False

    async def emit_many(kind: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
        audited.append((namespace, list(subjects)))

    async def active_records(org: str, ns: str, keys: Any) -> list[Any]:
        scoped = {"scope": "item:plan", "origin_item": copy}
        return [
            DecisionRecord(KEY, json.dumps(scoped), T0, False, "r1", (EXTRACTOR_AGENT, "-", "-"))
        ]

    async def restamp(org: str, mirror: str, r: Any, *args: Any) -> int:
        restamped.append(r.memory_key)
        return 1

    monkeypatch.setattr(decision_sources, "candidates", candidates)
    monkeypatch.setattr(dc, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(decision_sources, "content_authors", content_authors)
    monkeypatch.setattr(decision_purge, "mutations_behind", mutations_behind)
    monkeypatch.setattr(audit, "emit_many", emit_many)
    monkeypatch.setattr(decision_governing, "active_decision_records", active_records)
    monkeypatch.setattr(decision_governing, "_restamp", restamp)
    counts: Counter[str] = Counter()
    res = await dc.cascade_namespace("acme", MIRROR, [MIRROR], counts)
    assert terms.fake.named("tombstone")[0]["trace"] == f"decision_cascade:privacy:{TERMS}"
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[key]]
    assert terms.fake.named("set_edge_state") == []  # the stamp is the mark: none to add
    cascade, governing = audited
    assert cascade[0] == MIRROR and [s["action"] for s in cascade[1]] == ["deleted"]
    assert cascade[1][0]["reason"] == f"source_removed:{TERMS}"
    assert governing == (MIRROR, []) and restamped == []
    assert counts["deleted"] == 1 and res.left == 0


@pytest.mark.asyncio
async def test_only_a_counted_derived_from_edge_since_the_decision_is_followed(
    terms: _Terms,
) -> None:
    """A `depends_on` edge, a run's reflection, a tombstoned edge and one declared before
    the decision was created are left; an edge in the head's own second is followed, and
    one from a key the call purges itself takes no extractor row there."""
    terms.edges = [
        _into("note:x", relation="depends_on"),
        _into("reflection:r1", run_id="r1"),
        _into("note:p", tombstoned=True),
        _into(KEY),
        _into("note:s", at=CREATED - timedelta(seconds=1)),
        _into("decision:e", at=CREATED.replace(microsecond=0), declared=None),
    ]
    terms.rows.add(("acme", NS, EXTRACTOR_AGENT, "-", "-", KEY))
    batch = terms.batch(_head(created_at=CREATED + timedelta(microseconds=900_000)))
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.fake.named("derived_identities") == [["decision:e", KEY]]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert idents == [DECISION_ROW]
    assert _deleted(batch) == Counter(derived_deleted=1)


@pytest.mark.asyncio
async def test_a_row_written_only_before_the_decision_is_left(terms: _Terms) -> None:
    """A row whose every write predates the decision's head cannot be derived from it: it
    stays, kept beside the purge, so a row derived since at its key goes alone."""
    late = ("acme", NS, "agent-z", "-", "-", "note:x")
    terms.rows.add(late)
    terms.written = {AGENT_ROW: CREATED - timedelta(seconds=1), late: CREATED}
    batch = terms.batch(_head(created_at=CREATED + timedelta(microseconds=900_000)))
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, kw),) = terms.fake.named("purge_derived")
    assert AGENT_ROW not in idents and late in idents
    assert kw["kept"] == {AGENT_ROW}
    assert AGENT_ROW in terms.rows


@pytest.mark.asyncio
async def test_a_row_found_again_through_its_history_is_audited_once(terms: _Terms) -> None:
    """Pass 1 deletes the derived rows' heads and audits each; their history's mutation
    still runs at pass 2, which finds the rows again through the history alone and purges
    them again, unaudited, while the decision waits. Pass 3 finds none, and the decision
    goes."""
    with_history = set(DERIVED) - {PROMOTED_ROW}
    terms.held_back = True
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.rows == set() and terms.history == with_history
    assert _deleted(batch) == Counter(derived_deleted=4)
    assert terms.fake.named("purge_decisions") == []

    terms.fake.calls.clear()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert set(idents) == with_history
    assert _deleted(batch) == Counter() and batch.subjects == []
    assert terms.order().count("tombstone") == 0

    terms.fake.calls.clear()
    terms.held_back = False
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == []
    assert terms.fake.named("purge_derived") == []
    assert len(terms.fake.named("purge_decisions")) == 1
    assert _deleted(batch) == Counter(deleted=1)


@pytest.mark.asyncio
async def test_a_decision_with_its_own_terms_mark_is_left_to_its_cascade(
    terms: _Terms,
) -> None:
    """An extractor decision derived from this one, whose own edges carry a terms mark a
    delete has yet to act on, is purged by its own cascade after what was derived from
    it: this decision waits for it, then goes once it is gone."""
    own = (NS, EXTRACTOR_AGENT, "-", "-", "decision:e")
    terms.fake.stored[own] = [_edge("b.md", key=own, cause=TERMS)]
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert DECISION_ROW not in idents and DECISION_ROW in terms.rows
    assert terms.fake.named("purge_decisions") == []

    terms.fake.calls.clear()
    terms.rows.discard(DECISION_ROW)
    terms.history.discard(DECISION_ROW)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == []
    assert len(terms.fake.named("purge_decisions")) == 1


@pytest.mark.asyncio
async def test_a_batch_key_another_verdict_decides_is_followed(terms: _Terms) -> None:
    """A key of the batch that is not purged in this call (a retire, a keep) holds a row
    derived from the decision like any other: it goes with it."""
    batch = terms.batch()
    batch.edges = {**batch.edges, "decision:e": [_edge("c.md")]}
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert DECISION_ROW in idents


@pytest.mark.asyncio
async def test_the_pass_runs_at_most_its_budget_of_derived_groups(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the budget a writer's rows stay with the decision, and their keys are not
    taken whole: they are among the rows the purge keeps."""
    monkeypatch.setattr(acts, "DERIVED_GROUPS_PER_PASS", 3)
    batch = terms.batch()
    batch.counts["derived_groups"] = 1
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, kw),) = terms.fake.named("purge_derived")
    taken = set(sorted(WRITERS)[:2])
    assert {i[2:5] for i in idents} == taken
    assert kw["kept"] == {i for i in DERIVED if i[2:5] not in taken}
    assert batch.counts["derived_groups"] == 3 and terms.fake.named("purge_decisions") == []

    terms.fake.calls.clear()
    batch.counts["derived_groups"] = 3
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.fake.named("purge_derived") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget", "agent_keys"), [(3, ["note:x", "note:x2", "note:x3"]), (2, ["note:x", "note:x2"])]
)
async def test_the_budget_counts_a_writer_with_many_keys_as_its_groups(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch, budget: int, agent_keys: list[str]
) -> None:
    """Two keys a group: the promoted row costs one, the agent's three keys two. A budget
    of three takes the agent whole; one of two takes only its first keys, and the rest stay
    with the decision."""
    monkeypatch.setattr(acts.decision_purge.store, "GROUP_KEYS", 2)
    monkeypatch.setattr(acts, "DERIVED_GROUPS_PER_PASS", budget)
    more = [("acme", NS, "agent-x", "-", "-", k) for k in ("note:x2", "note:x3")]
    terms.edges += [_into(i[5]) for i in more]
    terms.rows |= set(more)
    terms.history |= set(more)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, kw),) = terms.fake.named("purge_derived")
    agent = [i[5] for i in idents if i[2:5] == ("agent-x", "-", "-")]
    assert agent == agent_keys and PROMOTED_ROW in idents
    assert kw["kept"] == (set(DERIVED) | set(more)) - set(idents)
    assert batch.counts["derived_groups"] == budget


@pytest.mark.asyncio
async def test_a_stopped_pass_takes_no_further_row_out_of_reads(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop is checked before each row: the rows after it are neither taken out of
    reads nor purged, and wait with the decision for the next pass."""
    asked = itertools.chain([False, False], itertools.repeat(True))
    monkeypatch.setattr(acts.pass_context, "stop_requested", lambda: next(asked))
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.order().count("tombstone") == 1 and len(terms.fake.named("demote")) == 1
    ((idents, kw),) = terms.fake.named("purge_derived")
    assert idents == [PROMOTED_ROW, AGENT_ROW]
    assert kw["kept"] == {PERSON_ROW, DECISION_ROW}
    assert terms.fake.named("purge_decisions") == []


@pytest.mark.asyncio
async def test_a_derived_rows_tombstone_leaves_the_run_ledger_to_the_purge(
    terms: _Terms,
) -> None:
    """Each live derived head leaves reads with a tombstone that keeps the key's run
    ledger, and the purge, which takes the runs, is told the row kept at the key (here
    written before the decision)."""
    kept = ("acme", NS, "agent-z", "-", "-", "note:x")
    terms.rows.add(kept)
    terms.written = {kept: CREATED - timedelta(days=1)}
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    retired = {"version": 5, "op": "decision.cascade", "keep_runs": True}
    assert terms.fake.named("retire_derived") == [retired, retired]
    ((_, kw),) = terms.fake.named("purge_derived")
    assert kw["kept"] == {kept}


@pytest.mark.asyncio
async def test_a_row_that_does_not_leave_reads_waits_alone(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contended tombstone waits quietly and a failed demote is noted: each keeps its
    row, and the decision, for the next pass; the other rows are purged."""
    from server.memory.app import handlers
    from server.memory.store.pg_memory import AdmissionContendedError

    async def tombstone(head: Any, **kw: Any) -> None:
        if head is terms.heads[AGENT_ROW]:
            raise AdmissionContendedError("contended")

    async def demote(input: Any) -> None:
        raise RuntimeError("shared store down")

    noted: list[str] = []
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(acts.promote, "handle_memory_demote", demote)
    monkeypatch.setattr(acts.pass_context, "note_failure", lambda e, what="": noted.append(what))
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert sorted(idents) == sorted([PERSON_ROW, DECISION_ROW])
    assert noted == ["derived_demote"]
    assert _deleted(batch) == Counter(derived_deleted=2)


@pytest.mark.asyncio
async def test_a_promoted_row_whose_source_is_gone_names_no_id(terms: _Terms) -> None:
    """A promoted row is named by the row it was promoted from alone: with no source read,
    its subject names no id, neither an empty one nor its own head's."""
    terms.promoted_from = "not an entry"
    terms.shared_id = "s-head"
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    derived = [s for s in batch.subjects if s["reason"] == f"derived_from:{TERMS}"]
    assert len(derived) == 4 and all(s.get("memory_id") not in ("", "s-head") for s in derived)
    assert sum("memory_id" not in s for s in derived) == 1


@pytest.mark.asyncio
async def test_a_cause_that_is_no_providers_terms_reads_no_derived_edge(terms: _Terms) -> None:
    causes = {"a.md": ("user_retired", T0)}
    batch = _batch(_head(created_at=CREATED), [_edge("a.md")], gone={"a.md"}, causes=causes)
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", "user_retired"))], NOW) == []
    assert terms.fake.named("edges_into") == [] and terms.fake.named("purge_derived") == []
    assert len(terms.fake.named("purge_decisions")) == 1


@pytest.mark.asyncio
async def test_a_derived_row_left_keeps_the_decision_for_the_next_pass(terms: _Terms) -> None:
    """A row the purge left whole keeps its head, so the pass that deletes it audits it;
    the decision goes once the pass after finds no row."""
    terms.left = {PERSON_ROW}
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.fake.named("purge_decisions") == []
    assert _deleted(batch) == Counter(derived_deleted=3)

    terms.fake.calls.clear()
    terms.left = set()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert idents == [PERSON_ROW]
    assert _deleted(batch) == Counter(derived_deleted=1)

    terms.fake.calls.clear()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == []
    assert len(terms.fake.named("purge_decisions")) == 1
    assert _deleted(batch) == Counter(deleted=1)


@pytest.mark.asyncio
async def test_a_retry_with_no_head_left_follows_no_derived_edge(terms: _Terms) -> None:
    """Pass 1 purges the derived row; pass 2 finds it gone, then the decision's purge
    answers 0, which leaves the key. Pass 3 reads no head at the key: it gives `delete`
    and purges the decision without reading an edge, so a memory derived from an earlier
    decision at the same key, declared before this one was created, is never reached."""
    terms.edges = [_into("note:x")]
    terms.fake.confirmed = 0
    terms.fake.stored[(NS, EXTRACTOR_AGENT, "-", "-", KEY)] = [_edge("a.md", cause=TERMS)]
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert _deleted(batch) == Counter(derived_deleted=1)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert len(terms.fake.named("purge_decisions")) == 1

    terms.fake.calls.clear()
    terms.fake.confirmed = None
    terms.edges = [_into("note:m0", at=CREATED - timedelta(days=1))]
    terms.rows = {("acme", NS, "agent-x", "-", "-", "note:m0")}
    batch = _batch(None, [_edge("a.md", cause=TERMS)], gone={"a.md"}, causes={"a.md": (TERMS, T0)})
    verdict, _frozen = acts.verdict_of(batch, KEY, {}, set(), NOW)
    assert verdict == Verdict("delete", TERMS)
    assert await acts.act_deletes(batch, [(KEY, verdict)], NOW) == []
    assert terms.fake.named("edges_into") == [] and terms.fake.named("purge_derived") == []
    assert len(terms.fake.named("purge_decisions")) == 1
    assert batch.counts == Counter(deleted=1)


@pytest.mark.asyncio
async def test_a_failed_derived_purge_leaves_the_decision(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> set[Any]:
        raise RuntimeError("store down")

    monkeypatch.setattr(acts.decision_purge, "purge_derived", down)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    assert terms.fake.named("purge_decisions") == [] and batch.subjects == []


@pytest.mark.asyncio
async def test_a_row_that_did_not_leave_reads_is_kept_beside_the_purge(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row whose tombstone was contended is still served: its key is not taken whole,
    and what serves it stays."""
    from server.memory.app import handlers
    from server.memory.store.pg_memory import AdmissionContendedError

    async def tombstone(head: Any, **kw: Any) -> None:
        if head is terms.heads[AGENT_ROW]:
            raise AdmissionContendedError("contended")

    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, kw),) = terms.fake.named("purge_derived")
    assert AGENT_ROW not in idents and kw["kept"] == {AGENT_ROW}


@pytest.mark.asyncio
async def test_a_row_of_the_same_writer_in_another_session_is_kept(terms: _Terms) -> None:
    """Same agent and user, the key in two sessions, only one row written since the
    decision: the other is kept beside the purge, which leaves what serves it there."""
    other = ("acme", NS, "agent-x", "u1", "-", "note:p")
    terms.rows.add(other)
    terms.written = {other: CREATED - timedelta(days=1)}
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, kw),) = terms.fake.named("purge_derived")
    assert PERSON_ROW in idents and other not in idents
    assert kw["kept"] == {other}


# The derived purge and its key step as their module defines them, before a fixture fakes
# them.
PURGE_DERIVED = decision_purge.purge_derived
PURGE_KEY_DERIVED = decision_purge.purge_key_derived


@pytest.mark.asyncio
async def test_a_key_whose_row_a_person_keeps_in_the_shadow_is_not_taken_whole(
    terms: _Terms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider's terms took d's document. Decision e, derived from d, is deleted in the
    same batch under a privacy cause while a person stands behind e's row in the shadow,
    which its purge leaves (`kept_there`), and another writer's row at e's key is
    derived from d too. The derived purge, run over a faked store, takes that row, and the
    tables that name no writer go whole at every other key derived from d but not at e's:
    e's procedure runs, learning candidates and suggestions, which are the key's whichever
    name holds its row, stay. Fails when the purge is told no row stays at e's key, which
    takes them whole."""
    e = DECISION_ROW[5]
    e_own = (NS, EXTRACTOR_AGENT, "-", "-", e)
    other = ("acme", NS, "agent-z", "-", "-", e)
    terms.rows.add(other)
    taken: list[tuple[list[str], list[Any]]] = []
    groups: list[tuple[Any, list[str]]] = []

    async def delete_key_derived(org: str, ns: str, whole: Any, rows: Any, **kw: Any) -> None:
        taken.append((sorted(whole), sorted(rows)))

    async def purge_group(org: str, ns: str, identity: Any, group: Any, **kw: Any) -> list[str]:
        groups.append((identity, sorted(group)))
        return list(group)  # every row's deletes ran and its residue check reads clean

    async def send_mutations(org: str, ns: str, rows: Any) -> None:
        return None

    monkeypatch.setattr(decision_purge, "purge_derived", PURGE_DERIVED)
    monkeypatch.setattr(decision_purge, "purge_key_derived", PURGE_KEY_DERIVED)
    monkeypatch.setattr(decision_purge.store, "delete_key_derived", delete_key_derived)
    monkeypatch.setattr(decision_purge, "_purge_group", purge_group)
    monkeypatch.setattr(decision_purge, "_send_mutations", send_mutations)
    batch = terms.batch()
    batch.heads = {**batch.heads, e: _frozen_head(memory_key=e, pinned=False)}
    batch.edges[e] = [_edge("b.md", key=e_own)]
    batch.beside, batch.beside_authors = (
        {e: _apart(memory_key=e, pinned=True)},
        {e: EXTRACTOR_WRITER},
    )
    ready = [(KEY, Verdict("delete", TERMS)), (e, Verdict("delete", "retention"))]
    await acts.act_deletes(batch, ready, NOW)
    ((whole, partial),) = taken
    derived = {i[5] for i in DERIVED if i != DECISION_ROW}
    assert whole == sorted(derived - {e}) and e not in whole
    assert other[2:] in partial
    assert (("agent-z", "-", "-"), [e]) in groups
    assert all(e not in keys for identity, keys in groups if identity == e_own[1:4])
    purged = {tuple(keys): kw["kept_there"] for keys, kw in terms.fake.named("purge_decisions")}
    assert purged[(e_own,)] == {e_own[4]: "pinned"}


ONE_HOP = ("decision:e",)
TWO_HOPS = ("decision:f", "decision:e")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [ONE_HOP, TWO_HOPS], ids=["pair", "three"])
async def test_decisions_derived_from_each_other_wait_on_none(
    terms: _Terms, path: tuple[str, ...]
) -> None:
    """Decision e is derived from d (this batch's key), and d from e, directly or through
    another decision f a provider's terms mark: each would wait for another for good. So
    d leaves e to its own cascade and is purged at once; on e's own pass, in another
    batch, e leaves the decision derived from it (d, or f) to its cascade the same way and
    is purged too."""
    for key in {KEY, *path}:
        own = (NS, EXTRACTOR_AGENT, "-", "-", key)
        terms.fake.stored[own] = [_edge("a.md", key=own, cause=TERMS)]
    hops = (KEY, *path)
    terms.edges += [_into(a, to_key=b) for a, b in itertools.pairwise(hops)]
    # The row e's own pass finds derived from it: d's, or f's through which d derives.
    d_row = ("acme", NS, EXTRACTOR_AGENT, "-", "-", hops[-2])
    terms.rows.add(d_row)
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == [KEY]
    ((idents, _),) = terms.fake.named("purge_derived")
    assert DECISION_ROW not in idents and DECISION_ROW in terms.rows
    # The other rows' history is gone by the next pass, and e holds d back no more.
    terms.fake.calls.clear()
    batch = terms.batch()
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", TERMS))], NOW) == []
    assert DECISION_ROW in terms.rows
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[batch.key(KEY)]]

    terms.fake.calls.clear()
    e_key = DECISION_ROW[5]
    e_own = (NS, EXTRACTOR_AGENT, "-", "-", e_key)
    batch_e = acts.Batch(
        org="acme",
        namespace=NS,
        pass_id="p2",
        heads={e_key: _head(memory_key=e_key, created_at=CREATED)},
        edges={e_key: [_edge("a.md", key=e_own)]},
        live=lambda ref: ref[1] != "a.md",
        causes={(e_key, "docs", "a.md"): (TERMS, T0)},
        counts=Counter(),
    )
    assert await acts.act_deletes(batch_e, [(e_key, Verdict("delete", TERMS))], NOW) == []
    assert d_row in terms.rows and terms.fake.named("purge_derived") == []
    assert [keys for keys, _ in terms.fake.named("purge_decisions")] == [[e_own]]


SHADOW = shadow_of(NS)
EXTRACTOR_WRITER = "worker:knowledge-source-sync"


def _moved_here() -> SimpleNamespace:
    """The tombstone a labelled write left under the namespace's name when it stored the
    decision in the derived shadow (`SUPERSEDED_TRACE`)."""
    return _head(tombstoned_at=T0, source_trace=SUPERSEDED_TRACE, version=8)


def _apart(**over: Any) -> SimpleNamespace:
    """The decision's row under the shadow's name, with its identity and id, a label set
    and the text `sha-edit`; not pinned unless `over` says."""
    base: dict[str, Any] = dict(
        namespace=SHADOW, version=12, label_set_id=7, pinned=False, content_sha256="sha-edit"
    )
    return _frozen_head(**(base | over))


def _ident(namespace: str, key: str) -> tuple[str, ...]:
    return ("acme", namespace, EXTRACTOR_AGENT, "-", "-", key)


# A person's attestation of the text `sha-edit`, and the tags of a recorded outcome.
ATTESTED: dict[str, Any] = dict(verified_by="user:u-1", verified_sha256="sha-edit")
OUTCOME = ["decision", OUTCOME_KNOWN_TAG]


@pytest.mark.asyncio
async def test_a_head_is_read_where_its_decision_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every key is read under the shadow's name too, in one statement. A key whose newest
    row under the namespace's name is the tombstone a move left, or that holds none there,
    takes its newest row under the shadow's name, unless that is a move's tombstone too. A
    key whose row here stands keeps it as its head, with the shadow's row beside it while
    that is served (a supersede that failed), or while it is the cascade's tombstone under
    a privacy cause, whose purge is owed. A row there that is neither (the tombstone a
    move back left, the cascade's retire, a person's delete, a live row a review rejected)
    marks the key unjudged there, with that row. Fails when the batch judges the move's
    tombstone, reads the other name only for a key whose row here is gone, sets beside a
    head a row no reader is served and no purge is owed, drops an owed purge, or leaves a
    row there that no verdict judged unmarked."""
    moved = _moved_here()
    owed = _apart(tombstoned_at=T0, source_trace="decision_cascade:privacy:retention")
    stored = {
        _ident(SHADOW, "both"): _apart(),
        _ident(SHADOW, "owed"): owed,
        _ident(SHADOW, "gone"): _apart(tombstoned_at=T0, source_trace="decision_cascade:x"),
        _ident(SHADOW, "moved"): _apart(),
        _ident(SHADOW, "none"): _apart(),
        _ident(SHADOW, "back"): _apart(tombstoned_at=T0, source_trace=SUPERSEDED_TRACE),
        _ident(SHADOW, "returned"): _apart(tombstoned_at=T0, source_trace=SUPERSEDED_TRACE),
        _ident(SHADOW, "deleted"): _apart(tombstoned_at=T0, source_trace="memory.delete"),
        _ident(SHADOW, "rejected"): _apart(status="rejected"),
    }
    asked: list[list[tuple[str, ...]]] = []

    async def rows_by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
        asked.append(sorted(idents))
        return {i: stored[i] for i in idents if i in stored}

    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
    keys = (
        "alone",
        "both",
        "owed",
        "gone",
        "moved",
        "none",
        "back",
        "returned",
        "deleted",
        "rejected",
    )
    standing = ("alone", "both", "owed", "gone", "returned", "deleted", "rejected")
    here = {_ident(NS, k): _head(memory_key=k) for k in standing}
    found = {**here, _ident(NS, "moved"): moved, _ident(NS, "back"): moved}
    heads, beside, unjudged = await dc._where_stored([_ident(NS, k) for k in keys], found)
    assert heads == {
        **here,
        _ident(NS, "moved"): stored[_ident(SHADOW, "moved")],
        _ident(NS, "none"): stored[_ident(SHADOW, "none")],
        _ident(NS, "back"): moved,
    }
    assert beside == {_ident(NS, "both"): stored[_ident(SHADOW, "both")], _ident(NS, "owed"): owed}
    there = ("gone", "back", "returned", "deleted", "rejected")
    assert unjudged == {_ident(NS, k): stored[_ident(SHADOW, k)] for k in there}
    assert asked == [sorted(_ident(SHADOW, k) for k in keys)]


# The key's newest row under the namespace's name beside the shadow's served row: the
# tombstone a move left; an unfrozen row a supersede that failed left served; a tombstone
# another hand wrote. Each with the namespaces whose row a delete tombstones with no one
# behind the shadow's row, and with someone behind it, None where that keeps the key.
HERE: dict[str, tuple[SimpleNamespace, list[str], list[str] | None]] = {
    "moved": (_moved_here(), [SHADOW], None),
    "both names served": (_frozen_head(pinned=False), [NS, SHADOW], [NS]),
    "deleted here": (
        _frozen_head(pinned=False, tombstoned_at=T0, source_trace="memory.delete", version=10),
        [SHADOW],
        [],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("here", sorted(HERE))
@pytest.mark.parametrize(
    ("row", "written", "kept_by"),
    [
        (_apart(pinned=True), (NS, EXTRACTOR_WRITER), "pinned"),
        (_apart(**ATTESTED), (NS, EXTRACTOR_WRITER), "attested"),
        (_apart(), (SHADOW, "user:u-1"), "edited"),
        (_apart(tags=OUTCOME), (NS, EXTRACTOR_WRITER), "outcome"),
        (_apart(), (NS, EXTRACTOR_WRITER), ""),
    ],
    ids=["pinned", "attested", "edited", "outcome", "no one stands behind it"],
)
async def test_a_decision_stored_in_the_shadow_is_judged_by_its_row_there(
    fake: _Store,
    monkeypatch: pytest.MonkeyPatch,
    row: SimpleNamespace,
    written: tuple[str, str],
    kept_by: str,
    here: str,
) -> None:
    """A labelled write stored the decision in the derived shadow, and a privacy removal
    that is not a provider's terms marked its edge. Under the namespace's name the key
    holds the tombstone the move left, an unfrozen row a supersede that failed left served,
    or a tombstone another hand wrote. A pass judges the row the shadow holds too: pinned,
    attested at its text, holding a text a person wrote (its author read under the
    shadow's name, since no version under the namespace's name holds that text) or a
    recorded outcome, that row stays. Where it is the head (the move's), the key stays
    (R8), its edge written `kept` with its quotes emptied, and no purge runs. Where it is
    beside the namespace's row, that row keeps its own verdict (R9, R2p): a served one
    leaves every read by the cascade's tombstone, and the purge takes the namespace's name
    alone. With no one behind it, the served rows leave every read by the cascade's
    tombstone and the key is purged under both names. The audit row carries the shadow
    row's label where that row is the head or the purge takes it, and not where the purge
    takes the namespace's name alone and writes nothing there, the row's history stating no
    text it takes. Fails when the pass judges the namespace's row alone, purges the
    row a person stands behind, keeps the namespace's row nobody stands behind served, or
    reads the shadow row's author under the namespace's name alone."""
    ns_row, tombstoned, kept_here = HERE[here]
    edge = _edge("a.md", cause="retention")
    key = (NS, EXTRACTOR_AGENT, "-", "-", KEY)
    fake.stored = {key: [edge]}
    heads = {_ident(NS, KEY): ns_row, _ident(SHADOW, KEY): row}
    authors = {(NS, "sha"): EXTRACTOR_WRITER, (written[0], "sha-edit"): written[1]}
    audited: list[dict[str, Any]] = []
    asked: list[str] = []

    async def candidates(org: str, ns: str, dns: Any, limit: int, **kw: Any) -> list[Any]:
        return [Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=False)]

    async def rows_by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
        return {i: heads[i] for i in idents if i in heads}

    async def head_facts(org: str, ns: str, uris: Any, **kw: Any) -> dict[str, HeadFacts]:
        live = HeadFacts(2, False, None, "-", "d1", 2, {}, ())
        return {u: live for u in uris if (ns, u) == ("docs", "a.md")}

    async def content_authors(org: str, ns: str, pairs: Any) -> dict[str, str]:
        if pairs:
            asked.append(ns)
        return {k: authors[(ns, sha)] for k, sha in pairs if (ns, sha) in authors}

    async def closed() -> bool:
        return False

    async def no_plan(*args: Any, **kw: Any) -> None:
        raise AssertionError("a version plan over a row stored apart")

    async def emit_many(kind: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
        audited.extend(subjects)

    monkeypatch.setattr(decision_sources, "candidates", candidates)
    monkeypatch.setattr(dc, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(decision_sources, "content_authors", content_authors)
    monkeypatch.setattr(dc.decision_gates, "versions_ready", closed)
    monkeypatch.setattr(decision_purge, "mutations_behind", closed)
    monkeypatch.setattr(dc.decision_lineage_links, "ready", closed)
    monkeypatch.setattr(dc, "act_versions", no_plan)
    monkeypatch.setattr(audit, "emit_many", emit_many)
    counts: Counter[str] = Counter()
    res = await dc.cascade_namespace("acme", NS, ["docs"], counts)
    (subject,) = audited
    if kept_by and kept_here is None:
        assert fake.tombstoned == [] and fake.named("purge_decisions") == []
        ((uris, kw),) = fake.named("set_edge_state")
        assert uris == ["a.md"]
        assert (kw["state"], kw["kept_by"], kw["judged_version"], kw["scrub_text"]) == (
            "kept",
            kept_by,
            12,
            True,
        )
        assert subject["action"] == "kept" and counts["kept"] == 1
    else:
        assert fake.tombstoned == (kept_here if kept_by else tombstoned)
        for tomb in fake.named("tombstone"):
            assert tomb["trace"] == "decision_cascade:privacy:retention"
        ((keys, kw),) = fake.named("purge_decisions")
        assert keys == [key] and list(kw["kept_there"]) == ([key[4]] if kept_by else [])
        assert subject["action"] == "deleted" and counts["deleted"] == 1
    stored = audit_label.stored_subject("acme", NS, subject)
    if kept_by and kept_here is not None:
        # The purge takes the namespace's name alone and finds nothing to redact there.
        assert audit_label.FIELD not in stored
    else:
        assert [entry["namespace"] for entry in stored[audit_label.FIELD]] == [SHADOW]
    # The served head's author, then the shadow row's beside it, each under the
    # namespace's name first.
    first = [NS, NS] if here == "both names served" else [NS]
    assert asked == (first + [SHADOW] if kept_by == "edited" else first)
    assert res.left == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pinned", "action"), [(True, "kept"), (False, "deleted")], ids=["pinned", "unpinned"]
)
async def test_a_decision_stored_in_the_shadow_that_a_removal_reached_in_part_is_judged_whole(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, pinned: bool, action: str
) -> None:
    """The decision the shadow holds cites two documents, and one was removed for privacy.
    A decision's row stored apart takes no new version, so no plan moves it: pinned, the
    row stays, its edge at the removed document written `kept` with its quotes emptied and
    the other left, and the plan's steps that leave the row run over its versions
    (`_settle_apart`, tests/unit/test_decision_cascade_versions.py); otherwise it leaves
    every read and is purged whole. Fails when the pass plans to move the row, or leaves
    the key with the removed document's words on its edge."""
    settled: list[str] = []

    async def ready() -> bool:
        return True

    async def settle_apart(batch: acts.Batch, key: str, verdict: Verdict) -> bool:
        settled.append(verdict.kept_by)
        return True

    async def closed() -> bool:
        return False

    async def no_plan(*args: Any, **kw: Any) -> None:
        raise AssertionError("a version plan over a row stored apart")

    monkeypatch.setattr(dc.decision_gates, "versions_ready", ready)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", closed)
    monkeypatch.setattr(dc.decision_lineage_links, "ready", closed)
    monkeypatch.setattr(dc, "act_versions", no_plan)
    monkeypatch.setattr(acts, "_settle_apart", settle_apart)
    causes = {"a.md": ("retention", T0)}
    edges = [_edge("a.md"), _edge("b.md")]
    batch = _batch(_apart(pinned=pinned), edges, gone={"a.md"}, causes=causes)
    row = dc.Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=True)
    res = dc.SweepResult()
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    assert [s["action"] for s in batch.subjects] == [action] and res.left == 0
    if pinned:
        ((uris, kw),) = fake.named("set_edge_state")
        assert uris == ["a.md"]
        assert (kw["state"], kw["kept_by"], kw["scrub_text"]) == ("kept", "pinned", True)
        assert fake.tombstoned == [] and fake.named("purge_decisions") == []
        assert settled == ["pinned"]
    else:
        assert fake.tombstoned == [SHADOW] and settled == []
        assert [keys for keys, _ in fake.named("purge_decisions")] == [[batch.key(KEY)]]


async def _gates_closed(monkeypatch: pytest.MonkeyPatch, *, versions: bool) -> None:
    """The version gate as `versions` says, the mutation tables caught up, no lineage link
    written, and no plan over a row stored apart."""

    async def gate() -> bool:
        return versions

    async def closed() -> bool:
        return False

    async def no_plan(*args: Any, **kw: Any) -> None:
        raise AssertionError("a version plan over a row stored apart")

    monkeypatch.setattr(dc.decision_gates, "versions_ready", gate)
    monkeypatch.setattr(dc.decision_purge, "mutations_behind", closed)
    monkeypatch.setattr(dc.decision_lineage_links, "ready", closed)
    monkeypatch.setattr(dc, "act_versions", no_plan)


async def _decide(batch: acts.Batch) -> dc.SweepResult:
    """`_decide_batch` over the batch's key, whose content the extractor wrote."""
    res = dc.SweepResult()
    row = dc.Candidate(memory_key=KEY, memory_id=M2, edges=(), fresh=True)
    await dc._decide_batch(batch, [row], {KEY: EXTRACTOR_WRITER}, set(), res)
    return res


def test_a_tombstone_under_the_namespace_name_is_deleted_while_the_row_beside_it_stays() -> None:
    """Another hand tombstoned the namespace's row, and the shadow still serves the
    decision, pinned. A privacy removal deletes the tombstone (R2p), judged by its own
    row, and the pin keeps the row beside it, which the delete neither tombstones nor
    purges, unless a provider's terms took the source. With the author of the shadow
    row's text not read, no verdict is given. Fails when the pin on the row beside keeps
    the key, or goes unheard."""
    tomb = _frozen_head(pinned=False, tombstoned_at=T0, source_trace="memory.delete")
    for cause, kept in (("retention", True), (TERMS, False)):
        batch = _batch(tomb, [_edge("a.md")], gone={"a.md"}, causes={"a.md": (cause, T0)})
        batch.beside, batch.beside_authors = {KEY: _apart(pinned=True)}, {KEY: EXTRACTOR_WRITER}
        verdict, frozen = acts.verdict_of(batch, KEY, {}, set(), NOW)
        assert verdict is not None and (verdict.action, frozen) == ("delete", ""), verdict
        assert acts._keeps_beside(batch, KEY, verdict.cause) is kept
        batch.beside_authors = {}
        assert acts.verdict_of(batch, KEY, {}, set(), NOW) == (None, "")


@pytest.mark.asyncio
async def test_a_version_plan_judges_the_head_by_its_own_reason(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both names serve the decision, no one stands behind the namespace's row, the
    shadow's row is pinned, and a privacy removal took one of the two documents. The
    namespace's row is planned version by version by its own reason, none, so the plan
    takes from it what the removal took, and the pinned row beside it stays
    (`_take_beside`), as the expiry leaves it (`decision_rederive._expire_key`, which
    purges the namespace's name alone while that row stands). Fails when the plan hears
    the pin on the row beside, which would keep the namespace's row serving the removed
    document's words."""
    planned: list[str] = []

    async def plan(
        batch: acts.Batch, key: str, verdict: Verdict, frozen: str, *a: Any, **kw: Any
    ) -> Verdict:
        planned.append(frozen)
        return Verdict("none")

    await _gates_closed(monkeypatch, versions=True)
    monkeypatch.setattr(dc, "act_versions", plan)
    edges = [_edge("a.md"), _edge("b.md")]
    causes = {"a.md": ("retention", T0)}
    batch = _batch(_frozen_head(pinned=False), edges, gone={"a.md"}, causes=causes)
    batch.beside, batch.beside_authors = {KEY: _apart(pinned=True)}, {KEY: EXTRACTOR_WRITER}
    res = await _decide(batch)
    assert planned == [""] and res.left == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "kept_by"),
    [(_apart(), ""), (_apart(pinned=True), "pinned"), (_apart(tags=OUTCOME), "outcome")],
    ids=["no one stands behind it", "pinned", "outcome"],
)
async def test_a_decision_stored_in_the_shadow_that_lost_a_document_is_settled(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, row: SimpleNamespace, kept_by: str
) -> None:
    """The decision the shadow holds cites two documents, and one went with no privacy
    cause. No plan runs over its versions, and the key settles, so no sweep selects it
    again (tests/unit/test_decision_candidates_sql.py): its own edge at the gone document
    is dropped and the row stays served by the other; for a row a person or a process
    stands behind, that edge is written `kept` with its quotes and nothing is dropped.
    Fails when the verdict stays `none`, which leaves the live edge at the gone document
    for every sweep to select again."""
    await _gates_closed(monkeypatch, versions=True)
    edges = [_edge("a.md"), _edge("b.md")]
    batch = _batch(row, edges, gone={"a.md"}, causes={"a.md": ("deleted", T0)})
    res = await _decide(batch)
    assert fake.named("tombstone") == [] and fake.named("purge_decisions") == []
    if kept_by:
        ((uris, kw),) = fake.named("set_edge_state")
        assert uris == ["a.md"]
        assert (kw["state"], kw["kept_by"], kw["scrub_text"]) == ("kept", kept_by, False)
        assert fake.named("drop_edges") == []
    else:
        assert fake.named("drop_edges") == [["a.md"]] and fake.named("set_edge_state") == []
    assert res.left == 0


@pytest.mark.asyncio
async def test_a_decision_stored_in_the_shadow_whose_documents_went_stays_served(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both documents of the decision the shadow holds went with no privacy cause, and no
    one stands behind it. It is not retired (R10), which would tombstone the row under the
    shadow's name for a revive to restore: its own edges are dropped and the row stays
    served, as the move's tombstone under the namespace's name is judged (R4). Fails when
    the pass tombstones the row or leaves an edge at a gone document."""
    await _gates_closed(monkeypatch, versions=True)
    causes = {"a.md": ("deleted", T0), "b.md": ("store_retired", T0)}
    edges = [_edge("a.md"), _edge("b.md")]
    batch = _batch(_apart(), edges, gone={"a.md", "b.md"}, causes=causes)
    res = await _decide(batch)
    assert fake.named("drop_edges") == [["a.md", "b.md"]]
    assert fake.named("tombstone") == [] and fake.named("set_edge_state") == []
    assert fake.named("purge_decisions") == [] and res.left == 0

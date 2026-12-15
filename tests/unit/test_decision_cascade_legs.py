"""What the decision cascade does once a key has its verdict
(`server.memory.app.decision_cascade_acts`), over fakes of the edge store, the tombstone
write and the purge: a retire tombstones exactly with no content refusal and writes own
edges only; a contended edge write leaves the key; a keep under a privacy cause empties
the quotes and marks the earlier edges; a judge records the version judged; a drop names
own edges only; a privacy delete's first phase stamps and tombstones with no audit row,
its second purges by the record's deadline and leaves an unconfirmed key; the public
counts (the kill switch: tests/unit/test_decision_cascade_backfill.py)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index.domain import PURGE_DUE_BY
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_cascade_acts as acts
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Verdict
from server.workers.status import PUBLIC_COUNTS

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
    answer one edge fewer than it was given."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.short = False
        self.confirmed: int | None = None
        self.stored: dict[Any, list[LineageEdge]] = {}

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            self.calls.append(("set_edge_state", ([e.source_uri for e in edges], kw)))
            if self.short:
                self.short = False
                return len(edges) - 1
            return len(edges)

        async def drop_edges(org: str, edges: Any, **kw: Any) -> None:
            self.calls.append(("drop_edges", [e.source_uri for e in edges]))

        async def tombstone(head: Any, **kw: Any) -> None:
            self.calls.append(("tombstone", kw))

        async def retire_derived(head: Any, **kw: Any) -> None:
            self.calls.append(("retire_derived", kw))

        async def announce(events: Any) -> None:
            self.calls.append(("announce", [name for name, _ in events]))

        async def purge(org: str, keys: Any, **kw: Any) -> int:
            self.calls.append(("purge_decisions", (list(keys), kw)))
            return len(keys) if self.confirmed is None else self.confirmed

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: self.stored.get(k, []) for k in keys}

        from server.memory.app import handlers

        monkeypatch.setattr(acts.store, "set_edge_state", set_edge_state)
        monkeypatch.setattr(acts.store, "drop_edges", drop_edges)
        monkeypatch.setattr(acts.store, "edges_of_decisions", edges_of_decisions)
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
    }
    assert batch.counts == Counter(deleted=1)
    assert batch.subjects[0]["reason"] == "source_removed:retention"

    fake.confirmed = 0
    fake.stored[(NS, EXTRACTOR_AGENT, "-", "-", KEY)] = [_edge("a.md", cause="retention")]
    batch = _batch(_head(), [_edge("a.md")], gone={"a.md"}, causes={"a.md": ("retention", T0)})
    assert await acts.act_deletes(batch, [(KEY, Verdict("delete", "retention"))], NOW) == [KEY]
    assert batch.counts == Counter() and batch.subjects == []

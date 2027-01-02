"""The lineage app (`server.memory.app.decision_lineage`): the edge `record_mined` writes
for a mined row, which stored edge it may replace, and what a removal of documents would
do to their decisions."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.erasure.store import steps_lineage
from server.knowledge.app import document_removals, document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import Removal
from server.memory.api.models_crud import MemoryRestoreOutput
from server.memory.app import decision_lineage
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
M2 = "00000000-0000-0000-0000-0000000000a2"
QUOTE = Quote("ship it now", None, "", None, None, None, "")


def _row(key: str = "decision:k", uri: str = "a.md", **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="o",
        namespace="ns",
        agent=AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=M2,
        version=42,
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha-now",
        value="Decided.",
        tags=["decision"],
        source_resource_id=f"knowledge:docs/{uri}#Intro",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _edge(row: Any, uri: str = "a.md", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=decision_lineage.memory_key_of(row),
        doc_namespace="docs",
        source_uri=uri,
        memory_id=row.memory_id,
        section="Intro",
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
        version=7,
    )
    base.update(over)
    return LineageEdge(**base)


class _Store:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, edges: list[LineageEdge]) -> None:
        self.edges = edges
        self.reads = 0
        self.inserts = 0
        self.writes: list[LineageEdge] = []
        self.rewrites: list[tuple[LineageEdge, int]] = []
        self.landed = True
        self.forms: list[str] = []  # each rewrite's form
        monkeypatch.setattr(decision_sources, "edges_of_decisions", self.edges_of_decisions)
        monkeypatch.setattr(decision_sources, "write_edges", self.write_edges)
        monkeypatch.setattr(decision_sources, "rewrite_edges", self.rewrite_edges)

    async def edges_of_decisions(self, org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        self.reads += 1
        out: dict[Any, list[LineageEdge]] = {}
        for e in self.edges:
            if e.key in keys:
                out.setdefault(e.key, []).append(e)
        return out

    async def write_edges(self, edges: Any, **kw: Any) -> None:
        self.inserts += bool(edges)
        self.writes.extend(edges)

    async def rewrite_edges(self, pairs: Any, **kw: Any) -> list[LineageEdge]:
        self.rewrites.extend(pairs)
        self.forms.append(kw.get("form", "plain"))
        return [] if self.landed else [e for e, _over in pairs]


def _fresh(row: Any, uri: str = "a.md", **md: Any) -> LineageEdge:
    return decision_lineage.fresh_edge(
        "o",
        row,
        doc_namespace="docs",
        source_uri=uri,
        section="Intro",
        doc_revision=3,
        doc_metadata=md,
        quotes=[QUOTE],
        check_flags=(),
    )


async def _mine(row: Any, uri: str = "a.md", **md: Any) -> None:
    await decision_lineage.record_mined("o", [(row, _fresh(row, uri, **md))])


@pytest.mark.parametrize(("md", "owner"), [({"_user_id": "u"}, "u"), ({}, "")])
async def test_the_edge_records_the_documents_owner(
    monkeypatch: pytest.MonkeyPatch, md: dict[str, Any], owner: str
) -> None:
    st = _Store(monkeypatch, [])
    await _mine(_row(), **md)
    (edge,) = st.writes
    assert edge.doc_user_id == owner


@pytest.mark.parametrize(
    ("stored", "row", "action"),
    [
        ({"state": "refused"}, {}, None),
        ({"state": "kept", "kept_by": "pinned"}, {}, None),
        ({"state": "retired", "cause": "deleted"}, {"tombstoned_at": "2026-01-01"}, None),
        ({"state": "retired", "cause": "deleted"}, {}, None),
        ({"state": "deleted", "source_uri": ""}, {}, "write"),
        (
            {"state": "live", "quotes": (Quote("old", None, "", None, None, None, ""),)},
            {},
            "rewrite",
        ),
        (None, {}, "write"),
    ],
    ids=["refused", "kept", "retired, row gone", "retired, restored", "deleted", "live", "none"],
)
async def test_record_mined_replaces_only_what_it_may(
    monkeypatch: pytest.MonkeyPatch, stored: Any, row: dict[str, Any], action: str | None
) -> None:
    mined = _row(**row)
    st = _Store(monkeypatch, [] if stored is None else [_edge(mined, **stored)])
    await _mine(mined)
    if action is None:
        assert st.writes == [] and st.rewrites == []
        return
    (edge,) = st.writes if action == "write" else [e for e, _ in st.rewrites]
    assert (edge.state, edge.cause, edge.memory_id) == ("live", "", M2)
    assert edge.quotes == (QUOTE,) and edge.doc_revision == 3 and edge.judged_version == 42
    if action == "rewrite":
        assert st.rewrites[0][1] == 7 and st.writes == []
    else:
        assert st.rewrites == []


@pytest.mark.parametrize(
    ("stored", "row", "restored", "left"),
    [
        ({"state": "refused"}, {}, False, True),
        ({"cause": "erasure"}, {}, False, True),
        ({"state": "kept", "kept_by": "pinned"}, {}, False, True),
        ({"state": "retired", "cause": "deleted"}, {"tombstoned_at": "2026-01-01"}, False, True),
        ({"state": "retired", "cause": "deleted"}, {}, True, True),
        ({"state": "retired", "cause": "deleted"}, {}, False, False),
        ({"state": "kept", "kept_by": "pinned", "memory_id": M1}, {}, False, False),
        ({"state": "retired", "cause": "deleted", "memory_id": M1}, {}, True, False),
        ({}, {}, True, False),
    ],
    ids=[
        "refused",
        "erasure",
        "kept",
        "retired, row gone",
        "retired, restore marked",
        "retired",
        "earlier kept",
        "earlier retired",
        "live",
    ],
)
def test_a_fresh_edge_leaves_as_stored_only_what_it_never_replaces(
    stored: dict[str, Any], row: dict[str, Any], restored: bool, left: bool
) -> None:
    """A row's own `retired` edge stays while its own edges mark a person's restore
    (`restored`): turned live by a mining, it would take the restore with it."""
    mined = _row(**row)
    assert decision_lineage.left_as_stored(_edge(mined, **stored), mined, restored=restored) is left


async def test_record_mined_rewrites_a_retired_edge_a_document_restore_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row a document's restore brought back: its edge at that document `live`, and its
    edge at a.md, a document back since, `retired`. The own edges mark no restore, so a
    mining of a.md turns that edge live. Fails when the mining leaves it, as it leaves the
    edges of a row a person restored."""
    mined = _row()
    retired = _edge(mined, state="retired", cause="deleted")
    st = _Store(monkeypatch, [retired, _edge(mined, "b.md")])
    await _mine(mined)
    assert [(e.source_uri, e.state) for e, _version in st.rewrites] == [("a.md", "live")]
    assert decision_lineage.restore_marked_by(mined, [retired]) is True


async def test_record_mined_rewrites_the_edges_a_document_restore_cut_short_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `knowledge.restore` of a.md brought the row back, but its edge write did not land:
    a.md's edge is `retired` with the restore's stamp, b.md's `retired`. The own edges
    mark no person's restore, so a mining of a.md turns that edge live. Fails when the
    all-`retired` edges read as a person's restore and the mining leaves the edge."""
    mined = _row()
    stamped = _edge(mined, state="retired", cause="deleted", kept_by="document")
    other = _edge(mined, "b.md", state="retired", cause="deleted")
    st = _Store(monkeypatch, [stamped, other])
    await _mine(mined)
    assert [(e.source_uri, e.state, e.kept_by) for e, _v in st.rewrites] == [("a.md", "live", "")]
    assert decision_lineage.restore_marked_by(mined, [stamped, other]) is False
    assert decision_lineage.restore_marked_by(mined, [replace(stamped, kept_by=""), other])


async def test_the_edges_of_a_run_are_one_read_and_one_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when recording the edges of several rows reads or inserts once per row."""
    rows = [
        _row(f"decision:k{i}", memory_id=f"00000000-0000-0000-0000-00000000000{i}")
        for i in range(3)
    ]
    stale = _edge(rows[2], quotes=(Quote("old", None, "", None, None, None, ""),))
    st = _Store(monkeypatch, [stale])
    await decision_lineage.record_mined("o", [(row, _fresh(row)) for row in rows])
    assert (st.reads, st.inserts) == (1, 1)
    assert [e.key[4] for e in st.writes] == ["decision:k0", "decision:k1"]
    assert [(e.key[4], over) for e, over in st.rewrites] == [("decision:k2", 7)]


async def test_a_remine_at_a_new_revision_is_one_read_one_rewrite_and_one_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrites of a run's changed edges go one statement per edge: every
    stored edge of a document re-mined at a new revision differs from the fresh one."""
    rows = [
        _row(f"decision:k{i}", memory_id=f"00000000-0000-0000-0000-00000000000{i}")
        for i in range(3)
    ]
    stored = [_edge(row) for row in rows]
    read = [decision_sources._row(e, e.version) | {"changed_at": None} for e in stored]
    back = [
        {
            "namespace": "ns",
            "agent": AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_key": e.key[4],
            "doc_namespace": "docs",
            "source_uri": "a.md",
            "version": e.version + 1,
            "memory_id": e.memory_id,
            "state": "live",
            "cause": "",
            "doc_revision": 3,
            "pass_id": "",
        }
        for e in stored
    ]
    ch = RecordingCH().on("source_uri, memory_id", read).on("source_uri, version", back)
    monkeypatch.setattr(decision_sources, "_default_client", lambda: ch)
    missed = await decision_lineage.record_mined("o", [(row, _fresh(row)) for row in rows])
    assert missed == []
    assert [s.kind for s in ch.calls] == ["query_all", "execute", "query_all"]
    assert len(ch.calls[1].params["keys"]) == 3


async def test_record_mined_answers_the_rewrites_that_did_not_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row()
    st = _Store(monkeypatch, [_edge(row, quotes=())])
    st.landed = False
    fresh = _fresh(row)
    assert await decision_lineage.record_mined("o", [(row, fresh)]) == [fresh]


async def test_a_placement_rewrites_an_edge_that_differs_in_what_it_supports_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a placement onto a decision this document is a source of leaves its
    stored edge naming the version and stance it stored because its words read alike, or
    when a re-mine rewrites an edge for its versions or stance."""
    row = _row()
    fresh = replace(_fresh(row), record_ids=("v3",), stance="changes")
    stored = replace(fresh, record_ids=("v2",), stance="restates", version=7)
    st = _Store(monkeypatch, [stored])
    await decision_lineage.record_mined("o", [(row, fresh)])
    assert st.rewrites == []
    await decision_lineage.record_mined("o", [(row, fresh)], form="placed")
    assert st.rewrites == [(fresh, 7)] and st.forms == ["plain", "placed"]


async def test_an_earlier_edge_at_another_address_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row(uri="b.md")
    earlier = _edge(row, "a.md", memory_id=M1, state="retired", cause="deleted")
    st = _Store(monkeypatch, [earlier])
    await _mine(row, "b.md")
    (edge,) = st.writes
    assert (edge.source_uri, edge.memory_id, edge.state) == ("b.md", M2, "live")
    assert st.rewrites == []


@pytest.mark.parametrize(
    ("stored", "rewritten"),
    [
        ({"state": "live"}, True),
        ({"state": "retired", "cause": "deleted"}, True),
        ({"state": "kept", "kept_by": "pinned", "cause": "unknown"}, True),
        ({"state": "refused"}, False),
        ({"state": "retired", "cause": "erasure"}, False),
    ],
)
async def test_an_earlier_incarnations_edge_at_the_address(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], rewritten: bool
) -> None:
    row = _row()
    st = _Store(monkeypatch, [_edge(row, memory_id=M1, **stored)])
    await _mine(row)
    assert st.writes == []
    if rewritten:
        ((edge, over),) = st.rewrites
        assert over == 7 and (edge.memory_id, edge.state, edge.cause) == (M2, "live", "")
    else:
        assert st.rewrites == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_rewrite_over_a_version_stamped_since_lands_nothing(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("decision_sources"), ddl("documents"))
    row = _row()
    read = _edge(row, memory_id=M1, state="retired", cause="deleted", doc_user_id="u")
    await ch.insert(decision_sources.TABLE, [decision_sources._row(read, read.version)])
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    fresh = replace(read, memory_id=M2, state="live", cause="", quotes=(QUOTE,))
    assert await decision_sources.rewrite_edges([(fresh, read.version)], ch=ch) == [fresh]
    (head,) = await ch.query_all("SELECT cause, quotes FROM loom.decision_sources FINAL")
    assert head == {"cause": "erasure", "quotes": "[]"}


class _Removal:
    """Edges of documents, rows, authors and heads for `removal_effects`; with `restored`,
    a decision a person restored too, whose edge at the gone `gone.md` records it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, restored: bool = False) -> None:
        rows = {
            "unfrozen": _row("decision:unfrozen"),
            "pinned": _row("decision:pinned", pinned=True),
            "elsewhere": _row("decision:elsewhere"),
            "hidden": _row("decision:hidden", namespace="secret"),
            "unknown": _row("decision:unknown"),
        }
        if restored:
            rows["restored"] = _row("decision:restored")
        self.rows = {decision_lineage.memory_key_of(r): r for r in rows.values()}
        doc_edges = [_edge(r) for r in rows.values()]
        others = [_edge(rows["elsewhere"], "b.md")]
        if restored:
            kept = dict(state="kept", cause="deleted", kept_by="restored")
            others.append(_edge(rows["restored"], "gone.md", **kept))

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            return [e for e in doc_edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            out: dict[Any, list[LineageEdge]] = {}
            for e in [*doc_edges, *others]:
                if e.key in keys:
                    out.setdefault(e.key, []).append(e)
            return out

        async def by_identity(keys: Any, **kw: Any) -> Any:
            return {k: self.rows[k[1:]] for k in keys if k[1:] in self.rows}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            return {k: "worker:knowledge-source-sync" for k, _ in pairs if k != "decision:unknown"}

        async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
            return ns != "secret"

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
            live = HeadFacts(1, False, None, "-", "d", 1, {}, ())
            return {u: live for u in uris if u == "b.md"}

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(decision_lineage, "memory_rows_by_identity_keys", by_identity)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(document_state, "head_facts", head_facts)


async def test_removal_effects_count_what_a_removal_would_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Removal(monkeypatch)
    got = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    assert got == {"a.md": (1, 1), "c.md": (0, 0)}


async def test_removal_effects_count_a_restore_another_document_s_edge_records_as_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision a person restored while gone.md is gone, whose edge there records the
    restore, is kept by the cascade once a.md goes too (R8). Fails when the preview reads
    the frozen rule over the edges at a.md alone and counts it among those a removal
    retires."""
    _Removal(monkeypatch, restored=True)
    got = await decision_lineage.removal_effects("o", "docs", ["a.md"])
    assert got == {"a.md": (1, 2)}


async def test_restorable_counts_leave_out_a_row_another_document_s_edge_records_a_restore_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A served decision whose edge at the deleted a.md is live, and whose edge at the gone
    gone.md records a person's restore: the cascade keeps it when a.md goes (R8), so a
    restore of a.md brings nothing back. Fails when the count reads the frozen rule over
    the edges at a.md alone and counts the decision restorable."""
    now = datetime.now(UTC).replace(tzinfo=None)
    restored = _row("decision:restored", memory_id=M3)
    kept = _edge(restored, "gone.md", state="kept", cause="deleted", kept_by="restored")
    _Restore(monkeypatch, [_edge(restored), kept], [restored])
    deleted = {"a.md": now - timedelta(days=1)}
    assert await decision_lineage.restorable_counts("o", "docs", deleted) == {}


async def test_removal_effects_name_at_most_a_thousand_documents() -> None:
    with pytest.raises(ValueError):
        await decision_lineage.removal_effects("o", "docs", [f"{i}.md" for i in range(1001)])


M3 = "00000000-0000-0000-0000-0000000000a3"
M4 = "00000000-0000-0000-0000-0000000000a4"


class _Restore:
    """A deleted document's edges with each key's head (tombstoned or served), its
    author, the caller's namespaces, another writer's records and memory.restore, for
    `restorable_counts` and `restore_for_document`. The edge writes land on what the reads
    answer after them (`stored`, by memory id and address), but with `lose_live` a write of
    `live` edges, and a stamp of an edge whose memory id is in `lose_stamp`, which lands
    none, and with `fail_clear` a clear of a stamp raises. A restore serves its row from
    then on, and answers restored only for a row it found tombstoned; an answer
    `("written", error)` raises once it has served it, and `live` serves it first, as
    another call's restore just before. A review
    lease of a memory id in `busy` is held elsewhere and raises OverloadedError; `waits`
    lists each lease's wait. `events` orders the review leases taken, the stamps, restores,
    clears and live writes."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        edges: list[LineageEdge],
        heads: list[Any],
        *,
        others: frozenset[str] = frozenset(),
        restore: dict[str, Any] | None = None,
    ) -> None:
        self.restored: list[str] = []
        self.written: list[tuple[list[str], dict[str, Any]]] = []
        self.audited: list[tuple[str, list[str]]] = []
        self.events: list[tuple[str, str]] = []
        self.lose_live = False
        self.lose_stamp: set[str] = set()
        self.fail_clear = False
        self.busy: set[str] = set()
        self.waits: list[float] = []
        self.stored = {(e.memory_id, e.source_uri): (e.state, e.kept_by) for e in edges}
        by_key = {decision_lineage.memory_key_of(h): h for h in heads}
        self.heads = by_key
        answers = restore or {}

        def now(e: LineageEdge) -> LineageEdge:
            state, kept_by = self.stored[(e.memory_id, e.source_uri)]
            return replace(e, state=state, kept_by=kept_by)

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            return [now(e) for e in edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: [now(e) for e in edges if e.key == k] for k in keys}

        async def by_identity(keys: Any, **kw: Any) -> Any:
            return {k: by_key[k[1:]] for k in keys if k[1:] in by_key}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            return {k: "worker:knowledge-source-sync" for k, _ in pairs}

        async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
            return ns != "secret"

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
            return {}

        async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> Any:
            if key in others:
                return SimpleNamespace(agent="planner", user_id="-", session_id="-")
            return None

        async def handle_memory_restore(input: Any) -> Any:
            self.restored.append(input.memory_key)
            self.events.append(("restore", input.memory_key))
            answer = answers.get(input.memory_key, "restored")
            if isinstance(answer, BaseException):
                raise answer
            key = (input.namespace, AGENT, "-", "-", input.memory_key)
            row = by_key[key]
            found_live = row.tombstoned_at is None or answer == "live"
            if answer in ("restored", "live") or isinstance(answer, tuple):
                by_key[key] = SimpleNamespace(**{**vars(row), "tombstoned_at": None})
            if isinstance(answer, tuple):
                raise answer[1]
            return MemoryRestoreOutput(
                restored=answer == "restored" and not found_live,
                expired=answer == "expired",
                memory_id=row.memory_id,
                version=row.version + 1,
            )

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            if not edges:
                return 0
            kept_by = kw.get("kept_by", "")
            kind = "live" if kw["state"] == "live" else "stamp" if kept_by else "clear"
            self.events.extend((kind, e.memory_id) for e in edges)
            if self.fail_clear and kind == "clear":
                raise RuntimeError("the clear failed")
            lost = kind == "stamp" and any(e.memory_id in self.lose_stamp for e in edges)
            if (self.lose_live and kind == "live") or lost:
                return 0
            self.written.append(([e.memory_id for e in edges], kw))
            for e in edges:
                self.stored[(e.memory_id, e.source_uri)] = (kw["state"], kept_by)
            return len(edges)

        @contextlib.asynccontextmanager
        async def review_lease(
            org: str, memory_id: str, *, wait_s: float = 5.0
        ) -> AsyncIterator[None]:
            self.waits.append(wait_s)
            if memory_id in self.busy:
                raise OverloadedError("busy", retry_after_s=1)
            self.events.append(("lease", memory_id))
            yield

        async def emit_many(event: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
            self.audited.append((namespace, [s["memory_id"] for s in subjects]))

        from server.memory.app import decision_review
        from server.memory.app import restore as memory_restore

        monkeypatch.setattr(decision_review, "review_lease", review_lease)
        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(decision_lineage, "memory_rows_by_identity_keys", by_identity)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(decision_lineage.records, "live_writer_record", live_writer_record)
        monkeypatch.setattr(decision_lineage.audit, "emit_many", emit_many)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(memory_restore, "handle_memory_restore", handle_memory_restore)


async def test_restorable_counts_count_the_rows_a_restore_brings_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a naive UTC time as ClickHouse answers it is compared with an aware
    clock (a TypeError), or when a retirement past the window, an earlier incarnation's
    edge, the live edge of a frozen row, a privacy-marked edge or a namespace the caller
    may not read counts as restorable: a restore answers `replaced` or brings nothing
    back for each."""
    now = datetime.now(UTC).replace(tzinfo=None)
    gone = {"tombstoned_at": now, "source_trace": "decision_cascade:deleted"}
    fresh = _row("decision:fresh", memory_id=M1, **gone)
    old = _row("decision:old", memory_id=M2, **gone)
    unfrozen = _row("decision:unfrozen", memory_id=M3)
    pinned = _row("decision:pinned", memory_id=M4, pinned=True)
    # The key was mined again from another document: its head is a later row.
    remined = _row("decision:remined", memory_id=M2)
    marked = _row("decision:marked", memory_id=M2, **gone)
    hidden = _row("decision:hidden", namespace="secret", memory_id=M2, **gone)
    edges = [
        _edge(fresh, state="retired", changed_at=now - timedelta(days=2)),
        _edge(old, state="retired", changed_at=now - timedelta(days=20)),
        _edge(unfrozen),
        _edge(pinned),
        _edge(remined, memory_id=M1, state="retired", changed_at=now),
        _edge(marked, state="retired", cause="retention", changed_at=now),
        _edge(hidden, state="retired", changed_at=now),
    ]
    _Restore(monkeypatch, edges, [fresh, old, unfrozen, pinned, remined, marked, hidden])
    deleted_at = now - timedelta(days=1)
    got = (await decision_lineage.restorable_counts("o", "docs", {"a.md": deleted_at}))["a.md"]
    assert (got.retired, got.restorable) == (2, 2)
    assert got.ids == (M1, M3)
    first = now - timedelta(days=2) + decision_lineage.MEMORY_RESTORE_WINDOW
    assert got.until == first.replace(tzinfo=UTC)


async def test_a_restore_of_an_earlier_incarnations_document_restores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K's retired edge at the document names m1; K's head is m2, mined from another
    document and tombstoned by the cascade. Fails when the restore brings m2 back."""
    head = _row(
        memory_id=M2, tombstoned_at=datetime.now(UTC), source_trace="decision_cascade:deleted"
    )
    edge = _edge(head, memory_id=M1, state="retired", changed_at=datetime.now(UTC))
    fake = _Restore(monkeypatch, [edge], [head])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 1, 0)
    assert fake.restored == []


async def test_a_restore_leaves_a_decision_a_person_restored_and_counts_it_in_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person restored the decision with memory.restore, which writes no edge, so its
    edge at a.md is still `retired` while its row is served. Fails when the document's
    restore restores it again and turns that edge live, so the own edges no longer mark
    the restore the cascade's next pass keeps on them (R8), or when the preview counts
    it among the decisions the restore brings back."""
    now = datetime.now(UTC)
    row = _row("decision:back", memory_id=M3)
    fake = _Restore(monkeypatch, [_edge(row, state="retired", changed_at=now)], [row])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert [ids for ids, _kw in fake.written if ids] == []
    assert fake.restored == [] and fake.audited == []
    deleted = {"a.md": now.replace(tzinfo=None) - timedelta(days=1)}
    assert await decision_lineage.restorable_counts("o", "docs", deleted) == {}


async def test_a_restore_brings_back_the_edge_of_a_decision_another_document_s_restore_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision of a.md, b.md and c.md came back through a.md's restore, which turned
    a.md's edge live, while b.md and c.md are still gone. Fails when the restore of b.md
    leaves b.md's edge `retired`, reading the served row as one a person restored: the
    decision then counts no source at b.md while c.md is gone, so a mining of a.md that
    no longer states it finds no other source and deletes what b.md still states; or
    when the preview leaves it out of what the restore of b.md brings back."""
    now = datetime.now(UTC)
    row = _row("decision:back", memory_id=M3)
    edges = [
        _edge(row, "a.md", changed_at=now),
        _edge(row, "b.md", state="retired", changed_at=now),
        _edge(row, "c.md", state="retired", changed_at=now),
    ]
    fake = _Restore(monkeypatch, edges, [row])
    deleted = {"b.md": now.replace(tzinfo=None) - timedelta(days=1)}
    got = (await decision_lineage.restorable_counts("o", "docs", deleted))["b.md"]
    assert (got.retired, got.restorable, got.ids) == (1, 1, (M3,))
    assert await decision_lineage.restore_for_document("o", "docs", "b.md") == (1, 0, 0)
    key = decision_lineage.memory_key_of(row)
    assert fake.written == [
        ([M3], {"state": "retired", "cause": "", "kept_by": "document", "pass_id": ""}),
        ([M3], {"state": "live", "judged_version": {key: 43}}),
    ]
    assert fake.restored == ["decision:back"]


async def test_a_restore_stamps_the_edge_under_the_lease_before_it_restores_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the document's restore restores the row before its edge carries the
    restore's stamp, or outside the decision's review lease: cut short between the row and
    the live write, the row's `retired` edges would read as a person's restore (R8), which
    no privacy cause or deletion of its documents undoes."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    row = _row("decision:back", **gone)
    fake = _Restore(monkeypatch, [_edge(row, state="retired", changed_at=datetime.now(UTC))], [row])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.events == [
        ("lease", M2),
        ("stamp", M2),
        ("restore", "decision:back"),
        ("live", M2),
    ]
    assert fake.stored == {(M2, "a.md"): ("live", "")}


async def test_a_restore_that_did_not_bring_the_row_back_clears_its_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore that failed before it wrote the row, and one past the window, each after
    the edge was stamped. Fails when either leaves the stamp, which would read a person's
    later `memory.restore` of the row as a document's, or when the stamp of a restore that
    failed after it wrote the row is cleared: that row answers to its documents."""
    from server.core.errors import BackendUnavailableError

    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    rows = [
        _row(f"decision:{name}", memory_id=mid, **gone)
        for name, mid in (("down", M1), ("written", M2), ("expired", M3))
    ]
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in rows]
    answers = {
        "decision:down": BackendUnavailableError("down"),
        "decision:written": ("written", BackendUnavailableError("down after the write")),
        "decision:expired": "expired",
    }
    fake = _Restore(monkeypatch, edges, rows, restore=answers)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 1)
    assert fake.stored == {
        (M1, "a.md"): ("retired", ""),
        (M2, "a.md"): ("retired", "document"),
        (M3, "a.md"): ("retired", ""),
    }
    assert [kind for kind, _id in fake.events if kind == "live"] == []


@pytest.mark.parametrize("why", ["busy lease", "stamp lost"])
async def test_a_decision_deferred_before_its_restore_keeps_its_edge_as_it_was(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """A review, a move or the cascade holds one decision's review lease, or that
    decision's edge moved since the read so its stamp does not land, while the other
    decision is free. Fails when the document's restore waits for the lease (200 busy
    leases would add minutes to the request), restores the held decision's row or leaves a
    stamp on its edge, fails the other decision, counts the deferred one rather than noting
    it (`decisions_deferred`), or notes a busy lease with the reason a review's own save
    gives, which asks for a retry that restores no decision: the cascade's next pass
    revives it once every document is back (R3)."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    held, free = _row("decision:held", memory_id=M1, **gone), _row("decision:free", **gone)
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in (held, free)]
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        decision_lineage.degradations,
        "partial",
        lambda op, effect, e: noted.append((effect, str(e))),
    )
    fake = _Restore(monkeypatch, edges, [held, free])
    if why == "busy lease":
        fake.busy = {M1}
        reason = (
            "decision busy; the cascade's next pass restores it once all its documents are back"
        )
    else:
        fake.lose_stamp = {M1}
        reason = "edge moved"
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.waits == [0, 0]
    assert fake.restored == ["decision:free"]
    assert fake.stored[(M1, "a.md")] == ("retired", "")
    assert fake.stored[(M2, "a.md")] == ("live", "")
    assert noted == [("decisions_deferred", reason)]


async def test_a_second_document_restore_finishes_a_stamped_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision of a.md and b.md, both deleted and the row retired; a.md is restored,
    but the write that turns its edge live does not land. Fails when the row's edges then
    read as a person's restore (every one `retired`, the stamp left), or when a second
    `restore_for_document` of a.md leaves the stamped edge of the row it brought back: it
    counts it and turns it live."""
    now = datetime.now(UTC)
    gone = {"tombstoned_at": now, "source_trace": "decision_cascade:deleted"}
    row = _row("decision:back", **gone)
    edges = [
        _edge(row, state="retired", cause="deleted", changed_at=now),
        _edge(row, "b.md", state="retired", cause="deleted", changed_at=now),
    ]
    fake = _Restore(monkeypatch, edges, [row])
    fake.lose_live = True
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.stored[(M2, "a.md")] == ("retired", "document")
    key = decision_lineage.memory_key_of(row)
    back = fake.heads[key]
    stored = (await decision_sources.edges_of_decisions("o", [key]))[key]
    assert decision_lineage.served(back) and not decision_lineage.restore_marked_by(back, stored)
    fake.lose_live = False
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.stored == {(M2, "a.md"): ("live", ""), (M2, "b.md"): ("retired", "")}


@pytest.mark.parametrize("stamped", [False, True], ids=["read unstamped", "read stamped"])
async def test_a_restore_that_finds_the_row_served_since_its_read_counts_it_in_none(
    monkeypatch: pytest.MonkeyPatch, stamped: bool
) -> None:
    """The restore of a.md read the row tombstoned, and another call restored it before
    this restore's memory.restore, which finds it served. Fails when an edge read without
    the stamp counts the row restored or turns live: a person's restore may have brought it
    back, and its edges must mark that restore. An edge read stamped, which a document's
    restore cut short left, is finished: it counts and turns live."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    row = _row("decision:back", **gone)
    edge = _edge(row, state="retired", changed_at=datetime.now(UTC))
    fake = _Restore(
        monkeypatch,
        [replace(edge, kept_by="document") if stamped else edge],
        [row],
        restore={"decision:back": "live"},
    )
    counts = (1, 0, 0) if stamped else (0, 0, 0)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == counts
    last = ("live", M2) if stamped else ("clear", M2)
    assert fake.events == [("lease", M2), ("stamp", M2), ("restore", "decision:back"), last]
    assert fake.stored == {(M2, "a.md"): ("live", "") if stamped else ("retired", "")}


@pytest.mark.parametrize("other", ["retired", "stamped", "live"])
async def test_a_row_another_documents_restore_served_since_the_read_is_finished(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """Restores of a.md and b.md both read the decision's row tombstoned; b.md's restore
    brought the row back first, so a.md's finds it served with a.md's edge read unstamped.
    Fails when a.md's restore answers the row as one a person restored while b.md's edge
    carries b.md's stamp (its live write still to come) or is live: a.md counts none and
    gets no audit row, and its edge stays `retired` while a.md is live, so a mining of b.md
    that no longer states the decision finds no other live source. With b.md's edge
    `retired` and unstamped, as a person's restore leaves the row, it counts in none and
    its stamp is cleared."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    row = _row("decision:back", **gone)
    kept_by = "document" if other == "stamped" else ""
    edges = [
        _edge(row, state="retired", changed_at=datetime.now(UTC)),
        _edge(
            row,
            "b.md",
            state="live" if other == "live" else "retired",
            kept_by=kept_by,
            changed_at=datetime.now(UTC),
        ),
    ]
    fake = _Restore(monkeypatch, edges, [row], restore={"decision:back": "live"})
    finished = other != "retired"
    counts = (1, 0, 0) if finished else (0, 0, 0)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == counts
    assert fake.stored[(M2, "a.md")] == (("live", "") if finished else ("retired", ""))
    assert fake.audited == ([("ns", [M2])] if finished else [])


async def test_a_strict_clear_that_fails_defers_the_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restore of a.md finds the row served, brought back by another call after its
    read, and the clear of its stamp fails. Fails when the failure is dropped or fails the
    request: the decision counts in none and is noted `decisions_deferred`, the stamp left
    on the row, which then answers to its documents."""
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    row = _row("decision:back", **gone)
    edge = _edge(row, state="retired", changed_at=datetime.now(UTC))
    fake = _Restore(monkeypatch, [edge], [row], restore={"decision:back": "live"})
    fake.fail_clear = True
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert noted == ["decisions_deferred"]
    assert fake.stored == {(M2, "a.md"): ("retired", "document")}
    assert fake.audited == []


@pytest.mark.parametrize("again", [False, True], ids=["cleared at its new version", "moved again"])
async def test_a_strict_clear_a_privacy_mark_overtook_clears_the_stamp_at_its_new_version(
    monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    """A document's restore stamped the row's edges and found the row served, brought back
    by another call, a person's perhaps; a privacy mark (`mark_source`, which keeps
    `kept_by`) rewrote a.md's edge between the stamp and the clear. Fails when the clear
    answers done with a.md's stamp on: the row the person restored answers to its
    documents, and the mark's pass purges it (R9). Read again, a.md's edge is cleared at
    its new version with the mark's cause kept; a clear whose edges keep moving (`again`:
    rewritten before each clear) raises, so its failure is noted. The edges land as
    `decision_sources.set_edge_state` lands them: only on an edge still at the version
    read."""
    now = datetime.now(UTC)
    row = _row("decision:back")
    stored = {
        e.source_uri: e
        for e in (
            _edge(row, state="retired", cause="deleted", changed_at=now),
            _edge(row, "b.md", state="retired", cause="deleted", changed_at=now),
        )
    }

    async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
        return {k: [e for e in stored.values() if e.key == k] for k in keys}

    async def set_edge_state(edges: Any, *, state: str, kept_by: str = "", **kw: Any) -> int:
        written = 0
        for e in edges:
            held = stored[e.source_uri]
            if again and not kept_by:
                held = replace(held, version=held.version + 1)
            if held.version == e.version:
                held = replace(
                    held,
                    state=state,
                    cause=kw.get("cause", ""),
                    kept_by=kept_by,
                    version=held.version + 1,
                )
                written += 1
            stored[e.source_uri] = held
        return written

    monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)
    stamped = await decision_lineage.stamp_restore(list(stored.values()))
    assert stamped is not None
    marked = stored["a.md"]
    stored["a.md"] = replace(marked, cause="retention", version=marked.version + 1)
    if again:
        with pytest.raises(RuntimeError):
            await decision_lineage.clear_served_stamps(stamped)
        return
    await decision_lineage.clear_served_stamps(stamped)
    assert {(e.source_uri, e.state, e.cause, e.kept_by) for e in stored.values()} == {
        ("a.md", "retired", "retention", ""),
        ("b.md", "retired", "deleted", ""),
    }


async def test_a_restore_leaves_a_decision_another_writer_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    taken, free = _row("decision:taken", memory_id=M1, **gone), _row("decision:free", **gone)
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in (taken, free)]
    fake = _Restore(monkeypatch, edges, [taken, free], others=frozenset({"decision:taken"}))
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 1, 0)
    assert fake.restored == ["decision:free"]
    key = decision_lineage.memory_key_of(free)
    assert fake.written == [
        ([M2], {"state": "retired", "cause": "", "kept_by": "document", "pass_id": ""}),
        ([M2], {"state": "live", "judged_version": {key: 43}}),
    ]


async def test_a_restore_never_touches_a_refused_or_marked_edge_or_an_unreadable_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refused edge's row or a privacy-marked one is restored (the first
    must stay rejected, the second is purged), or when a decision in a namespace the
    caller may not read is restored or counted: the cascade revives it (R3)."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    refused = _row("decision:refused", memory_id=M1, **gone)
    marked = _row("decision:marked", memory_id=M3, **gone)
    hidden = _row("decision:hidden", namespace="secret", memory_id=M4, **gone)
    edges = [
        _edge(refused, state="refused"),
        _edge(marked, state="retired", cause="retention", changed_at=datetime.now(UTC)),
        _edge(hidden, state="retired", changed_at=datetime.now(UTC)),
    ]
    fake = _Restore(monkeypatch, edges, [refused, marked, hidden])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert fake.restored == []
    assert fake.audited == []


async def test_a_refusal_is_replaced_and_a_failure_counts_in_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A content refusal (422) or a blacklist pattern answers `replaced`; a backend
    failure counts in no outcome and leaves the edge `retired` for the worker's revive,
    while its siblings are still restored. Fails when a transient failure reads as
    `replaced`, or one decision's failure fails the others, or when a restore that did not
    bring its row back leaves the document restore's stamp on its edge, which would read
    a person's later restore of the row as a document's."""
    from fastapi import HTTPException

    from server.core.errors import BackendUnavailableError, ValidationError

    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    rows = [
        _row(f"decision:{name}", memory_id=mid, **gone)
        for name, mid in (("forgotten", M1), ("blacklisted", M2), ("down", M3), ("fine", M4))
    ]
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in rows]
    answers = {
        "decision:forgotten": ValidationError("refused", reason="forgotten"),
        "decision:blacklisted": HTTPException(422, {"code": "BLACKLISTED"}),
        "decision:down": BackendUnavailableError("down"),
    }
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    fake = _Restore(monkeypatch, edges, rows, restore=answers)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 2, 0)
    assert sorted(fake.restored) == sorted(r.memory_key for r in rows)
    assert [ids for ids, kw in fake.written if kw["state"] == "live"] == [[M4]]
    assert fake.stored == {
        (M1, "a.md"): ("retired", ""),
        (M2, "a.md"): ("retired", ""),
        (M3, "a.md"): ("retired", ""),
        (M4, "a.md"): ("live", ""),
    }
    assert noted == ["decisions_deferred"]


async def test_a_row_whose_key_is_pinned_is_not_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 409 of the pinned row that holds the key answers `replaced`, as a refused text
    does; another 409 is a failure and escapes."""
    from fastapi import HTTPException

    from server.memory.app import pin_guard

    row = _row(tombstoned_at=datetime.now(UTC), source_trace="decision_cascade:deleted")
    edge = _edge(row, state="retired")
    answers: dict[str, Any] = {row.memory_key: pin_guard.pinned_refusal(row.memory_key, "")}
    _Restore(monkeypatch, [edge], [row], restore=answers)
    assert await decision_lineage.restore_row("o", "ns", row.memory_key) is None
    assert await decision_lineage._restore_one("o", edge, {}, read_served=False) == "replaced"
    answers[row.memory_key] = HTTPException(409, {"code": "PRECONDITION_FAILED"})
    with pytest.raises(HTTPException):
        await decision_lineage.restore_row("o", "ns", row.memory_key)


async def test_pr_edges_count_as_live_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row that also cites a merged PR's description stays when its document goes: the PR
    edge is live with no document row and no privacy record at its address. A removed
    document's edge is not, nor one at a PR's address where a document was removed, or
    purged after a privacy removal. Records are read for the PR addresses with no row."""
    pr, stored, purged = (f"pr:github.com/acme/shop#{n}" for n in (7, 8, 9))
    cites = {"pr": pr, "gone": "gone.md", "stored": stored, "purged": purged}
    rows = {name: _row(f"decision:{name}") for name in cites}
    heads = {decision_lineage.memory_key_of(r): r for r in rows.values()}
    edges = {
        decision_lineage.memory_key_of(r): [_edge(r), _edge(r, cites[name])]
        for name, r in rows.items()
    }
    recorded: list[str] = []

    async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        deleted = HeadFacts(1, True, None, "-", "d", 1, {}, ())
        return {u: deleted for u in uris if u in ("gone.md", stored)}

    async def removed_records_of(org: str, ns: str, uris: Any) -> dict[str, list[Removal]]:
        recorded.extend(uris)
        record = Removal("r1", "privacy", "retention", "purged", "", "", None, (), "")
        return {purged: [record]} if purged in uris else {}

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(document_removals, "removed_records_of", removed_records_of)
    got = await decision_lineage._live_elsewhere("o", "docs", {"a.md"}, heads, edges)
    assert got == {decision_lineage.memory_key_of(rows["pr"])}
    assert sorted(recorded) == [pr, purged]


class _Marks:
    """A fake of the reads and the state write `mark_source` makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, edges: list[LineageEdge]) -> None:
        self.edges = edges
        self.pages: list[tuple[str, str]] = []
        self.suffixes: list[str] = []
        self.by_documents: list[list[str]] = []
        self.sets: list[tuple[list[LineageEdge], dict[str, Any]]] = []
        self.short = 0
        self.lost: set[str] = set()  # keys rewritten since their read: not written
        monkeypatch.setattr(decision_sources, "edges_of_source", self.edges_of_source)
        monkeypatch.setattr(decision_sources, "edges_of_documents", self.edges_of_documents)
        monkeypatch.setattr(decision_sources, "set_edge_state", self.set_edge_state)

    async def edges_of_source(
        self, org: str, namespace: str, name: str, *, after: Any, limit: int, uri_suffix: str
    ) -> list[LineageEdge]:
        self.pages.append(after)
        self.suffixes.append(uri_suffix)
        mine = sorted(
            (e for e in self.edges if e.source_name == name and e.source_uri.endswith(uri_suffix)),
            key=lambda e: (e.key[4], e.source_uri),
        )
        return [e for e in mine if (e.key[4], e.source_uri) > after][:limit]

    async def edges_of_documents(
        self, org: str, doc_namespace: str, uris: Any, *, namespace: str
    ) -> list[LineageEdge]:
        assert namespace == doc_namespace
        self.by_documents.append(list(uris))
        return [e for e in self.edges if e.source_uri in uris]

    async def set_edge_state(self, edges: Any, **kw: Any) -> int:
        self.sets.append((list(edges), kw))
        return sum(e.key[4] not in self.lost for e in edges) - self.short


def _holding(
    *held: str, asked: list[list[str]] | None = None
) -> Callable[[Sequence[str]], Awaitable[list[str]]]:
    """A reader of a page's holds that answers those of `held` among the addresses asked,
    and records each call's addresses in `asked`."""

    async def reader(uris: Sequence[str]) -> list[str]:
        if asked is not None:
            asked.append(list(uris))
        return [u for u in uris if u in held]

    return reader


def _cited(key: str, uri: str = "a.md", **over: Any) -> LineageEdge:
    return _edge(_row(key, uri), uri, source_name="drive", **over)


async def test_mark_source_stamps_markable_edges_by_state_and_kept_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marks = _Marks(
        monkeypatch,
        [
            _cited("decision:1"),
            _cited("decision:2", state="retired"),
            _cited("decision:3", kept_by="pinned"),
            _cited("decision:4", state="kept"),  # a kept edge is not markable
            _cited("decision:5", cause="source_removed"),  # a privacy cause stands
            _cited("decision:6", "held.md"),
            _edge(_row("decision:7"), source_name="other"),
        ],
    )
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=_holding("held.md")
    )
    assert (out.marked, out.held, out.complete) == (3, ["held.md"], True)
    groups = [([e.key[4] for e in edges], kw) for edges, kw in marks.sets]
    assert groups == [
        (["decision:1"], dict(state="live", cause="rolling_expired", kept_by="", pass_id="p1")),
        (
            ["decision:3"],
            dict(state="live", cause="rolling_expired", kept_by="pinned", pass_id="p1"),
        ),
        (["decision:2"], dict(state="retired", cause="rolling_expired", kept_by="", pass_id="p1")),
    ]
    assert marks.pages == [("", "")]


async def test_mark_source_pages_by_key_and_narrows_to_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=_holding()
    )
    assert (out.marked, out.complete, out.after) == (5, True, ("decision:4", "4.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md"), ("decision:3", "3.md")]
    marks.sets.clear()
    await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=_holding(),
        uris=["2.md"],
    )
    assert marks.by_documents == [["2.md"]]
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:2"]]


async def test_mark_source_asks_for_the_holds_once_a_page_with_the_addresses_it_would_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader of the holds is asked once a page, beside its writes, with the sorted
    distinct addresses of the edges the page would write, and not at all for a page with
    no edge to write."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 3)
    _Marks(
        monkeypatch,
        [
            _cited("decision:1", "b.md"),
            _cited("decision:2", "a.md"),
            _cited("decision:3", "a.md"),
            _cited("decision:4", "c.md", cause="source_removed"),  # a privacy cause stands
            _cited("decision:5", "d.md", state="kept"),  # a kept edge is not markable
            _cited("decision:6", "a.md"),
            _cited("decision:7", "e.md", state="kept"),
        ],
    )
    asked: list[list[str]] = []
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=_holding(asked=asked)
    )
    assert asked == [["a.md", "b.md"], ["a.md"]]
    assert (out.marked, out.held, out.complete) == (4, [], True)


async def test_mark_source_leaves_a_page_whose_reader_answers_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page whose reader of the holds answers None is left unwritten and ends the pages:
    the position stays past the last page written whole, where the next call resumes."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 1)
    marks = _Marks(monkeypatch, [_cited("decision:1", "1.md"), _cited("decision:2", "2.md")])
    answers: list[list[str] | None] = [[], None]

    async def reader(uris: Sequence[str]) -> list[str] | None:
        return answers.pop(0)

    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=reader
    )
    assert (out.marked, out.held, out.complete, out.after) == (
        1,
        [],
        False,
        ("decision:1", "1.md"),
    )
    assert marks.pages == [("", ""), ("decision:1", "1.md")]
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:1"]]
    marks.sets.clear()
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=_holding(),
        after=out.after,
    )
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:2"]]
    assert (out.complete, out.after) == (True, ("decision:2", "2.md"))


async def test_mark_source_answers_no_address_of_a_page_whose_reader_answers_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page the reader of the holds leaves answers none of its addresses, as held or as
    left to the cascade: the next call reads the page again and answers them then."""
    marks = _Marks(
        monkeypatch,
        [
            _cited("decision:1"),
            _cited("decision:2", "marked.md", cause="optout", kept_by="pinned"),
        ],
    )

    async def reader(uris: Sequence[str]) -> None:
        return None

    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=reader,
        due=lambda e: True,
    )
    assert (out.held, out.pending, out.complete, out.after) == ([], [], False, ("", ""))
    assert marks.sets == []
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=_holding(),
        due=lambda e: True,
    )
    assert (out.marked, out.pending, out.complete) == (1, ["marked.md"], True)


async def test_mark_source_keeps_what_the_pages_before_a_left_page_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The addresses the pages written whole answered, as held or as left to the cascade,
    stay answered when the reader of the holds leaves a later page."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(
        monkeypatch,
        [
            _cited("decision:1", "held.md"),
            _cited("decision:2", "marked.md", cause="optout", kept_by="pinned"),
            _cited("decision:3"),
        ],
    )
    answers: list[list[str] | None] = [["held.md"], None]

    async def reader(uris: Sequence[str]) -> list[str] | None:
        return answers.pop(0)

    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=reader,
        due=lambda e: True,
    )
    assert (out.held, out.pending) == (["held.md"], ["marked.md"])
    assert (out.complete, out.after) == (False, ("decision:2", "marked.md"))
    assert marks.sets == []


async def test_mark_source_in_a_mirror_takes_the_copies_its_suffix_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stamp given a mirrored source's suffix takes an edge citing another
    source's copy of the same name, by the pages or by the addresses: in a mirror a
    document is its source's by the id its address ends in, never by its name."""
    marks = _Marks(monkeypatch, [_cited("decision:1", "a.md#s1"), _cited("decision:2", "a.md#s0")])
    out = await decision_lineage.mark_source(
        "o",
        "acl-mirror",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=_holding(),
        uri_suffix="#s1",
    )
    assert (out.marked, out.complete) == (1, True) and marks.suffixes == ["#s1"]
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:1"]]
    marks.sets.clear()
    await decision_lineage.mark_source(
        "o",
        "acl-mirror",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=_holding(),
        uris=["a.md#s1", "a.md#s0"],
        uri_suffix="#s1",
    )
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:1"]]
    assert marks.suffixes == ["#s1"]  # the addresses alone are read, by no page
    # With no suffix, every address of the source's name is its own, as in a namespace.
    marks.sets.clear()
    await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p3", held=_holding()
    )
    assert marks.suffixes == ["#s1", ""]
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:1", "decision:2"]]


async def test_mark_source_stops_between_pages_once_told_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=_holding(),
        stop=lambda: len(marks.pages) == 2,
    )
    # Each page read is stamped whole; the next call resumes past the last one.
    assert (out.marked, out.complete, out.after) == (4, False, ("decision:3", "3.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md")]
    marks.sets.clear()
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=_holding(),
        after=out.after,
    )
    assert (out.marked, out.complete) == (1, True)
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:4"]]


async def test_mark_source_stops_at_a_page_written_short_and_resumes_at_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pages go on past a page with an edge rewritten since its read, or the
    position moves past that page: its edge must be read again."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    marks.lost = {"decision:2"}
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=_holding()
    )
    assert (out.marked, out.complete, out.after) == (3, False, ("decision:1", "1.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md")]


async def test_a_short_stamp_is_incomplete_and_a_cause_must_be_a_privacy_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marks = _Marks(monkeypatch, [_cited("decision:1")])
    marks.short = 1
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=_holding()
    )
    assert (out.marked, out.complete) == (0, False)
    with pytest.raises(ValueError, match="privacy cause"):
        await decision_lineage.mark_source(
            "o", "docs", "drive", cause="source_retired", pass_id="p1", held=_holding()
        )
    # A due stamp turns kept edges live, which only a provider's terms may do.
    with pytest.raises(ValueError, match="provider's terms"):
        await decision_lineage.mark_source(
            "o",
            "docs",
            "drive",
            cause="optout",
            pass_id="p1",
            held=_holding(),
            due=lambda e: True,
        )


async def test_mark_source_stamps_due_edges_and_restates_kept_ones_under_the_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an edge not yet due is stamped, when a `kept` edge under a provider's
    terms stays kept (a keep made before the terms kept nothing), when a due one kept for
    another cause stays kept past its window, when one not yet due, or at a held address,
    is turned live, or when a due edge whose other privacy mark the cascade has yet to act
    on goes unanswered: a keep the cascade makes for that cause would then outlive the
    window."""
    marks = _Marks(
        monkeypatch,
        [
            _cited("decision:1"),
            _cited("decision:2", "later.md"),  # not due yet
            _cited("decision:3", state="kept", cause="rolling_expired", kept_by="pinned"),
            _cited("decision:4", state="kept", cause="retention", kept_by="pinned"),
            _cited("decision:5", "held.md", state="kept", cause="rolling_expired"),
            _cited("decision:6", "later.md", state="kept", cause="optout", kept_by="pinned"),
            _cited("decision:7", "marked.md", cause="optout", kept_by="pinned"),
            _cited("decision:8", "later.md", state="retired", cause="optout"),  # not due yet
            _cited("decision:9", "stamped.md", cause="rolling_expired"),  # the terms decide
        ],
    )
    asked: list[list[str]] = []
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=_holding("held.md", asked=asked),
        due=lambda e: e.source_uri != "later.md",
    )
    assert (out.marked, out.restated, out.held, out.complete) == (1, 2, ["held.md"], True)
    assert out.pending == ["marked.md"]
    # The kept edges it would turn live are asked about with the edge it would stamp; the
    # edge left to the cascade, those not yet due and the one already stamped are not.
    assert asked == [["a.md", "held.md"]]
    groups = [([e.key[4] for e in edges], kw) for edges, kw in marks.sets]
    assert groups == [
        (["decision:1"], dict(state="live", cause="rolling_expired", kept_by="", pass_id="p1")),
        (["decision:3", "decision:4"], dict(state="live", cause="rolling_expired", pass_id="p1")),
    ]
    # Without `due`, a kept edge stays as it is.
    marks.sets.clear()
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p2", held=_holding()
    )
    assert (out.restated, out.pending) == (0, [])
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:1", "decision:2"]]

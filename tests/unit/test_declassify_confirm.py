"""The confirm of a declassification: it counts the rows it rewrote, a row that moved since the
selection left out, a memory row whose head moved before its write among them, and a memory
row whose version landed before what follows it failed counted in; a decision's or another
kind's memory row whose new label still names a namespace is rewritten in the shadow,
superseded under a newer live version of its key as any row is, and one whose label the drop
empties moves to the target; the confirm answers alike whatever the type of a row its caller
does not read; a memory row moved from the shadow to the target answers the event the
target's webhooks are sent for it, which a disclosure's rewrite sends and one left in the
shadow does not; its audit row names the rows written by kind and id, its journal record
counts them; a refusal part-way still writes the audit row and the journal record of the rows
already widened, then answers; the audit row is written before the removal estimates are
lowered, and a failure of those, or of the journal record, neither loses the rows' answer nor
hides a refusal; a document another write holds is left at once, and the rows after it are
still rewritten; a document a source sync owns refuses the confirm in place too; a reviewed
confirm of the writes of no run writes its audit row alone, marking the newest write it
hashed, and answers an error when that row is not written; a review hashes no write whose
audit row may not have landed, so one that lands after it with an earlier time stamp still
waits; a run with more writes than one review marks is marked the oldest first over more
confirms, and a cut never splits the writes of one time; and a row whose title an answer
carries is recorded read by its whole key and its revision."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import set_ids
from server.core.datetimes import iso_utc_ms, to_naive_utc
from server.core.errors import GovernanceOutboxUnavailable, ValidationError
from server.knowledge.app import move, writes
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.app import declassify, declassify_places, read_receipts, set_chunks
from server.memory.domain.labels import SUPERSEDED_TRACE, LabelSet
from server.memory.store import apart_turns
from server.memory.store import declassify as store
from server.memory.store.pg_memory import AdmissionContendedError

HANDLE = declassify.handle_governance_declassify.__wrapped__  # type: ignore[attr-defined]
_REAL_PLACE = declassify_places.place


def _no_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memory writer with no ClickHouse client: its stores are stood in for, and a row
    holds no link to retire."""

    async def no_links(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(declassify_places, "get_client", lambda: object())
    monkeypatch.setattr(apart_turns, "retire_links_of", no_links)


def _row(i: int) -> store.Selected:
    return store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", f"k{i}"),
        version=i,
        id=f"m{i}",
        title=f"k{i}",
        input_namespaces=("legal#0",),
        reach_removed=(),
        label_set_id=set_ids.set_id(("legal#0",)),
        run="r1",
        writer="ana",
        written_at=datetime(2026, 1, 1),
        first_written_at=datetime(2026, 1, 1),
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A caller who reads and holds the role of every namespace; the selection's rows; what
    each row's writer answers, in order; the audit rows and journal records written."""
    state: dict[str, Any] = {"rows": [_row(1), _row(2), _row(3)], "placed": [], "audit": []}
    state["journal"] = []

    async def allowed(*a: Any, **kw: Any) -> None:
        return None

    async def facts(org: str, names: Any) -> dict[str, Any]:
        return {n: NamespaceLabelFacts() for n in names}

    async def select(*a: Any, **kw: Any) -> list[Any]:
        return list(state["rows"])

    async def place(org: str, target: str, row: Any, label: Any, landed: Any) -> None:
        answer = state["placed"].pop(0)
        if isinstance(answer, Exception):
            raise answer
        if answer:
            landed()

    async def emit(event: str, **kw: Any) -> str:
        state["audit"].append((event, kw["subject"]))
        return ""

    async def emit_strict(event: str, **kw: Any) -> str:
        if isinstance(state.get("strict"), Exception):
            raise state["strict"]
        state["strict"] = True
        return await emit(event, **kw)

    async def record(change: Any) -> list[str]:
        state["journal"].append(change)
        return []

    monkeypatch.setattr(declassify, "refuse_bots", lambda: None)
    monkeypatch.setattr(declassify, "authorize_drop", allowed)
    monkeypatch.setattr(declassify.namespace_labels, "facts", facts)
    monkeypatch.setattr(store, "select", select)
    monkeypatch.setattr(declassify_places, "place", place)
    monkeypatch.setattr(declassify.audit, "emit", emit)
    monkeypatch.setattr(declassify.audit, "emit_strict", emit_strict)
    monkeypatch.setattr(declassify.governance_journal, "record", record)
    monkeypatch.setattr(declassify, "writer_actor", lambda: "ana@example.com")
    return state


async def _confirm(**fields: Any) -> Any:
    body = {"org": "acme", "namespace": "team", "run": "r1", "drop_namespaces": ["legal"]}
    preview = (await HANDLE(GovernanceDeclassifyInput(**body, **fields))).preview_sha256
    return await HANDLE(
        GovernanceDeclassifyInput(**body, **fields, dry_run=False, preview_sha256=preview)
    )


async def test_a_confirm_counts_the_rows_it_rewrote(world: dict[str, Any]) -> None:
    world["placed"] = [True, False, True]  # the second moved since the selection
    out = await _confirm()
    assert (out.count, out.declassified, out.moved_to_target) == (3, 2, 2)
    ((event, subject),) = world["audit"]
    assert (event, subject["count"], subject["moved"]) == ("governance.declassified", 2, 2)
    # The rows written, by ids that name no content; the journal record counts them.
    assert subject["rows"] == {"memory": ["m1", "m3"]}
    (change,) = world["journal"]
    assert (change.body["count"], change.effect) == (2, "widening")
    assert "reason" not in change.body and "rows" not in change.body
    assert "strict" not in world


async def test_a_memory_row_whose_head_moved_before_its_write_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fenced write refuses a head that moved after it was read, writing nothing: the
    row is left as it is, and neither its vectors nor its chunks are relabelled."""
    row = _row(1)
    current = SimpleNamespace(
        version=row.version, tombstoned_at=None, memory_type="semantic", tags=[]
    )
    after: list[str] = []

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {keys[0]: current}

    async def refuse(*a: Any, **kw: Any) -> int:
        raise AdmissionContendedError("the memory changed while it was read")

    async def unexpected(*a: Any, **kw: Any) -> int:
        after.append("relabel")
        return 0

    repo = declassify_places.memory_repo
    _no_client(monkeypatch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", refuse)
    monkeypatch.setattr(repo, "reemit_embedding_rows_for_keys", unexpected)
    monkeypatch.setattr(declassify_places, "version_over", lambda head: head.version + 1)
    monkeypatch.setattr(set_chunks, "relabel_row_chunks", unexpected)
    label = LabelSet(
        entries=("hr#0",), reach_removed=(), writer_rule="person", writer_kind="person"
    )
    await declassify_places.place("acme", "team", row, label, lambda: after.append("landed"))
    assert after == []


async def test_a_memory_row_under_a_newer_live_version_of_its_key_is_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow row a failed supersede left live beside a newer version of its
    key under the target is written over that version, which would serve the older text
    and lose the newer write without an error, or is left live, which every later dry run
    would select again under a confirm that never declassifies it."""
    row = _row(5)
    current = SimpleNamespace(version=5, tombstoned_at=None)
    newer = SimpleNamespace(version=7, tombstoned_at=None)
    after: list[str] = []
    superseded: list[tuple[list[Any], str]] = []

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {keys[0]: newer, keys[1]: current}

    async def unexpected(*a: Any, **kw: Any) -> None:
        after.append("written")

    async def supersede(rows: list[Any], op: str) -> None:
        superseded.append((rows, op))

    repo = declassify_places.memory_repo
    _no_client(monkeypatch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", unexpected)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", supersede)
    monkeypatch.setattr(declassify_places, "queue_written", unexpected)
    label = LabelSet(entries=(), reach_removed=(), writer_rule="person", writer_kind="person")
    await declassify_places.place("acme", "team", row, label, lambda: after.append("landed"))
    assert after == []
    assert superseded == [([current], "governance.declassify")]


async def test_a_memory_row_counts_once_its_version_landed(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row moves to the target, and its embedding queue fails: its new version is
    live, so the audit row and the journal record count it, and the failure answers."""
    monkeypatch.setattr(declassify_places, "place", _REAL_PLACE)
    world["rows"] = [_row(1)]
    current = SimpleNamespace(version=1, tombstoned_at=None)

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {keys[1]: current}

    async def insert(*a: Any, **kw: Any) -> None:
        return None

    async def store_set(*a: Any, **kw: Any) -> None:
        return None

    async def supersede(*a: Any, **kw: Any) -> None:
        return None

    async def queue(*a: Any, **kw: Any) -> None:
        raise RuntimeError("the backend is unavailable")

    repo = declassify_places.memory_repo
    _no_client(monkeypatch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(declassify_places, "next_version", lambda: 2)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", supersede)
    monkeypatch.setattr(declassify_places, "queue_written", queue)
    monkeypatch.setattr(declassify.labels, "record_write", store_set)
    with pytest.raises(RuntimeError, match="unavailable"):
        await _confirm()
    ((_, subject),) = world["audit"]
    assert (subject["count"], subject["moved"]) == (1, 1)
    assert [c.body["count"] for c in world["journal"]] == [1]


def _written(
    monkeypatch: pytest.MonkeyPatch,
    head: Any,
    *,
    memory_type: str = "semantic",
    tags: tuple[str, ...] = (),
) -> list[str]:
    """The writer's stores, `team~derived`'s row of `memory_type` and `tags` at version 5
    and `head` its key's version in `team`: each write lands as version 6, and the version
    stored is the row of its columns. Returns the namespaces written to, in order."""
    current = SimpleNamespace(
        org="acme",
        namespace="team~derived",
        agent="-",
        user_id="-",
        session_id="-",
        memory_key="k5",
        content_sha256="",
        version=5,
        tombstoned_at=None,
        memory_type=memory_type,
        tags=list(tags),
    )
    written: list[str] = []

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        found = {"team~derived": current, "team": head}
        return {k: found[k[1]] for k in keys if found[k[1]] is not None}

    async def done(*a: Any, **kw: Any) -> None:
        return None

    async def insert(rows: list[dict[str, Any]], heads: Any, **kw: Any) -> None:
        written.extend(r["namespace"] for r in rows)

    repo = declassify_places.memory_repo
    _no_client(monkeypatch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(repo, "reemit_embedding_rows_for_keys", done)
    monkeypatch.setattr(declassify_places, "next_version", lambda: 6)
    monkeypatch.setattr(declassify_places, "version_over", lambda head: 6)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", done)
    monkeypatch.setattr(declassify_places, "queue_written", done)
    monkeypatch.setattr(set_chunks, "relabel_row_chunks", done)
    return written


_GONE = datetime(2026, 1, 2)


@pytest.mark.parametrize(
    ("head", "event"),
    [
        (None, "memory.written"),
        (SimpleNamespace(version=4, tombstoned_at=None, source_trace=""), "memory.revised"),
        (SimpleNamespace(version=4, tombstoned_at=_GONE, source_trace=""), "memory.written"),
        (
            SimpleNamespace(version=4, tombstoned_at=_GONE, source_trace=SUPERSEDED_TRACE),
            "memory.revised",
        ),
    ],
)
async def test_a_memory_row_moved_to_the_target_answers_its_event(
    monkeypatch: pytest.MonkeyPatch, head: Any, event: str
) -> None:
    """Fails when a row moved from the shadow to the target is announced as a new key over
    a version the target's webhooks last announced as live, a live one or the one a write
    to the shadow deleted unannounced, or as a revision of a key they last heard deleted
    or never heard of."""
    _written(monkeypatch, head)
    label = LabelSet(entries=(), reach_removed=(), writer_rule="person", writer_kind="person")
    moved = await declassify_places.place("acme", "team", _row(5), label, lambda: None)
    assert moved is not None
    assert (moved[0], moved[1]["namespace"], moved[1]["version"]) == (event, "team", 6)


async def test_a_memory_row_left_in_the_shadow_answers_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written = _written(monkeypatch, None)
    label = LabelSet(
        entries=("hr#0",), reach_removed=(), writer_rule="person", writer_kind="person"
    )
    assert await declassify_places.place("acme", "team", _row(5), label, lambda: None) is None
    assert written == ["team~derived"]


_KIND_ROWS = [
    pytest.param("decision", (), id="kind"),
    pytest.param("semantic", ("decision",), id="tagged"),
]


@pytest.mark.parametrize(("memory_type", "tags"), _KIND_ROWS)
async def test_a_kind_row_whose_new_label_still_names_a_namespace_is_rewritten_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: tuple[str, ...]
) -> None:
    """Fails when a decision's or another kind's row whose label keeps a namespace after
    the drop is left as it was, or not counted: its text does not change, and leaving it
    would make the confirm's count say the type of a row its caller may not read."""
    written = _written(monkeypatch, None, memory_type=memory_type, tags=tags)
    landed: list[str] = []
    label = LabelSet(
        entries=("hr#0",), reach_removed=(), writer_rule="person", writer_kind="person"
    )
    row = _row(5)
    assert (
        await declassify_places.place("acme", "team", row, label, lambda: landed.append("")) is None
    )
    assert (written, landed) == (["team~derived"], [""])


@pytest.mark.parametrize("label_keeps", [("hr#0",), ()], ids=["kept_in_shadow", "moved"])
@pytest.mark.parametrize(("memory_type", "tags"), _KIND_ROWS)
async def test_a_kind_row_under_a_newer_live_version_of_its_key_is_superseded(
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
    tags: tuple[str, ...],
    label_keeps: tuple[str, ...],
) -> None:
    """Fails when a decision's or another kind's shadow row that a failed supersede left
    live beside a newer version of its key under the target is left live, which every
    later dry run would select again, or is written over that version, which would serve
    the older text: it is superseded and not counted, whatever its new label."""
    row = _row(5)
    current = SimpleNamespace(
        version=5, tombstoned_at=None, memory_type=memory_type, tags=list(tags)
    )
    newer = SimpleNamespace(version=7, tombstoned_at=None, memory_type=memory_type, tags=[])
    after: list[str] = []
    superseded: list[tuple[list[Any], str]] = []

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {k: newer if k[1] == "team" else current for k in keys}

    async def unexpected(*a: Any, **kw: Any) -> None:
        after.append("written")

    async def supersede(rows: list[Any], op: str) -> None:
        superseded.append((rows, op))

    repo = declassify_places.memory_repo
    monkeypatch.setattr(declassify_places, "get_client", lambda: object())
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", unexpected)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", supersede)
    monkeypatch.setattr(declassify_places, "queue_written", unexpected)
    label = LabelSet(
        entries=label_keeps, reach_removed=(), writer_rule="person", writer_kind="person"
    )
    await declassify_places.place("acme", "team", row, label, lambda: after.append("landed"))
    assert after == []
    assert superseded == [([current], "governance.declassify")]


@pytest.mark.parametrize(("memory_type", "tags"), _KIND_ROWS)
async def test_a_kind_row_whose_label_the_drop_empties_moves_to_the_target(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: tuple[str, ...]
) -> None:
    """Fails when a decision's or another kind's row the drop leaves with no namespace in
    its label is left in the shadow rather than moved beside its typed record."""
    written = _written(monkeypatch, None, memory_type=memory_type, tags=tags)
    landed: list[str] = []
    label = LabelSet(entries=(), reach_removed=(), writer_rule="person", writer_kind="person")
    row = _row(5)
    moved = await declassify_places.place("acme", "team", row, label, lambda: landed.append(""))
    assert moved is not None and moved[1]["namespace"] == "team"
    assert (written, landed) == (["team"], [""])


def _shadow_store(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: tuple[str, ...]
) -> dict[tuple[str, ...], Any]:
    """`team~derived`'s one live memory row, k1, of `memory_type` and `tags`, labelled
    `hr#0` and `legal#0`, as the selection and the writer read it: a version a write
    stores becomes its key's head, and the selection selects each live head whose label
    holds a dropped entry. The caller reads `legal` and not `hr`, so its label scope of the
    target admits no shadow row labelled `hr#0`. Returns the heads by their identity."""
    from server.core import label_scope

    entries = ("hr#0", "legal#0")
    first = SimpleNamespace(
        org="acme",
        namespace="team~derived",
        agent="-",
        user_id="-",
        session_id="-",
        memory_key="k1",
        memory_id="m1",
        version=1,
        tombstoned_at=None,
        memory_type=memory_type,
        tags=list(tags),
        input_namespaces=list(entries),
        reach_removed=[],
        label_set_id=label_scope.label_identity(entries, 0),
        derived_from_run="r1",
        actor="ana",
        content_sha256="",
        updated_at=datetime(2026, 1, 1),
        created_at=datetime(2026, 1, 1),
    )

    def identity(r: Any) -> tuple[str, ...]:
        return (r.org, r.namespace, r.agent, r.user_id, r.session_id, r.memory_key)

    heads = {identity(first): first}

    async def select(org: str, target: str, selector: Any, **kw: Any) -> list[store.Selected]:
        dropped = set(kw["entries"])
        return [
            store.Selected(
                table="loom.memory",
                key=(h.namespace, h.agent, h.user_id, h.session_id, h.memory_key),
                version=h.version,
                id=h.memory_id,
                title=h.memory_key,
                input_namespaces=tuple(h.input_namespaces),
                reach_removed=tuple(h.reach_removed),
                label_set_id=h.label_set_id,
                run=h.derived_from_run,
                writer=h.actor,
                written_at=h.updated_at,
                first_written_at=h.created_at,
            )
            for h in heads.values()
            if h.tombstoned_at is None and dropped & set(h.input_namespaces)
        ]

    async def read_heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {k: heads[k] for k in keys if k in heads}

    async def insert(rows: list[Any], prior: Any, **kw: Any) -> None:
        heads.update((identity(r), r) for r in rows)

    async def done(*a: Any, **kw: Any) -> None:
        return None

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        legal = label_scope.label_identity(("legal#0",), 0)
        return label_scope.LabelScope(targets=("team",), shadows={"team~derived": (legal,)})

    async def reach(org: str, namespace: str, role: Any) -> bool:
        return namespace != "hr"

    repo = declassify_places.memory_repo
    monkeypatch.setattr(store, "select", select)
    monkeypatch.setattr(declassify.label_scope, "scope", scope)
    monkeypatch.setattr(declassify.authz, "row_reach", reach)
    monkeypatch.setattr(declassify.labels, "record_write", done)
    monkeypatch.setattr(declassify_places, "get_client", lambda: object())
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", read_heads)
    monkeypatch.setattr(
        repo, "build_memory_version_row", lambda head, **kw: SimpleNamespace(**(vars(head) | kw))
    )
    monkeypatch.setattr(repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(repo, "reemit_embedding_rows_for_keys", done)
    monkeypatch.setattr(declassify_places, "version_over", lambda head: head.version + 1)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", done)
    monkeypatch.setattr(declassify_places, "queue_written", done)
    monkeypatch.setattr(set_chunks, "relabel_row_chunks", done)
    return heads


async def test_a_confirm_answers_alike_for_a_kind_row_its_caller_does_not_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row labelled `hr#0` and `legal#0`, which the caller dropping `legal` does not read:
    a decision's, one tagged a decision and a fact are each listed unread by the dry run,
    rewritten in the shadow under `hr#0` alone and counted by the confirm, and selected by
    no later dry run. Fails when the confirm's answer, its audit row or its journal record,
    or the next dry run, differs by the type or the tags of a row its caller does not
    read."""
    monkeypatch.setattr(declassify_places, "place", _REAL_PLACE)
    body = {"org": "acme", "namespace": "team", "run": "r1", "drop_namespaces": ["legal"]}
    answers = []
    for memory_type, tags in (("decision", ()), ("semantic", ("decision",)), ("semantic", ())):
        world["audit"].clear()
        world["journal"].clear()
        heads = _shadow_store(monkeypatch, memory_type, tags)
        preview = await HANDLE(GovernanceDeclassifyInput(**body))
        assert (preview.count, preview.titles) == (1, [])
        assert [g.model_dump() for g in preview.unreadable] == [
            {"unreadable_namespaces": 1, "rows": 1}
        ]
        out = await HANDLE(
            GovernanceDeclassifyInput(**body, dry_run=False, preview_sha256=preview.preview_sha256)
        )
        again = await HANDLE(GovernanceDeclassifyInput(**body))
        assert (out.count, out.declassified, out.moved_to_target, again.count) == (1, 1, 0, 0)
        (head,) = heads.values()
        assert (head.namespace, head.version, head.input_namespaces) == (
            "team~derived",
            2,
            ["hr#0"],
        )
        assert (head.memory_type, head.tags) == (memory_type, list(tags))
        journal = [(c.body, c.effect) for c in world["journal"]]
        answers.append((preview, out, again, list(world["audit"]), journal))
    assert answers[0] == answers[1] == answers[2]


@pytest.mark.parametrize("moved", [None, ("memory.written", {"memory_key": "k1"})])
async def test_a_disclosure_announces_the_row_it_moved_to_the_target(
    monkeypatch: pytest.MonkeyPatch, moved: Any
) -> None:
    """Fails when a labelled row a disclosure moves to the target sends no event, though
    every reader of the target reads it now, or when one left in the shadow sends one."""
    announced: list[Any] = []

    async def place(org: str, target: str, row: Any, label: Any, landed: Any) -> Any:
        landed()
        return moved

    async def announce(changes: Any, **kw: Any) -> bool:
        announced.extend(changes)
        return True

    async def store_set(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(declassify_places, "place", place)
    monkeypatch.setattr(declassify.webhooks, "announce", announce)
    monkeypatch.setattr(declassify.labels, "record_write", store_set)
    monkeypatch.setattr(declassify, "writer_actor", lambda: "ana@example.com")
    row = SimpleNamespace(
        namespace="team~derived",
        agent="-",
        user_id="-",
        session_id="-",
        memory_key="k1",
        version=1,
        memory_id="m1",
        input_namespaces=(),
        reach_removed=(),
        label_set_id=0,
        derived_from_run="",
        actor="ana",
        updated_at=None,
        created_at=datetime(2026, 1, 1),
    )
    label = await declassify.drop_items("acme", "team", row)  # type: ignore[arg-type]
    assert label is not None
    assert announced == ([] if moved is None else [moved])


async def test_a_refusal_part_way_audits_the_rows_already_widened(world: dict[str, Any]) -> None:
    refused = ValidationError("the document could not be moved")
    world["placed"] = [True, False, refused]
    with pytest.raises(ValidationError):
        await _confirm()
    ((_, subject),) = world["audit"]
    assert (subject["count"], subject["moved"]) == (1, 1)
    assert [c.body["count"] for c in world["journal"]] == [1]


@pytest.fixture
def estimates_down(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Rows that carry a dropped removal entry, and a summary whose read fails; the audit
    rows written when the estimates were read, for each read."""
    world["rows"] = [replace(r, reach_removed=("legal#0:public",)) for r in world["rows"]]
    audited_at_read: list[int] = []

    async def entries_of(org: str, targets: Any) -> Any:
        audited_at_read.append(len(world["audit"]))
        raise RuntimeError("the summary cannot be read")

    monkeypatch.setattr(declassify.namespace_labels, "entries_of", entries_of)
    return audited_at_read


async def test_the_audit_row_stands_before_the_estimates_and_their_failure(
    world: dict[str, Any], estimates_down: list[int]
) -> None:
    world["placed"] = [True, True, True]
    out = await _confirm()
    assert (out.declassified, estimates_down) == (3, [1])
    assert [c.body["count"] for c in world["journal"]] == [3]


async def test_a_failed_estimate_does_not_hide_the_refusal(
    world: dict[str, Any], estimates_down: list[int]
) -> None:
    world["placed"] = [True, ValidationError("held")]
    with pytest.raises(ValidationError, match="held"):
        await _confirm()
    assert ([s["count"] for _, s in world["audit"]], estimates_down) == ([1], [1])


@pytest.fixture
def journal_down(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A governance outbox that refuses every record."""

    async def record(change: Any, **kw: Any) -> list[str]:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(declassify.governance_journal, "record", record)


async def test_a_failed_journal_record_answers_the_rows_rewritten(
    world: dict[str, Any], estimates_down: list[int], journal_down: None
) -> None:
    """Fails when a journal record that fails after the rows were rewritten answers a
    retryable error for a change already made, whose retry with the same preview would
    then be refused, or skips the estimates."""
    world["placed"] = [True, True, True]
    out = await _confirm()
    assert (out.declassified, estimates_down) == (3, [1])
    assert [s["count"] for _, s in world["audit"]] == [3]


async def test_a_failed_journal_record_does_not_hide_the_refusal(
    world: dict[str, Any], journal_down: None
) -> None:
    world["placed"] = [True, ValidationError("held")]
    with pytest.raises(ValidationError, match="held"):
        await _confirm()
    assert [s["count"] for _, s in world["audit"]] == [1]


async def test_a_refusal_before_any_row_writes_no_audit_row(world: dict[str, Any]) -> None:
    world["placed"] = [ValidationError("held")]
    with pytest.raises(ValidationError):
        await _confirm()
    assert (world["audit"], world["journal"]) == ([], [])


async def test_a_document_another_write_holds_is_left_and_the_others_rewritten(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relabel in place takes the source's claim without waiting, as a move does: a
    held claim leaves that document, never a 503 that stops the confirm part-way."""
    monkeypatch.setattr(declassify_places, "place", _REAL_PLACE)
    world["rows"] = [
        replace(
            _row(i),
            table="loom.documents",
            key=("team~derived", f"notes/{i}.md"),
            id=f"d{i}",
            input_namespaces=("hr#0", "legal#0"),
            label_set_id=set_ids.set_id(("hr#0", "legal#0")),
        )
        for i in (1, 2, 3)
    ]
    stored: list[str] = []

    async def get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        version = int(uri.split("/")[1].removesuffix(".md"))
        return SimpleNamespace(
            org=org,
            namespace=ns,
            source_uri=uri,
            version=version,
            superseded_at=None,
            title=uri,
            content="text",
            actor="ana@example.com",
        )

    @asynccontextmanager
    async def claim_source(org: str, ns: str, uri: str, *, wait_s: float) -> AsyncIterator[bool]:
        assert wait_s == 0
        yield uri != "notes/2.md"

    async def heads_under_claim(org: str, ns: str, lives: dict[str, Any]) -> Any:
        return SimpleNamespace(rows=lives)

    async def admit(*a: Any, **kw: Any) -> Any:
        return SimpleNamespace(held=False)

    async def store_edit(now: Any, row: Any, *a: Any, **kw: Any) -> None:
        stored.append(now.source_uri)

    owners: list[tuple[str, str, int]] = []

    async def relabel_owner(org: str, ns: str, uri: str, label: Any) -> None:
        owners.append((ns, uri, int(label["label_set_id"])))

    async def record_write(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(declassify.labels, "record_write", record_write)
    monkeypatch.setattr(move.documents_repo, "get_one", get_one)
    monkeypatch.setattr(move.documents_repo, "version_past", lambda v: v + 1)
    monkeypatch.setattr(move.documents_repo, "build_document_row", lambda now, **kw: kw)
    monkeypatch.setattr(writes.source_claims, "claim_source", claim_source)
    monkeypatch.setattr(writes.source_claims, "heads_under_claim", heads_under_claim)
    monkeypatch.setattr(writes.document_gate, "admit", admit)
    monkeypatch.setattr(writes, "_store_edit", store_edit)
    monkeypatch.setattr(writes.item_links_write, "relabel_owner", relabel_owner)
    out = await _confirm()
    assert (out.count, out.declassified, stored) == (3, 2, ["notes/1.md", "notes/3.md"])
    # Fails when a document relabelled in place keeps the rows it owns under its old label.
    narrowed = set_ids.set_id(("hr#0",))
    assert owners == [("team~derived", f"notes/{i}.md", narrowed) for i in (1, 3)]
    ((_, subject),) = world["audit"]
    assert subject["rows"] == {"document": ["d1", "d3"]}


async def test_a_synced_document_refuses_the_confirm_in_place_too(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document a source sync owns is relabelled in place: the sync's next
    pass writes it again under the label it derives, as it would write a moved one back.
    The confirm refuses it with nothing of it changed."""
    monkeypatch.setattr(declassify_places, "place", _REAL_PLACE)
    world["rows"] = [
        replace(
            _row(1),
            table="loom.documents",
            key=("team~derived", "notes/1.md"),
            id="d1",
            input_namespaces=("hr#0", "legal#0"),
            label_set_id=set_ids.set_id(("hr#0", "legal#0")),
        )
    ]

    async def get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        return SimpleNamespace(
            org=org,
            namespace=ns,
            source_uri=uri,
            version=1,
            superseded_at=None,
            actor=SYNC_WORKER_ACTOR,
        )

    async def relabel_in_place(*a: Any, **kw: Any) -> bool:
        raise AssertionError("a synced document is relabelled in place")

    async def record_write(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(declassify.labels, "record_write", record_write)
    monkeypatch.setattr(move.documents_repo, "get_one", get_one)
    monkeypatch.setattr(writes, "relabel_in_place", relabel_in_place)
    with pytest.raises(ValidationError, match="synced"):
        await _confirm()
    assert (world["audit"], world["journal"]) == ([], [])


async def test_a_reviewed_confirm_of_no_run_writes_its_audit_row_alone(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime(2026, 1, 2, tzinfo=UTC)
    write = store.Declared(at, "memory.set", "bot", "m1", "k1", "", "", "", ())
    asked: list[Any] = []

    async def last_review(org: str, target: str, run: str, **kw: Any) -> datetime:
        asked.append(run)
        return datetime(1970, 1, 1)

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        asked.append(kw["run"])
        return [write]

    async def answers(org: str, target: str) -> bool:
        return True

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(declassify, "answers_for_target", answers)
    body = {"org": "acme", "namespace": "team", "run": "", "reviewed": True}
    preview = (await HANDLE(GovernanceDeclassifyInput(**body))).preview_sha256
    out = await HANDLE(GovernanceDeclassifyInput(**body, dry_run=False, preview_sha256=preview))
    assert (out.count, out.declassified, asked) == (1, 0, ["", "", "", ""])
    ((_, subject),) = world["audit"]
    assert (subject["run"], subject["reviewed"], subject["count"]) == ("", True, 1)
    # The review marks the newest write it hashed, and its row is written or refused.
    assert (subject["reviewed_through"], world["strict"]) == ("2026-01-02T00:00:00.000Z", True)
    assert world["journal"] == []


async def test_a_reviewed_confirm_whose_audit_row_fails_answers_the_error(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is what settles the run: a confirm that could not write it says so rather
    than answering a review the worklist never sees."""
    write = store.Declared(datetime(2026, 1, 2), "memory.set", "bot", "m1", "k1", "", "", "r1", ())

    async def last_review(org: str, target: str, run: str, **kw: Any) -> datetime:
        return datetime(1970, 1, 1)

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        return [write]

    async def answers(org: str, target: str) -> bool:
        return True

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(declassify, "answers_for_target", answers)
    world["strict"] = RuntimeError("the audit log cannot be written")
    body = {"org": "acme", "namespace": "team", "run": "r1", "reviewed": True}
    preview = (await HANDLE(GovernanceDeclassifyInput(**body))).preview_sha256
    with pytest.raises(RuntimeError, match="cannot be written"):
        await HANDLE(GovernanceDeclassifyInput(**body, dry_run=False, preview_sha256=preview))
    assert world["audit"] == []


async def test_a_write_that_lands_after_a_review_with_an_earlier_stamp_still_waits(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op's audit row lands after its time stamp, so of two writes of one run the newer
    may land first. The review hashes only writes stamped `LANDED_S` before its read: the
    newest it marks is older than any write still in flight, which waits for the next
    review."""
    now = to_naive_utc(datetime.now(UTC))

    def write(at: datetime, memory_id: str) -> store.Declared:
        return store.Declared(at, "memory.set", "bot", memory_id, memory_id, "", "", "r1", ())

    old = write(now - timedelta(minutes=10), "m0")
    landed = [old, write(now - timedelta(seconds=1), "m2")]
    in_flight = write(now - timedelta(seconds=2), "m1")
    reviews: list[datetime] = []

    async def last_review(org: str, target: str, run: str, **kw: Any) -> datetime:
        return reviews[-1] if reviews else datetime(1970, 1, 1)

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        since, before = to_naive_utc(kw["since"]), kw["before"][0]
        return sorted(
            (w for w in landed if since <= w.ts < before), key=lambda w: w.ts, reverse=True
        )

    async def answers(org: str, target: str) -> bool:
        return True

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(declassify, "answers_for_target", answers)
    body = {"org": "acme", "namespace": "team", "run": "r1", "reviewed": True}
    preview = (await HANDLE(GovernanceDeclassifyInput(**body))).preview_sha256
    out = await HANDLE(GovernanceDeclassifyInput(**body, dry_run=False, preview_sha256=preview))
    ((_, subject),) = world["audit"]
    assert (out.count, subject["reviewed_through"]) == (1, iso_utc_ms(old.ts))
    reviews.append(old.ts)
    landed.append(in_flight)
    # By the next review both later writes have landed, and both wait for it.
    monkeypatch.setattr(declassify, "LANDED_S", 0)
    assert (await HANDLE(GovernanceDeclassifyInput(**body))).count == 2


async def _reviewed_twice(
    monkeypatch: pytest.MonkeyPatch, written: list[store.Declared]
) -> list[tuple[int, str]]:
    """Two reviewed confirms of run r1 over `written`, each reading after the mark of the
    one before, with a review bound of two writes: each confirm's count and the time it
    marked through."""
    monkeypatch.setattr(store, "REVIEWED_WRITES_MAX", 2)
    reviews: list[datetime] = []

    async def last_review(org: str, target: str, run: str, **kw: Any) -> datetime:
        return reviews[-1] if reviews else datetime(1970, 1, 1)

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        assert kw["oldest_first"]
        since = to_naive_utc(kw["since"])
        return [w for w in written if w.ts >= since][: kw["cap"]]

    async def answers(org: str, target: str) -> bool:
        return True

    async def emit_strict(event: str, **kw: Any) -> str:
        reviews.append(datetime.fromisoformat(kw["subject"]["reviewed_through"].rstrip("Z")))
        return ""

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(declassify, "answers_for_target", answers)
    monkeypatch.setattr(declassify.audit, "emit_strict", emit_strict)
    body = {"org": "acme", "namespace": "team", "run": "r1", "reviewed": True}
    marked = []
    for _ in range(2):
        preview = (await HANDLE(GovernanceDeclassifyInput(**body))).preview_sha256
        out = await HANDLE(GovernanceDeclassifyInput(**body, dry_run=False, preview_sha256=preview))
        marked.append((out.count, iso_utc_ms(reviews[-1])))
    return marked


async def test_a_run_past_the_review_bound_settles_in_two_confirms(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run holding more Declared complete writes than one review marks is marked the
    oldest first: the first confirm marks through the newest of the oldest two, and the
    next marks the rest."""
    start = to_naive_utc(datetime.now(UTC)) - timedelta(hours=1)
    written = [
        store.Declared(
            start + timedelta(minutes=i), "memory.set", "bot", f"m{i}", "", "", "", "r1", ()
        )
        for i in range(3)
    ]
    assert await _reviewed_twice(monkeypatch, written) == [
        (2, iso_utc_ms(written[1].ts)),
        (1, iso_utc_ms(written[2].ts)),
    ]


async def test_a_review_cut_leaves_every_write_of_the_cut_time_to_the_next(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review marks through a time, so where the bound falls between two writes of one
    time it marks neither: none is counted reviewed without being hashed."""
    start = to_naive_utc(datetime.now(UTC)) - timedelta(hours=1)
    at = [start, start + timedelta(minutes=1), start + timedelta(minutes=1)]
    written = [
        store.Declared(ts, "memory.set", "bot", f"m{i}", "", "", "", "r1", ())
        for i, ts in enumerate(at)
    ]
    assert await _reviewed_twice(monkeypatch, written) == [
        (1, iso_utc_ms(at[0])),
        (2, iso_utc_ms(at[2])),
    ]


async def test_a_reviewed_preview_hashes_each_writes_revision(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime(2026, 1, 2, tzinfo=UTC)
    written = {"revision": 1}

    async def last_review(org: str, target: str, run: str, **kw: Any) -> datetime:
        return datetime(1970, 1, 1)

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        uri = "kb://acme/a.md"
        upsert = ("knowledge.upsert", "bot", "", "", uri, "a" * 64, "r1", ())
        return [store.Declared(at, *upsert, revision=written["revision"])]

    async def answers(org: str, target: str) -> bool:
        return True

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(declassify, "answers_for_target", answers)
    body = GovernanceDeclassifyInput(org="acme", namespace="team", run="r1", reviewed=True)
    first = (await HANDLE(body)).preview_sha256
    written["revision"] = 2
    assert (await HANDLE(body)).preview_sha256 != first


def test_a_read_receipt_names_the_whole_key_and_the_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[tuple[str, Any, Any]] = []
    monkeypatch.setattr(
        read_receipts, "note_memory", lambda ns, key, **kw: noted.append(("memory", key, kw))
    )
    monkeypatch.setattr(
        read_receipts, "note_document", lambda ns, uri, **kw: noted.append(("document", uri, kw))
    )
    key = "k" * 300
    memory = store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", key),
        version=5,
        id="m1",
        title=key[:200],
        input_namespaces=("legal#0",),
        reach_removed=(),
        label_set_id=7,
        run="",
        writer="",
        written_at=datetime(2026, 1, 1),
        first_written_at=datetime(2026, 1, 1),
    )
    document = store.Head(
        table="loom.documents",
        namespace="team~derived",
        item_key="kb://acme/plan.md",
        title="Plan",
        version=9,
        revision=4,
        label_set_id=7,
        input_namespaces=("legal#0",),
        reach_removed=(),
    )
    declassify.note_read(memory)
    declassify.note_read(document)
    (_, memory_key, memory_kw), (_, uri, document_kw) = noted
    assert (memory_key, memory_kw["version"], memory_kw["label_set_id"]) == (key, 5, 7)
    assert (uri, document_kw["revision"], document_kw["doc_version"]) == (
        "kb://acme/plan.md",
        4,
        9,
    )

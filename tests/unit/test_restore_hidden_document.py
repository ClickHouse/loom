"""knowledge.restore reads the newest row at its address whatever label columns it carries
(`documents.get_one`) and judges it by the request's label scope of the target before any
answer names it: a document that carries a removal entry its caller does not hold, or,
while the removals are unread, any entry whose holder it does not hold, answers as an empty
address does, whatever state it is in, and takes nothing from the hidden row: `not_found`,
or `purged` with the cause, time and `doc_id` of the address's newest privacy record, which
carries no label, with the same audit row. The read takes the row's bytes, and under the
Postgres authority statements that follow its head's state, so the request holds its store
figures back where the org may hold a labelled row (`request_work.withhold_store_parts_in`),
decided by the org before the read.

The statements are those the fakes below note, one for each read the store sends, as in
`test_shadow_document_reads_work.py`. The address is read under the target and under its
derived shadow, and judged as one address (`test_restore_under_shadow.py`): a document stored
in the shadow that the caller may not read answers as an empty address too, and so does the
tombstone a labelled write left under the target beside it."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import audit_label, ch, label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeRestoreInput, KnowledgeRestoreOutput
from server.knowledge.app import restore
from server.knowledge.domain.removals import Removal
from server.knowledge.store import deletions, document_removals, document_text, pg_documents
from server.knowledge.store import documents as documents_repo
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW, SET = "docs~derived", 5  # the derived shadow, and the label set stored there
ENTRY = "hr#0:everyone"  # the removal entry the hidden document carries
NOW = datetime(2030, 6, 1, 12, 0, 0)
DELETED = NOW - timedelta(days=1)  # inside the restore window
TAG = "knowledge.restore req-1"

# Scopes that leave the document out: one holds no reader of its entry, and one could not
# read the removals, so a row carrying an entry whose holder it does not hold is left out.
LEAVES_ENTRY_OUT = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, org=ORG)
REMOVALS_UNREAD = LabelScope(targets=(NS,), summary_unread=True, org=ORG)
# One that holds the entry, and the plain filter.
HOLDS_ENTRY = LabelScope(targets=(NS,), unheld={NS: ("ops#1:everyone",)}, org=ORG)
READS_SET = LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
# A privacy record of an earlier document at the address: an empty address answers `purged`
# with its doc_id, and so must a hidden document's, whose own doc_id the record does not name.
EARLIER = "00000000-0000-0000-0000-00000000000a"
EARLIER_PURGE = Removal(
    removal_id="r0",
    kind="privacy",
    cause="retention",
    state="purged",
    source_name="",
    item_type="",
    item_time=None,
    hold_ids=(),
    pass_id="p0",
    source_uri=URI,
    doc_id=EARLIER,
    changed_at=NOW - timedelta(days=30),
)
# What the address's privacy records hold, and the answer an empty address then gets.
_RECORDS: dict[str, tuple[list[Removal], tuple[str, str]]] = {
    "no record": ([], ("not_found", "")),
    "another document's record": ([EARLIER_PURGE], ("purged", EARLIER)),
}


def _row(superseded_at: datetime | None) -> dict[str, Any]:
    """The target's document, which carries the removal entry."""
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
        "tags": [],
        "metadata": "{}",
        "version": 4,
        "revision": 3,
        "superseded_at": superseded_at,
        "ingested_at": NOW - timedelta(days=3),
        "actor": "human:ana",
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [ENTRY],
    }


def _shadow_row(superseded_at: datetime | None) -> dict[str, Any]:
    """A document a labelled write stored in the shadow, under `SET`."""
    return {
        **_row(superseded_at),
        "namespace": SHADOW,
        "doc_id": "99999999-9999-9999-9999-999999999999",
        "version": 6,
        "label_set_id": SET,
        "reach_removed": [],
    }


def _left_behind() -> dict[str, Any]:
    """The unlabelled tombstone that labelled write left under the target, older than the
    shadow's row."""
    return {**_row(DELETED), "version": 5, "reach_removed": []}


# Where the document the caller may not read is stored: the target, carrying the removal
# entry, or the shadow, under a set the scope does not read.
_WHERE = {"target": _row, "shadow": _shadow_row}


def _sent(rows: int) -> None:
    """Note one ClickHouse statement that found `rows` rows (100 bytes a row)."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


class _CH:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        ns = params["ns"]
        found = [dict(self.rows[(ns, u)]) for u in params["uris"] if (ns, u) in self.rows]
        _sent(len(found))
        return found


# Each state of the document at the address and the call that meets it, with what an
# unjudged read would answer: a delete to restore, a live document, another revision
# than the precondition, a delete past the window, and a move's tombstone.
_STATES: dict[str, tuple[datetime | None, int | None, str | None]] = {
    "deleted": (DELETED, None, None),
    "live": (None, None, None),
    "another revision": (DELETED, 9, None),
    "expired": (NOW - timedelta(days=120), None, None),
    "moved": (DELETED, None, "elsewhere"),
}
# How the store holds it: ClickHouse's row alone, or under the Postgres authority a
# published head with its row, or a head committed and not yet in ClickHouse.
_HELD = {
    "clickhouse": (False, False),
    "postgres published": (True, False),
    "postgres owed": (True, True),
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "rows": {},
        "heads": {},
        "moved_to": None,
        "records": [],
        "scope": LEAVES_ENTRY_OUT,
        "scopes": [],
        "possible": True,
        "notes": [],
        "written": [],
    }

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        _sent(0)
        return []

    async def text_at(
        org: str, namespace: str, at: Any, *, columns: Any = (), ch: Any = None
    ) -> dict[str, dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        return {u: {c: "text" for c in columns} for u in at}

    async def removed_records_of(org: str, namespace: str, uris: Any) -> dict[str, Any]:
        records = list(state["records"])
        _sent(len(records))
        return {uris[0]: records} if records else {}

    async def scope_of(org: str, names: Any) -> LabelScope:
        state["scopes"].append(tuple(names))
        return state["scope"]

    async def possible(org: str) -> bool:
        return state["possible"]

    async def emit(event_type: str, *_a: Any, subject: dict[str, Any], **_k: Any) -> None:
        # As the row is stored: with the labels the request noted of the rows it names.
        state["notes"].append(audit_label.stored_subject(_k["org"], _k["namespace"], subject))

    async def moved_to(*_a: Any) -> str | None:
        return state["moved_to"]

    async def row_in_scope(*_a: Any, **_k: Any) -> bool:
        return False

    async def judge(*_a: Any, **_k: Any) -> None:
        return None

    async def claimed(doc: Any, *_a: Any, **_k: Any) -> KnowledgeRestoreOutput:
        """The write back, past every answer a read decides: what reaching it means."""
        state["written"].append(doc.source_uri)
        return restore._answer(doc, restored=True)

    async def decisions(*_a: Any) -> tuple[int, int, int]:
        return 0, 0, 0

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state["rows"]))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(document_text, "text_at", text_at)
    monkeypatch.setattr(restore.document_removals, "removed_records_of", removed_records_of)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    monkeypatch.setattr(restore.audit, "emit", emit)
    monkeypatch.setattr(deletions, "moved_to", moved_to)
    monkeypatch.setattr(restore, "row_in_scope", row_in_scope)
    monkeypatch.setattr(restore, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(restore.document_rules, "judge", judge)
    monkeypatch.setattr(restore, "_claimed", claimed)
    monkeypatch.setattr(restore, "_restore_decisions", decisions)
    return state


def _store(
    state: dict[str, Any], superseded_at: datetime | None, held: str, row: Any = _row
) -> None:
    """Store the row `row` builds, as `held` says, under the name it carries."""
    postgres, owed = _HELD[held]
    stored = row(superseded_at) if callable(row) else row
    key = (stored["namespace"], URI)
    if postgres:
        state["heads"][key] = pg_documents.Head(stored, owed=owed)
    if not owed:
        state["rows"][key] = stored


async def _call(if_revision: int | None = None) -> tuple[Any, str, dict[str, str]]:
    """The answer, the `Server-Timing` and the ledger row's store columns of one restore
    in its own HTTP request."""
    body = KnowledgeRestoreInput(org=ORG, namespace=NS, source_uri=URI, if_revision=if_revision)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        out = await restore.handle_knowledge_restore(body)
        timing = server_timing_header(5, narrowed=False)
    store = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return out.model_dump(), timing, store


@pytest.mark.parametrize("where", list(_WHERE))
@pytest.mark.parametrize("records", list(_RECORDS))
@pytest.mark.parametrize("scope", [LEAVES_ENTRY_OUT, REMOVALS_UNREAD], ids=["entry", "unread"])
@pytest.mark.parametrize("held", list(_HELD))
@pytest.mark.parametrize("state", list(_STATES))
async def test_a_document_the_caller_cannot_read_answers_as_an_empty_address(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    held: str,
    scope: LabelScope,
    records: str,
    where: str,
) -> None:
    """Fails when a restore answers a document its caller's labels hide by its state
    (`live`, `revision_mismatch`, `expired`, `moved`), naming its `doc_id` and `revision`,
    or restores it; when it judges the address's privacy records by that document, so a
    record of an earlier document there answers `purged` for an empty address and
    `not_found` for the hidden one; or when the request's `Server-Timing` or ledger row
    grows with its row or with the statements its head takes. The same call meets an empty
    address and then that document, and both answer alike with the same audit row and
    figures."""
    monkeypatch.setattr(pg, "enabled", lambda: _HELD[held][0])
    world["scope"] = scope
    world["records"], (reason, doc_id) = _RECORDS[records]
    superseded_at, if_revision, moved_to = _STATES[state]
    world["moved_to"] = moved_to
    empty = await _call(if_revision)
    empty_notes = list(world["notes"])
    world["notes"].clear()
    _store(world, superseded_at, held, _WHERE[where])
    hidden = await _call(if_revision)
    assert hidden == empty
    assert world["notes"] == empty_notes
    assert world["written"] == []
    answer, timing, store = empty
    assert (answer["reason"], answer["doc_id"], answer["revision"]) == (reason, doc_id, None)
    assert "ch;" not in timing and "pg;" not in timing and store == {}
    assert world["scopes"] == [(NS,), (NS,)]


@pytest.mark.parametrize("held", list(_HELD))
async def test_a_document_whose_entry_the_caller_holds_is_answered(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Fails when the judgment leaves out a document the caller reads: one whose removal
    entry it holds is answered by its state, a live one with its id and revision, and a
    deleted one restored."""
    monkeypatch.setattr(pg, "enabled", lambda: _HELD[held][0])
    world["scope"] = HOLDS_ENTRY
    _store(world, None, held)
    answer, _, _ = await _call()
    assert (answer["reason"], answer["doc_id"], answer["revision"]) == (
        "live",
        "11111111-1111-1111-1111-111111111111",
        3,
    )
    _store(world, DELETED, held)
    answer, _, _ = await _call()
    assert answer["restored"] is True and world["written"] == [URI]


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_org_decides_the_hold_before_the_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, possible: bool
) -> None:
    """Fails when the hold follows what the read found, or holds the figures back in an org
    with no label set and no removal entry, where every reader reads every row: an empty
    address holds them back exactly where the org may hold a labelled row."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    world["scope"], world["possible"] = PLAIN, possible
    answer, timing, store = await _call()
    assert answer["reason"] == "not_found"
    assert ("ch;" not in timing) is possible
    assert (store == {}) is possible


@pytest.mark.parametrize("records", list(_RECORDS))
@pytest.mark.parametrize("scope", [LEAVES_ENTRY_OUT, REMOVALS_UNREAD], ids=["entry", "unread"])
@pytest.mark.parametrize("held", list(_HELD))
async def test_a_tombstone_beside_a_hidden_shadow_document_answers_as_an_empty_address(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    held: str,
    scope: LabelScope,
    records: str,
) -> None:
    """Fails when the unlabelled tombstone a labelled write left under the target is
    restored, or answered by its state, while that write's document, which the caller may
    not read, is live in the shadow: the address answers as an empty one, with the same
    audit row, `Server-Timing` and ledger row, and nothing is written."""
    monkeypatch.setattr(pg, "enabled", lambda: _HELD[held][0])
    world["scope"] = scope
    world["records"], (reason, doc_id) = _RECORDS[records]
    empty = await _call()
    empty_notes = list(world["notes"])
    world["notes"].clear()
    _store(world, DELETED, held, _left_behind())
    _store(world, None, held, _shadow_row)
    hidden = await _call()
    assert hidden == empty
    assert world["notes"] == empty_notes
    assert world["written"] == []
    answer, timing, store = empty
    assert (answer["reason"], answer["doc_id"], answer["revision"]) == (reason, doc_id, None)
    assert "ch;" not in timing and "pg;" not in timing and store == {}


@pytest.mark.parametrize("held", list(_HELD))
async def test_a_shadow_document_the_caller_reads_is_answered_and_its_audit_row_labelled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Fails when a document stored in the shadow that the caller may read is left out, or
    when the audit row of a call that names it carries no label, so that every reader of
    the namespace would be served it: a live one is answered with its id and revision, the
    target's tombstone beside it left, and a deleted one restored."""
    monkeypatch.setattr(pg, "enabled", lambda: _HELD[held][0])
    world["scope"] = READS_SET
    _store(world, DELETED, held, _left_behind())
    _store(world, None, held, _shadow_row)
    answer, _, _ = await _call()
    assert (answer["reason"], answer["doc_id"], answer["revision"]) == (
        "live",
        "99999999-9999-9999-9999-999999999999",
        3,
    )
    (note,) = world["notes"]
    assert [(e["namespace"], e["label_set_id"]) for e in note["row_labels"]] == [(SHADOW, SET)]
    _store(world, DELETED, held, _shadow_row)
    answer, _, _ = await _call()
    assert answer["restored"] is True and world["written"] == [URI]

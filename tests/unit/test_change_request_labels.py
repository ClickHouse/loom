"""A change request carries the label of what its asker read. `memory.suggest_change`
records the label the asker's own revision of the memory would take from its runs' reads
(`write.revision_label`) on the request, in the label columns `loom.memory` stores; an
accept writes the text with that label joined with the accepting person's, so the accepted
row is served only to readers both admit. A reader the recorded label leaves out is not
shown the change, its counts or its history, and a decision it sends answers as for no
change. A request a build that records no label filed is not accepted; a labelled one
waits for every live build to record labels. A user erasure takes the requests whose label
holds the user's person entry, and an erasure of a label namespace the requests its label
reaches.

The requests live in a clickhouse-local `loom.memory_change_requests` built from
schemas/schema.sql and are read and written by the real statements; the memories live in
the in-process loom.memory of `test_labelled_row_rewrites`, whose label machinery computes
the labels."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances, label_scope, request_work
from server.core.errors import OverloadedError, ValidationError
from server.erasure.store import predicates, steps_labels, steps_memory
from server.erasure.store.census import _CENSUS
from server.memory import store as mr
from server.memory.api.models_change_requests import (
    ChangeRequestDecideInput,
    ChangeRequestsInput,
    SuggestChangeInput,
)
from server.memory.app import change_requests as app
from server.memory.domain import change_requests as domain
from server.memory.domain.labels import LabelSet
from server.memory.store import change_requests as change_store
from server.memory.store import reads as memory_reads
from server.observability import invocation
from tests.unit.claims_fake import memory_claims
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_store import MemoryStore, heads_from
from tests.unit.test_labelled_row_rewrites import (
    BOT,
    KEPT_SETS,
    NS,
    OLD,
    ORG,
    READ_S,
    REWRITTEN,
    SETS,
    SHADOW,
    Recorded,
    _accepting,
    _live,
    _run_read,
    _set,
    _signed_in,
)
from tests.unit.test_labelled_row_rewrites import recorded as recorded  # the fixture
from tests.unit.test_labelled_row_rewrites import store as store  # the fixture

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The label set of what the asker read, a row whose label names `s`.
ASKED_SET = label_scope.label_identity((READ_S,), 0)
ASKED_FP = domain.fingerprint("text", REWRITTEN)
HELD = "Deploys freeze on Friday."
# The label columns of a request, as loom.memory stores them, and the mark of a build
# that recorded them.
LABEL_COLUMNS = (
    "input_namespaces",
    "label_set_id",
    "reach_removed",
    "derived_from_run",
    "label_recorded",
)


@pytest.fixture
def table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> KeptCH:
    """`loom.memory_change_requests` on clickhouse-local, as every statement of the store
    reads and writes it, with no refusal or erasure holding a row back; the memories'
    heads read from the in-process loom.memory; every live build at this one."""
    ch = KeptCH(tmp_path, ddl("memory_change_requests"))

    @asynccontextmanager
    async def published(_ch: Any, _rows: Any, *, content: bool) -> AsyncIterator[None]:
        yield

    async def unblocked(**_: Any) -> None:
        return None

    async def at_build(_migration: int) -> bool:
        return True

    monkeypatch.setattr(change_store, "_default_client", lambda: ch)
    policy = SimpleNamespace(
        publication=published, content_policy_row=change_store.refusals.content_policy_row
    )
    monkeypatch.setattr(change_store, "refusals", policy)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", unblocked)
    monkeypatch.setattr(instances, "fleet_at_cached", at_build)
    monkeypatch.setattr(memory_reads, "heads_by_ids", heads_from(mr.get_by_id))
    monkeypatch.setattr(memory_reads, "heads_by_ids_for_write", heads_from(mr.get_by_id))
    app._TOTALS.pop((ORG, NS))
    return ch


def _scope(monkeypatch: pytest.MonkeyPatch, *, reads_asked: bool) -> None:
    """The request's label scope: the label sets of the harness (`SETS`), and with
    `reads_asked` the set of what the asker read too."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {SHADOW: (*SETS, *((ASKED_SET,) if reads_asked else ()))}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows, kept={SHADOW: KEPT_SETS})

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _pinned(store: MemoryStore) -> str:
    """A pinned memory at `OLD`, stored in the target with no label; its id."""
    memory_id = await _set(HELD, key=OLD, label=None)
    store.versions[-1]["pinned"] = 1
    return memory_id


def _bot_reads(monkeypatch: pytest.MonkeyPatch, *entries: str) -> None:
    """The asking bot's call over MCP, whose runs read rows whose labels name `entries`."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, *entries)
    monkeypatch.setattr(invocation, "call_transport", lambda: "mcp")


async def _suggest(memory_id: str, value: str = REWRITTEN) -> Any:
    return await app.suggest(
        SuggestChangeInput(org=ORG, namespace=NS, memory_id=memory_id, action="text", value=value)
    )


async def _rows(ch: KeptCH, *columns: str) -> list[dict[str, Any]]:
    """The asks stored, with `columns`."""
    return await ch.query_all(
        f"SELECT {', '.join(columns)} FROM loom.memory_change_requests FINAL"
        " WHERE requester != '' ORDER BY asked_at"
    )


def _decision(memory_id: str, version: int, decision: str = "accept") -> ChangeRequestDecideInput:
    return ChangeRequestDecideInput(
        org=ORG,
        namespace=NS,
        memory_id=memory_id,
        fingerprint=ASKED_FP,
        decision=decision,
        if_version=version,
    )


def _version(store: MemoryStore) -> int:
    (head,) = _live(store, OLD).values()
    return int(head["version"])


async def test_an_accepted_change_carries_the_label_of_what_its_asker_read(
    store: MemoryStore,
    table: KeptCH,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an accepted change request stores the asked text under the accepting
    person's label and the row's alone: the asking bot's run read a row whose label set
    names `s`, so the text may hold what only readers of `s` read. The request records the
    label the bot's own revision would take, its set stored before the request, and the
    accept joins it with the person's, who read nothing: the text is memory.set's write
    in the derived shadow under the row's memory id, labelled `s`."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    recorded.labels.clear()
    assert (await _suggest(memory_id)).recorded
    _accepting(monkeypatch)
    said = await app.decide(_decision(memory_id, _version(store)))
    assert (said.decided, said.state) == (True, "accepted")
    after = _live(store, OLD)
    assert list(after) == [SHADOW], after
    row = after[SHADOW]
    assert (row["memory_id"], row["value"]) == (memory_id, json.dumps(REWRITTEN))
    assert (row["input_namespaces"], row["label_set_id"]) == ([READ_S], ASKED_SET)
    # The request carries the label in loom.memory's columns, its set stored first.
    (ask,) = await _rows(table, *LABEL_COLUMNS)
    assert ask == {
        "input_namespaces": [READ_S],
        "label_set_id": ASKED_SET,
        "reach_removed": [],
        "derived_from_run": "",
        "label_recorded": 1,
    }
    assert recorded.labels[0].entries == (READ_S,)


async def test_a_reader_the_askers_label_leaves_out_is_not_shown_the_change(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader of the memory whose label scope does not hold the set of what
    the asker read is shown the change, counted it, or has a decision on it recorded: the
    list and the worklist leave it out and count none, a decision answers as for a change
    nobody asked for, with no row written, and a second ask of the same text is answered
    as the first. A reader who holds the set is shown it."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    assert (await _suggest(memory_id)).recorded
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    assert (listed.cards, listed.total) == ([], 0)
    assert await app.waiting_for_worklist(ORG, NS, 10, None) == (0, False, [])  # type: ignore[arg-type]
    memory_claims(monkeypatch)
    for decision in ("accept", "reject"):
        said = await app.decide(_decision(memory_id, _version(store), decision))
        assert (said.decided, said.state) == (False, "")
    assert len(await _rows(table, "requester")) == 1
    assert list(_live(store, OLD)) == [NS]
    # Another asker the first one's label leaves out is answered as the only one.
    _bot_reads(monkeypatch)
    _signed_in(monkeypatch, dataclasses.replace(BOT, subject="sa:other", token_id="jti-o"))
    again = await _suggest(memory_id)
    assert (again.recorded, again.asked, again.agents) == (True, 1, 1)
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=True)
    shown = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    assert [(c.memory_id, c.suggestions[0].value) for c in shown.cards] == [(memory_id, REWRITTEN)]
    assert shown.total == 1


def _asked_by_an_older_build(memory_id: str, version: int) -> dict[str, Any]:
    """An ask of `REWRITTEN` as a build that records no label writes it: the columns of
    `loom.memory_change_requests` as its first migration made them."""
    return {
        "org": ORG,
        "namespace": NS,
        "memory_id": memory_id,
        "fingerprint": ASKED_FP,
        "requester": "r-older",
        "memory_key": OLD,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "action": "text",
        "suggested_value": json.dumps(REWRITTEN),
        "reason": "",
        "base_version": version,
        "base_sha256": "",
        "asked_by": "process:sa:helper",
        "asked_agent": "bot",
        "asked_session": "",
        "asked_at": datetime(2026, 12, 1, 9, 0),
        "state": "open",
        "decided_by": "",
        "decided_at": None,
        "version": 1,
    }


async def test_a_change_asked_by_a_build_that_records_no_label_is_not_accepted(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change an older build filed, which records nothing of what its asker
    read, is accepted: its text may hold what the memory's readers may not read. The
    accept is refused, 422 `label_not_recorded`, with nothing written, and the change still
    waits: once its asker asks again, the accept writes the newest ask's text with the
    label that ask recorded."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)
    await table.insert(domain.TABLE, [_asked_by_an_older_build(memory_id, _version(store))])
    _accepting(monkeypatch)
    before = list(store.versions)
    with pytest.raises(ValidationError) as refused:
        await app.decide(_decision(memory_id, _version(store)))
    assert (refused.value.status_code, refused.value.to_detail().get("reason")) == (
        422,
        "label_not_recorded",
    )
    assert "suggest" in refused.value.message
    assert store.versions == before
    assert (
        await table.query_all(
            "SELECT state FROM loom.memory_change_requests FINAL WHERE requester = ''"
        )
        == []
    )
    _bot_reads(monkeypatch)
    assert (await _suggest(memory_id)).recorded
    _accepting(monkeypatch)
    said = await app.decide(_decision(memory_id, _version(store)))
    assert (said.decided, said.state) == (True, "accepted")
    after = _live(store, OLD)
    assert list(after) == [NS]
    assert after[NS]["value"] == json.dumps(REWRITTEN)


async def test_a_labelled_change_waits_for_every_build_to_record_labels(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request whose asker read a labelled row is stored while a live build
    does not record labels: that build would list it to every reader of the memory and
    accept it under the person's label alone. It is refused 503 `rollout_incomplete` with
    nothing stored; one whose asker read nothing labelled is filed."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)

    async def table_only(migration: int) -> bool:
        return migration <= domain.CHANGE_REQUESTS_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", table_only)
    _bot_reads(monkeypatch, READ_S)
    with pytest.raises(OverloadedError) as refused:
        await _suggest(memory_id)
    assert refused.value.to_detail().get("reason") == "rollout_incomplete"
    assert await _rows(table, "requester") == []
    _bot_reads(monkeypatch)
    assert (await _suggest(memory_id)).recorded
    assert len(await _rows(table, "requester")) == 1


# ---- erasure ---------------------------------------------------------------------------

_PERSON_ENTRY = "user:p1/sa:helper"


def _ask(namespace: str, requester: str, **label: Any) -> dict[str, Any]:
    """An ask of a memory in `namespace` by a bot, labelled `label`."""
    row = _asked_by_an_older_build("8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a10", 1)
    return {**row, "namespace": namespace, "requester": requester, **label}


@pytest.fixture
def requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KeptCH]:
    """`loom.memory_change_requests` on clickhouse-local, the one table the label reach
    reads here."""

    async def untitled(*_: Any) -> int:
        return 0

    for name in ("APPENDED", "FAMILIES", "_OUTSIDE_TABLES"):
        monkeypatch.setattr(steps_labels, name, ())
    monkeypatch.setattr(steps_labels, "_untitle_threads", untitled)
    yield KeptCH(tmp_path, ddl("memory_change_requests"))


async def test_a_user_erasure_takes_the_requests_whose_label_holds_the_users_entry(
    requests: KeptCH,
) -> None:
    """Fails when a user erasure leaves a request whose recorded label holds the user's
    person entry, filed on another user's memory by a bot that read for the user: its text
    may hold what the bot read for them. The step deletes it, and the census counts it in
    the user's scope, as it counts the label sets that hold the entry."""
    await requests.insert(
        domain.TABLE,
        [_ask(NS, "r1", input_namespaces=[_PERSON_ENTRY], label_set_id=5), _ask(NS, "r2")],
    )
    n = await steps_memory.delete_change_requests_by_user(ORG, "p1", ["p1"], ch=requests)
    assert n == 1
    left = await requests.query_all("SELECT input_namespaces FROM loom.memory_change_requests")
    assert left == [{"input_namespaces": []}]
    (substrate,) = [s for s in _CENSUS if s.table == domain.TABLE]
    assert predicates.LABEL_SET_USER in substrate.user_pred


async def test_an_erasure_of_a_label_namespace_takes_the_requests_its_label_reaches(
    requests: KeptCH,
) -> None:
    """Fails when an erasure of a label namespace leaves a request whose recorded label it
    reaches: one of a label set naming it, judged in the derived shadow of the memory's
    namespace though stored in the namespace itself, or one carrying a removal entry that
    names it. Each is deleted where the plan admits it and counted outside where it does
    not; a request of another set stays."""
    await requests.insert(
        domain.TABLE,
        [
            _ask("c", "r1", input_namespaces=["r#5"], label_set_id=7),
            _ask("c", "r2", input_namespaces=["q#5"], label_set_id=8),
            _ask("d", "r3", reach_removed=["r#5:everyone"]),
        ],
    )
    assert await steps_labels.count_outside(ORG, "c~derived", [7], [], [], ch=requests) == 1
    n = await steps_labels.erase_reached(ORG, "c~derived", [7], [], None, ch=requests)
    n += await steps_labels.erase_reached(ORG, "d", [], ["r#5:everyone"], [0], ch=requests)
    assert n == 2
    left = await requests.query_all(
        "SELECT namespace, label_set_id FROM loom.memory_change_requests"
    )
    assert left == [{"namespace": "c", "label_set_id": 8}]


def test_a_request_stores_its_label_in_the_memory_rows_columns() -> None:
    """Fails when a request records its asker's label in other columns than a row of that
    label stores it in, or drops its removals or its run."""
    label = LabelSet((READ_S,), ("hr#3:declassified",), "bot", "agent", derived_from_run="r")
    assert {c: change_store.label_columns(label)[c] for c in LABEL_COLUMNS} == {
        "input_namespaces": [READ_S],
        "label_set_id": ASKED_SET,
        "reach_removed": ["hr#3:declassified"],
        "derived_from_run": "r",
        "label_recorded": 1,
    }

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
from unittest.mock import AsyncMock

import pytest

from server.auth import namespace_labels
from server.core import instances, label_scope, naming, request_work
from server.core.errors import (
    LabelTooWideError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.erasure.store import predicates, steps_labels, steps_memory
from server.erasure.store.census import _CENSUS
from server.memory import store as mr
from server.memory.api.models_change_requests import (
    ChangeRequestDecideInput,
    ChangeRequestsInput,
    SuggestChangeInput,
)
from server.memory.app import change_requests as app
from server.memory.app import decision_moves, labels, write
from server.memory.domain import change_requests as domain
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import RefusedChange
from server.memory.store import change_requests as change_store
from server.memory.store import decision_moves as move_store
from server.memory.store import reads as memory_reads
from server.memory.store.rows import next_version
from server.observability import invocation
from server.transport.http import server_timing_header
from tests.unit.claims_fake import memory_claims
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    FieldBoundCH,
    KeptCH,
    ddl,
    ddl_less_vector_codec,
)
from tests.unit.memory_store import MemoryStore, heads_from
from tests.unit.test_labelled_row_rewrites import (
    BOT,
    ITEM,
    KEPT_SETS,
    MOVER,
    NS,
    OLD,
    ORG,
    READ_S,
    REWRITTEN,
    SETS,
    SHADOW,
    Recorded,
    _accepting,
    _for_person,
    _live,
    _person_reads_namespace,
    _run_read,
    _set,
    _signed_in,
    settling_heads,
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
LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "label_recorded")


class CountedCH(KeptCH):
    """A `KeptCH` whose reads count into the request's work bag as a server's statements
    do (`request_work.note_ch_summary`): one statement each, a byte per row it answers."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        request_work.note_ch_summary({"read_rows": len(rows), "read_bytes": len(rows)})
        return rows


@pytest.fixture
def table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> KeptCH:
    """`loom.memory_change_requests` on clickhouse-local, as every statement of the store
    reads and writes it, with no refusal or erasure holding a row back; the memories'
    heads read from the in-process loom.memory; every live build at this one."""
    ch = CountedCH(tmp_path, ddl("memory_change_requests"))

    @asynccontextmanager
    async def published(
        _ch: Any, _rows: Any, *, content: bool, admit: Any = None
    ) -> AsyncIterator[None]:
        if admit is not None:
            await admit()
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
    monkeypatch.setattr(memory_reads, "settling_heads_by_ids", settling_heads)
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
        "label_recorded": 1,
    }
    assert recorded.labels[0].entries == (READ_S,)


async def test_an_ask_whose_memory_left_before_its_write_held_its_place_stores_nothing(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision move's purge took the memory's head from the namespace after an ask read
    it and before the ask's write held its place (`refusals.publication`, here as its block
    starts). Fails when the ask lands there all the same, in a store the decision left,
    whose next reader closes it unseen: it answers 404 and stores nothing. An ask whose
    memory stands is stored at a version drawn once its write held its place, past a stamp
    a decision move drew meanwhile."""
    _scope(monkeypatch, reads_asked=False)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    held: list[int] = []
    purged = False

    @asynccontextmanager
    async def published(
        _ch: Any, _rows: Any, *, content: bool, admit: Any = None
    ) -> AsyncIterator[None]:
        held.append(next_version())
        if purged:
            store.versions[:] = [v for v in store.versions if v["memory_id"] != memory_id]
        if admit is not None:
            await admit()
        yield

    monkeypatch.setattr(change_store.refusals, "publication", published)
    assert (await _suggest(memory_id)).recorded
    purged = True
    with pytest.raises(NotFoundError):
        await _suggest(memory_id, "Deploys freeze on Thursday.")
    (ask,) = await _rows(table, "version")
    assert ask["version"] > held[0]


async def test_a_reject_whose_memory_left_before_its_write_held_its_place_stores_nothing(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision move's purge took the memory's head from the namespace after a person
    read the change and before their reject's write held its place. Fails when the reject
    lands there all the same, in a store the decision left, told recorded while the change
    still waits where the decision went: it answers 404 and stores nothing. A reject whose
    memory stands is stored at a version drawn once its write held its place, which a
    decision move's stamp then orders as it orders an ask's."""
    _scope(monkeypatch, reads_asked=False)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    assert (await _suggest(memory_id)).recorded
    _accepting(monkeypatch)
    memory_claims(monkeypatch)
    kept = list(store.versions)
    held: list[int] = []
    purged = True

    @asynccontextmanager
    async def published(
        _ch: Any, _rows: Any, *, content: bool, admit: Any = None
    ) -> AsyncIterator[None]:
        held.append(next_version())
        if purged:
            store.versions[:] = [v for v in store.versions if v["memory_id"] != memory_id]
        if admit is not None:
            await admit()
        yield

    monkeypatch.setattr(change_store.refusals, "publication", published)
    with pytest.raises(NotFoundError):
        await app.decide(_decision(memory_id, _version(store), "reject"))
    decisions = "SELECT state, version FROM loom.memory_change_requests FINAL WHERE requester = ''"
    assert await table.query_all(decisions) == []
    store.versions[:], purged = kept, False
    said = await app.decide(_decision(memory_id, _version(store), "reject"))
    assert (said.decided, said.state) == (True, "rejected")
    ((state, version),) = [(r["state"], r["version"]) for r in await table.query_all(decisions)]
    assert state == "rejected" and version > held[-1]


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


async def test_a_decision_on_a_hidden_change_sends_the_store_figures_of_one_on_none(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer to a decision on a change the caller is not served differs in
    `Server-Timing` from one on a memory nobody asked to change: the statements that read
    its asks count rows the caller is not told of. Both answer as for no change and leave
    the store parts out, and so do the list, a request and, where the org may hold a
    labelled row, the worklist."""
    _scope(monkeypatch, reads_asked=True)
    asked = await _pinned(store)
    other = await _set("Builds run nightly.", key="builds", label=None)
    store.versions[-1]["pinned"] = 1
    (nobody,) = _live(store, "builds").values()
    _bot_reads(monkeypatch, READ_S)
    assert (await _suggest(asked)).recorded
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    timings = []
    for memory_id, version in ((asked, _version(store)), (other, int(nobody["version"]))):
        with request_work.bind(request_work.RequestWork()):
            said = await app.decide(_decision(memory_id, version))
            assert (said.decided, said.state) == (False, "")
            timings.append(server_timing_header(5, narrowed=False))
    assert timings == ["app;dur=5", "app;dur=5"]
    # The worklist holds its figures back only where the org may hold a labelled row.
    monkeypatch.setattr(label_scope, "_labels_possible", AsyncMock(return_value=True))
    for listed in (
        app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS)),
        app.waiting_for_worklist(ORG, NS, 10, None),  # type: ignore[arg-type]
    ):
        with request_work.bind(request_work.RequestWork()):
            await listed
            assert request_work.store_parts_withheld()
    _bot_reads(monkeypatch, READ_S)
    with request_work.bind(request_work.RequestWork()):
        await _suggest(asked)
        assert request_work.store_parts_withheld()


@pytest.mark.parametrize("read", ["namespace", "item"])
async def test_a_request_on_a_kind_row_its_askers_label_would_store_apart_is_refused(
    store: MemoryStore,
    table: KeptCH,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
) -> None:
    """Fails when an asker whose run read a row whose label set names `s`, or a mirrored
    document's item alone, files a request on a protected decision stored in its namespace
    itself: its own memory.update_by_id of the decision is refused, since a decision's
    record is kept only beside a row of its namespace, so the request is refused as that
    write is, 422 `label_too_wide` with limit 0 and cause `record`, with no request or label
    set stored. For items alone the refusal names no namespace, says the revision draws on
    restricted documents and is counted as a refused write drawn from a mirror. One whose
    run read nothing labelled is filed."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _set(HELD, key=OLD, label=None, memory_type="decision")
    store.versions[-1]["pinned"] = 1
    if read == "namespace":
        _bot_reads(monkeypatch, READ_S)
    else:
        _signed_in(monkeypatch, MOVER)
        _run_read(monkeypatch, items=(ITEM,), reader=MOVER.subject)
    recorded.labels.clear()
    with pytest.raises(LabelTooWideError) as refused:
        await _suggest(memory_id)
    detail = refused.value.to_detail()
    named = [] if read == "item" else ["s"]
    assert (refused.value.status_code, detail["reason"], detail["cause"]) == (
        422,
        "label_too_wide",
        "record",
    )
    assert (detail["limit"], detail["namespaces"]) == (0, named)
    if read == "item":
        assert refused.value.message == write.REVISION_KIND_FROM_ITEMS_TEXT
        assert recorded.counted == [("refused", "person")]
    else:
        assert refused.value.message == write.REVISION_KIND_LABEL_TEXT.format(names="s")
        assert recorded.counted == []
    assert (await _rows(table, "requester"), recorded.labels) == ([], [])
    _bot_reads(monkeypatch)
    assert (await _suggest(memory_id)).recorded


@pytest.mark.parametrize(
    ("user_id", "reason", "message"),
    [
        ("-", "renamed_readers", write.REVISION_OUTCOME_TEXT),
        ("u2", "person_entry_user", write.REVISION_PERSON_ENTRY_USER_TEXT),
    ],
    ids=["shared", "another-user"],
)
async def test_a_request_whose_askers_label_would_change_who_reads_the_row_is_refused(
    store: MemoryStore,
    table: KeptCH,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    user_id: str,
    reason: str,
    message: str,
) -> None:
    """Fails when a bot reading for one person files a request on a protected row that its
    own memory.update_by_id could not revise: its label's person entry would file a shared
    row under that person (422 `renamed_readers`), or names another person than the user
    the row is stored under (422 `person_entry_user`). The request is refused as that write
    is, with no request or label set stored."""
    memory_id = await _set(HELD, key=OLD, label=None, user_id=user_id)
    store.versions[-1]["pinned"] = 1
    _bot_reads(monkeypatch)
    _person_reads_namespace(monkeypatch)
    recorded.labels.clear()
    with _for_person():
        with pytest.raises(ValidationError) as refused:
            await _suggest(memory_id)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"], detail["message"]) == (
        422,
        reason,
        message,
    )
    assert (await _rows(table, "requester"), recorded.labels) == ([], [])


async def test_a_change_rejected_after_a_labelled_ask_is_new_to_a_reader_its_label_leaves_out(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader the asker's label leaves out learns that a person rejected the
    change: the refusal's offer names the day (`rejected_on`) in place of the call that
    asks for it, or memory.suggest_change answers the rejection and files nothing. To that
    reader the change is one nobody asked for: the offer is the call, and the request is
    filed. A reader the label admits is told the day, and its request is not filed."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    assert (await _suggest(memory_id)).recorded
    _accepting(monkeypatch)
    memory_claims(monkeypatch)
    said = await app.decide(_decision(memory_id, _version(store), "reject"))
    assert (said.decided, said.state) == (True, "rejected")

    async def unblocked(**_: Any) -> None:
        return None

    async def at_build(_migration: int) -> bool:
        return True

    monkeypatch.setattr(app.blacklist_guard, "find_match", unblocked)
    monkeypatch.setattr(app, "fleet_at_cached", at_build)
    change = RefusedChange(ORG, NS, memory_id, OLD, _version(store), "text", REWRITTEN)
    _bot_reads(monkeypatch)
    _signed_in(monkeypatch, dataclasses.replace(BOT, subject="sa:other", token_id="jti-o"))
    _, served = await app.offer(change)
    assert list(served) == ["rejected_on"]
    told = await _suggest(memory_id)
    assert (told.recorded, told.rejected_on is not None) == (False, True)
    _scope(monkeypatch, reads_asked=False)
    _, offered = await app.offer(change)
    assert list(offered) == ["next"]
    assert offered["next"]["op"] == "memory.suggest_change"
    filed = await _suggest(memory_id)
    assert (filed.recorded, filed.rejected_on) == (True, None)
    assert len(await _rows(table, "requester")) == 2


def _everyone_reads(monkeypatch: pytest.MonkeyPatch, namespace: str) -> None:
    """Every member of the org is granted `namespace`, so a write's label drops its entry
    and carries the removal in its place."""

    async def grants(org: str, target: str, names: Any) -> label_scope.TargetGrants:
        return label_scope.TargetGrants(
            target=target, granted_everyone=frozenset(n for n in names if n == namespace)
        )

    monkeypatch.setattr(namespace_labels, "target_grants", grants)


async def test_an_accepted_change_keeps_the_removals_its_asker_read_under(
    store: MemoryStore, table: KeptCH, recorded: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accepted change drops the removal entry of what its asker read: the
    bot's run read rows of `s`, which every member is granted, so its label names no
    entry and carries the removal of `s`, recorded before the request. The accepted row
    is stored in the namespace itself with that removal, so it lapses with the grant and
    an erasure of `s` reaches the row."""
    _scope(monkeypatch, reads_asked=True)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    _everyone_reads(monkeypatch, "s")
    recorded.labels.clear()
    assert (await _suggest(memory_id)).recorded
    (ask,) = await _rows(table, *LABEL_COLUMNS)
    (removal,) = ask["reach_removed"]
    assert removal.startswith(READ_S + ":")
    assert ask == {
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [removal],
        "label_recorded": 1,
    }
    assert [label.reach_removed for label in recorded.labels] == [(removal,)]
    _accepting(monkeypatch)
    _everyone_reads(monkeypatch, "s")
    said = await app.decide(_decision(memory_id, _version(store)))
    assert (said.decided, said.state) == (True, "accepted")
    after = _live(store, OLD)
    assert list(after) == [NS]
    row = after[NS]
    assert (row["value"], row["input_namespaces"], row["label_set_id"]) == (
        json.dumps(REWRITTEN),
        [],
        0,
    )
    assert row["reach_removed"] == [removal]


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


@pytest.mark.parametrize(
    "entry", [_PERSON_ENTRY, "user:P1/sa:helper"], ids=["as-spelled", "other-case"]
)
async def test_a_user_erasure_takes_the_requests_whose_label_holds_the_users_entry(
    requests: KeptCH, entry: str
) -> None:
    """Fails when a user erasure leaves a request whose recorded label holds the user's
    person entry, filed on another user's memory by a bot that read for the user: its text
    may hold what the bot read for them, or when it leaves one whose entry is stored in
    another letter case than the user's spelling, which names the same person. The step
    deletes it, and the census counts it in the user's scope, as it counts the label sets
    that hold the entry."""
    await requests.insert(
        domain.TABLE,
        [_ask(NS, "r1", input_namespaces=[entry], label_set_id=5), _ask(NS, "r2")],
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


async def test_the_census_of_a_label_erasure_counts_the_reached_requests_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the census of what a label erasure's step leaves (`label_reach.residue`,
    through `steps_labels.count_reached`) misses a request its reach takes, stored by a
    late ask after the step read: the erasure would complete beside it. One the plan admits
    counts, judged as a row of its label as the step deletes it; one the plan leaves, one
    of another set and one of another namespace do not. The requests' statement is sent on
    every call, whatever either statement finds."""
    monkeypatch.setattr(steps_labels, "REACH_TABLES", ("loom.memory",))
    ch = FieldBoundCH(tmp_path, ddl_less_vector_codec("memory"), ddl("memory_change_requests"))
    cols = "org, namespace, agent, user_id, session_id, memory_id, memory_key, memory_type, value"
    await ch.execute(
        f"INSERT INTO loom.memory ({cols}, version, label_set_id) VALUES "
        f"('{ORG}', 'c~derived', 'a', '-', '-', generateUUIDv4(), 'late', 'semantic', 'v', 1, 7)"
    )
    await ch.insert(
        domain.TABLE,
        [
            _ask("c", "r1", input_namespaces=["r#5"], label_set_id=7),
            _ask("c", "r2", input_namespaces=["r#5", "q#1"], label_set_id=8),
            _ask("c", "r3", input_namespaces=["q#5"], label_set_id=9),
            _ask("e", "r4", input_namespaces=["r#5"], label_set_id=7),
            _ask("d", "r5", reach_removed=["r#5:everyone"]),
        ],
    )
    table = domain.TABLE
    admitted = await steps_labels.count_reached(ORG, "c~derived", [7, 8], [], [7], ch=ch)
    assert admitted == {"loom.memory": 1, table: 1}
    every = await steps_labels.count_reached(ORG, "c~derived", [7, 8], [], None, ch=ch)
    assert every == {"loom.memory": 1, table: 2}
    removed = await steps_labels.count_reached(ORG, "d", [], ["r#5:everyone"], None, ch=ch)
    assert removed == {table: 1}
    assert await steps_labels.count_reached(ORG, "f~derived", [7], [], None, ch=ch) == {}
    assert ch.statements == 8


def test_a_request_stores_its_label_in_the_memory_rows_columns() -> None:
    """Fails when a request records its asker's label in other columns than a row of that
    label stores it in, or drops its removals."""
    label = LabelSet((READ_S,), ("hr#3:declassified",), "bot", "agent")
    assert change_store.label_columns(label) == {
        "input_namespaces": [READ_S],
        "label_set_id": ASKED_SET,
        "reach_removed": ["hr#3:declassified"],
        "label_recorded": 1,
    }


class WrittenCH(KeptCH):
    """A `KeptCH` whose `INSERT ... SELECT` answers that it wrote every row it selected,
    as a server's summary does, so a decision move's copy reads as whole."""

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        await super().execute(sql, params, **kw)
        return 1 << 20


# The tables a decision move's keyed copy reads and writes (`move_store.copy_rows`).
_MOVED_TABLES = (
    "memory_doc_stats",
    "memory_folds",
    "decision_rederivations",
    "memory_code_links",
    "memory_event_refs",
    "memory_instruction_refs",
    "memory_change_requests",
    "memory_belief_sources",
    "decision_reviews",
    "decision_sources",
)
COLLECTION = "c"
MIRROR = "acl-" + "0" * 24


@dataclasses.dataclass
class Moved:
    """A decision move's keyed copy on clickhouse-local: the label sets each shadow holds
    (`held`), the item reads the move made, the labels it recorded at the target, and the
    stamps its carries draw, in order (`decision_purge.request_stamp`)."""

    ch: KeptCH
    held: dict[str, set[int]]
    read: list[tuple[str, int]] = dataclasses.field(default_factory=list)
    carried: list[tuple[str, LabelSet]] = dataclasses.field(default_factory=list)
    stamps: list[int] = dataclasses.field(default_factory=list)

    def labels(self) -> list[tuple[str, tuple[str, ...], int]]:
        return [(target, label.entries, label.label_set_id) for target, label in self.carried]


@pytest.fixture
def moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Moved:
    """The tables a keyed copy writes, with the label sets of `Moved.held` read through
    `labels.items_of_set` (LabelStateUnavailable for one the shadow does not hold), each
    carried label recorded under its target's shadow, and each carry's stamp the next of
    `Moved.stamps`, drawn outside the fence the move tests check."""
    w = Moved(WrittenCH(tmp_path, *(ddl(t) for t in _MOVED_TABLES)), {})
    monkeypatch.setattr(move_store, "_default_client", lambda: w.ch)
    monkeypatch.setattr(change_store, "_default_client", lambda: w.ch)

    async def request_stamp(org: str, namespace: str) -> int:
        return w.stamps.pop(0)

    monkeypatch.setattr(decision_moves.decision_purge, "request_stamp", request_stamp)

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[()]]:
        w.read.append((shadow, label_set))
        if label_set not in w.held.get(shadow, ()):
            raise namespace_labels.LabelStateUnavailable()
        return 0, ()

    async def record(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        w.carried.append((target, label))
        w.held.setdefault(naming.shadow_of(target), set()).add(label.label_set_id)

    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    monkeypatch.setattr(labels, "record_carried", record)
    for name in ("APPENDED", "FAMILIES", "_OUTSIDE_TABLES"):
        monkeypatch.setattr(steps_labels, name, ())

    async def untitled(*_: Any) -> int:
        return 0

    monkeypatch.setattr(steps_labels, "_untitle_threads", untitled)
    return w


R_SET = label_scope.label_identity(("r#5",), 0)
# A move's stamp above every request these tests write before it.
STAMP = 3
_COPIES = (
    "SELECT namespace, requester FROM loom.memory_change_requests ORDER BY namespace, requester"
)


@pytest.mark.parametrize("filed", ["before", "during"])
async def test_a_moved_decisions_labelled_ask_is_erased_with_its_label_in_the_mirror(
    moved: Moved, monkeypatch: pytest.MonkeyPatch, filed: str
) -> None:
    """Fails when a narrowing that moves a decision into its collection's mirror copies a
    labelled ask there without recording its label under the mirror: an erasure of the
    namespace the label names finds the label sets of each shadow that holds one, so it
    would take the collection's ask and leave the mirror's copy. The label is recorded
    under the mirror, with its set's items read in the collection's shadow, before the
    copy, and for an ask filed while the copy runs (`during`), which takes no lease, once
    the copy wrote it. The erasure then leaves no ask in either store."""
    ch = moved.ch
    moved.held[naming.shadow_of(COLLECTION)] = {R_SET}
    row = _ask(COLLECTION, "r1", input_namespaces=["r#5"], label_set_id=R_SET)
    await ch.insert(domain.TABLE, [_ask(COLLECTION, "r2")])
    if filed == "before":
        await ch.insert(domain.TABLE, [row])
    else:
        copy = move_store.copy_rows

        async def filing(*a: Any, **kw: Any) -> list[str]:
            await ch.insert(domain.TABLE, [row])
            return await copy(*a, **kw)

        monkeypatch.setattr(move_store, "copy_rows", filing)
    await decision_moves._copy_keyed(
        ORG,
        OLD,
        [row["memory_id"]],
        from_store=COLLECTION,
        to_store=MIRROR,
        to_key=OLD,
        scope="",
        stamp=STAMP,
    )
    assert moved.read == [(naming.shadow_of(COLLECTION), R_SET)]
    assert moved.labels() == [(MIRROR, ("r#5",), R_SET)]
    assert len(await ch.query_all(_COPIES)) == 4
    # The erasure of `r`: each shadow's label sets that name it, the collection's from the
    # ask's own write, the mirror's from the move.
    for shadow, held in moved.held.items():
        await steps_labels.erase_reached(ORG, shadow, sorted(held), [], None, ch=ch)
    assert await ch.query_all(_COPIES) == [
        {"namespace": MIRROR, "requester": "r2"},
        {"namespace": COLLECTION, "requester": "r2"},
    ]


async def test_an_ask_filed_on_a_moved_decisions_copy_keeps_the_label_its_write_recorded(
    moved: Moved,
) -> None:
    """Fails when a widening fails over an ask an agent filed in the collection on the copy
    the move wrote there, whose own write recorded its label under the collection's
    shadow: the source's shadow holds no such set, so reading its items there finds none,
    and the move, with every repeat of it, would end `failed`. That ask's label is left as
    its write recorded it, and the source's ask is carried."""
    ch = moved.ch
    q_set = label_scope.label_identity(("q#5",), 0)
    moved.held |= {naming.shadow_of(MIRROR): {R_SET}, naming.shadow_of(COLLECTION): {q_set}}
    row = _ask(MIRROR, "r1", input_namespaces=["r#5"], label_set_id=R_SET)
    there = _ask(COLLECTION, "r2", input_namespaces=["q#5"], label_set_id=q_set)
    await ch.insert(domain.TABLE, [row, there])
    await decision_moves._copy_keyed(
        ORG,
        OLD,
        [row["memory_id"]],
        from_store=MIRROR,
        to_store=COLLECTION,
        to_key=OLD,
        scope="",
        stamp=STAMP,
    )
    assert moved.labels() == [(COLLECTION, ("r#5",), R_SET)]
    assert moved.read == [
        (naming.shadow_of(MIRROR), R_SET),
        (naming.shadow_of(MIRROR), q_set),
        (naming.shadow_of(COLLECTION), q_set),
    ]
    assert await ch.query_all(_COPIES) == [
        {"namespace": MIRROR, "requester": "r1"},
        {"namespace": COLLECTION, "requester": "r1"},
        {"namespace": COLLECTION, "requester": "r2"},
    ]


async def test_a_move_of_an_ask_whose_set_no_shadow_holds_fails_and_records_nothing(
    moved: Moved,
) -> None:
    """Fails when a move copies an ask whose label set neither the source's shadow nor the
    target's holds: no label can be recorded for the copy, so a label erasure would miss
    it. The move raises LabelStateUnavailable before the copy, which ends it `failed`,
    records no label and copies no ask."""
    ch = moved.ch
    row = _ask(COLLECTION, "r1", input_namespaces=["r#5"], label_set_id=R_SET)
    await ch.insert(domain.TABLE, [row])
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await decision_moves._copy_keyed(
            ORG,
            OLD,
            [row["memory_id"]],
            from_store=COLLECTION,
            to_store=MIRROR,
            to_key=OLD,
            scope="",
            stamp=STAMP,
        )
    assert moved.carried == []
    assert moved.read == [(naming.shadow_of(COLLECTION), R_SET), (naming.shadow_of(MIRROR), R_SET)]
    assert await ch.query_all(_COPIES) == [{"namespace": COLLECTION, "requester": "r1"}]


async def test_a_moves_copy_of_the_change_requests_writes_none_above_its_stamp(
    moved: Moved,
) -> None:
    """Fails when a move's copy of the change requests (`_copy_keyed`) writes one at a
    version above the move's stamp, which may have landed after the stamp was drawn: a
    redaction in the target could delete it there, and the purge's check, which counts the
    source's requests above the stamp, would then carry it back. It stays at the source
    alone, for that check to find and carry."""
    ch = moved.ch
    below, above = _ask(MIRROR, "r1"), _ask(MIRROR, "r2", version=STAMP + 1)
    await ch.insert(domain.TABLE, [below, above])
    await decision_moves._copy_keyed(
        ORG,
        OLD,
        [below["memory_id"]],
        from_store=MIRROR,
        to_store=COLLECTION,
        to_key=OLD,
        scope="",
        stamp=STAMP,
    )
    assert await ch.query_all(_COPIES) == [
        {"namespace": MIRROR, "requester": "r1"},
        {"namespace": MIRROR, "requester": "r2"},
        {"namespace": COLLECTION, "requester": "r1"},
    ]


class AskedAgainCH(KeptCH):
    """A `KeptCH` on which `again`, a change request asked again, lands right after a
    copy's count and before its insert, and whose `INSERT ... SELECT` of the change
    requests answers the rows it wrote, as a server's summary does."""

    again: dict[str, Any] | None = None

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        row = await super().query_one(sql, params)
        if sql.startswith("SELECT count() AS n") and self.again is not None:
            again, self.again = self.again, None
            await self.insert(domain.TABLE, [again])
        return row

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        if not sql.startswith(f"INSERT INTO {domain.TABLE} SELECT"):
            return await super().execute(sql, params, **kw)
        before = await self._rows()
        await super().execute(sql, params, **kw)
        return await self._rows() - before

    async def _rows(self) -> int:
        (row,) = await self.query_all(f"SELECT count() AS rows FROM {domain.TABLE}")
        return int(row["rows"])


@pytest.mark.parametrize("since", [None, 1], ids=["move", "carry"])
async def test_a_request_asked_again_above_the_stamp_during_a_copy_is_copied_whole(
    tmp_path: Path, since: int | None
) -> None:
    """A request at or below a copy's stamp is asked again above it between the copy's
    count and its insert. Fails when the copy reads the requests with FINAL, under which
    its filter on the version runs after the newest row is picked: the insert then misses
    the row its count read, and the copy answers that it wrote short, which fails the
    move or drops the carry. The copy reads each request's newest row at or below the
    stamp, the same in both statements, and writes it; the purge's check carries the row
    asked again."""
    ch = AskedAgainCH(tmp_path, ddl("memory_change_requests"))
    asked = _ask(MIRROR, "r1", version=STAMP - 1)
    await ch.insert(domain.TABLE, [asked])
    ch.again = {**asked, "version": STAMP + 2}
    assert await move_store.copy_change_requests(
        ORG,
        [asked["memory_id"]],
        from_namespace=MIRROR,
        to_namespace=COLLECTION,
        to_key=OLD,
        since=since,
        until=STAMP,
        ch=ch,
    )
    held = await ch.query_all(
        "SELECT requester, version FROM loom.memory_change_requests WHERE namespace = {ns:String}",
        {"ns": COLLECTION},
    )
    assert held == [{"requester": "r1", "version": STAMP - 1}]


async def test_a_request_the_other_store_lacks_is_found_and_carried_with_its_label(
    moved: Moved, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check a decision move's purge runs before its deletes
    (`change_requests.not_held_in`) misses a request of the decision's memory id written
    since the move's stamp that the store it moves to lacks, one filed after the copy or
    one asked again since at a newer version, or names one that store holds at the same or
    a newer version, one of another memory id, or one written before the stamp, which the
    copy brought there and a redaction deleted since, or counts an id's requests from
    another id's stamp; or when the carry (`decision_moves._carry_asks`) does not write it
    there at the key the move writes the decision at, its label recorded there first,
    writes back one written before the stamp, or writes one above the stamp it drew before
    its copy, which its next check would skip. Each carry leaves the check finding none
    but a request above its stamp, which the next carry brings."""
    ch = moved.ch
    moved.held[naming.shadow_of(MIRROR)] = {R_SET}
    stamp = STAMP
    moved.stamps = [6, 8, 10]
    copied, newer, redacted = _ask(MIRROR, "r1"), _ask(MIRROR, "r2"), _ask(MIRROR, "r4")
    mid = copied["memory_id"]
    another = {**_ask(MIRROR, "r9"), "memory_id": "5e0c0d1a-7b2f-4c3e-8d4a-9f1b2c3d4e5f"}
    there = [{**copied, "namespace": COLLECTION}, {**newer, "namespace": COLLECTION, "version": 2}]
    await ch.insert(domain.TABLE, [copied, newer, redacted, another, *there])

    async def lacking(since: int = stamp) -> set[str]:
        return await change_store.not_held_in(ORG, MIRROR, COLLECTION, [mid], since={mid: since})

    assert await lacking() == set()
    assert await lacking(since=0) == {mid}  # every request: the one a redaction deleted
    other = another["memory_id"]
    both = [mid, other]
    assert await change_store.not_held_in(ORG, MIRROR, COLLECTION, both, since={mid: stamp}) == {
        other
    }
    by_id = {mid: 0, other: stamp}
    assert await change_store.not_held_in(ORG, MIRROR, COLLECTION, both, since=by_id) == {mid}
    late = _ask(MIRROR, "r3", input_namespaces=["r#5"], label_set_id=R_SET, version=5)
    await ch.insert(domain.TABLE, [late])
    assert await lacking() == {mid}
    to = {OLD: "decision:moved"}

    stamps = decision_moves._Stamps.held(MIRROR, {mid: decision_moves._Stamp(stamp)}, {OLD: mid})

    async def carry() -> set[str]:
        return await decision_moves._carry_asks(
            ORG, {OLD: {mid}}, from_store=MIRROR, to_store=COLLECTION, renamed=to, stamps=stamps
        )

    assert await carry() == {OLD}
    assert moved.labels() == [(COLLECTION, ("r#5",), R_SET)]
    assert await lacking() == set()
    # Asked again after that carry, and asked while the next draws its stamp.
    await ch.insert(domain.TABLE, [{**copied, "version": 7}, _ask(MIRROR, "r5", version=9)])
    assert await lacking() == {mid}
    assert await carry() == {OLD}
    assert await lacking() == {mid}
    assert await carry() == {OLD}
    assert await lacking() == set()
    held = await ch.query_all(
        "SELECT requester, memory_key, version FROM loom.memory_change_requests FINAL"
        " WHERE namespace = {ns:String} ORDER BY requester",
        {"ns": COLLECTION},
    )
    assert [(r["requester"], r["version"]) for r in held] == [
        ("r1", 7),
        ("r2", 2),
        ("r3", 5),
        ("r5", 9),
    ]
    assert {r["memory_key"] for r in held if r["requester"] != "r2"} == {"decision:moved"}


async def test_a_change_the_store_a_decision_leaves_closed_is_carried_open(
    moved: Moved, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ask filed at the source since the move's stamp, after the purge deleted the
    source's head (under Postgres a carry that failed leaves the key so until the next
    call), and a reader of the source's open changes that found no head there and closed
    the change (`decision_row(..., "closed")`, at the ask's version and time) over a
    person's earlier decision. Fails when the check (`change_requests.not_held_in`) counts
    the `closed` row, which keeps the key from its purge once the ask is carried, or the
    carry (`decision_moves._carry_asks`) copies it, or the person's decision it replaced,
    to the store the decision moves to: there the change would read as decided at its last
    ask, and the ask, told recorded, would never show. It is carried alone, and the change
    waits there."""
    ch = moved.ch
    stamp, moved.stamps = STAMP, [6]
    decided = {
        **_ask(MIRROR, domain.DECISION),
        "state": "accepted",
        "decided_by": "user:p1",
        "decided_at": datetime(2026, 12, 1, 8, 0),
        "version": 4,
    }
    asked = _ask(MIRROR, "r1", version=5)
    mid = asked["memory_id"]
    await ch.insert(domain.TABLE, [decided])
    await ch.insert(domain.TABLE, [asked])
    (group,) = await change_store.open_page(ORG, MIRROR)
    assert (group.asked, group.last_version) == (1, 5)
    closed = change_store.decision_row(ORG, MIRROR, group, "closed")
    assert (closed["version"], closed["decided_at"]) == (5, asked["asked_at"])
    await ch.insert(domain.TABLE, [closed])
    assert await change_store.open_page(ORG, MIRROR) == []

    async def lacking() -> set[str]:
        return await change_store.not_held_in(ORG, MIRROR, COLLECTION, [mid], since={mid: stamp})

    assert await lacking() == {mid}
    carried = await decision_moves._carry_asks(
        ORG,
        {OLD: {mid}},
        from_store=MIRROR,
        to_store=COLLECTION,
        renamed={OLD: "decision:moved"},
        stamps=decision_moves._Stamps.held(MIRROR, {mid: decision_moves._Stamp(stamp)}, {OLD: mid}),
    )
    assert carried == {OLD}
    assert await lacking() == set()
    held = await ch.query_all(
        "SELECT requester, state, version FROM loom.memory_change_requests"
        " WHERE namespace = {ns:String}",
        {"ns": COLLECTION},
    )
    assert held == [{"requester": "r1", "state": "open", "version": 5}]
    (waiting,) = await change_store.open_page(ORG, COLLECTION, memory_id=mid)
    assert (waiting.asked, waiting.last_version, waiting.memory_key) == (1, 5, "decision:moved")

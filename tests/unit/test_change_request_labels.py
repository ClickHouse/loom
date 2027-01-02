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

import asyncio
import dataclasses
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.core import instances, label_scope, naming, request_work
from server.core.errors import (
    ChangeRequestLimitError,
    LabelTooWideError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.erasure.store import predicates, steps_labels, steps_memory
from server.erasure.store.census import _CENSUS
from server.identity.domain.read_scope import ReadFilters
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
# The label scope of a reader of the whole namespace, with nothing left out.
_EVERY_LABEL = label_scope.LabelScope((NS,), org=ORG)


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
    return ch


@dataclasses.dataclass
class _Shadow:
    """The label sets of the target's shadow: `stored`, the live ones, which a read by id
    finds (`live_sets_by_id`, each read's ids in `by_id`); `copy`, this process's copy of
    them (`shadow_sets`), which a write that stores a set drops, so the next read loads
    `stored`; `reads`, those whose entries the caller's labels read. `down` fails a read by
    id; `past_bound` leaves a scope that takes the set of what the asker read past a bound
    on its items (`items_past_bound`)."""

    stored: set[int]
    copy: set[int]
    reads: set[int]
    by_id: list[list[int]] = dataclasses.field(default_factory=list)
    down: bool = False
    past_bound: bool = False


def _cited() -> Mapping[str, tuple[namespace_labels.ShadowSet, ...]]:
    """The label sets a citation read by id, by shadow (`namespace_labels.citing`)."""
    return namespace_labels._cited_sets.get()


def _shadow(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stored: set[int],
    copy: set[int],
    reads: set[int],
    memo: bool = False,
) -> _Shadow:
    """The request's label scope over the shadow's sets as `_Shadow` holds them: those of
    this process's copy and those a citation read by id (`namespace_labels._with_cited`)
    that the caller reads. With `memo`, each request keeps the scopes it built
    (`namespace_labels.scope_memo`), as the server's loader does, so a read after a set was
    stored takes the scope built before unless it builds apart from the request."""
    sets = _Shadow(set(stored), set(copy), set(reads))
    record_entries = labels._record_entries

    async def recording(org: str, target: str, label: LabelSet, **kw: Any) -> None:
        await record_entries(org, target, label, **kw)
        if label.label_set_id and label.label_set_id not in sets.stored:
            sets.stored.add(label.label_set_id)
            sets.copy = set(sets.stored)

    def loaded(ids: set[int]) -> namespace_labels.ShadowSets:
        return namespace_labels.ShadowSets(
            tuple(namespace_labels.ShadowSet(i, ()) for i in sorted(ids))
        )

    async def shadow_sets(org: str, shadows: Any) -> dict[str, namespace_labels.ShadowSets]:
        return {s: loaded(sets.copy) for s in shadows}

    async def live_sets_by_id(org: str, shadow: str, ids: Any) -> Any:
        sets.by_id.append(sorted(ids))
        if sets.down:
            raise ConnectionError("replica down")
        return loaded(set(ids) & sets.stored).sets

    def build(targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        held = namespace_labels._with_cited({SHADOW: loaded(sets.copy)})[SHADOW].ids
        shadows = {SHADOW: tuple(i for i in sorted(held) if i in sets.reads)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(
            targets=targets,
            shadows=shadows,
            kept={SHADOW: KEPT_SETS},
            items_past_bound=sets.past_bound and ASKED_SET in held,
        )

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        if not memo:
            return build(targets)
        auth = auth_context.current_auth()
        bound = namespace_labels.scope_memo.get()
        if bound is None or bound[0] is not auth:
            bound = (auth, {})
            namespace_labels.scope_memo.set(bound)
        # Keyed as the server's memo keys a scope, and by the sets a citation read by id.
        cited = {s: tuple(c.label_set_id for c in v) for s, v in _cited().items()}
        key = (namespace_labels.scope_key(org, targets), tuple(sorted(cited.items())))
        if key not in bound[1]:
            bound[1][key] = build(targets)
        return bound[1][key]

    monkeypatch.setattr(labels, "_record_entries", recording)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "live_sets_by_id", live_sets_by_id)
    monkeypatch.setattr(label_scope, "_loader", loader)
    return sets


def _scope(monkeypatch: pytest.MonkeyPatch, *, reads_asked: bool) -> None:
    """The request's label scope: the label sets of the harness (`SETS`), and with
    `reads_asked` the set of what the asker read too, each stored and in this process's
    copy."""
    every = {*SETS, ASKED_SET}
    _shadow(monkeypatch, stored=every, copy=every, reads=every if reads_asked else set(SETS))


async def _pinned(store: MemoryStore, *, key: str = OLD, user_id: str = "-") -> str:
    """A pinned memory at `key` under `user_id`, stored in the target with no label; its
    id."""
    memory_id = await _set(HELD, key=key, label=None, user_id=user_id)
    store.versions[-1]["pinned"] = 1
    return memory_id


async def _asks(
    table: KeptCH,
    store: MemoryStore,
    memory_id: str,
    *,
    key: str = OLD,
    n: int,
    prefix: str,
    at: int = 0,
    labelled: bool = False,
    change: str = "",
) -> list[str]:
    """`n` open changes of the memory at `key`, one ask of `REWRITTEN` each, asked `at`
    seconds and on past a fixed moment, one a second; with `labelled`, each asker read a
    row of `ASKED_SET`; with `change`, `n` asks of that one change, each by a session of its
    own. Their fingerprints, the oldest first."""
    (head,) = _live(store, key).values()
    await table.execute(
        """
        INSERT INTO loom.memory_change_requests (org, namespace, memory_id, fingerprint,
          requester, memory_key, agent, user_id, session_id, action, suggested_value, reason,
          base_version, base_sha256, asked_by, asked_agent, asked_session, asked_at, state,
          decided_by, decided_at, version, input_namespaces, label_set_id, reach_removed,
          label_recorded)
        SELECT {org:String}, {ns:String}, {mid:UUID},
          if({change:String} != '', {change:String},
            lower(hex(SHA256(concat({prefix:String}, toString(number)))))),
          concat({prefix:String}, toString(number)), {key:String}, 'a', {user:String}, '-',
          'text', {value:String}, '', {version:UInt64}, '', 'process:sa:helper', 'bot', '',
          toDateTime64('2026-12-01 09:00:00', 3) + toIntervalSecond({at:UInt32} + number),
          'open', '', NULL, 1, if({labelled:Bool}, [{read:String}], []),
          if({labelled:Bool}, {set:UInt64}, 0), [], 1
        FROM numbers({n:UInt32})
        """,
        {"org": ORG, "ns": NS, "mid": memory_id, "key": key, "user": head["user_id"],
         "value": json.dumps(REWRITTEN), "version": int(head["version"]), "prefix": prefix,
         "at": at, "labelled": labelled, "read": READ_S, "set": ASKED_SET, "n": n,
         "change": change},
    )  # fmt: skip
    if change:
        return [change] * n
    return [hashlib.sha256(f"{prefix}{i}".encode()).hexdigest() for i in range(n)]


def _bot_reads(monkeypatch: pytest.MonkeyPatch, *entries: str) -> None:
    """The asking bot's call over MCP, whose runs read rows whose labels name `entries`."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, *entries)
    monkeypatch.setattr(invocation, "call_transport", lambda: "mcp")


async def _suggest(memory_id: str, value: str = REWRITTEN, **sent: Any) -> Any:
    return await app.suggest(
        SuggestChangeInput(
            org=ORG, namespace=NS, memory_id=memory_id, action="text", value=value, **sent
        )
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


async def test_an_ask_of_what_its_asker_no_longer_reads_is_refused(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an agent files a change with the label of what its run read after its
    labels stopped reading it, as after a grant removed since the read: its own list would
    not show the change and its limit would not count it, so it could file any number. The
    ask is refused, 422 `label_too_wide` with cause `unheld`, naming nothing, and nothing is
    stored; once its labels read the set again, the same ask is filed."""
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    _scope(monkeypatch, reads_asked=False)
    with pytest.raises(LabelTooWideError) as refused:
        await _suggest(memory_id)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"], detail["cause"]) == (
        422,
        "label_too_wide",
        "unheld",
    )
    assert (detail["limit"], detail["namespaces"]) == (0, [])
    assert await _rows(table, "requester") == []
    _scope(monkeypatch, reads_asked=True)
    assert (await _suggest(memory_id)).recorded
    assert len(await _rows(table, "requester")) == 1


async def _asked_alone(memory_id: str) -> Any:
    """`_suggest` as a request of its own, whose label scopes it builds for itself."""

    async def request() -> Any:
        namespace_labels.scope_memo.set(None)
        return await _suggest(memory_id)

    return await asyncio.create_task(request())


async def test_an_ask_whose_label_set_the_request_stored_is_filed(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an ask is judged by the label scope its request built before it stored
    the set of what its asker read (`_asker_label`): that scope lacks the set, so the first
    ask of every new set would be refused `unheld` though its asker reads the set. The
    write that stores the set drops this process's copy, so the scope built apart for the
    check reads it, with no read by id."""
    sets = _shadow(
        monkeypatch, stored=set(SETS), copy=set(SETS), reads={*SETS, ASKED_SET}, memo=True
    )
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    assert (await _asked_alone(memory_id)).recorded
    assert ASKED_SET in sets.stored and sets.by_id == []
    assert [r["label_set_id"] for r in await _rows(table, "label_set_id")] == [ASKED_SET]


async def test_an_ask_whose_label_set_another_replica_stored_is_read_by_its_id(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an ask whose label set another replica stored since this process loaded
    its copy of the shadow's sets is refused `unheld`: the set was live, so this process's
    write of it stored nothing and dropped no copy. The check reads the set by its id and
    judges it as a loaded one."""
    sets = _shadow(
        monkeypatch, stored={*SETS, ASKED_SET}, copy=set(SETS), reads={*SETS, ASKED_SET}, memo=True
    )
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    assert (await _asked_alone(memory_id)).recorded
    assert sets.copy == set(SETS) and sets.by_id == [[ASKED_SET]]
    assert len(await _rows(table, "requester")) == 1


@pytest.mark.parametrize("left_out", ["unread", "past_bound"])
async def test_an_ask_whose_label_state_the_check_could_not_judge_is_refused_as_unavailable(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch, left_out: str
) -> None:
    """Fails when an ask whose label set the check could not judge is filed, or refused
    `unheld`, which tells its asker that its labels lost what its run read: the read of the
    set by its id failed (`unread`), or the set was left out past a bound on its items
    (`past_bound`). Both answer 503 `label_state_unavailable` with nothing stored; once the
    set is read, the same ask is filed. Fails too when the answer's retry hint is not the
    label check's (`namespace_labels.judged_at`): a read again may clear an unread set, so
    it asks for a resend after 5 s, and past the bound the same ask is refused again, so it
    carries no wait and is classed `configuration`, which no SDK resends."""
    sets = _shadow(
        monkeypatch, stored={*SETS, ASKED_SET}, copy=set(SETS), reads={*SETS, ASKED_SET}, memo=True
    )
    sets.down, sets.past_bound = left_out == "unread", left_out == "past_bound"
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch, READ_S)
    refusal = (
        namespace_labels.LabelSetsPastBound
        if left_out == "past_bound"
        else namespace_labels.LabelStateUnavailable
    )
    with pytest.raises(refusal) as refused:
        await _asked_alone(memory_id)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"]) == (503, "label_state_unavailable")
    assert "nothing was filed" in detail["message"]
    hint = (detail.get("retry_after_s"), detail.get("retryable"), detail.get("category"))
    assert hint == ((None, False, "configuration") if left_out == "past_bound" else (5, True, None))
    assert await _rows(table, "requester") == []
    sets.down = sets.past_bound = False
    assert (await _asked_alone(memory_id)).recorded


async def test_the_limit_counts_no_change_its_caller_is_not_shown(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels do not read what the askers of `MAX_OPEN` open
    changes read is refused at the limit: its list shows none of them, so the refusal would
    tell it that changes it cannot list wait. A caller who reads them is refused."""
    memory_id = await _pinned(store)
    await _asks(table, store, memory_id, n=domain.MAX_OPEN, prefix="r", labelled=True)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    assert (listed.cards, listed.total) == ([], 0)
    assert (await _suggest(memory_id, "Deploys freeze on Thursday.")).recorded
    _scope(monkeypatch, reads_asked=True)
    with pytest.raises(ChangeRequestLimitError):
        await _suggest(memory_id, "Deploys freeze on Monday.")


@pytest.mark.parametrize(("listed_max", "cards"), [(2, 2), (1, 1)], ids=["all", "first"])
async def test_the_changes_a_caller_is_shown_below_newer_hidden_ones_are_all_read(
    store: MemoryStore,
    table: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    listed_max: int,
    cards: int,
) -> None:
    """Fails when the open changes are read up to a number of the newest and no further:
    the 6 changes newer than any the caller is shown fill two reads of 3, so the count
    would find none of its 6, file a 7th over the limit, list no card and answer a decision
    on its oldest change as for one closed. Each read below the last one's last change
    finds them: the limit refuses, the list holds every shown change of each card it
    lists, both memories' or, past `LISTED_MAX`, the first's and `truncated`, and the
    decision records."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 3)
    monkeypatch.setattr(app, "MAX_OPEN", 6)
    monkeypatch.setattr(app, "LISTED_MAX", listed_max)
    first = await _pinned(store)
    second = await _pinned(store, key="builds")
    oldest, *_ = await _asks(table, store, first, n=3, prefix="older", at=1)
    await _asks(table, store, second, key="builds", n=1, prefix="second", at=4)
    await _asks(table, store, first, n=2, prefix="newer", at=5)
    await _asks(table, store, first, n=6, prefix="hidden", at=10, labelled=True)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    with pytest.raises(ChangeRequestLimitError):
        await _suggest(first, "Deploys freeze on Thursday.")
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    held = [(c.memory_id, len(c.suggestions) + c.more_suggestions) for c in listed.cards]
    assert held == [(first, 5), (second, 1)][:cards]
    assert (listed.total, listed.truncated) == (cards, cards < 2)
    count, capped, entries = await app.waiting_for_worklist(ORG, NS, 10, None)  # type: ignore[arg-type]
    assert (count, capped, [e.ref for e in entries]) == (cards, cards < 2, [first, second][:cards])
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    decision = _decision(first, _version(store), "reject").model_copy(
        update={"fingerprint": oldest}
    )
    said = await app.decide(decision)
    assert (said.decided, said.state) == (True, "rejected")


async def test_a_change_the_caller_is_not_shown_takes_no_place_in_a_read_of_the_open_ones(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change with an ask the caller is not served takes a place in a read of
    the open changes: six of them, newer than the two it is shown, would fill two reads of
    3, so the reads the list and the limit make, and what they answer, would turn on
    changes neither answers anything of. The read judges the asks' labels in its
    statements, so both make as many reads with those changes as without them."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 3)
    memory_id = await _pinned(store)
    await _asks(table, store, memory_id, n=2, prefix="shown", at=1)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    windows: list[int] = []
    open_changes = change_store.open_changes

    async def counted(*args: Any, **kwargs: Any) -> change_store.Window:
        found = await open_changes(*args, **kwargs)
        windows.append(len(found.changes))
        return found

    monkeypatch.setattr(change_store, "open_changes", counted)

    async def read() -> tuple[int, int, list[int]]:
        windows.clear()
        listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
        return listed.total, await app._shown_total(ORG, NS), list(windows)

    alone = await read()
    await _asks(table, store, memory_id, n=6, prefix="hidden", at=10, labelled=True)
    assert await read() == alone == (1, 2, [2, 2])


async def test_a_read_cut_into_slices_answers_as_one_read_whatever_rows_it_hides(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what a read of the open changes answers turns on how it cuts the
    namespace's rows into slices, which follow the rows its caller is not shown too: four
    memories' changes, two each the caller is shown, asked at the same moments, are read
    in one slice and in slices of 3 rows, then beside 6 hidden changes of each memory,
    newer than the rest, which cut the rows into more slices. Every list page, its cursor,
    the count the limit reads and the worklist's entries stay the same."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 3)
    keys = [f"rule-{i}" for i in range(4)]
    memories = {key: await _pinned(store, key=key) for key in keys}
    for key, memory_id in memories.items():
        await _asks(table, store, memory_id, key=key, n=2, prefix=f"{key}-shown-", at=1)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    slices: list[int] = []
    cut = change_store._slices

    def counted(memory: str, cuts: Sequence[Any]) -> Iterator[tuple[str, dict[str, Any]]]:
        slices.append(len(cuts) + 1)
        return cut(memory, cuts)

    monkeypatch.setattr(change_store, "_slices", counted)

    async def read(rows: int) -> tuple[list[dict[str, Any]], int, list[Any]]:
        monkeypatch.setattr(change_store, "OPEN_READ_SLICE", rows)
        slices.clear()
        pages, cursor = [], ""
        while True:
            asked = ChangeRequestsInput(org=ORG, namespace=NS, limit=1, cursor=cursor)
            page = await app.list_cards(asked)
            pages.append(page.model_dump())
            if not (cursor := page.next_cursor):
                break
        _, _, entries = await app.waiting_for_worklist(ORG, NS, 10, None)  # type: ignore[arg-type]
        return pages, await app._shown_total(ORG, NS), entries

    whole = await read(1_000)
    assert (len(whole[0]), whole[1], max(slices)) == (4, 8, 1)
    assert await read(3) == whole
    alone = max(slices)
    for key, memory_id in memories.items():
        await _asks(
            table, store, memory_id, key=key, n=6, prefix=f"{key}-hidden-", at=10, labelled=True
        )
    assert await read(3) == whole
    assert max(slices) > alone > 1


async def test_each_row_of_a_change_is_read_at_its_newest_version(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of the open changes judges or shows a row at a version older than
    its newest, as FINAL never does: a session that asks again after a decision closed the
    change replaces its own ask, so the change waits again, asked at its new time with its
    new reason. Both versions of the ask sit in one part, as before a merge joins them."""
    memory_id = await _pinned(store)
    ask = _asked_by_an_older_build(memory_id, _version(store))
    closed = {**ask, "requester": "", "suggested_value": "", "asked_by": "", "asked_agent": "",
              "state": "closed", "decided_by": "process:sa:helper",
              "decided_at": datetime(2026, 12, 1, 9, 30)}  # fmt: skip
    again = {**ask, "reason": "asked again", "asked_at": datetime(2026, 12, 1, 10), "version": 2}
    columns = ", ".join(ask)
    rows = "\n".join(json.dumps(r, default=str) for r in (ask, closed, again))
    await table.execute(
        f"INSERT INTO loom.memory_change_requests ({columns}) SETTINGS optimize_on_insert = 0"
        f" SELECT {columns} FROM format(JSONEachRow, $${rows}$$)"
    )
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    (card,) = listed.cards
    (shown,) = card.suggestions
    assert (shown.reason, shown.asked_at.replace(tzinfo=None), shown.asked) == (
        "asked again",
        datetime(2026, 12, 1, 10),
        1,
    )
    assert await app._shown_total(ORG, NS) == 1
    stored = (
        "SELECT version FROM loom.memory_change_requests WHERE requester != '' ORDER BY version"
    )
    assert [r["version"] for r in await table.query_all(stored)] == [1, 2]


async def test_the_changes_of_one_memory_are_judged_in_ranges_and_read_in_batches(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of the open changes cuts the rows by memory alone, so one memory's
    changes fall in one range however many they are, or reads the changes it keeps whole
    in one statement however many rows they hold: that statement would hold whatever the
    memory's asks hold. One memory's 4 changes of 2 asks, beside 4 hidden ones, are judged
    in ranges of 3 rows and read whole 2 rows a statement, and every list page, its
    cursor, the count the limit reads and the worklist's entries are those of one range
    and one statement."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 3)
    memory_id = await _pinned(store)
    changes = [hashlib.sha256(f"change-{i}".encode()).hexdigest() for i in range(4)]
    for i, change in enumerate(changes):
        await _asks(table, store, memory_id, n=2, prefix=f"c{i}-", at=2 * i, change=change)
    await _asks(table, store, memory_id, n=4, prefix="hidden-", at=10, labelled=True)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    statements: dict[str, int] = {}
    cut, batched = change_store._slices, change_store._batched

    def ranges(memory: str, cuts: Sequence[Any]) -> Iterator[tuple[str, dict[str, Any]]]:
        statements["ranges"] = max(statements.get("ranges", 0), len(cuts) + 1)
        return cut(memory, cuts)

    def batches(kept: Sequence[tuple[Any, ...]]) -> Iterator[list[tuple[str, str]]]:
        made = list(batched(kept))
        statements["batches"] = max(statements.get("batches", 0), len(made))
        return iter(made)

    monkeypatch.setattr(change_store, "_slices", ranges)
    monkeypatch.setattr(change_store, "_batched", batches)

    async def read(rows: int, batch: int) -> tuple[list[dict[str, Any]], int, list[Any]]:
        monkeypatch.setattr(change_store, "OPEN_READ_SLICE", rows)
        monkeypatch.setattr(change_store, "OPEN_READ_BATCH", batch)
        statements.clear()
        pages, cursor = [], ""
        while True:
            asked = ChangeRequestsInput(org=ORG, namespace=NS, limit=1, cursor=cursor)
            page = await app.list_cards(asked)
            pages.append(page.model_dump())
            if not (cursor := page.next_cursor):
                break
        _, _, entries = await app.waiting_for_worklist(ORG, NS, 10, None)  # type: ignore[arg-type]
        return pages, await app._shown_total(ORG, NS), entries

    whole = await read(1_000, 1_000)
    (card,) = whole[0][0]["cards"]
    assert [s["fingerprint"] for s in card["suggestions"]] == changes[::-1]
    assert [s["asked"] for s in card["suggestions"]] == [2] * 4
    assert (whole[1], statements) == (4, {"ranges": 1, "batches": 1})
    assert await read(3, 2) == whole
    assert statements["ranges"] > 2 and statements["batches"] > 1


@pytest.mark.parametrize("meanwhile", ["asked", "erased"])
async def test_a_change_asked_or_erased_while_a_read_judges_it_is_listed_once_or_not_at_all(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """Fails when the next read of the open changes goes below the last one the read
    before found whole, or when a change found whole with no ask is listed: between the
    statement that judged a read of two and the one that reads them whole, the last of
    them is asked again, so a read below it as found would take the changes above it
    again, or its only ask is erased, which leaves the decision it was asked after, so the
    list would name a change of no action. The next read goes below the place the judging
    statement gave it, and a change with no ask left is not read: the list holds each
    change once, and none erased."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 2)
    memory_id = await _pinned(store)
    changes = await _asks(table, store, memory_id, n=4, prefix="c", at=1)
    closed = {**_asked_by_an_older_build(memory_id, _version(store)), "fingerprint": changes[2],
              "requester": "", "state": "closed", "decided_at": datetime(2026, 12, 1, 9)}  # fmt: skip
    await table.insert("loom.memory_change_requests", [closed])
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    read, armed = table.query_all, [meanwhile]

    async def judged_then_read(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if armed and "WITH argMaxIf" in sql:
            if armed.pop() == "asked":
                await _asks(table, store, memory_id, n=1, prefix="late", at=60, change=changes[2])
            else:
                await table.execute(
                    "DELETE FROM loom.memory_change_requests"
                    " WHERE fingerprint = {fp:String} AND requester != ''",
                    {"fp": changes[2]},
                )
        return await read(sql, params, **kw)

    monkeypatch.setattr(table, "query_all", judged_then_read)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    (card,) = listed.cards
    shown = [s.fingerprint for s in card.suggestions]
    if meanwhile == "asked":
        assert shown == [changes[2], changes[3], changes[1], changes[0]]
    else:
        assert shown == [changes[3], changes[1], changes[0]]


async def test_a_list_past_its_cap_reads_the_older_changes_below_where_it_judged_the_last(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list that stops past `LISTED_MAX` reads the older changes of the memory
    it lists below the last change of its stop as found whole: that change is asked again
    between the statement that judged it and the one that reads it whole, so a read below
    it as found would take the listed memory's newer change of the same read again. The
    read goes below the place the judging statement gave it, and the card holds each
    change once."""
    monkeypatch.setattr(change_store, "OPEN_READ_MAX", 3)
    monkeypatch.setattr(app, "LISTED_MAX", 1)
    first = await _pinned(store)
    second = await _pinned(store, key="builds")
    older = await _asks(table, store, first, n=2, prefix="older", at=1)
    (stop,) = await _asks(table, store, first, n=1, prefix="stop", at=4)
    await _asks(table, store, second, key="builds", n=1, prefix="second", at=5)
    (newest,) = await _asks(table, store, first, n=1, prefix="newest", at=6)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    read, armed = table.query_all, [True]

    async def judged_then_read(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if armed and "WITH argMaxIf" in sql:
            armed.pop()
            await _asks(table, store, first, n=1, prefix="late", at=60, change=stop)
        return await read(sql, params, **kw)

    monkeypatch.setattr(table, "query_all", judged_then_read)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    (card,) = listed.cards
    assert (card.memory_id, listed.truncated) == (first, True)
    assert [s.fingerprint for s in card.suggestions] == [stop, newest, older[1], older[0]]


async def test_the_asks_of_a_change_add_no_row_past_the_sessions_that_ask_it(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change stores a row a call, with no bound on the rows every read of it
    groups: a principal's asks that name no session or run would each add one, as would a
    new session each call. A principal's asks that name neither are one asker, whose row
    the next replaces; past `MAX_ASKS` asks of the change in the caller's read scope a new
    session's ask is filed as that one, with the session it came from for its erasure, and
    a session that asked already keeps its own row. The answer counts the askers of the
    rows it is served."""
    monkeypatch.setattr(app, "MAX_ASKS", 3)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    alone = [await _suggest(memory_id) for _ in range(2)]
    assert [(a.recorded, a.asked, a.agents) for a in alone] == [(True, 1, 1)] * 2
    assert (await _suggest(memory_id, session_id="s-1")).asked == 2
    await _asks(table, store, memory_id, n=1, prefix="other", change=ASKED_FP)
    past = [await _suggest(memory_id, session_id=s) for s in ("s-2", "s-3", "s-1")]
    assert [a.asked for a in past] == [3, 3, 3]
    rows = await _rows(table, "requester", "asked_session")
    principal = domain.requester(app.writer_actor())
    assert [(r["requester"] == principal, r["asked_session"]) for r in rows] == [
        (False, ""),
        (True, "s-3"),
        (False, "s-1"),
    ]


async def test_an_ask_past_the_bound_answers_a_caller_as_one_below_it(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what an ask answers turns on asks of the change its caller is not
    served: 3 asks it is not served put the change past `MAX_ASKS`, so its ask is filed as
    its principal's, and it still answers as the change's one asker, as below them."""
    monkeypatch.setattr(app, "MAX_ASKS", 3)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    await _asks(table, store, memory_id, n=1, prefix="h", change=ASKED_FP, labelled=True)
    below = await _suggest(memory_id, session_id="s-1")
    await _asks(table, store, memory_id, n=2, prefix="i", at=5, change=ASKED_FP, labelled=True)
    past = [await _suggest(memory_id, session_id=s) for s in ("s-2", "s-3")]
    answered = {(a.recorded, a.asked, a.agents, a.rejected_on) for a in (below, *past)}
    assert answered == {(True, 1, 1, None)}
    principal = domain.requester(app.writer_actor())
    rows = await _rows(table, "requester", "asked_session")
    assert [r["asked_session"] for r in rows if r["requester"] == principal] == ["s-3"]
    assert len(rows) == 5


async def test_a_session_that_asked_below_the_bound_keeps_its_row_past_it(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a session that asked below `MAX_ASKS` and asks again past it, where its
    caller is not served every ask of the change, is filed as its principal's ask: its own
    row would keep its first ask, and a reader served every ask would count the session
    twice. Its second ask replaces its own row, as below the bound, and the change holds
    no row of the principal."""
    monkeypatch.setattr(app, "MAX_ASKS", 3)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    first = await _suggest(memory_id, session_id="s-1", reason="first")
    await _asks(table, store, memory_id, n=3, prefix="h", at=5, change=ASKED_FP, labelled=True)
    again = await _suggest(memory_id, session_id="s-1", reason="again")
    assert {(a.recorded, a.asked, a.agents) for a in (first, again)} == {(True, 1, 1)}
    own = domain.requester(app.writer_actor(), "s-1")
    rows = await _rows(table, "requester", "asked_session", "reason")
    mine = [(r["asked_session"], r["reason"]) for r in rows if r["requester"] == own]
    assert mine == [("s-1", "again")]
    assert domain.requester(app.writer_actor()) not in {r["requester"] for r in rows}
    assert len(rows) == 4


async def test_an_erasure_of_a_session_takes_its_ask_filed_in_its_principals_row(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an erasure of a session leaves its ask past `MAX_ASKS`, which is filed in
    its principal's row over that principal's ask that named no session: the row keeps the
    session in `asked_session`, which the step matches in every version of the row. No
    version holds the session after it, and the other session's row stays."""
    monkeypatch.setattr(app, "MAX_ASKS", 2)
    memory_id = await _pinned(store)
    _bot_reads(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    for session in ("", "s-1", "s-2"):
        assert (await _suggest(memory_id, session_id=session)).recorded
    principal = domain.requester(app.writer_actor())
    rows = await _rows(table, "requester", "asked_session")
    assert {(r["requester"] == principal, r["asked_session"]) for r in rows} == {
        (True, "s-2"),
        (False, "s-1"),
    }
    assert await steps_memory.delete_change_requests_by_session(ORG, NS, "s-2", ch=table) >= 1
    every = await table.query_all(
        "SELECT asked_session FROM loom.memory_change_requests WHERE requester != ''"
    )
    assert "s-2" not in {r["asked_session"] for r in every}
    left = {r["asked_session"] for r in await _rows(table, "asked_session")}
    assert "s-1" in left and left <= {"", "s-1"}


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "unlabelled"])
async def test_a_person_kept_to_a_user_is_judged_by_every_ask_of_the_change_they_decide(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """Fails when a person kept to their own user is shown, counted or decides a change by
    its asks under their user alone, or is shown the text of an ask under another: a
    restore keeps a memory's id under another user's key, so its change can hold an ask
    under each. A change one of whose asks another user's asker filed from what the person
    does not read is neither listed nor counted, and a decision on it answers as for no
    change, with no row written. One whose every ask they are served is listed with the
    text asked under their user, counted by their asks alone, and decided."""
    memory_id = await _pinned(store, user_id="u1")
    version = _version(store)
    ask = {**_asked_by_an_older_build(memory_id, version), "label_recorded": 1}
    other = {"input_namespaces": [READ_S], "label_set_id": ASKED_SET} if labelled else {}
    await table.insert(
        "loom.memory_change_requests",
        [
            {**ask, "user_id": "u1", "reason": "under u1"},
            {**ask, "requester": "r-copy", "user_id": "u2", "reason": "under u2",
             "asked_at": datetime(2026, 12, 1, 9, 5), **other},
        ],
    )  # fmt: skip
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    read = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(app, "request_scope", lambda: read)
    listed = await app.list_cards(ChangeRequestsInput(org=ORG, namespace=NS))
    assert await app._shown_total(ORG, NS) == listed.total == (0 if labelled else 1)
    if labelled:
        assert listed.cards == []
        for decision in ("reject", "accept"):
            said = await app.decide(_decision(memory_id, version, decision))
            assert (said.decided, said.state) == (False, "")
        assert (
            await table.query_all("SELECT 1 FROM loom.memory_change_requests WHERE requester = ''")
            == []
        )
    else:
        (card,) = listed.cards
        (shown,) = card.suggestions
        assert (shown.value, shown.reason, shown.asked) == (REWRITTEN, "under u1", 1)
        said = await app.decide(_decision(memory_id, version, "reject"))
        assert (said.decided, said.state) == (True, "rejected")
    assert len(await _rows(table, "requester")) == 2


@pytest.mark.parametrize(
    "state", ["", "accepted", "rejected"], ids=["open", "accepted", "rejected"]
)
async def test_a_change_asked_under_another_copy_alone_answers_as_one_nobody_asked_for(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when what a caller kept to one user is told of a change turns on asks under
    another copy of the memory, which its read scope does not keep: a decision on a change
    asked only under another user's copy would answer `closed` or the state a decision
    left, where one on a change nobody asked for answers `decided: false` with no state,
    and a request for it would count that user's askers or answer that a person rejected
    it. Both answer as for a change nobody asked for. Fails too when the decision under
    that copy is told once the caller has asked too, which the caller's asks do not date
    before: a second request, the offer of a later refused write or a decision would say
    that a person rejected it (`rejected_on`, `rejected`) or closed it. A change rejected
    there stays rejected, so the caller's request is filed and nothing waits; one opened
    again by the caller's ask waits, and the caller's decision decides it."""
    memory_id = await _pinned(store, user_id="u1")
    version = _version(store)
    ask = {**_asked_by_an_older_build(memory_id, version), "label_recorded": 1,
           "user_id": "u2", "asked_agent": "other-bot"}  # fmt: skip
    decided = {"requester": "", "state": state, "decided_by": "human:p", "version": 2,
               "decided_at": datetime(2026, 12, 1, 9, 30)}  # fmt: skip
    await table.insert("loom.memory_change_requests", [ask, *([{**ask, **decided}] * bool(state))])
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    read = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(app, "request_scope", lambda: read)
    asked = _decision(memory_id, version, "reject")
    nobody = asked.model_copy(update={"fingerprint": domain.fingerprint("text", "Never asked.")})
    answers = [await app.decide(d) for d in (asked, nobody)]
    assert [(a.decided, a.state) for a in answers] == [(False, "")] * 2
    _bot_reads(monkeypatch)
    said = await _suggest(memory_id)
    assert (said.recorded, said.rejected_on, said.asked, said.agents) == (True, None, 1, 1)
    again = await _suggest(memory_id)
    assert (again.recorded, again.rejected_on, again.asked) == (True, None, 1)

    async def unblocked(**_: Any) -> None:
        return None

    async def at_build(_migration: int) -> bool:
        return True

    monkeypatch.setattr(app.blacklist_guard, "find_match", unblocked)
    monkeypatch.setattr(app, "fleet_at_cached", at_build)
    _, offered = await app.offer(RefusedChange(ORG, NS, memory_id, OLD, version, "text", REWRITTEN))
    assert list(offered) == ["next"]
    _accepting(monkeypatch)
    decided = await app.decide(asked)
    waits = state != "rejected"
    assert (decided.decided, decided.state) == (waits, "rejected" if waits else "")


async def test_a_decision_filed_under_the_callers_copy_is_told_with_no_ask_left(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller kept to one user is not told of a decision filed under its own
    copy of the memory once no ask of the change is left, as after an erasure of the
    asker's session: a request for the change a person rejected would be filed and never
    listed, and a decision on it would answer as for no change. Both answer the
    rejection."""
    memory_id = await _pinned(store, user_id="u1")
    version = _version(store)
    decided_at = datetime(2026, 12, 1, 9, 30)
    await table.insert(
        "loom.memory_change_requests",
        [{**_asked_by_an_older_build(memory_id, version), "requester": "", "user_id": "u1",
          "state": "rejected", "decided_by": "human:p", "decided_at": decided_at,
          "version": 2}],
    )  # fmt: skip
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    read = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(app, "request_scope", lambda: read)
    said = await app.decide(_decision(memory_id, version, "reject"))
    assert (said.decided, said.state) == (False, "rejected")
    _bot_reads(monkeypatch)
    asked = await _suggest(memory_id)
    assert (asked.recorded, asked.rejected_on) == (False, decided_at.date())


async def test_a_decision_filed_under_a_later_askers_copy_is_told_to_an_earlier_asker(
    store: MemoryStore, table: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller kept to one user is told of a decision only where it is filed
    under its own copy of the memory: a person who rejects a change decides it for every
    asker, and files it under the copy of its last ask, here another user's. The caller
    asked before that decision, so a request for the change answers the rejection, and a
    decision answers it as rejected."""
    memory_id = await _pinned(store, user_id="u1")
    version = _version(store)
    ask = {**_asked_by_an_older_build(memory_id, version), "label_recorded": 1}
    decided_at = datetime(2026, 12, 1, 9, 30)
    await table.insert(
        "loom.memory_change_requests",
        [
            {**ask, "requester": "r-u1", "user_id": "u1"},
            {**ask, "requester": "r-u2", "user_id": "u2", "asked_at": datetime(2026, 12, 1, 9, 5)},
            {**ask, "requester": "", "user_id": "u2", "asked_at": datetime(2026, 12, 1, 9, 5),
             "state": "rejected", "decided_by": "human:p", "decided_at": decided_at,
             "version": 2},
        ],
    )  # fmt: skip
    _accepting(monkeypatch)
    _scope(monkeypatch, reads_asked=False)
    memory_claims(monkeypatch)
    read = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(app, "request_scope", lambda: read)
    said = await app.decide(_decision(memory_id, version, "reject"))
    assert (said.decided, said.state) == (False, "rejected")
    _bot_reads(monkeypatch)
    asked = await _suggest(memory_id)
    assert (asked.recorded, asked.rejected_on) == (False, decided_at.date())


@pytest.mark.parametrize(
    ("read", "shown"),
    [
        (
            ReadFilters(scope="namespace", user_id=None, session_id="s2"),
            ["m-u1-s1", "m-u1-s2", "m-u2-s1"],
        ),
        (ReadFilters(scope="own_user", user_id="u1", session_id=None), ["m-u1-s1", "m-u1-s2"]),
        (ReadFilters(scope="own_session", user_id="u1", session_id="s2"), ["m-u1-s2"]),
    ],
    ids=["namespace", "own_user", "own_session"],
)
async def test_the_open_read_holds_the_changes_of_the_callers_read_scope(
    table: KeptCH, read: ReadFilters, shown: list[str]
) -> None:
    """Fails when the open changes of a caller bound to one user or session hold a change
    asked of another's memory, which it would read and drop, when a caller of the whole
    namespace is kept to the session its body names, or when a rejected change is open: one
    rejected under its own identity, or under the identity of another copy of its memory,
    which the decision row carries."""
    ids = {name: str(uuid.uuid5(uuid.NAMESPACE_URL, name)) for name in
           ("m-u1-s1", "m-u1-s2", "m-u2-s1", "m-decided", "m-copy")}  # fmt: skip
    decided_as = {"m-decided": ("u1", "s2"), "m-copy": ("u2", "s1")}
    rows = []
    for name, mid in ids.items():
        _, user, session = name.split("-") if name not in decided_as else ("m", "u1", "s2")
        ask = {**_asked_by_an_older_build(mid, 1), "user_id": user, "session_id": session}
        rows.append(ask)
        if name in decided_as:
            user, session = decided_as[name]
            rows.append({**ask, "requester": "", "state": "rejected", "user_id": user,
                         "session_id": session, "decided_at": datetime(2026, 12, 2, 9, 0),
                         "decided_by": "human:p"})  # fmt: skip
    await table.insert("loom.memory_change_requests", rows)
    found = await change_store.open_changes(ORG, NS, label=_EVERY_LABEL, read=read)
    names = {mid: name for name, mid in ids.items()}
    assert sorted(names[g.memory_id] for g in found.changes) == shown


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
    _bot_reads(monkeypatch)
    with request_work.bind(request_work.RequestWork()):
        assert (await _suggest(asked)).recorded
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


async def _waiting(namespace: str, memory_id: str = "") -> list[domain.Group]:
    """The open changes of `namespace`, of `memory_id` alone when it is given."""
    label = label_scope.LabelScope((namespace,), org=ORG)
    ids = (memory_id,) if memory_id else ()
    return (await change_store.open_changes(ORG, namespace, label=label, memory_ids=ids)).changes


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
    (group,) = await _waiting(MIRROR)
    assert (group.asked, group.last_version) == (1, 5)
    closed = change_store.decision_row(ORG, MIRROR, group, "closed")
    assert (closed["version"], closed["decided_at"]) == (5, asked["asked_at"])
    await ch.insert(domain.TABLE, [closed])
    assert await _waiting(MIRROR) == []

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
    (waiting,) = await _waiting(COLLECTION, mid)
    assert (waiting.asked, waiting.last_version, waiting.memory_key) == (1, 5, "decision:moved")


async def test_a_session_folded_into_its_principals_row_since_the_stamp_is_carried(
    moved: Moved,
) -> None:
    """A principal's row past `MAX_ASKS`, which the move copied, takes a new session's ask
    at the source after the stamp, at the key the target holds already. Fails when the
    purge's check (`change_requests.not_held_in`) misses it there, or when the carry
    (`decision_moves._carry_asks`) drops the session the ask came from (`asked_session`),
    which a session's erasure in the target matches; the copy's own version of the row, of
    the earlier session, is left there. A redaction of the key at the source deletes the
    row under the memory's own identity, whoever it is filed under."""
    ch = moved.ch
    moved.stamps = [6]
    principal = domain.requester("process:sa:helper")
    copied = {**_ask(MIRROR, principal), "asked_session": "s-1"}
    mid = copied["memory_id"]
    folded = {**copied, "asked_session": "s-2", "reason": "again", "version": 5}
    await ch.insert(domain.TABLE, [copied, {**copied, "namespace": COLLECTION}, folded])

    async def lacking() -> set[str]:
        return await change_store.not_held_in(ORG, MIRROR, COLLECTION, [mid], since={mid: STAMP})

    assert await lacking() == {mid}
    stamps = decision_moves._Stamps.held(MIRROR, {mid: decision_moves._Stamp(STAMP)}, {OLD: mid})
    carried = await decision_moves._carry_asks(
        ORG, {OLD: {mid}}, from_store=MIRROR, to_store=COLLECTION, renamed={}, stamps=stamps
    )
    assert carried == {OLD}
    assert await lacking() == set()
    held = await ch.query_all(
        "SELECT requester, asked_session, reason, version FROM loom.memory_change_requests"
        " FINAL WHERE namespace = {ns:String}",
        {"ns": COLLECTION},
    )
    assert held == [
        {"requester": principal, "asked_session": "s-2", "reason": "again", "version": 5}
    ]
    await steps_memory.delete_change_requests_by_session(ORG, COLLECTION, "s-2", ch=ch)
    await change_store.purge_keys(ORG, (MIRROR,), [("a", "-", "-", OLD)], ch=ch)
    left = await ch.query_all("SELECT namespace, asked_session FROM loom.memory_change_requests")
    assert left == [{"namespace": COLLECTION, "asked_session": "s-1"}]  # the copy's own

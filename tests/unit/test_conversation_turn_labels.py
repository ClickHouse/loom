"""A conversation turn drawn from per-item reads: the label its write stores
(`labels.turn_label`, over the faked world of `test_per_item_write`), and how
conversation.append, conversation.import and conversation.save_message store a turn of
that label in its namespace's derived shadow and answer its outcome
(`server.knowledge.app.conversations`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances, label_scope, request_work
from server.core.errors import DerivationPendingError, OverloadedError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_conversations import (
    ConversationAppendInput,
    ConversationImportInput,
    ConversationSaveMessageInput,
)
from server.knowledge.app import conversations as app
from server.knowledge.store import conversations as repo
from server.knowledge.store.conversations import StoredEmbedding, StoredMessage
from server.memory.app import labels
from server.memory.domain.labels import LabelSet, Resolved
from tests.unit import test_per_item_write as written
from tests.unit._fake_credentials import OPENAI_KEY
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, ddl_less_vector_codec
from tests.unit.session_reach_fakes import everyone
from tests.unit.test_conversation_saved_messages import _Store
from tests.unit.test_per_item_write import BOT, P1, PERSON, World, _ctx, _item

pytestmark = pytest.mark.asyncio

# The faked world, records and readers of the write tests.
world = written.world
person_read = written.person_read
bot_read = written.bot_read

SHADOW = "team~derived"


@pytest.fixture(autouse=True)
def _leases(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


async def _turn(auth: Any = PERSON, op: str = "conversation.append", **kw: Any) -> LabelSet | None:
    return await labels.turn_label(_ctx(auth, op, **kw))


# --- the label a turn is stored with --------------------------------------------------------


async def test_a_turn_that_read_no_item_takes_no_label(world: World) -> None:
    assert await _turn() is None
    assert world.stored_sets == []


async def test_a_persons_turn_is_kept_for_its_person(world: World, person_read: Any) -> None:
    person_read(1, 2)
    world.admitted = frozenset({P1})
    got = await _turn()
    assert got is not None and got.person == P1
    assert label_scope.kept_entry(P1) in got.entries
    assert got.items == (_item(1), _item(2)) and got.item_set_id
    assert labels.store_namespace("team", got) == SHADOW
    held = labels.per_item_fields(got)["withheld"]
    assert held is not None and held.kept_in is not None


async def test_a_kept_turn_offers_no_publish_in_dashboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn kept for a token that reads as its creator offers
    `publish_in_dashboard`, as a kept memory does: no dashboard page lists a turn and no
    declassification lifts one, so the way forward would do nothing."""
    resolved = Resolved(
        "kept",
        person=P1,
        reason="derived_from_mirror",
        kept_in=("team", P1),
        routes=("publish_in_dashboard",),
    )
    settled = LabelSet((label_scope.kept_entry(P1),), (), "person", "person", resolved=resolved)

    async def own_items(*_a: Any) -> LabelSet:
        return settled

    monkeypatch.setattr(labels, "_own_items", own_items)
    memory = labels.per_item_fields(settled)["withheld"]
    assert memory is not None and [w.route for w in memory.ways_forward] == ["publish_in_dashboard"]
    got = await _turn()
    held = labels.per_item_fields(got)["withheld"]
    assert held is not None and held.kept_in is not None and held.ways_forward == []


async def test_a_turn_every_reader_may_open_is_labelled(world: World, person_read: Any) -> None:
    person_read(1)
    got = await _turn(op="conversation.save_message")
    assert got is not None and got.item_set_id and got.stored_apart
    assert not any(label_scope.is_kept_entry(e) for e in got.entries)


async def test_a_bots_turn_is_stored_apart_for_the_items_readers(
    world: World, bot_read: Any
) -> None:
    bot_read(1)
    got = await _turn(BOT, op="conversation.import")
    assert got is not None and got.item_set_id
    assert labels.store_namespace("team", got) == SHADOW


async def test_no_turn_carries_an_item_before_every_build_holds_such_turns(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet_at_cached(migration: int) -> bool:
        return migration != label_scope.TURN_PER_ITEM_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    person_read(1)
    with pytest.raises(OverloadedError) as e:
        await _turn()
    assert e.value.extra["reason"] == "rollout_incomplete"


async def test_a_marked_request_whose_reads_attribute_nothing_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    with pytest.raises(DerivationPendingError):
        await _turn()


async def test_a_turn_with_no_writer_takes_no_label_whatever_the_mark(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    ctx = _ctx(PERSON, "conversation.append")
    no_writer = labels.WriteContext(ctx.org, ctx.target, ctx.op, None, None, "")
    assert await labels.turn_label(no_writer) is None


# --- each op stores the turn under its label and answers its outcome ----------------------


class _Turns:
    """The conversation store calls a turn's write makes, held in memory, the label sets
    recorded before the turn, and the reads made of the turn's stored name. `reads` are the
    shadow's label sets the caller reads (None: every one), as `message_home` judges a
    shadow copy."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: list[Any] = []
        self.recorded: list[tuple[str, str, LabelSet]] = []
        self.state_reads: list[tuple[str, Any]] = []
        self.reads: set[int] | None = None

        def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> Any:
            ctx = _ctx(PERSON, op)
            return labels.WriteContext(
                org, target, ctx.op, ctx.auth, ctx.principal, "", user_id=kw.get("user_id", "-")
            )

        async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
            self.recorded.append((org, target, label))

        async def logging_on(*_a: Any, **_k: Any) -> bool:
            return True

        async def home(org: str, namespace: str, agent: str, tid: str, mid: str, **_: Any) -> Any:
            copies = [r for r in self.rows if r.msg_id == mid]
            if any(r.namespace == namespace for r in copies):
                return repo.TurnHome(namespace)
            read = {
                r.label_set_id for r in copies if self.reads is None or r.label_set_id in self.reads
            }
            return repo.TurnHome(SHADOW, tuple(sorted(read))) if read else None

        async def exists(
            org: str, namespace: str, agent: str, tid: str, mid: str, **_: Any
        ) -> bool:
            return any((r.namespace, r.msg_id) == (namespace, mid) for r in self.rows)

        async def append(row: Any, **_k: Any) -> None:
            self.rows.append(row)

        async def state(
            org: str, namespace: str, agent: str, tid: str, mid: str, **kw: Any
        ) -> StoredMessage | None:
            sets = kw.get("label_sets")
            self.state_reads.append((namespace, sets))
            held = [
                r
                for r in self.rows
                if (r.namespace, r.msg_id) == (namespace, mid)
                and (sets is None or r.label_set_id in sets)
            ]
            if not held:
                return None
            row = held[-1]
            return StoredMessage(
                role=row.role,
                content=row.content,
                run_id=row.run_id,
                ts=row.ts,
                owners=(row.user_id,),
                tombstoned=False,
                unsaved=1,
                label_set_id=row.label_set_id,
            )

        async def no_vector(*_a: Any, **_k: Any) -> StoredEmbedding:
            return StoredEmbedding(current=0, unsaved=0, foreign=0)

        async def no_retention(*_a: Any) -> int:
            return 0

        monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
        monkeypatch.setattr(labels, "record_write", record_write)
        monkeypatch.setattr(repo, "namespace_logging_enabled", logging_on)
        monkeypatch.setattr(repo, "message_home", home)
        monkeypatch.setattr(repo, "message_exists", exists)
        monkeypatch.setattr(repo, "append", append)
        monkeypatch.setattr(repo, "message_state", state)
        monkeypatch.setattr(repo, "embedding_state", no_vector)
        monkeypatch.setattr(app, "_conversation_retention_days", no_retention)


def _system_turn(**kw: Any) -> dict[str, Any]:
    # A system turn takes the no-embed path; it is the shortest real write.
    return {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "thread_id": "t",
        "msg_id": "m1",
        "role": "system",
        "content": "what the read served",
        **kw,
    }


def _assert_kept(turns: _Turns, out: Any, user_id: str = P1) -> None:
    [row] = turns.rows
    [(org, target, label)] = turns.recorded
    assert (org, target) == ("acme", "team")
    # the shadow holds the turn, with its label, under its person's handle
    assert (row.namespace, row.user_id) == (SHADOW, user_id)
    assert (row.label_set_id, row.input_namespaces) == (label.label_set_id, label.entries)
    assert label_scope.kept_entry(P1) in row.input_namespaces
    assert out.stored is True and out.reason == ""
    assert out.withheld is not None and out.withheld.kept_in is not None


async def test_an_append_drawn_from_a_read_is_kept_in_the_shadow(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    out = await app.handle_conversation_append(ConversationAppendInput(**_system_turn()))
    _assert_kept(turns, out)


async def test_a_resent_append_finds_its_turn_in_the_shadow_and_answers_a_duplicate(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    turn = ConversationAppendInput(**_system_turn())
    await app.handle_conversation_append(turn)
    again = await app.handle_conversation_append(turn)
    assert (again.stored, again.reason) == (True, "duplicate")
    # nothing written twice, the turn read where it is stored, and no outcome answered
    [row] = turns.rows
    assert turns.state_reads == [(SHADOW, (row.label_set_id,))]
    assert again.withheld is None


async def test_an_append_that_read_no_item_stays_in_its_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = _Turns(monkeypatch)
    out = await app.handle_conversation_append(ConversationAppendInput(**_system_turn()))
    [row] = turns.rows
    assert (row.namespace, row.label_set_id, turns.recorded) == ("team", 0, [])
    assert out.withheld is None and out.applied is None


async def test_an_import_drawn_from_a_read_is_kept_in_the_shadow(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    at = datetime.now(UTC) - timedelta(days=1)
    out = await app.handle_conversation_import(ConversationImportInput(**_system_turn(ts=at)))
    _assert_kept(turns, out)


async def test_an_import_kept_in_the_shadow_takes_the_window_the_sweep_applies_there(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an import kept in the shadow is judged by its thread's namespace's
    retention window alone: the sweep removes a shadow turn at the shadow's window (its
    org's default), so a turn already past it would be stored only to be removed."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    windows = {"team": 0, SHADOW: 7}

    async def window(org: str, namespace: str) -> int:
        return windows[namespace]

    monkeypatch.setattr(app, "_conversation_retention_days", window)
    at = datetime.now(UTC) - timedelta(days=30)
    out = await app.handle_conversation_import(ConversationImportInput(**_system_turn(ts=at)))
    assert (out.stored, out.reason) == (False, "deleted")
    # refused before its label set is recorded
    assert turns.rows == [] and turns.recorded == []


async def test_a_turn_kept_for_its_person_names_no_other_user(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    with pytest.raises(ValidationError) as e:
        await app.handle_conversation_append(
            ConversationAppendInput(**_system_turn(user_id="someone-else"))
        )
    assert e.value.extra == {"reason": "person_entry_user"}
    assert turns.rows == [] and turns.recorded == []


# The turn a save of `_save` stores, as it reads it back: kept for P1 under label set 7.
_SAVED = StoredMessage(
    role="assistant",
    content="A saved answer",
    run_id="-",
    ts=datetime(2026, 1, 1),
    owners=(P1,),
    tombstoned=False,
    unsaved=0,
    label_set_id=7,
)


def _save() -> ConversationSaveMessageInput:
    return ConversationSaveMessageInput(
        org="acme",
        namespace="team",
        agent="client",
        conversation_id="c-1",
        message_id="m-1",
        role="assistant",
        content="A saved answer",
        user_id=P1,
    )


async def test_a_save_of_a_turn_drawn_from_a_read_is_kept_in_the_shadow(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    store = _Store(monkeypatch, [None, _SAVED], StoredEmbedding(current=0, unsaved=0, foreign=0))
    homes: list[str | None] = []

    async def home(org: str, namespace: str, *_a: Any, **_k: Any) -> str | None:
        found = next((m.namespace for m, _ in store.appends), None)
        homes.append(found)
        return found

    monkeypatch.setattr(repo, "message_home", home)
    out = await app.handle_conversation_save_message(_save())
    ((msg, _),) = store.appends
    [(_, _, label)] = turns.recorded
    assert (msg.namespace, msg.user_id, msg.label_set_id) == (SHADOW, P1, label.label_set_id)
    # its vector row is read under the stored turn's label set
    [vector] = store.embeddings
    assert (vector["namespace"], vector["label_set_id"]) == (SHADOW, 7)
    assert out.indexed is True and out.reason == ""
    assert out.withheld is not None and out.withheld.kept_in is not None
    assert homes == [None, None]


async def test_a_save_of_a_kept_turn_names_its_persons_handle_as_spelled(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save of a kept turn takes the handle in another case for its person's:
    the turn would be stored and saved under the handle, and the saved-message reads and
    the unsave, which find a saved turn by `user_id` as sent, would never find it again."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    store = _Store(monkeypatch, [None, _SAVED], StoredEmbedding(current=0, unsaved=0, foreign=0))

    async def no_home(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(repo, "message_home", no_home)
    with pytest.raises(ValidationError) as e:
        await app.handle_conversation_save_message(
            _save().model_copy(update={"user_id": P1.upper()})
        )
    assert e.value.extra == {"reason": "person_entry_user"}
    assert repr(P1) in e.value.message
    # nothing stored, and no label set recorded for it
    assert (store.appends, store.embeddings, turns.recorded) == ([], [], [])


async def test_a_refused_save_of_a_turn_it_stored_answers_the_turns_outcome(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save that stored a kept turn and is then refused (here its embed
    failed) answers without the turn's outcome: the turn stays stored, kept for its
    person, and the caller would not be told so."""
    person_read(1)
    world.admitted = frozenset({P1})
    _Turns(monkeypatch)
    store = _Store(monkeypatch, [None, _SAVED], StoredEmbedding(current=0, unsaved=0, foreign=0))
    store.embed_error = "the provider refused the text"

    async def no_home(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(repo, "message_home", no_home)
    out = await app.handle_conversation_save_message(_save())
    assert len(store.appends) == 1
    assert (out.indexed, out.reason) == (False, "embed_failed")
    assert out.withheld is not None and out.withheld.kept_in is not None


def _homes(monkeypatch: pytest.MonkeyPatch, *homes: repo.TurnHome | None) -> None:
    """`message_home` answers `homes` in order, the last answer repeating."""
    answers = list(homes)

    async def home(*_a: Any, **_k: Any) -> repo.TurnHome | None:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(repo, "message_home", home)


async def test_a_save_whose_turn_is_gone_under_the_lock_stores_it_with_its_label(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save computes its turn's label only when the look before the thread
    lock finds no turn: a turn found then and removed before the look under the lock (an
    unsave of a turn its namespace does not record, an erasure) would be written into the
    namespace with no label, for every reader of it, although its writer read an item."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    store = _Store(monkeypatch, [None, _SAVED], StoredEmbedding(current=0, unsaved=0, foreign=0))
    _homes(monkeypatch, repo.TurnHome(SHADOW, (7,)), None)
    out = await app.handle_conversation_save_message(_save())
    ((msg, _),) = store.appends
    [(_, _, label)] = turns.recorded
    assert (msg.namespace, msg.user_id, msg.label_set_id) == (SHADOW, P1, label.label_set_id)
    assert out.indexed is True and out.withheld is not None and out.withheld.kept_in is not None


async def test_a_save_whose_found_turn_reads_as_gone_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a save writes the turn its lookup found, once it reads as gone (removed
    between the two reads): the save computed no label for it, so the row would land in
    the shadow with no label set, or in the namespace for every reader of it."""
    turns = _Turns(monkeypatch)
    store = _Store(monkeypatch, [None], StoredEmbedding(current=0, unsaved=0, foreign=0))
    _homes(monkeypatch, repo.TurnHome(SHADOW, (7,)))
    out = await app.handle_conversation_save_message(_save())
    assert (store.appends, store.embeddings, turns.recorded) == ([], [], [])
    assert (out.indexed, out.reason, out.withheld) == (False, "deleted", None)


async def test_a_save_under_a_key_another_readers_copy_holds_embeds_nothing(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save of a new turn whose key another reader's copy holds in the shadow
    still embeds it: no vector of the turn is stored there, so the provider call is paid
    for nothing."""
    person_read(1)
    world.admitted = frozenset({P1})
    _Turns(monkeypatch)
    held = StoredEmbedding(current=0, unsaved=0, foreign=0, key_held=1)
    store = _Store(monkeypatch, [None, _SAVED], held)
    _homes(monkeypatch, None)

    async def no_embed(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no vector is stored, so none is built")

    monkeypatch.setattr(app, "_embed_turns", no_embed)
    out = await app.handle_conversation_save_message(_save())
    assert len(store.appends) == 1 and store.embeddings == []
    assert (out.indexed, out.reason) == (True, "")


@pytest.mark.parametrize("op", ["append", "import"])
async def test_a_turn_under_a_key_another_readers_copy_holds_embeds_nothing(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an append or an import of a new turn whose key another reader's copy holds
    in the shadow still sends its text to the embedder, whose vector is not stored there,
    so the provider call is paid for nothing; or when its answer differs from a new turn's
    under a free key: an append that answered `indexed` at once would tell a reader who
    guessed a thread and a text that another reader holds a turn with that text. An append
    answers `pending`, as one whose vector is queued, and an import `indexed`."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)

    async def held_state(*_a: Any, **_k: Any) -> StoredEmbedding:
        return StoredEmbedding(current=0, unsaved=0, foreign=0, key_held=1)

    async def held(*_a: Any, **_k: Any) -> bool:
        return True

    async def no_embed(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no vector is stored, so none is built")

    def no_queue(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("no vector is stored, so none is queued")

    monkeypatch.setattr(repo, "embedding_state", held_state)
    monkeypatch.setattr(repo, "vector_held", held)
    monkeypatch.setattr(app, "_embed_turns", no_embed)
    monkeypatch.setattr(app, "_embed_after_answer", no_queue)
    monkeypatch.setattr(app, "get_embedder", lambda: SimpleNamespace(model_name="fake"))
    turn = _system_turn(role="user")
    if op == "append":
        out = await app.handle_conversation_append(ConversationAppendInput(**turn))
    else:
        at = datetime.now(UTC) - timedelta(days=1)
        out = await app.handle_conversation_import(ConversationImportInput(**turn, ts=at))
    _assert_kept(turns, out)
    if op == "append":
        assert (out.indexed, out.not_indexed) == (False, "pending")
    else:
        assert (out.indexed, out.not_indexed) == (True, "")


async def test_a_turn_refused_before_its_write_records_no_label_set(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn's label set is recorded before what refuses the turn: an import or
    a save answered 409 on a key another agent's different turn holds, and a save of a turn
    that reads as a credential, would each leave a label set and its items that no row
    carries."""
    from fastapi import HTTPException

    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    conflict = StoredEmbedding(current=0, unsaved=0, foreign=0, key_other_turn=1)
    store = _Store(monkeypatch, [None], conflict)
    _homes(monkeypatch, None)
    at = datetime.now(UTC) - timedelta(days=1)
    for refused in (
        app.handle_conversation_import(ConversationImportInput(**_system_turn(role="user", ts=at))),
        app.handle_conversation_save_message(_save()),
    ):
        with pytest.raises(HTTPException) as e:
            await refused
        assert e.value.status_code == 409
    credential = _save().model_copy(update={"content": f"my key is {OPENAI_KEY}"})
    out = await app.handle_conversation_save_message(credential)
    assert out.reason == "high_sensitivity"
    assert (turns.rows, store.appends, turns.recorded) == ([], [], [])


async def test_a_shadow_copy_shows_no_save_of_another_readers_copy_under_its_key() -> None:
    """Fails when a shadow copy's state takes its key's head whoever saved it: under the
    Postgres authority every copy of the key in the derived shadow shares one head, so
    another reader's save would make this copy read as theirs, and a save of it would answer
    `owner_mismatch`, telling its reader that a saved turn they cannot read is stored under
    the key. The saver's own copy, and a turn of the namespace, show the save."""
    from server.knowledge.store import pg_conversation_states

    at = datetime(2026, 1, 1, tzinfo=UTC)
    head = pg_conversation_states.Head(
        "acme", SHADOW, "t", "a", "m1", "x", True, at, None, "", False, None, None, at, 1
    )
    theirs = StoredMessage(
        role="user",
        content="the same words",
        user_id="y",
        run_id="-",
        ts=at,
        owners=("y",),
        tombstoned=False,
        unsaved=1,
    )
    hidden = repo._with_head(theirs, head, "y", copies=True)
    assert (hidden.user_id, hidden.owners, hidden.saved_at, hidden.unsaved) == (
        "y",
        ("y",),
        None,
        1,
    )
    mine = theirs.model_copy(update={"user_id": "x", "owners": ("x",)})
    shown = repo._with_head(mine, head, "x", copies=True)
    assert (shown.user_id, shown.saved_at, shown.unsaved) == ("x", at.replace(tzinfo=None), 0)
    assert repo._with_head(theirs, head, "y").owners == ("x", "y")


# --- a turn is addressed only where the request reads it ----------------------------------


async def test_another_readers_turn_under_a_kept_turns_msg_id_is_stored_for_them(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn kept in the shadow answers another reader's turn under its msg_id
    (the same text, when the server derives the id) as a duplicate: that reader's turn would
    be dropped, and the answer would tell them the kept turn exists. The second reader read
    no item and reads none of the shadow's label sets, so their turn is stored in the
    namespace, as a turn of a thread holding no such msg_id is."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    turn = ConversationAppendInput(**_system_turn())
    _assert_kept(turns, await app.handle_conversation_append(turn))
    world.records.clear()
    turns.reads = set()
    out = await app.handle_conversation_append(turn)
    assert (out.stored, out.reason, out.withheld) == (True, "", None)
    kept, theirs = turns.rows
    assert (kept.namespace, theirs.namespace, theirs.label_set_id) == (SHADOW, "team", 0)
    assert len(turns.recorded) == 1


async def test_a_resent_turn_is_answered_before_its_label(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-sent append or import computes its label before it finds its msg_id:
    it would record a label set it never uses, and a request whose label is refused (here
    503 `derivation_pending`, for a request that served an item and whose reads attribute
    nothing) would be refused instead of answered as the duplicate it is."""
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    await app.handle_conversation_append(ConversationAppendInput(**_system_turn()))
    world.records.clear()
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    with pytest.raises(DerivationPendingError):
        await app.handle_conversation_append(ConversationAppendInput(**_system_turn(msg_id="m2")))
    at = datetime.now(UTC) - timedelta(days=1)
    for resent in (
        app.handle_conversation_append(ConversationAppendInput(**_system_turn())),
        app.handle_conversation_import(ConversationImportInput(**_system_turn(ts=at))),
    ):
        out = await resent
        assert (out.stored, out.reason, out.withheld) == (True, "duplicate", None)
    assert len(turns.rows) == 1 and len(turns.recorded) == 1


async def test_an_unsave_never_reaches_a_turn_kept_for_another_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an unsave that names the holder of a turn kept in the shadow reaches it:
    a caller who reads none of the shadow's label sets would unsave or remove another
    reader's turn. The turn reads as absent, so the unsave finds no saved turn."""
    from server.knowledge.api.models_conversations import ConversationUnsaveMessageInput

    unsaved: list[Any] = []

    async def no_home(*_a: Any, **_k: Any) -> None:
        return None  # the kept copy is not the caller's to address

    async def owner(org: str, namespace: str, *_a: Any, **_k: Any) -> str | None:
        return P1 if namespace == SHADOW else None

    async def unsave(*a: Any, **k: Any) -> None:
        unsaved.append((a, k))

    monkeypatch.setattr(repo, "message_home", no_home)
    monkeypatch.setattr(repo, "saved_message_owner", owner)
    monkeypatch.setattr(repo, "unsave_message", unsave)
    out = await app.handle_conversation_unsave_message(
        ConversationUnsaveMessageInput(
            org="acme",
            namespace="team",
            agent="a",
            conversation_id="t",
            message_id="m1",
            user_id=P1,
        )
    )
    assert out.found is False and unsaved == []


# One msg_id of thread `t`, held twice in the shadow of `team`: a turn kept for x (label set
# 9) and another reader's turn labelled for its items' readers (label set 7).
_COPIES = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content,"
    " ts, user_id, writer, label_set_id) VALUES"
    " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'kept', '2026-01-01 10:00:00', 'x',"
    " 'human:x', 9),"
    " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'labelled', '2026-01-01 10:01:00',"
    " 'r', 'human:r', 7)"
)


def _reads_sets(monkeypatch: pytest.MonkeyPatch, *sets: int) -> None:
    """The request reads `team` and the label sets `sets` of its derived shadow."""

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={SHADOW: sets} if sets else {})

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_turn_is_addressed_only_where_the_request_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `message_home` takes a shadow copy the request's label condition leaves
    out for the turn's home, or `message_state` folds another label set's copy into the
    request's: a re-sent turn, a save or an unsave would answer from, or act on, a turn the
    request cannot read. A copy in the namespace is the turn's home unless the shadow holds
    one the request reads and wrote, or that is stored or saved for its user: a turn
    another writer stored in the namespace under the msg_id since would take the place of
    the request's own, and an unsave would answer `not saved` for a turn it saved."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = LocalCH(ddl("conversations"), _COPIES)
    key = ("acme", "team", "a", "t", "m1")
    _reads_sets(monkeypatch)
    assert await repo.message_home(*key, ch=ch) is None
    _reads_sets(monkeypatch, 7)
    assert await repo.message_home(*key, ch=ch) == repo.TurnHome(SHADOW, (7,))
    turn = ("acme", SHADOW, "a", "t", "m1")
    mine = await repo.message_state(*turn, user_id="r", label_sets=(7,), ch=ch)
    assert mine is not None and (mine.content, mine.owners, mine.label_set_id) == (
        "labelled",
        ("r",),
        7,
    )
    every = await repo.message_state(*turn, user_id="r", ch=ch)
    assert every is not None and every.owners == ("r", "x")
    ch.setup.append(
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role)"
        " VALUES ('acme', 'team', 'a', 't', 'm1', 'user')"
    )
    assert await repo.message_home(*key, ch=ch) == repo.TurnHome("team")
    assert await repo.message_home(*key, writer="human:r", ch=ch) == repo.TurnHome(SHADOW, (7,))
    assert await repo.message_home(*key, user_id="r", ch=ch) == repo.TurnHome(SHADOW, (7,))
    # x's copy is not one the request reads, whoever it is for
    assert await repo.message_home(*key, writer="human:x", ch=ch) == repo.TurnHome("team")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_key_held_by_more_copies_than_one_read_judges_reads_as_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key held by more copies than `message_home` judges, none of them one the
    request reads, reads as absent: a copy the request reads may lie past the read's bound,
    and the request would store another over it. It addresses none of them instead. A key
    held by as many as it judges has none past the bound, and reads as absent."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    copies = (
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " label_set_id) SELECT 'acme', 'team~derived', 'a', 't', 'm1', 'user', number + 100"
        " FROM numbers({n})"
    )
    key = ("acme", "team", "a", "t", "m1")
    _reads_sets(monkeypatch, 7)
    bound = LocalCH(ddl("conversations"), copies.format(n=repo._TURN_COPIES_MAX))
    assert await repo.message_home(*key, ch=bound) is None
    more = LocalCH(ddl("conversations"), copies.format(n=repo._TURN_COPIES_MAX + 1))
    assert await repo.message_home(*key, ch=more) == repo.TurnHome(SHADOW, ())


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_turns_key_reads_keep_to_the_copies_the_request_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the saved owner or the vector row of a shadow turn's key is read across
    label sets: another reader's saved copy would answer an unsave of the caller's own
    turn as not found, and another reader's vector row would read as a row another user
    owns. That row is `key_held`, so no row is written over it; a failed embed's
    placeholder holds the key for nobody."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = LocalCH(
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        _COPIES,
        "ALTER TABLE loom.conversations UPDATE is_saved = true WHERE 1 SETTINGS mutations_sync = 2",
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, embedding_dim, user_id, label_set_id, ts) VALUES"
        " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'fake', 2, 'x', 9,"
        " '2026-01-01 10:00:00')",
    )
    turn = ("acme", SHADOW, "a", "t", "m1")
    assert await repo.saved_message_owner(*turn, label_sets=(7,), ch=ch) == "r"
    assert await repo.saved_message_owner(*turn, label_sets=(7, 9), user_id="r", ch=ch) == "r"
    assert await repo.saved_message_owner(*turn, label_sets=(9,), user_id="r", ch=ch) == "x"
    state = {"user_id": "r", "embedding_model": "fake", "role": "user", "content_sha256": ""}
    mine = await repo.embedding_state(*turn, **state, label_sets=(7,), ch=ch)
    assert (mine.current, mine.foreign, mine.key_foreign, mine.key_held) == (0, 0, 0, 1)
    every = await repo.embedding_state(*turn, **state, ch=ch)
    assert (every.current, every.foreign, every.key_foreign, every.key_held) == (1, 1, 1, 0)
    vector = {"embedding_model": "fake", "ch": ch}
    assert await repo.vector_held("acme", SHADOW, "t", "m1", label_sets=(7,), **vector)
    assert not await repo.vector_held("acme", SHADOW, "t", "m1", label_sets=(9,), **vector)
    ch.setup.append(
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, embedding_dim, user_id, label_set_id, ts) VALUES"
        " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'fake', 0, 'x', 9,"
        " '2026-01-01 11:00:00')"
    )
    placeholder = await repo.embedding_state(*turn, **state, label_sets=(7,), ch=ch)
    assert placeholder.key_held == 0
    assert not await repo.vector_held("acme", SHADOW, "t", "m1", label_sets=(7,), **vector)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_reconcile_judges_a_row_by_its_own_copys_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a shadow reconcile reads the text a row was built from across label sets:
    r's copy under the same agent and msg_id would stand for x's, the row's 240-character
    cut would match no longer text, and the row would be retired instead of passed to x's
    copy under another agent, which holds the text it was built from."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    said = {person: f"what {person} said " * 30 for person in ("r", "x")}
    ch = KeptCH(
        tmp_path,
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        # r's copy sorts first, where a read across label sets takes its text
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " content, ts, user_id, label_set_id, tombstoned_at) VALUES"
        f" ('acme', 'team~derived', 'a', 't', 'm1', 'user', '{said['r']}',"
        " '2026-01-01 10:00:00', 'r', 7, NULL),"
        f" ('acme', 'team~derived', 'a', 't', 'm1', 'user', '{said['x']}',"
        " '2026-01-01 10:01:00', 'x', 9, '2026-01-02 00:00:00'),"
        f" ('acme', 'team~derived', 'b', 't', 'm1', 'user', '{said['x']}',"
        " '2026-01-01 10:02:00', 'x', 9, NULL)",
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, content_excerpt, embedding_model, embedding_dim, user_id, label_set_id, ts)"
        f" VALUES ('acme', 'team~derived', 'a', 't', 'm1', 'user', '{said['x'][:240]}', 'fake',"
        " 2, 'x', 9, '2026-01-01 10:01:00')",
    )
    when = datetime(2026, 1, 2)
    await repo.tombstone_embeddings(
        "acme", SHADOW, "a", "t", msg_ids=["m1"], when=when, label_sets=(9,), ch=ch
    )
    rows = await ch.query_all(
        "SELECT agent, label_set_id, tombstoned_at IS NULL AS live"
        " FROM loom.conversation_embeddings FINAL"
    )
    assert [tuple(r.values()) for r in rows] == [("b", 9, 1)]


# Under the Postgres authority, the head of `_COPIES`' key: x saved their kept copy.
_X_SAVED = (
    "INSERT INTO loom.conversation_states (org, namespace, thread_id, agent, msg_id, user_id,"
    " is_saved, saved_at, ts, version) VALUES ('acme', 'team~derived', 't', 'a', 'm1', 'x',"
    " true, '2026-01-01 10:05:00', '2026-01-01 10:00:00', 1)"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_under_postgres_a_shadow_copy_shows_no_save_of_another_readers_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read of a shadow copy's user or saved state takes its key's head whoever
    saved it: every copy of the key in the derived shadow shares one head, so once x saves
    their kept copy, r's thread read would show r's copy as x's, an undo's reconcile would
    pass x's save onto the vector row r's copy takes, a vector stored for r's copy would be
    marked saved for x, and x's saved messages would show r's text. x's copy, and a request
    that addresses every copy, show it. A thread read serves each reader the copy it reads,
    and a reader of neither none."""
    from server.core import pg
    from server.knowledge.store import pg_conversation_states

    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = LocalCH(ddl("conversations"), ddl("conversation_states"), _COPIES, _X_SAVED)

    async def users(*sets: int) -> list[tuple[str, str]]:
        _reads_sets(monkeypatch, *sets)
        rows = await repo.list_thread("acme", "team", "a", "t", reach=everyone("team"), ch=ch)
        return [(r.content, r.user_id) for r in rows]

    assert await users() == []
    assert await users(7) == [("labelled", "r")]
    assert await users(9) == [("kept", "x")]
    # x's saved messages, to a reader of both copies: x's copy alone, not r's newer text
    _reads_sets(monkeypatch, 7, 9)
    saved = await repo.list_saved_messages(
        "acme",
        "team",
        "*",
        scope=WHOLE_NAMESPACE,
        user_id="x",
        listed=100,
        reach=everyone("team"),
        ch=ch,
    )
    assert [(r["msg_id"], r["content"]) for r in saved] == [("m1", "kept")]
    # the copies of one label set an undo of another agent's turn may pass its row to
    peers = {
        "org": "acme",
        "ns": SHADOW,
        "tid": "t",
        "agent": "b",
        "embedded": 100,
        "preserve_saved": True,
    }
    held = {7: ("r", False, None), 9: ("x", True, "2026-01-01 10:05:00.000")}
    for label_set, state in held.items():
        params = repo._copies(peers, (label_set,))
        [peer] = await ch.query_all(repo._peer_turns(True), params=params)
        assert (peer["user_id"], peer["is_saved"], peer["saved_at"]) == state

    at = datetime(2026, 1, 1, tzinfo=UTC)
    head = pg_conversation_states.Head(
        "acme", SHADOW, "t", "a", "m1", "x", True, at, None, "", False, None, None, at, 1
    )

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        return dict.fromkeys(keys, head)

    monkeypatch.setattr(pg_conversation_states, "read_by_keys", heads)
    turn = ("acme", SHADOW, "a", "t", "m1")
    assert await repo.saved_message_owner(*turn, label_sets=(7,), ch=ch) is None
    assert await repo.saved_message_owner(*turn, label_sets=(9,), ch=ch) == "x"
    assert await repo.saved_message_owner(*turn, label_sets=(7,), user_id="x", ch=ch) == "x"
    assert await repo.saved_message_owner(*turn, ch=ch) == "x"


# --- another reader's copy under the same msg_id is never the request's ---------------------


class _Deduplicating(KeptCH):
    """A `KeptCH` whose inserts send the deduplication token they are given, which the
    table's deduplication window reads, and keep each token sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.tokens: list[str] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        token = (settings or {}).get("insert_deduplication_token", "")
        given = f" SETTINGS insert_deduplication_token = '{token}'" if token else ""
        if token:
            self.tokens.append(token)
        for r in rows:
            cols = ", ".join(r)
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols}){given}"
                f" SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
            )


def _readers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Deduplicating:
    """A shared thread `t` of `team` on clickhouse-local, which each reader writes into
    (`_as`)."""
    from server.core import pg
    from server.core.vectors.index import class_index

    ch = _Deduplicating(
        tmp_path, ddl("conversations"), ddl_less_vector_codec("conversation_embeddings")
    )

    async def logging_on(*_a: Any, **_k: Any) -> bool:
        return True

    async def embed(contents: list[str], **_k: Any) -> list[app.EmbeddedTurn]:
        return [app.EmbeddedTurn(c, [0.1, 0.2], 2, "fake", "") for c in contents]

    async def no_retention(*_a: Any) -> int:
        return 0

    async def no_index(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(repo, "_default_client", lambda: ch)
    monkeypatch.setattr(repo, "namespace_logging_enabled", logging_on)
    monkeypatch.setattr(class_index, "write_rows", no_index)
    monkeypatch.setattr(app, "_embed_turns", embed)
    monkeypatch.setattr(app, "get_embedder", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(app, "_conversation_retention_days", no_retention)
    return ch


def _as(monkeypatch: pytest.MonkeyPatch, person: str) -> LabelSet:
    """The request is `person`'s: of the shadow it reads its own kept label set alone, and a
    turn it writes is kept for it."""
    label = LabelSet((label_scope.kept_entry(person),), (), "person", "person")

    async def turn_label(*_a: Any, **_k: Any) -> tuple[LabelSet, str]:
        return label, person

    async def recorded(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(app, "_turn_label", turn_label)
    monkeypatch.setattr(labels, "record_write", recorded)
    _reads_sets(monkeypatch, label.label_set_id)
    return label


def _import(
    agent: str = "a", content: str = "the same words", ago: timedelta = timedelta(days=1), **kw: Any
) -> ConversationImportInput:
    return ConversationImportInput(
        org="acme",
        namespace="team",
        agent=agent,
        thread_id="t",
        msg_id="m1",
        role="user",
        content=content,
        ts=datetime.now(UTC) - ago,
        **kw,
    )


async def _rows(ch: KeptCH, table: str) -> list[tuple[Any, ...]]:
    final = " FINAL" if table == "conversation_embeddings" else ""
    rows = await ch.query_all(
        f"SELECT namespace, agent, user_id, label_set_id, is_saved FROM loom.{table}{final}"
        " ORDER BY user_id, agent"
    )
    return [tuple(r.values()) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_two_readers_import_one_msg_id_into_the_shadow_and_both_turns_land(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a shadow turn's deduplication token leaves out its label set: the second
    reader's import of a msg_id the first one's kept turn holds sends the first one's
    token, ClickHouse drops its block, and the import answers stored for a turn that does
    not exist."""
    ch = _readers(monkeypatch, tmp_path)
    x = _as(monkeypatch, "x")
    assert (await app.handle_conversation_import(_import())).stored is True
    y = _as(monkeypatch, "y")
    out = await app.handle_conversation_import(_import())
    assert (out.stored, out.reason, out.indexed) == (True, "", True)
    assert len(set(ch.tokens)) == 2
    assert await _rows(ch, "conversations") == [
        (SHADOW, "a", "x", x.label_set_id, False),
        (SHADOW, "a", "y", y.label_set_id, False),
    ]
    # the key's one vector row stays the first reader's
    assert await _rows(ch, "conversation_embeddings") == [(SHADOW, "a", "x", x.label_set_id, False)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_save_and_an_import_under_another_readers_kept_msg_id_answer_as_any_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a save or an import judges a key by the vector row, saved owner or turns
    of another reader's kept copy under the same msg_id: the save would answer
    `owner_mismatch` and an import under another agent 409 EMBEDDING_KEY_CONFLICT, each
    telling the caller that a turn it cannot read exists (and, for a msg_id the server
    derives from the text, what it said). Neither touches that copy's rows."""
    ch = _readers(monkeypatch, tmp_path)
    x = _as(monkeypatch, "x")
    await app.handle_conversation_import(_import(content="what x said"))
    held = await _rows(ch, "conversation_embeddings")
    y = _as(monkeypatch, "y")
    other = await app.handle_conversation_import(_import(agent="b", content="what y said"))
    assert (other.stored, other.reason, other.indexed) == (True, "", True)
    z = _as(monkeypatch, "z")
    saved = await app.handle_conversation_save_message(
        ConversationSaveMessageInput(
            org="acme",
            namespace="team",
            agent="a",
            conversation_id="t",
            message_id="m1",
            role="user",
            content="what z said",
            user_id="z",
        )
    )
    assert (saved.indexed, saved.reason) == (True, "")
    assert await _rows(ch, "conversations") == [
        (SHADOW, "a", "x", x.label_set_id, False),
        (SHADOW, "b", "y", y.label_set_id, False),
        (SHADOW, "a", "z", z.label_set_id, True),
    ]
    # x's vector row is as x's import left it: neither replaced nor saved for another
    assert await _rows(ch, "conversation_embeddings") == held


_BATCH = "imp_0123456789abcdef"


async def _undo_one_of_two_imports(
    monkeypatch: pytest.MonkeyPatch,
    ch: _Deduplicating,
    undone: str,
    *,
    y_ago: timedelta,
    y_saves: bool = False,
) -> None:
    """x, then y, import one turn into `team`'s shadow in one batch, y's stamped `y_ago`,
    y saves its copy when `y_saves`, and `undone` undoes the batch: x's copy holds the key's
    one vector row, y's none."""
    from server.knowledge.api.models_conversations import ConversationUndoImportInput
    from server.knowledge.app import conversation_undo
    from server.knowledge.store import conversation_batches

    ch.create(ddl("conversation_threads"))
    monkeypatch.setattr(conversation_batches, "_default_client", lambda: ch)
    batch = {"import_batch": _BATCH}
    for person, ago in (("x", timedelta(days=1)), ("y", y_ago)):
        _as(monkeypatch, person)
        monkeypatch.setattr(app, "session_owner", lambda person=person: f"human:{person}")
        await app.handle_conversation_import(_import(metadata=batch, ago=ago))
    if y_saves:
        saved = await app.handle_conversation_save_message(
            ConversationSaveMessageInput(
                org="acme",
                namespace="team",
                agent="a",
                conversation_id="t",
                message_id="m1",
                role="user",
                content="the same words",
                user_id="y",
            )
        )
        assert (saved.indexed, saved.reason) == (True, "")

    async def writers(org: str, me: str) -> tuple[str, ...]:
        return (me,)

    _as(monkeypatch, undone)
    monkeypatch.setattr(conversation_undo, "session_owner", lambda: f"human:{undone}")
    monkeypatch.setattr(conversation_undo, "my_writer_list", writers)
    out = await conversation_undo.handle_conversation_undo_import(
        ConversationUndoImportInput(org="acme", namespace="team", batch_id=_BATCH)
    )
    assert (out.turns_removed, out.more) == (1, False)


async def _live(ch: KeptCH, table: str) -> list[tuple[Any, ...]]:
    """Each row of `table` as its user, label set and whether it is live."""
    rows = await ch.query_all(
        "SELECT user_id, label_set_id, tombstoned_at IS NULL AS live"
        f" FROM loom.{table} ORDER BY user_id"
    )
    return [tuple(r.values()) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_an_undo_of_one_readers_import_leaves_another_readers_vector_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an undo reconciles a shadow turn's embeddings across label sets: the
    key's one vector row is the first reader's, which the reconcile does not count as held
    by that reader's turn under the same agent, so the second reader's undo would tombstone
    it and the first reader's live turn would lose its vector search for good."""
    ch = _readers(monkeypatch, tmp_path)
    await _undo_one_of_two_imports(monkeypatch, ch, "y", y_ago=timedelta(days=1))
    x, y = (_as(monkeypatch, p).label_set_id for p in ("x", "y"))
    assert await _live(ch, "conversations") == [("x", x, 1), ("y", y, 0)]
    assert await _live(ch, "conversation_embeddings FINAL") == [("x", x, 1)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_kept_turn_an_undo_removed_reads_as_removed_to_its_writer_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the removed turns `memory.set_from_messages` leaves out are read in the
    namespace alone: y's kept turn, which y's undo tombstoned in the shadow, would read as
    never stored, and a later import of y's session would extract memories from it again.
    x's live copy under the same msg_id is no removal of x's."""
    ch = _readers(monkeypatch, tmp_path)
    await _undo_one_of_two_imports(monkeypatch, ch, "y", y_ago=timedelta(days=1))

    async def writers(org: str, me: str) -> tuple[str, ...]:
        return (me,)

    monkeypatch.setattr(app, "my_writer_list", writers)
    for person, removed in (("y", {"m1"}), ("x", set())):
        monkeypatch.setattr(app, "session_owner", lambda person=person: f"human:{person}")
        assert await app.removed_turns("acme", "team", "a", "t", ["m1"]) == removed


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_an_undo_passes_its_row_to_no_copy_of_another_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an undo's reconcile lets another reader's copy in the shadow hold or take
    the caller's row: y saved their copy of the turn whose vector row x's copy holds, so x's
    undo would leave x's row live under x's label set, held by y's copy, and y's copy would
    read as held for good, never getting a vector of its own. The row is retired, and the
    walk embeds y's copy."""
    from server.knowledge.workers import conversation_embed_repair

    ch = _readers(monkeypatch, tmp_path)
    ch.create(ddl("namespaces"))
    await ch.execute(
        "INSERT INTO loom.namespaces (org, namespace, active, conversation_logging_enabled)"
        " VALUES ('acme', 'team', true, true)"
    )
    y_ago = timedelta(days=1, hours=1)
    await _undo_one_of_two_imports(monkeypatch, ch, "x", y_ago=y_ago, y_saves=True)
    x, y = (_as(monkeypatch, p).label_set_id for p in ("x", "y"))
    assert await _live(ch, "conversation_embeddings FINAL") == [("x", x, 0)]
    after = repo.WalkedTurn(datetime(2000, 1, 1), "", "", "", "", "")
    until = datetime.now(UTC).replace(tzinfo=None)
    turns = await repo.turns_to_embed(after, since=after.ts, until=until, limit=10, ch=ch)
    assert [(t.user_id, t.label_set_id) for t in turns] == [("y", y)]
    assert await conversation_embed_repair._repair(turns[0]) == "embedded"
    assert await _live(ch, "conversation_embeddings FINAL") == [("y", y, 1)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_the_walk_embeds_a_copy_whose_undone_sibling_held_the_keys_vector_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the walk or the repair counts a retired vector row: x's copy held the
    key's one row and y's wrote none, so once x's import is undone y's live copy holds no
    vector. The walk would pass it over as embedded, the repair would take x's retired row
    for a row another reader's copy holds and store none, and a row stored at y's older
    time would lose to x's tombstone."""
    from server.knowledge.workers import conversation_embed_repair

    ch = _readers(monkeypatch, tmp_path)
    ch.create(ddl("namespaces"))
    await ch.execute(
        "INSERT INTO loom.namespaces (org, namespace, active, conversation_logging_enabled)"
        " VALUES ('acme', 'team', true, true)"
    )
    await _undo_one_of_two_imports(monkeypatch, ch, "x", y_ago=timedelta(days=1, hours=1))
    y = _as(monkeypatch, "y").label_set_id
    after = repo.WalkedTurn(datetime(2000, 1, 1), "", "", "", "", "")
    until = datetime.now(UTC).replace(tzinfo=None)
    turns = await repo.turns_to_embed(after, since=after.ts, until=until, limit=10, ch=ch)
    # x's undone copy carries a stamp and is not walked
    assert [(t.namespace, t.user_id, t.label_set_id) for t in turns] == [(SHADOW, "y", y)]
    assert await conversation_embed_repair._repair(turns[0]) == "embedded"
    assert await _live(ch, "conversation_embeddings FINAL") == [("y", y, 1)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize("again", ["import", "save"])
async def test_a_copy_whose_undone_sibling_held_the_keys_vector_row_is_embedded_when_sent_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, again: str
) -> None:
    """Fails when a re-sent import or a save counts a retired vector row of another reader's
    copy as holding the key: y's copy would answer `indexed` with no vector under its
    msg_id, and no vector search would ever find it."""
    ch = _readers(monkeypatch, tmp_path)
    await _undo_one_of_two_imports(monkeypatch, ch, "x", y_ago=timedelta(days=1, hours=1))
    y = _as(monkeypatch, "y").label_set_id
    if again == "import":
        out = await app.handle_conversation_import(_import(ago=timedelta(days=1, hours=1)))
        assert (out.stored, out.reason, out.indexed) == (True, "duplicate", True)
    else:
        saved = await app.handle_conversation_save_message(
            ConversationSaveMessageInput(
                org="acme",
                namespace="team",
                agent="a",
                conversation_id="t",
                message_id="m1",
                role="user",
                content="the same words",
                user_id="y",
            )
        )
        assert (saved.indexed, saved.reason) == (True, "")
    assert await _live(ch, "conversation_embeddings FINAL") == [("y", y, 1)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_the_repair_walk_embeds_the_shadow_copy_it_walked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the repair walk reads a shadow turn across label sets: x's live copy,
    whose sibling under the same msg_id was undone, would read as tombstoned and never get
    its vector, and a repair would embed the latest copy's text, another reader's."""
    from server.knowledge.workers import conversation_embed_repair

    ch = _readers(monkeypatch, tmp_path)
    await ch.execute(
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " content, ts, user_id, label_set_id, tombstoned_at) VALUES"
        " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'what x said',"
        " '2026-01-01 10:00:00', 'x', 9, NULL),"
        " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'what y said',"
        " '2026-01-01 10:01:00', 'y', 7, '2026-01-02 00:00:00')"
    )
    walked = repo.WalkedTurn(datetime(2026, 1, 1, 10), "acme", SHADOW, "t", "a", "m1", "", "x", 9)
    assert await conversation_embed_repair._repair(walked) == "embedded"
    vectors = await ch.query_all(
        "SELECT user_id, label_set_id, content_excerpt FROM loom.conversation_embeddings FINAL"
    )
    assert [tuple(r.values()) for r in vectors] == [("x", 9, "what x said")]

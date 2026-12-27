"""A conversation turn drawn from per-item reads: the label its write stores
(`labels.turn_label`, over the faked world of `test_per_item_write`), and how
conversation.append, conversation.import and conversation.save_message store a turn of
that label in its namespace's derived shadow and answer its outcome
(`server.knowledge.app.conversations`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import instances, label_scope, request_work
from server.core.errors import DerivationPendingError, OverloadedError, ValidationError
from server.knowledge.api.models_conversations import (
    ConversationAppendInput,
    ConversationImportInput,
    ConversationSaveMessageInput,
)
from server.knowledge.app import conversations as app
from server.knowledge.store import conversations as repo
from server.knowledge.store.conversations import StoredEmbedding, StoredMessage
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from tests.unit import test_per_item_write as written
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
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

        async def home(org: str, namespace: str, agent: str, tid: str, mid: str) -> Any:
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


async def test_a_save_of_a_turn_drawn_from_a_read_is_kept_in_the_shadow(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_read(1)
    world.admitted = frozenset({P1})
    turns = _Turns(monkeypatch)
    mine = StoredMessage(
        role="assistant",
        content="A saved answer",
        run_id="-",
        ts=datetime(2026, 1, 1),
        owners=(P1,),
        tombstoned=False,
        unsaved=0,
        label_set_id=7,
    )
    store = _Store(monkeypatch, [None, mine], StoredEmbedding(current=0, unsaved=0, foreign=0))
    homes: list[str | None] = []

    async def home(org: str, namespace: str, *_a: Any) -> str | None:
        found = next((m.namespace for m, _ in store.appends), None)
        homes.append(found)
        return found

    monkeypatch.setattr(repo, "message_home", home)
    out = await app.handle_conversation_save_message(
        ConversationSaveMessageInput(
            org="acme",
            namespace="team",
            agent="client",
            conversation_id="c-1",
            message_id="m-1",
            role="assistant",
            content="A saved answer",
            user_id=P1,
        )
    )
    ((msg, _),) = store.appends
    [(_, _, label)] = turns.recorded
    assert (msg.namespace, msg.user_id, msg.label_set_id) == (SHADOW, P1, label.label_set_id)
    # its vector row is read under the stored turn's label set
    [vector] = store.embeddings
    assert (vector["namespace"], vector["label_set_id"]) == (SHADOW, 7)
    assert out.indexed is True and out.reason == ""
    assert out.withheld is not None and out.withheld.kept_in is not None
    assert homes == [None, None]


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
    " ts, user_id, label_set_id) VALUES"
    " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'kept', '2026-01-01 10:00:00', 'x', 9),"
    " ('acme', 'team~derived', 'a', 't', 'm1', 'user', 'labelled', '2026-01-01 10:01:00',"
    " 'r', 7)"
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
    request cannot read. A copy in the namespace is the turn's home whatever the shadow
    holds."""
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

"""The two passes' picks, the order rule, when a turn's wait for a slot starts, and who
owns an embedded file."""

from __future__ import annotations

import socket
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import T0, Backend
from loom_chat_app.store.base import (
    POSTED_MAX,
    NewTurn,
    Store,
    StoreUnavailable,
    Turn,
    posted_item,
    turn_id,
)
from loom_chat_app.store.embedded import EmbeddedStore

TTL = 30
OWNER = "SELECT value FROM chat_app_meta WHERE key = 'embedded_owner'"


def new(
    key: str, requester: str = "member-1", thread: str = "thread-1", seconds: int = 0
) -> NewTurn:
    return NewTurn(
        turn_id("testing", "workspace-1", "channel-1", key),
        "testing",
        "workspace-1",
        "channel-1",
        thread,
        key,
        requester,
        "mention",
        T0 + timedelta(seconds=seconds),
    )


async def admitted(store: Store, *turns: NewTurn) -> None:
    """Store the turns and run each one's admission pass."""
    for t in turns:
        assert await store.put(t)
        picked = await store.pick_stored("a", TTL)
        assert picked is not None and picked.turn_id == t.turn_id
        assert await store.mark_admitted(t.turn_id, "a")


async def row(store: Store, t: NewTurn) -> Turn:
    found = await store.turn(t.turn_id)
    assert found is not None
    return found


async def waited(backend: Backend, seconds: int) -> None:
    """Every open turn has waited `seconds` more for a slot."""
    backend.clock.advance(seconds)
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_turns SET queued_since = queued_since - make_interval(secs => $1) "
            "WHERE state IN ('stored', 'admitted')",
            float(seconds),
        )


async def test_put_stores_a_turn_once(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    assert not await store.put(q)
    stored = await row(store, q)
    assert (stored.state, stored.attempts, stored.requester) == ("stored", 0, "member-1")
    assert stored.posted_at == q.posted_at


async def test_the_admission_pick_takes_stored_turns_without_the_order_rule(store: Store) -> None:
    q1, q2 = new("m1"), new("m2", seconds=1)
    await admitted(store, q1)
    assert await store.put(q2)
    picked = await store.pick_stored("a", TTL)
    # Q1 is open and earlier in the same thread, yet Q2's admission pass runs.
    assert picked is not None and (picked.turn_id, picked.was) == (q2.turn_id, "stored")
    assert await store.pick_stored("a", TTL) is None  # never an admitted turn


async def test_the_answering_pick_takes_admitted_turns_in_order(store: Store) -> None:
    q1, q2, q3 = new("m1"), new("m2", seconds=1), new("m3", "member-2", seconds=2)
    await admitted(store, q2, q1, q3)  # Q2's row is written first, as a redelivery would
    first = await store.pick("a", TTL)
    assert first is not None and (first.turn_id, first.was) == (q1.turn_id, "admitted")
    # Q2 waits for Q1, the same requester's earlier turn; Q3 is another requester's.
    second = await store.pick("a", TTL)
    assert second is not None and second.turn_id == q3.turn_id
    assert await store.pick("a", TTL) is None
    await store.settle(
        q1.turn_id, "a", state="posted", outcome="ok", reason="", run_id="", request_id="", marks={}
    )
    third = await store.pick("a", TTL)
    assert third is not None and third.turn_id == q2.turn_id


async def test_the_answering_pick_skips_a_stored_turn(store: Store) -> None:
    assert await store.put(new("m1"))
    assert await store.pick("a", TTL) is None


async def test_the_admission_pass_is_not_an_attempt(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    picked = await store.pick_stored("a", TTL)
    assert picked is not None and picked.attempts == 1
    assert await store.mark_admitted(q.turn_id, "a")
    after = await row(store, q)
    assert (after.state, after.attempts, after.lease_holder, after.lease_until) == (
        "admitted",
        0,
        "",
        None,
    )
    assert not await store.mark_admitted(q.turn_id, "a")  # no lease left to end


async def test_earlier_open_is_what_holds_a_turn_back(store: Store) -> None:
    q1, q2, q3 = new("m1", seconds=5), new("m2", seconds=6), new("m3", "member-2", seconds=7)
    await admitted(store, q2, q3)
    assert not await store.earlier_open(await row(store, q2))
    # A redelivered earlier question is written later but holds Q2 back.
    await admitted(store, q1)
    assert await store.earlier_open(await row(store, q2))
    assert not await store.earlier_open(await row(store, q1))
    assert not await store.earlier_open(await row(store, q3))
    picked = [await store.pick("a", TTL), await store.pick("a", TTL), await store.pick("a", TTL)]
    assert [p.turn_id for p in picked if p] == [q1.turn_id, q3.turn_id]


async def test_add_posted_keeps_one_item_per_key_up_to_the_bound(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    item = posted_item("channel-1", "post-1", "message", "answer")
    await store.add_posted(q.turn_id, item)
    await store.add_posted(q.turn_id, item)
    assert (await row(store, q)).marks["posted"] == [item]
    for n in range(2, POSTED_MAX + 5):
        await store.add_posted(q.turn_id, posted_item("channel-1", f"post-{n}", "message", "note"))
    posted = (await row(store, q)).marks["posted"]
    assert len(posted) == POSTED_MAX and posted[0] == item


async def test_clear_posted_forgets_only_the_posts_it_names(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    answer = posted_item("channel-1", "post-1", "message", "answer")
    chart = posted_item("", "file-2", "file", "chart")
    await store.add_posted(q.turn_id, answer)
    await store.add_posted(q.turn_id, chart)
    # The chart was recorded after the delete read the record: it stays for the next read.
    await store.clear_posted(q.turn_id, ["post-1"])
    assert (await row(store, q)).marks["posted"] == [chart]
    await store.clear_posted(q.turn_id, ["file-2", "post-9"])
    assert (await row(store, q)).marks["posted"] == []


async def test_set_request_id_keeps_the_first_id_so_every_setter_agrees(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    assert await store.set_request_id(q.turn_id, "chat-first") == "chat-first"
    assert await store.set_request_id(q.turn_id, "chat-second") == "chat-first"
    assert (await row(store, q)).request_id == "chat-first"


async def test_a_fence_takes_back_a_lapsed_lease_but_not_a_live_one(
    store: Store, backend: Backend
) -> None:
    q = new("m1")
    await admitted(store, q)
    assert await store.pick("a", TTL) is not None
    assert not await store.fence(q.turn_id, "b", TTL)
    assert await store.fence(q.turn_id, "a", TTL)
    await backend.lapse_leases()
    assert await store.fence(q.turn_id, "b", TTL)
    assert (await row(store, q)).lease_holder == "b"


async def test_renew_extends_only_the_holders_leases(store: Store) -> None:
    q1, q2 = new("m1"), new("m2", "member-2")
    await admitted(store, q1, q2)
    assert await store.pick("a", TTL) is not None
    assert await store.pick("b", TTL) is not None
    assert await store.renew([q1.turn_id, q2.turn_id], "a", TTL) == {q1.turn_id}
    assert await store.renew([], "a", TTL) == set()


async def test_put_sets_the_wait_the_passes_keep_and_settle_clears(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    put = await row(store, q)
    assert put.queued_since == put.created_at
    assert await store.pick_stored("a", TTL) is not None
    assert (await row(store, q)).queued_since == put.queued_since
    assert await store.mark_admitted(q.turn_id, "a")
    assert (await row(store, q)).queued_since == put.queued_since
    assert await store.pick("a", TTL) is not None
    assert (await row(store, q)).queued_since == put.queued_since
    assert await store.settle(
        q.turn_id, "a", state="posted", outcome="ok", reason="", run_id="", request_id="", marks={}
    )
    assert (await row(store, q)).queued_since is None


@pytest.mark.parametrize("ending", ["settle", "requeue", "reap"])
async def test_an_ended_turn_restarts_the_wait_of_the_requesters_later_turns(
    store: Store, backend: Backend, ending: str
) -> None:
    q1, q2, q3 = new("m1"), new("m2", seconds=1), new("m3", "member-2", seconds=2)
    await admitted(store, q1, q2, q3)
    before = {t.turn_id: (await row(store, t)).queued_since for t in (q2, q3)}
    assert await store.pick("a", TTL) is not None  # Q1
    backend.clock.advance(1)
    if ending == "settle":
        assert await store.settle(
            q1.turn_id,
            "a",
            state="failed",
            outcome="error",
            reason="x",
            run_id="",
            request_id="",
            marks={},
        )
    elif ending == "requeue":
        to = await store.requeue(
            q1.turn_id, "a", to="stored", counted=True, delay_s=0, reason="x", max_attempts=1
        )
        assert to == "dead"
    else:
        await backend.lapse_leases()
        assert await store.reap(max_attempts=1) == [(q1.turn_id, "dead")]
    ended = await row(store, q1)
    assert (await row(store, q2)).queued_since == ended.updated_at != before[q2.turn_id]
    assert (await row(store, q3)).queued_since == before[q3.turn_id]


async def test_a_retry_waits_from_its_next_attempt(store: Store, backend: Backend) -> None:
    q = new("m1")
    await admitted(store, q)
    assert await store.pick("a", TTL) is not None
    to = await store.requeue(
        q.turn_id, "a", to="admitted", counted=True, delay_s=5, reason="busy", max_attempts=5
    )
    assert to == "admitted"
    retried = await row(store, q)
    assert retried.queued_since == retried.next_attempt_at
    assert retried.next_attempt_at - retried.updated_at == timedelta(seconds=5)
    assert (retried.attempts, retried.reason) == (1, "busy")
    await backend.make_due()
    assert await store.pick("a", TTL) is not None
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(q.turn_id, "stored")]
    reaped = await row(store, q)
    assert reaped.queued_since == reaped.next_attempt_at
    assert (reaped.state, reaped.reason) == ("stored", "lease_lapsed")


async def test_an_uncounted_requeue_gives_the_attempt_back(store: Store) -> None:
    q = new("m1")
    await admitted(store, q)
    assert await store.pick("a", TTL) is not None
    to = await store.requeue(
        q.turn_id, "a", to="admitted", counted=False, delay_s=0, reason="drained", max_attempts=1
    )
    assert to == "admitted"
    assert (await row(store, q)).attempts == 0


async def test_replay_restarts_a_dead_turn(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    assert await store.pick_stored("a", TTL) is not None
    assert (
        await store.requeue(
            q.turn_id, "a", to="stored", counted=True, delay_s=0, reason="x", max_attempts=1
        )
        == "dead"
    )
    assert [t.turn_id for t in await store.dead(10)] == [q.turn_id]
    assert await store.replay(q.turn_id)
    replayed = await row(store, q)
    assert (replayed.state, replayed.attempts, replayed.reason) == ("stored", 0, "replayed")
    assert replayed.queued_since == replayed.updated_at
    assert not await store.replay(q.turn_id)


async def test_a_kept_requeue_holds_the_put_time_and_gives_the_attempt_back(
    store: Store, backend: Backend
) -> None:
    q = new("m1")
    await admitted(store, q)
    put_time = (await row(store, q)).queued_since
    picked = await store.pick("a", TTL)
    assert picked is not None and picked.attempts == 1
    assert await store.requeue_kept(
        q.turn_id, "a", retry_after_s=5, queue_wait_s=30, reason="overloaded"
    )
    waiting = await row(store, q)
    assert (waiting.state, waiting.attempts, waiting.reason, waiting.lease_holder) == (
        "admitted",
        0,
        "overloaded",
        "",
    )
    assert waiting.queued_since == put_time
    # Not due before Loom's wait ends.
    assert waiting.next_attempt_at - waiting.updated_at == timedelta(seconds=5)
    assert await store.pick("a", TTL) is None
    await backend.make_due()
    again = await store.pick("a", TTL)
    assert again is not None and again.attempts == 1
    assert (await row(store, q)).queued_since == put_time


@pytest.mark.parametrize(("retry_after_s", "kept"), [(3, True), (5, False)])
async def test_a_kept_requeue_is_refused_once_the_retry_would_end_past_the_wait(
    store: Store, backend: Backend, retry_after_s: float, kept: bool
) -> None:
    q = new("m1")
    await admitted(store, q)
    # The wait for a slot began 26 s ago: 4 s of a 30 s wait remain.
    if backend.kind == "postgres":
        await backend.pg("UPDATE chat_turns SET queued_since = queued_since - interval '26 s'")
    else:
        backend.clock.advance(26)
    assert await store.pick("a", TTL) is not None
    assert (
        await store.requeue_kept(
            q.turn_id, "a", retry_after_s=retry_after_s, queue_wait_s=30, reason="overloaded"
        )
        is kept
    )
    after = await row(store, q)
    assert (after.state, after.attempts) == (("admitted", 0) if kept else ("running", 1))


async def test_a_kept_requeue_after_the_lease_was_lost_changes_nothing(
    store: Store, backend: Backend
) -> None:
    q = new("m1")
    await admitted(store, q)
    assert await store.pick("a", TTL) is not None
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(q.turn_id, "stored")]
    assert await store.pick_stored("b", TTL) is not None
    assert not await store.requeue_kept(
        q.turn_id, "a", retry_after_s=0, queue_wait_s=30, reason="overloaded"
    )
    taken = await row(store, q)
    assert (taken.state, taken.lease_holder) == ("running", "b")


async def test_counts_and_due_report_the_turns_by_state_and_those_due(
    store: Store, backend: Backend
) -> None:
    await admitted(store, new("m1"))
    assert await store.put(new("m2", "member-2"))
    backend.clock.advance(10)
    if backend.kind == "postgres":
        await backend.pg("UPDATE chat_turns SET next_attempt_at = now() - interval '10 seconds'")
    assert dict((await store.counts()).by_state) == {"admitted": 1, "stored": 1}
    due = await store.due()
    assert due.turns == 2 and due.oldest_s >= 9


async def test_the_slot_wait_leaves_out_a_turn_held_back_and_a_retry_not_yet_due(
    store: Store, backend: Backend
) -> None:
    q1, q2, q3 = new("m1"), new("m2", seconds=1), new("m3", "member-2", seconds=2)
    await admitted(store, q1, q2)
    assert await store.pick("a", TTL) is not None  # Q1, which holds Q2 back
    await waited(backend, 20)
    assert await store.slot_wait() == 0.0
    # A retry waits for its next attempt first.
    to = await store.requeue(
        q1.turn_id, "a", to="admitted", counted=True, delay_s=5, reason="busy", max_attempts=5
    )
    assert to == "admitted"
    assert await store.slot_wait() == 0.0
    await admitted(store, q3)
    await waited(backend, 10)
    assert 10 <= await store.slot_wait() < 15


async def test_the_embedded_store_refuses_a_sqlite_without_strict_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 36, 0))
    with pytest.raises(StoreUnavailable, match="embedded_sqlite_too_old"):
        await EmbeddedStore(tmp_path / "turns.db").open()
    assert not (tmp_path / "turns.db").exists()


class BusyCommit:
    """A connection whose COMMIT fails busy and leaves the transaction open, as SQLite's
    does."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql == "COMMIT":
            busy = sqlite3.OperationalError("database is locked")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            busy.sqlite_errorname = "SQLITE_BUSY"
            raise busy
        return self.db.execute(sql, *args)

    @property
    def in_transaction(self) -> bool:
        return self.db.in_transaction


async def test_a_failed_commit_is_rolled_back_and_the_next_call_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EmbeddedStore(tmp_path / "turns.db")
    await store.open()
    try:
        db = store._db
        assert db is not None
        monkeypatch.setattr(store, "_db", BusyCommit(db))
        with pytest.raises(StoreUnavailable, match="SQLITE_BUSY"):
            await store.put(new("m1"))
        monkeypatch.setattr(store, "_db", db)
        assert await store.put(new("m1"))  # the failed one left no row
    finally:
        await store.close()


async def test_ping_answers_on_an_open_store(store: Store) -> None:
    await store.ping()


async def test_one_process_at_a_time_owns_an_embedded_file(store: Store, backend: Backend) -> None:
    assert await store.take_owner()
    assert await store.take_owner()  # held for the process's life
    if backend.kind != "embedded":
        return  # every replica shares a Postgres store
    assert backend.path is not None
    second = EmbeddedStore(backend.path)
    await second.open()
    try:
        assert not await second.take_owner()
        assert [r["value"] for r in backend.lite(OWNER)] == [socket.gethostname()]
        await store.close()
        assert await second.take_owner()
    finally:
        await second.close()


async def test_set_delivery_records_where_the_answer_went_and_keeps_it(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    assert (await row(store, q)).delivery == "thread"
    assert await store.pick_stored("a", TTL) is not None
    assert await store.set_delivery(q.turn_id, "a", "asker")
    landed = {"dm_conversation": "D1", "dm_message_key": "171.2"}
    assert await store.set_delivery(q.turn_id, "a", "asker", **landed)
    # A later call that names no direct message keeps the one recorded.
    assert await store.set_delivery(q.turn_id, "a", "asker")
    stored = await row(store, q)
    assert (stored.delivery, stored.dm_conversation, stored.dm_message_key) == (
        "asker",
        "D1",
        "171.2",
    )


async def test_set_delivery_writes_only_under_the_turns_lease(store: Store) -> None:
    q = new("m1")
    assert await store.put(q)
    assert not await store.set_delivery(q.turn_id, "a", "asker")  # not running
    assert await store.pick_stored("a", TTL) is not None
    assert not await store.set_delivery(q.turn_id, "b", "asker")
    assert (await row(store, q)).delivery == "thread"


async def test_turn_by_dm_finds_the_turn_whose_answer_is_that_direct_message(
    store: Store,
) -> None:
    q, other = new("m1"), new("m2")
    assert await store.put(q)
    assert await store.pick_stored("a", TTL) is not None
    landed = {"dm_conversation": "D1", "dm_message_key": "171.2"}
    assert await store.set_delivery(q.turn_id, "a", "asker", **landed)
    assert await store.put(other)
    found = await store.turn_by_dm("testing", "workspace-1", "D1", "171.2")
    assert found is not None and found.turn_id == q.turn_id
    assert await store.turn_by_dm("testing", "workspace-1", "D1", "171.3") is None
    assert await store.turn_by_dm("testing", "workspace-2", "D1", "171.2") is None
    # A turn whose answer went nowhere direct is never found by an empty key.
    assert await store.turn_by_dm("testing", "workspace-1", "", "") is None


async def older_meta(backend: Backend, seconds: int) -> None:
    """Every meta row written `seconds` earlier, as if that much time passed."""
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_app_meta SET updated_at = updated_at - make_interval(secs => $1)",
            seconds,
        )
    else:
        backend.clock.advance(seconds)


async def test_a_meta_claim_is_taken_once_until_dropped_or_released(
    store: Store, backend: Backend
) -> None:
    assert await store.meta_claim("alerted:kind:a")
    assert not await store.meta_claim("alerted:kind:a")
    await store.meta_delete(["alerted:kind:a"])
    assert await store.meta_claim("alerted:kind:a")
    assert await store.meta_claim("alerted:kind:b")
    assert await store.meta_claim("alerted:kind:c")
    assert await store.meta_claim("alerted:other:a")
    await store.meta_delete(["alerted:kind:a", "alerted:kind:b"])
    assert await store.meta_claim("alerted:kind:a")
    assert await store.meta_claim("alerted:kind:b")
    await store.meta_release("alerted:kind:", keep=["alerted:kind:b"])
    assert await store.meta_claim("alerted:kind:a")
    assert not await store.meta_claim("alerted:kind:b")
    assert await store.meta_claim("alerted:kind:c")
    assert not await store.meta_claim("alerted:other:a")
    # Only the keys written at least that long ago go.
    await older_meta(backend, 600)
    assert await store.meta_claim("alerted:kind:d")
    await store.meta_release("alerted:kind:", keep=["alerted:kind:b"], older_than_s=600)
    assert await store.meta_claim("alerted:kind:a")
    assert not await store.meta_claim("alerted:kind:b")
    assert not await store.meta_claim("alerted:kind:d")


async def test_a_meta_lease_is_held_for_its_period(store: Store, backend: Backend) -> None:
    assert await store.meta_lease("lease:a", "replica-a", 600)
    assert not await store.meta_lease("lease:a", "replica-b", 600)
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_app_meta SET updated_at = updated_at - interval '601 seconds' "
            "WHERE key = 'lease:a'"
        )
    else:
        backend.clock.advance(601)
    assert await store.meta_lease("lease:a", "replica-b", 600)
    assert await store.meta_get("lease:a") == "replica-b"


async def test_a_meta_lease_its_holder_renews_starts_its_period_again(
    store: Store, backend: Backend
) -> None:
    assert await store.meta_lease("lease:a", "replica-a", 600)
    assert not await store.meta_renew("lease:a", "replica-b")
    await older_meta(backend, 500)
    assert await store.meta_renew("lease:a", "replica-a")
    await older_meta(backend, 500)
    # Taken a thousand seconds ago, but renewed half way.
    assert await store.meta_lease_held("lease:a", 600)
    assert not await store.meta_lease("lease:a", "replica-b", 600)
    assert not await store.meta_renew("lease:missing", "replica-a")
    await older_meta(backend, 101)
    assert not await store.meta_lease_held("lease:a", 600)
    assert not await store.meta_lease_held("lease:missing", 600)


async def test_a_meta_lease_is_released_only_by_its_holder(store: Store) -> None:
    assert await store.meta_lease("lease:a", "replica-a", 600)
    await store.meta_release_lease("lease:a", "replica-b")
    assert await store.meta_get("lease:a") == "replica-a"
    await store.meta_release_lease("lease:a", "replica-a")
    assert await store.meta_lease("lease:a", "replica-b", 600)


async def test_meta_put_writes_a_value_meta_get_reads(store: Store) -> None:
    assert await store.meta_get("group_check:group:staff") is None
    await store.meta_put("group_check:group:staff", '{"outside": 1}')
    await store.meta_put("group_check:group:staff", '{"outside": 0}')
    assert await store.meta_get("group_check:group:staff") == '{"outside": 0}'

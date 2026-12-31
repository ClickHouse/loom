"""Pending batches' turns that speak to the question reach
the synthesis window as raw rows; nothing pending, nothing matching, or a
failed read leaves the answer as it was."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.context import current_auth
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, read_filters_bound
from server.knowledge.store import conversations as conversation_repo
from server.memory.app import pending_evidence as P
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.session_reach_fakes import every_session, read_for_a_group, reader_of


def _batch(
    qid: str, sid: str, msgs: list[tuple[str, str]], enq: str = "2026-09-12 15:00:00"
) -> dict:
    return {
        "queue_id": qid,
        "session_id": sid,
        "enqueued_at": enq,
        "payload": json.dumps(
            {"session_id": sid, "messages": [{"role": r, "content": c} for r, c in msgs]}
        ),
    }


def test_rank_picks_the_turns_that_share_words_with_the_question() -> None:
    batches = [
        _batch(
            "q1",
            "ns:s9",
            [
                ("user", "Let us decide: the cache should be an LRU with a 512 MB cap."),
                ("assistant", "Noted, LRU cache with a 512 MB cap."),
                ("user", "Also lunch is at noon."),
            ],
        ),
        _batch("q2", "ns:s10", [("user", "The deploy window moved to Friday.")]),
    ]
    turns = P.rank_pending_turns("What did we decide about the cache cap?", batches, max_turns=3)
    assert [t.index for t in turns] == [0, 1]
    assert (
        turns[0].queue_id == "q1"
        and turns[0].session_id == "ns:s9"
        and turns[0].score > turns[1].score
    )
    # a turn sharing one word is not evidence
    lunch = P.rank_pending_turns("Is lunch at noon?", batches, min_overlap=2)
    assert lunch[0].content.startswith("Also lunch")
    assert P.rank_pending_turns("cache", batches) == [] or all(
        t.score >= 1 for t in P.rank_pending_turns("cache", batches)
    )
    assert P.rank_pending_turns("", batches) == []
    # a malformed payload is skipped, not raised, and named
    with degradations.unit():
        broken = [{"queue_id": "x", "payload": "{not json"}]
        assert P.rank_pending_turns("cache cap", broken) == []
        assert degradations.current() == ["memory.ask: pending_batch_dropped (JSONDecodeError)"]
    for payload in ('{"messages": "hi"}', "[1]"):
        with degradations.unit():
            other = [{"queue_id": "x", "payload": payload}]
            assert P.rank_pending_turns("cache cap", other) == []
            assert degradations.current() == [
                "memory.ask: pending_batch_dropped (messages is not a list)"
            ]


def test_hits_carry_key_source_session_and_label() -> None:
    turns = P.rank_pending_turns(
        "cache cap", [_batch("q1", "ns:s9", [("user", "the cache cap is 512 MB")])]
    )
    (h,) = P.pending_hits(turns, namespace="ns")
    assert h.memory_key == "pending:q1:0" and h.source == "pending"
    assert h.session_id == "ns:s9" and h.namespace == "ns"
    assert h.content_excerpt.startswith("[user] the cache cap")
    assert h.created_at == "2026-09-12 15:00:00"


async def _pending_for(question: str) -> list[Any]:
    return await P.pending_evidence_for(
        question,
        org="o",
        namespace="n",
        agent="a",
        user_id=None,
        held_out=True,
        session_id=None,
        session_ids=[],
    )


@pytest.mark.asyncio
async def test_pending_evidence_for_is_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(**kw):
        raise RuntimeError("ch down")

    monkeypatch.setattr(P, "session_reach", every_session)
    monkeypatch.setattr(P, "pending_batches", _boom)
    assert await _pending_for("q") == []

    async def _none(**kw):
        return []

    monkeypatch.setattr(P, "pending_batches", _none)
    assert await _pending_for("q") == []


def test_settings_and_output_field() -> None:
    from server.memory.api.models_ask import MemoryAskOutput
    from server.settings import Settings

    s = Settings()
    assert s.memory_ask_pending_evidence_turns == 5 and s.memory_ask_pending_evidence_batches == 20
    assert MemoryAskOutput(answer="x", pending_evidence=2).pending_evidence == 2


# ---- the waiting turns a caller reads, on clickhouse-local -------------------

ORG, TEAM = "acme", "team"
CAP_QUESTION = "what is the cache cap?"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _queued(
    queue_id: str,
    *,
    session: str,
    owner: str,
    enqueuer: str = "",
    user: str = "u1",
    days_ago: int = 0,
    declared: str = "",
) -> str:
    """A batch of `team` waiting for extraction, queued `days_ago` days ago in `session`
    for `user`, whose request was stamped with the session owner `owner` and the enqueuer
    `enqueuer` ('' for none) and declared the class `declared` ('' for none)."""
    request: dict[str, Any] = {
        "session_id": session,
        "messages": [{"role": "user", "content": f"we set the cache cap in {queue_id}"}],
    }
    if declared:
        request["source_class"] = declared
    if owner:
        request["session_owner"] = owner
    if enqueuer:
        request["enqueued_by"] = enqueuer
    return (
        "INSERT INTO loom.memory_extraction_queue (org, namespace, agent, user_id, session_id,"
        " queue_id, payload, message_count, content_chars, status, enqueued_at, version) VALUES"
        f" ('{ORG}', '{TEAM}', 'a', '{user}', '{session}', '{queue_id}',"
        f" '{json.dumps(request)}', 1, 30, 'pending', now64(3) - toIntervalDay({days_ago}), 1)"
    )


async def _waiting_read(
    *batches: str,
    max_batches: int = 20,
    held: bool = True,
    session: str | None = None,
    sessions: tuple[str, ...] = (),
) -> list[str]:
    """The keys of the waiting turns the ask's read hands the pool, over a queue that
    holds `batches`, of which it reads the newest `max_batches`; `held` is whether the
    ask holds `external` rows out of its pool, and `session` and `sessions` what the ask
    is bounded to."""
    hits = await P.pending_evidence_for(
        CAP_QUESTION,
        org=ORG,
        namespace=TEAM,
        agent=None,
        user_id=None,
        held_out=held,
        max_batches=max_batches,
        ch=LocalCH(ddl("memory_extraction_queue"), *batches),
        session_id=session,
        session_ids=list(sessions),
    )
    return sorted(h.memory_key for h in hits)


@needs_clickhouse
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_a_waiting_turn_is_read_inside_the_callers_session_reach(
    monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The waiting-batch statement run on the table. In a namespace that is not the
    caller's own and does not record conversations, the caller reads the turns of the
    batch stamped with its own token as the owner, and of the batch stamped with no owner
    that its token queued, as the replay stamps a batch's turns. It reads neither another
    owner's batch, whoever queued it, nor a batch with no owner that another token or
    none queued. Where the namespace records conversations it reads all five. Fails when
    a waiting turn outside the caller's session reach joins the pool."""
    other = "process:sa:other"
    with reader_of(monkeypatch, ORG, TEAM, recording=recording) as me:
        read = await _waiting_read(
            _queued("q1", session="s1", owner=me),
            _queued("q2", session="s2", owner=other, enqueuer=me),
            _queued("q3", session="s3", owner=""),
            _queued("q4", session="s4", owner="", enqueuer=me),
            _queued("q5", session="s5", owner="", enqueuer=other),
        )
    mine = ["pending:q1:0", "pending:q4:0"]
    assert read == ([f"pending:q{n}:0" for n in range(1, 6)] if recording else mine)


@needs_clickhouse
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_a_waiting_turn_for_an_audience_is_read_only_where_every_session_is_read(
    monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The waiting-batch statement run on the table. Read for an audience that narrows
    it, the turns of a batch the caller's own token owns are not read in a namespace that
    is not the caller's own and does not record conversations, where only a session's
    writers read it. Where the namespace records conversations every reader reads every
    session, so the caller's batch and another owner's are both read. Either way the read
    holds the rows of no one user, so a batch queued for a user is not read, and the
    turns left out are no degradation of the answer. Fails when an ask for an audience
    reads the caller's own sessions."""
    with reader_of(monkeypatch, ORG, TEAM, recording=recording) as me:
        batches = (
            _queued("q1", session="s1", owner=me, user="-"),
            _queued("q2", session="s2", owner="process:sa:other", user="-"),
            _queued("q3", session="s3", owner=me),
        )
        alone = await _waiting_read(*batches)
        with read_for_a_group(ORG), degradations.unit():
            for_a_group = await _waiting_read(*batches)
            noted = degradations.current()
    every = ["pending:q1:0", "pending:q2:0", "pending:q3:0"]
    assert alone == (every if recording else ["pending:q1:0", "pending:q3:0"])
    assert for_a_group == (["pending:q1:0", "pending:q2:0"] if recording else [])
    assert noted == []


@needs_clickhouse
@pytest.mark.parametrize(
    ("scope", "read"),
    [
        (ReadFilters("own_session", "u1", "s1"), ["pending:q1:0"]),
        (ReadFilters("own_user", "u1", None), ["pending:q1:0", "pending:q2:0"]),
        (WHOLE_NAMESPACE, ["pending:q1:0", "pending:q2:0", "pending:q3:0"]),
    ],
    ids=["own_session", "own_user", "namespace"],
)
async def test_a_waiting_turn_is_read_inside_the_requests_read_scope(
    monkeypatch: pytest.MonkeyPatch, scope: ReadFilters, read: list[str]
) -> None:
    """The waiting-batch statement run on the table, where the caller reads every
    session: a token bounded to its session reads that session's waiting turns alone, one
    bounded to its user that user's, and a namespace-scoped token every user's. Fails when
    a token bounded to one session reads the same user's other session."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        with read_filters_bound(current_auth(), scope):
            got = await _waiting_read(
                _queued("q1", session="s1", owner=me),
                _queued("q2", session="s2", owner=me),
                _queued("q3", session="s3", owner=me, user="u2"),
            )
    assert got == read


@needs_clickhouse
@pytest.mark.parametrize(
    ("days", "read"),
    [(7, ["pending:q2:0"]), (0, ["pending:q1:0", "pending:q2:0"])],
    ids=["window", "no_window"],
)
async def test_a_batch_queued_before_the_retention_window_is_not_read(
    monkeypatch: pytest.MonkeyPatch, days: int, read: list[str]
) -> None:
    """The waiting-batch statement run on the table: a batch queued before its
    namespace's retention window starts is left out, as a turn said before it is, and a
    namespace with no window reads every waiting batch. Fails when a batch older than the
    window joins the pool."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True, days=days) as me:
        got = await _waiting_read(
            _queued("q1", session="s1", owner=me, days_ago=10),
            _queued("q2", session="s2", owner=me, days_ago=1),
        )
    assert got == read


@needs_clickhouse
async def test_the_waiting_read_is_limited_to_batches_inside_the_callers_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The waiting-batch statement run on the table, limited to one batch, newest first,
    where the caller reads only its own sessions: its own batch is that one, though
    another owner's batch was queued after it. Fails when the limit counts a batch
    outside the caller's session reach."""
    with reader_of(monkeypatch, ORG, TEAM, recording=False) as me:
        read = await _waiting_read(
            _queued("q1", session="s1", owner=me, days_ago=2),
            _queued("q2", session="s2", owner="process:sa:other", days_ago=1),
            max_batches=1,
        )
    assert read == ["pending:q1:0"]


@needs_clickhouse
@pytest.mark.parametrize("held", [True, False], ids=["hold_on", "hold_off"])
async def test_a_held_waiting_batch_takes_none_of_the_batches_the_read_is_limited_to(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """The waiting-batch statement run on the table, limited to the newest 20 batches.
    While the ask holds `external` rows out of its pool, a batch that declared `external`
    is none of them: the one batch that declared nothing, queued before 20 such batches,
    is read, and no turn of theirs is. With the hold off the newest 20 are read, whatever
    they declared, and the older batch is past the limit. Fails when the held batches
    fill the read."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        pages = [
            _queued(f"p{i:02d}", session=f"p{i}", owner=me, days_ago=1, declared="external")
            for i in range(20)
        ]
        read = await _waiting_read(
            *pages, _queued("q1", session="s1", owner=me, days_ago=2), held=held
        )
    # The pool takes the five best turns: with the hold off, of the newest 20 batches.
    assert read == (["pending:q1:0"] if held else [f"pending:p{i:02d}:0" for i in range(5)])


@needs_clickhouse
@pytest.mark.parametrize(
    "declared",
    ["imported", "derived", "asserted", "mystery", ""],
    ids=["imported", "derived", "asserted", "unknown", "none"],
)
async def test_the_waiting_read_keeps_a_batch_of_any_other_class_under_the_hold(
    monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    """The waiting-batch statement run on the table under the hold: a batch that declared
    a class other than `external`, one Loom does not know or none is read."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        read = await _waiting_read(_queued("q1", session="s1", owner=me, declared=declared))
    assert read == ["pending:q1:0"]


async def test_no_waiting_turn_is_read_when_the_reach_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace directory that cannot be read gives the ask no waiting turn and names
    the drop: the reach decides whose turns are read, so the read never runs without it."""

    async def unread(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    async def never(**_: Any) -> list[dict[str, Any]]:
        raise AssertionError("no waiting turn is read without the caller's reach")

    monkeypatch.setattr(conversation_repo, "session_reach_rows", unread)
    monkeypatch.setattr(P, "pending_batches", never)
    with degradations.unit():
        assert await _pending_for("q") == []
        assert degradations.current() == [
            "memory.ask: pending_evidence_dropped"
            " (BACKEND_UNAVAILABLE: the namespace directory could not be read)"
        ]


# ---- the session an ask is bounded to ----------------------------------------


@needs_clickhouse
@pytest.mark.parametrize(
    ("bound", "read"),
    [
        ({}, ["pending:q1:0", "pending:q2:0", "pending:q3:0"]),
        ({"session": "s1"}, ["pending:q1:0"]),
        ({"sessions": ("s1", "s3")}, ["pending:q1:0", "pending:q3:0"]),
        ({"session": "s2", "sessions": ("s1", "s2")}, ["pending:q2:0"]),
        ({"session": "s9"}, []),
    ],
    ids=["unbounded", "session", "session_set", "both", "another_session"],
)
async def test_a_waiting_turn_is_read_inside_the_sessions_the_ask_is_bounded_to(
    monkeypatch: pytest.MonkeyPatch, bound: dict[str, Any], read: list[str]
) -> None:
    """The waiting-batch statement run on the table, where the caller reads every
    session: an ask bounded to a session, to a set of sessions or to both reads the
    waiting turns of those sessions alone, and one bounded to neither every session's.
    Fails when a waiting turn of another session joins the pool."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        got = await _waiting_read(
            _queued("q1", session="s1", owner=me),
            _queued("q2", session="s2", owner=me),
            _queued("q3", session="s3", owner=me),
            **bound,
        )
    assert got == read


async def test_the_waiting_reads_refuse_a_call_that_names_no_session_bound() -> None:
    """The session bounds are required keywords of the read and of the hits built from
    it: a caller that names neither fails at the call instead of reading every session's
    batches."""
    with pytest.raises(TypeError, match="session_id"):
        await P.pending_batches(
            org=ORG, namespace=TEAM, scope=WHOLE_NAMESPACE, reach=None, held_out=True
        )
    with pytest.raises(TypeError, match="session_id"):
        await P.pending_evidence_for(
            CAP_QUESTION, org=ORG, namespace=TEAM, agent=None, user_id=None, held_out=True
        )

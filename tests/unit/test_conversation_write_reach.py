"""conversation.update, conversation.create and conversation.compact inside the caller's
session reach: where the caller reads only their own sessions (a shared namespace whose
Record conversations switch is off) and administers nothing, a thread that holds none of
their live turns is answered as a missing one and nothing is written, as
`conversation.get` and `conversation.delete` answer it; an admin of the namespace and a
caller who reads every session act as before."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core import pg
from server.knowledge.api.models_conversations import (
    ConversationCompactInput,
    ConversationCreateInput,
    ConversationUpdateInput,
)
from server.knowledge.app import conversations as app
from server.knowledge.app import thread_heads
from server.knowledge.store import conversations as conversation_repo
from server.knowledge.store import pg_threads, session_lexical
from server.llm.client import LLMResult
from tests.unit.ch_fake import ConversationsCH
from tests.unit.session_reach_fakes import everyone, mine_only

ORG, NS, TID = "acme", "team", "t-1"
ANA, BEN = "human:ana@example.com", "human:ben@example.com"
T0 = datetime(2026, 9, 1, 12, 0, 0)
HEAD = {
    "thread_id": TID,
    "title": "Ana's rollout plan",
    "metadata": '{"owner": "ana"}',
    "run_id": "run-a",
    "user_id": "-",
    "agent": "a",
    "created_at": T0,
    "updated_at": T0,
}


@pytest.fixture(autouse=True)
def _saved_write_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Ben calls in `NS`, reading only his own sessions and no admin of it unless the world
    says so. The thread `TID` holds a head (`head`) and live turns by `turns_by`; writes
    are recorded."""
    state: dict[str, Any] = {
        "admin": False,
        "everyone": False,
        "head": dict(HEAD),
        "turns_by": {ANA},
        "thread_rows": [],
        "pg_updates": [],
        "pg_creates": [],
        "unverified": 0,
    }

    async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
        return state["admin"]

    async def session_reach(org: str, namespaces: list[str]) -> Any:
        return everyone(*namespaces) if state["everyone"] else mine_only(NS, me=BEN)

    async def live_threads(org: str, ns: str, tids: list[str], *, reach: Any, **_: Any) -> set:
        mine = set(reach.mine) & state["turns_by"]
        return set(tids) if reach.by_ns[ns].everyone and state["turns_by"] or mine else set()

    async def fetch_thread(org: str, ns: str, agent: Any, tid: str, **_: Any) -> Any:
        return state["head"]

    async def insert_thread(row: dict[str, Any], **_: Any) -> None:
        state["thread_rows"].append(row)

    async def session_writers(org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        held = {pair: set(state["turns_by"]) for pair in pairs if state["turns_by"]}
        return session_lexical.SessionWriters(held, {})

    async def pg_update(*a: Any, **kw: Any) -> Any:
        state["pg_updates"].append((a, kw))
        return None if state["head"] is None else _pg_head()

    async def pg_create(*a: Any, **kw: Any) -> Any:
        state["pg_creates"].append((a, kw))
        return _pg_head()

    def noted() -> None:
        state["unverified"] += 1

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(app, "session_reach", session_reach)
    monkeypatch.setattr(app, "note_answered_unverified", noted)
    monkeypatch.setattr(conversation_repo, "live_threads", live_threads)
    monkeypatch.setattr(conversation_repo, "fetch_thread", fetch_thread)
    monkeypatch.setattr(thread_heads, "fetch_thread", fetch_thread)
    monkeypatch.setattr(conversation_repo, "insert_thread", insert_thread)
    monkeypatch.setattr(session_lexical, "session_writers", session_writers)
    monkeypatch.setattr(pg_threads, "update", pg_update)
    monkeypatch.setattr(pg_threads, "create", pg_create)
    return state


def _pg_head() -> pg_threads.Head:
    from datetime import UTC

    at = T0.replace(tzinfo=UTC)
    return pg_threads.Head(ORG, NS, TID, "a", "x", "{}", "-", "-", at, at, False)


def _update(title: str = "Ben's title") -> Any:
    return asyncio.run(
        app.handle_conversation_update(
            ConversationUpdateInput(org=ORG, namespace=NS, agent="a", thread_id=TID, title=title)
        )
    )


def _create(title: str = "Ben's title") -> Any:
    return asyncio.run(
        app.handle_conversation_create(
            ConversationCreateInput(org=ORG, namespace=NS, agent="a", thread_id=TID, title=title)
        )
    )


# ============================================================
# conversation.update
# ============================================================


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_an_update_of_a_thread_holding_none_of_the_callers_turns_answers_as_missing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Ana's thread holds a head and her turns alone: Ben's update answers what a thread
    id nothing holds answers, and neither store's head is written."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    hidden = _update()
    world["head"], world["turns_by"] = None, set()
    missing = _update()
    assert hidden.model_dump() == missing.model_dump()
    assert (hidden.updated, hidden.updated_at) == (False, None)
    assert world["thread_rows"] == [] and world["pg_updates"] == []


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("who", ["writer of a turn", "admin", "reader of every session"])
def test_an_update_by_a_caller_the_thread_opens_to_writes_the_head(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, authority: str, who: str
) -> None:
    """The positive controls: a thread holding one of Ben's turns, a thread of the
    namespace Ben administers, and one of a namespace where he reads every session."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    if who == "writer of a turn":
        world["turns_by"] = {ANA, BEN}
    elif who == "admin":
        world["admin"] = True
    else:
        world["everyone"] = True
    out = _update()
    assert out.updated is True
    written = world["pg_updates"] if authority == "postgres" else world["thread_rows"]
    assert len(written) == 1
    if authority == "clickhouse":
        assert written[0]["title"] == "Ben's title"


def test_an_admin_check_that_could_not_be_read_narrows_the_update_and_marks_the_answer(
    world: dict[str, Any],
) -> None:
    """Fail closed: an unread admin check acts as no admin, and the answer is the
    server's."""
    world["admin"] = None
    out = _update()
    assert out.updated is False and world["thread_rows"] == []
    assert world["unverified"] == 1


# ============================================================
# conversation.create
# ============================================================


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("held", ["head", "turns", "head and turns"])
def test_a_create_over_a_thread_holding_none_of_the_callers_turns_leaves_it_alone(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, authority: str, held: str
) -> None:
    """Ana's thread, by its head or her turns alone: Ben's create answers as a fresh create
    answers, a thread id and a time, and writes no head over hers."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    if held == "head":
        world["turns_by"] = set()
    elif held == "turns":
        world["head"] = None
    out = _create()
    assert out.thread_id == TID and isinstance(out.created_at, datetime)
    assert world["thread_rows"] == [] and world["pg_creates"] == []


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    "who", ["fresh thread", "writer of a turn", "admin", "reader of every session"]
)
def test_a_create_by_a_caller_the_thread_opens_to_writes_the_head(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, authority: str, who: str
) -> None:
    """A thread id nothing holds, a thread holding one of Ben's turns, a namespace Ben
    administers and one where he reads every session: the create writes the head."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    if who == "fresh thread":
        world["head"], world["turns_by"] = None, set()
    elif who == "writer of a turn":
        world["turns_by"] = {ANA, BEN}
    elif who == "admin":
        world["admin"] = True
    else:
        world["everyone"] = True
    _create()
    written = world["pg_creates"] if authority == "postgres" else world["thread_rows"]
    assert len(written) == 1


# ============================================================
# conversation.compact
# ============================================================


class _ReachCH(ConversationsCH):
    """`ConversationsCH` whose window read keeps the turns its bound reach admits, as
    `reach_sql` does: every turn of a namespace read whole, else the writer list's."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.window_params: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        rows = await super().query_all(sql, params)
        if "AS admitted" not in sql:
            return rows
        p = params or {}
        self.window_params.append(p)
        if "reach_writers" not in p:
            return rows
        return [
            r
            for r in rows
            if NS in p["reach_everyone"]
            or (NS in p["reach_mine_ns"] and r["writer"] in p["reach_writers"] and r["writer"])
        ]


class _LLM:
    provider = model = "fake"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, **kw: Any) -> LLMResult:
        self.prompts.append(kw["user"])
        return LLMResult(text="a summary", tokens_in=7, tokens_out=2, provider="fake", model="f")


def _turns(writer: str, start: int, n: int) -> list[dict[str, Any]]:
    return [
        {
            "msg_id": f"{writer[6:9]}{i}",
            "role": "user",
            "content": f"turn {i} by {writer}",
            "ts": T0 + timedelta(seconds=i),
            "metadata": "{}",
            "user_id": "-",
            "run_id": "-",
            "is_saved": False,
            "writer": writer,
        }
        for i in range(start, start + n)
    ]


def _compact(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> Any:
    import server.core.ch
    import server.llm.client

    fake, llm = _ReachCH(rows), _LLM()
    monkeypatch.setattr(server.core.ch, "get_client", lambda: fake)
    monkeypatch.setattr(server.llm.client, "get_llm_client", lambda: llm)
    out = asyncio.run(
        app.handle_conversation_compact(
            ConversationCompactInput(
                org=ORG, namespace=NS, agent="a", thread_id=TID, keep_recent=1, min_to_compact=2
            )
        )
    )
    return out, fake, llm


def test_a_compact_of_a_thread_holding_none_of_the_callers_turns_answers_as_missing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ana's six turns: Ben's compact answers what a thread with no turn answers, with no
    summarizer call, no token count and no write."""
    hidden, fake, llm = _compact(monkeypatch, _turns(ANA, 0, 6))
    missing, _, _ = _compact(monkeypatch, [])
    assert hidden.model_dump() == missing.model_dump()
    assert (hidden.compacted, hidden.reason, hidden.tokens_in) == (False, "nothing-to-compact", 0)
    assert llm.prompts == []
    assert fake.inserted == fake.embedded == fake.executed == []


def test_a_compact_of_a_shared_thread_summarizes_only_the_callers_turns(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ana's and Ben's turns interleaved: Ben's window is his own turns, so Ana's stay
    verbatim, out of the prompt and of the summary's sources, and the summary is his."""
    rows = sorted(_turns(ANA, 0, 4) + _turns(BEN, 10, 4), key=lambda r: r["msg_id"])
    rows.sort(key=lambda r: r["ts"])
    out, fake, llm = _compact(monkeypatch, rows)
    assert out.compacted is True and out.messages_summarized == 3
    [prompt] = llm.prompts
    assert ANA not in prompt and BEN in prompt
    [summary] = fake.inserted
    assert summary["writer"] == BEN
    assert summary["metadata"].count("ben") == 3 and "ana" not in summary["metadata"]
    tombstoned = [p["ids"] for sql, p in fake.executed if "ALTER TABLE loom.conversations" in sql]
    assert tombstoned == [["ben10", "ben11", "ben12"]]


@pytest.mark.parametrize("who", ["admin", "reader of every session"])
def test_a_compact_by_an_admin_or_a_reader_of_every_session_reads_every_turn(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The window read binds no reach for them: every live turn is a candidate."""
    world["admin" if who == "admin" else "everyone"] = True
    out, fake, _ = _compact(monkeypatch, _turns(ANA, 0, 6))
    assert out.compacted is True and out.messages_summarized == 5
    assert all("reach_writers" not in p for p in fake.window_params)

"""Literal completion: the raw turns that name the asked value join the count."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.knowledge.store import conversations as conversation_repo
from server.memory.app import ask_literal_evidence as le
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.session_reach_fakes import every_session, reader_of


def test_question_literals_places_quotes_and_nothing_for_abstract_questions() -> None:
    assert le.question_literals("How many events are happening in Chicago?") == ["Chicago"]
    assert le.question_literals("How many people do I know who work in Las Vegas, NV?") == [
        "Las Vegas"
    ]
    assert le.question_literals('How many people work at "Acme Corp"?') == ["Acme Corp"]
    assert (
        le.question_literals("How many people are celebrating their birthdays in the summer?") == []
    )
    # Only the first line (the stem) is read; the option block never contributes.
    assert le.question_literals("How many events in Houston?\nA) 9 events\nB) Denver") == [
        "Houston"
    ]


def test_turn_hits_dedupe_text_and_keys() -> None:
    rows = [
        {
            "session_id": "s0",
            "role": "user",
            "observed_at": "2024-10-01 08:10:00",
            "content": "CraftFit Fest is happening in Chicago, IL.",
        },
        {
            "session_id": "s0",
            "role": "user",
            "observed_at": "2024-10-01 08:10:00",
            "content": "Craft Fest is happening in Chicago, IL.",
        },
        {
            "session_id": "s0",
            "role": "user",
            "observed_at": "2024-10-01 08:11:00",
            "content": "craftfit fest is happening in chicago, il.",
        },
    ]

    class _R:
        memory_key = "turn:s0:08:10"

    hits = le.turn_hits(rows, [_R()], max_hits=10)
    assert [h.memory_key for h in hits] == ["turn:s0:08:10#2", "turn:s0:08:10#3"]
    assert hits[0].content_excerpt.startswith("[user @ 2024-10-01 08:10] CraftFit Fest")
    assert hits[0].source == "evidence"


def test_literal_complete_reads_each_literal_and_fails_open(monkeypatch) -> None:
    class _SI:
        org = "o"
        namespace = "n"

    calls: list[str] = []

    async def _fetch(**kw):
        calls.append(kw["literal"])
        return [
            {
                "session_id": "s0",
                "role": "user",
                "observed_at": "2024-10-01 08:10:00",
                "content": f"X is in {kw['literal']}",
            }
        ]

    monkeypatch.setattr(le, "fetch_turns_with_literal", _fetch)
    monkeypatch.setattr(le, "session_reach", every_session)
    out = asyncio.run(
        le.literal_complete(
            _SI(), "How many events are happening in Chicago?", [], max_hits=40, held_out=True
        )
    )
    assert calls == ["Chicago"] and len(out) == 1
    assert (
        asyncio.run(
            le.literal_complete(
                _SI(), "How many birthdays in summer?", [], max_hits=40, held_out=True
            )
        )
        == []
    )

    async def _boom(**kw):
        raise RuntimeError("ch down")

    monkeypatch.setattr(le, "fetch_turns_with_literal", _boom)
    assert (
        asyncio.run(
            le.literal_complete(
                _SI(), "How many events in Chicago?", [], max_hits=40, held_out=True
            )
        )
        == []
    )


# ---- the turns a caller reads, on clickhouse-local ---------------------------

ORG, TEAM = "acme", "team"
QUESTION = "How many events are happening in Chicago?"
MINE = "CraftFit Fest is happening in Chicago"
THEIRS = "The street fair is happening in Chicago"
UNWRITTEN = "A swap meet is happening in Chicago"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _said(
    turn: int, content: str, *, writer: str, session: str = "s1", user: str = "-", days_ago: int = 1
) -> str:
    """A user turn of `team`, said `days_ago` days ago and `turn` seconds on, so the
    turns of a day read in their number's order."""
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " session_id, role, content, content_sha256, observed_at, created_at, writer) VALUES"
        f" ('00000000-0000-0000-0000-{turn:012x}', '{ORG}', '{TEAM}', 'a', '{user}',"
        f" '{session}', 'user', '{content}', '', now() - toIntervalDay({days_ago}) + {turn},"
        f" now(), '{writer}')"
    )


async def _read(monkeypatch: pytest.MonkeyPatch, *turns: str, user: str | None = None) -> list[str]:
    """The text of each turn literal completion adds for the count question, asked for
    `user`, over a `loom.memory_evidence` that holds `turns`."""
    ch = LocalCH(ddl("memory_evidence"), *turns)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = NS(org=ORG, namespace=TEAM, user_id=user)
    hits = await le.literal_complete(asked, QUESTION, [], max_hits=40, held_out=True)
    return [h.content_excerpt.split("] ", 1)[1] for h in hits]


@needs_clickhouse
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_literal_completion_reads_the_turns_in_the_callers_session_reach(
    monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The literal statement run on the table. In a namespace that is not the caller's own
    and does not record conversations, the caller's own turn is a hit and a statement of
    the count, and neither another writer's turn nor a turn with no writer is; where the
    namespace records conversations, every turn is both. Fails when a turn outside the
    caller's session reach is read."""
    with reader_of(monkeypatch, ORG, TEAM, recording=recording) as me:
        read = await _read(
            monkeypatch,
            _said(1, MINE, writer=me),
            _said(2, THEIRS, writer="process:sa:other", session="s2"),
            _said(3, UNWRITTEN, writer="", session="s3"),
        )
    assert read == ([MINE, THEIRS, UNWRITTEN] if recording else [MINE])
    assert le.LAST_LITERAL_STATEMENTS.get() == len(read)


@needs_clickhouse
async def test_literal_completion_reads_no_turn_past_the_retention_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The literal statement run on the table: a turn older than its namespace's
    retention window is left out before the sweep removes it, as `memory.recall` leaves
    it out."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True, days=30) as me:
        read = await _read(
            monkeypatch, _said(1, THEIRS, writer=me, days_ago=40), _said(2, MINE, writer=me)
        )
    assert read == [MINE]
    assert le.LAST_LITERAL_STATEMENTS.get() == 1


@needs_clickhouse
async def test_the_literal_read_is_limited_to_turns_inside_the_callers_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The literal statement run on the table, limited to one row, oldest first, where
    the caller reads only its own sessions: its own turn is that row, though another
    writer's turn was said before it. Fails when the limit counts a turn outside the
    caller's session reach."""
    with reader_of(monkeypatch, ORG, TEAM, recording=False) as me:
        rows = await le.fetch_turns_with_literal(
            org=ORG,
            namespace=TEAM,
            literal="Chicago",
            limit=1,
            held_out=True,
            reach=await le.session_reach(ORG, [TEAM]),
            ch=LocalCH(
                ddl("memory_evidence"),
                _said(1, THEIRS, writer="process:sa:other", session="s2"),
                _said(2, MINE, writer=me),
            ),
        )
    assert [r["content"] for r in rows] == [MINE]


@needs_clickhouse
@pytest.mark.parametrize(
    ("asked", "read"),
    [("u1", [MINE]), (None, [MINE, THEIRS]), ("-", [MINE, THEIRS])],
    ids=["named", "none", "sentinel"],
)
async def test_literal_completion_reads_the_turns_of_the_user_the_ask_names(
    monkeypatch: pytest.MonkeyPatch, asked: str | None, read: list[str]
) -> None:
    """The literal statement run on the table, under a token that reads the whole
    namespace: an ask that names a user counts that user's turns alone, as its memory
    legs read that user's memories, and an ask that names none counts every user's.
    Fails when a count asked for one user reads another user's turn."""
    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        got = await _read(
            monkeypatch,
            _said(1, MINE, writer=me, user="u1"),
            _said(2, THEIRS, writer=me, user="u2", session="s2"),
            user=asked,
        )
    assert got == read


async def test_literal_completion_reads_no_turn_when_the_reach_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace directory that cannot be read gives the ask no turn and names the
    drop: the reach decides whose turns are read, so the read never runs without it."""

    async def unread(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    async def never(**_: Any) -> list[dict[str, Any]]:
        raise AssertionError("no turn is read without the caller's reach")

    monkeypatch.setattr(conversation_repo, "session_reach_rows", unread)
    monkeypatch.setattr(le, "fetch_turns_with_literal", never)
    with degradations.unit():
        asked = NS(org=ORG, namespace=TEAM)
        assert await le.literal_complete(asked, QUESTION, [], max_hits=5, held_out=True) == []
        assert degradations.current() == [
            "memory.ask: literal_turns_dropped"
            " (BACKEND_UNAVAILABLE: the namespace directory could not be read)"
        ]

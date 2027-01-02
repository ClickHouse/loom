"""The knowledge plane's conversation reads take rows under the names of the request's label
scope, its namespace's derived shadow among them when the scope reads one, and apply the label
condition to the rows those names prune to. The rows and bytes they read grow with a turn the
caller is not served, so `Server-Timing` and the request's ledger row would tell that turn from
no turn. Each read decides the request's store figures by its scope before its statement,
whatever it finds (`request_work.withhold_store_parts_under`):

- a thread's turns and their count (`list_thread`, `count_thread_msgs`), the recent threads,
  the saved messages and their ids, the live threads, turns and messages, and the titles of a
  namespace's threads (`server.knowledge.store.conversations`);
- a search's loaded scope (`session_lexical.load_label`), the sessions with recorded turns, a
  session's turn numbers, holder and window, and the titles of a search's hits
  (`server.knowledge.store.session_lexical`);
- the meaning leg (`conversation_search.vector_search`).

A scope whose condition reads a label column holds the figures back whatever this replica knows
yet of the org's labels; the plain filter holds them back where the org may hold a labelled
row. The reads of a thread's row and of a turn's copies at their keys take every row there
whatever the caller reads, and take the org check (`request_work.withhold_store_parts_in`).

A defect these fail on: a read whose `Server-Timing` differs between two worlds that differ
by one turn the caller is not served; a read under a scope that reads a label set that keeps
its figures where the org check has seen none; a read under the plain filter, or a read at a
key, that keeps them in an org that may hold a labelled row, or holds them back in one that
holds none; and an op that answers once it finds nothing, before any other read decides
(`conversation.get` by thread id finding no turn, a `ref` read finding no session,
`conversation.list`, `conversation.search` finding no hit), whose `Server-Timing` tells the
hidden turn from no turn.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from server.auth.fanout import Split
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_conversations import (
    ConversationGetInput,
    ConversationListInput,
    ConversationSearchInput,
)
from server.knowledge.app import conversation_search, session_search
from server.knowledge.app import conversations as app
from server.knowledge.domain.session_refs import format_ref
from server.knowledge.store import conversations, session_lexical
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.session_reach_fakes import every_session, everyone

ORG, NS, SID = "acme", "team", "s1"
SHADOW = shadow_of(NS)
REACH = everyone(NS)

# A scope that reads the shadow's label set 1, beside a turn of set 2 it does not read.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))


class _FiguresCH:
    """A ClickHouse client whose every statement reads one row more in the world with the
    turn the caller is not served, and answers no row: the label condition leaves that turn
    out after reading it. Each statement's summary is folded into the request as the client
    folds it."""

    def __init__(self, hidden: bool) -> None:
        self.hidden = hidden
        self.statements = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.statements += 1
        read = 1 + int(self.hidden)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self.query_all(sql, params)
        return None


Read = Callable[[Any], Awaitable[Any]]


async def _thread_page(ch: Any) -> Any:
    return await conversations.list_thread(ORG, NS, None, SID, reach=REACH, ch=ch)


async def _turn_count(ch: Any) -> Any:
    return await conversations.count_thread_msgs(ORG, NS, None, SID, reach=REACH, ch=ch)


async def _recent_threads(ch: Any) -> Any:
    return await conversations.recent_threads(ORG, NS, window_days=30, limit=10, reach=REACH, ch=ch)


async def _saved_page(ch: Any) -> Any:
    return await conversations.list_saved_messages(
        ORG, NS, "*", scope=WHOLE_NAMESPACE, user_id="u", listed=100, reach=REACH, ch=ch
    )


async def _saved_ids(ch: Any) -> Any:
    return await conversations.saved_message_ids(
        ORG, NS, "*", SID, ["m1"], scope=WHOLE_NAMESPACE, user_id="u", reach=REACH, ch=ch
    )


async def _namespace_titles(ch: Any) -> Any:
    return await conversations.thread_titles(ORG, NS, [SID], ch=ch)


async def _live_threads(ch: Any) -> Any:
    return await conversations.live_threads(ORG, NS, [SID], reach=REACH, ch=ch)


async def _live_turns(ch: Any) -> Any:
    return await conversations.live_turns(ORG, NS, [SID], ["m1"], reach=REACH, ch=ch)


async def _live_messages(ch: Any) -> Any:
    return await conversations.live_messages(ORG, NS, "a", SID, reach=None, ch=ch)


async def _ranked_turns(ch: Any) -> Any:
    """A search's first read of recorded turns, under the scope it loaded."""
    turns = await session_lexical.load_label(
        session_lexical.TurnFilter(org=ORG, namespaces=[NS], reach=REACH)
    )
    return await session_lexical.rank_conversations(turns, None, window=10, order="recent", ch=ch)


async def _recorded_sessions(ch: Any) -> Any:
    return await session_lexical.sessions_with_conversations(ORG, [(NS, SID)], ch=ch)


async def _turn_numbers(ch: Any) -> Any:
    return await session_lexical.conversation_turn_numbers(ORG, [(NS, SID, "m1")], ch=ch)


async def _session_holder(ch: Any) -> Any:
    return await session_lexical.session_source(ORG, [NS], SID, ch=ch)


async def _turn_window(ch: Any) -> Any:
    return await session_lexical.conversation_window(ORG, NS, SID, [1], ch=ch)


async def _hit_titles(ch: Any) -> Any:
    return await session_lexical.thread_titles(ORG, [(NS, SID)], ch=ch)


async def _nearest_turns(ch: Any) -> Any:
    query = conversation_search.ConversationVectorQuery(
        org=ORG,
        namespace=NS,
        agent="*",
        embedding_model="m",
        query_vec=[0.1, 0.2],
        top_k=5,
        scope=WHOLE_NAMESPACE,
        reach=REACH,
    )
    return await conversation_search.vector_search(query, ch=ch)


SCOPED: dict[str, Read] = {
    "conversations.list_thread": _thread_page,
    "conversations.count_thread_msgs": _turn_count,
    "conversations.recent_threads": _recent_threads,
    "conversations.list_saved_messages": _saved_page,
    "conversations.saved_message_ids": _saved_ids,
    "conversations.thread_titles": _namespace_titles,
    "conversations.live_threads": _live_threads,
    "conversations.live_turns": _live_turns,
    "conversations.live_messages": _live_messages,
    "session_lexical.load_label": _ranked_turns,
    "session_lexical.sessions_with_conversations": _recorded_sessions,
    "session_lexical.conversation_turn_numbers": _turn_numbers,
    "session_lexical.session_source": _session_holder,
    "session_lexical.conversation_window": _turn_window,
    "session_lexical.thread_titles": _hit_titles,
    "conversation_search.vector_search": _nearest_turns,
}


async def _thread_row(ch: Any) -> Any:
    return await conversations.fetch_thread(ORG, NS, None, SID, ch=ch)


async def _turn_home(ch: Any) -> Any:
    return await conversations.message_home(ORG, NS, "a", SID, "m1", ch=ch)


AT_A_KEY: dict[str, Read] = {
    "conversations.fetch_thread": _thread_row,
    "conversations.message_home": _turn_home,
}


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture(autouse=True)
def clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _timing(read: Read, *, hidden: bool) -> tuple[str, bool]:
    """`Server-Timing` of a request that ran `read` in the world with or without the turn
    the caller is not served, and whether a statement ran."""
    ch = _FiguresCH(hidden)
    with _request():
        await read(ch)
        timing = server_timing_header(1, narrowed=False)
    return timing, ch.statements > 0


async def _held(read: Read) -> bool:
    """Whether a request that ran `read` holds its store figures back."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(_FiguresCH(True))
    return work.store_parts_withheld


@pytest.mark.parametrize("name", sorted(SCOPED))
async def test_a_turn_the_scope_leaves_out_leaves_the_figures_as_no_turn(
    name: str,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Under a scope that reads a label set, the request's `Server-Timing` is the same with
    and without the shadow's turn of another set, even where this replica's check of the
    org has seen no labelled row yet."""
    asked = org_labels(False)
    scope_of(READS_A_SET)
    alone = await _timing(SCOPED[name], hidden=False)
    beside = await _timing(SCOPED[name], hidden=True)
    assert alone == beside == ("app;dur=1", True)
    assert asked == []


@pytest.mark.parametrize("name", sorted(SCOPED))
@pytest.mark.parametrize(
    ("possible", "withheld"),
    [(True, True), (False, False)],
    ids=["an org that may hold a labelled row", "an org that holds none"],
)
async def test_the_plain_filter_decides_by_the_org_check(
    name: str,
    possible: bool,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the figures are held back where the
    org may hold a labelled row, and kept where it holds none."""
    asked = org_labels(possible)
    scope_of(PLAIN)
    assert await _held(SCOPED[name]) is withheld
    assert set(asked) == {ORG}


@pytest.mark.parametrize("name", sorted(AT_A_KEY))
@pytest.mark.parametrize("scope", [READS_A_SET, PLAIN], ids=["reads a set", "plain"])
@pytest.mark.parametrize(
    ("possible", "withheld"),
    [(True, True), (False, False)],
    ids=["an org that may hold a labelled row", "an org that holds none"],
)
async def test_a_read_at_a_key_whatever_its_caller_reads_decides_by_the_org_check(
    name: str,
    scope: LabelScope,
    possible: bool,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """A thread's row and a turn's copies are read at their keys whatever the caller reads,
    and judged after: the figures are held back where the org may hold a labelled row,
    whatever the request's scope, and kept where it holds none."""
    asked = org_labels(possible)
    scope_of(scope)
    assert await _held(AT_A_KEY[name]) is withheld
    assert asked == [ORG]


async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    from server.core.diagnostics import private_work

    asked = org_labels(True)
    scope_of(PLAIN)
    reads = {**SCOPED, **AT_A_KEY}
    for name in sorted(reads):
        await reads[name](_FiguresCH(True))
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for name in sorted(reads):
            await reads[name](_FiguresCH(True))
    assert not work.store_parts_withheld
    assert asked == []


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Callable[[_FiguresCH], None]:
    """A caller who reads every session of the namespace, a fan-out of the namespace alone,
    and the stores' default client set to the one given."""
    monkeypatch.setattr(app, "session_reach", every_session)
    monkeypatch.setattr(session_search, "session_reach", every_session)

    async def fanout(org: str, namespace: str, scope: str | None, **_: Any) -> Split:
        return Split([namespace], [])

    monkeypatch.setattr(app, "namespaces_to_search", fanout)

    def install(ch: _FiguresCH) -> None:
        monkeypatch.setattr(conversations, "_default_client", lambda: ch)
        monkeypatch.setattr(session_lexical, "_default_client", lambda: ch)

    return install


async def _get_by_thread() -> Any:
    out = await app.handle_conversation_get(
        ConversationGetInput(org=ORG, namespace=NS, agent="*", thread_id=SID)
    )
    assert not out.found
    return out


async def _get_by_ref() -> Any:
    out = await app.handle_conversation_get(
        ConversationGetInput(org=ORG, namespace=NS, agent="*", ref=format_ref(SID, 3))
    )
    assert not out.found
    return out


async def _list() -> Any:
    out = await app.handle_conversation_list(
        ConversationListInput(org=ORG, namespace=NS, agent="*", thread_id=SID)
    )
    assert out.rows == []
    return out


async def _search() -> Any:
    out = await app.handle_conversation_search(
        ConversationSearchInput(org=ORG, namespace=NS, agent="*", thread_id=SID)
    )
    assert out.hits == []
    return out


OPS: dict[str, Callable[[], Awaitable[Any]]] = {
    "conversation.get, no turn of the thread": _get_by_thread,
    "conversation.get, a ref to no session": _get_by_ref,
    "conversation.list, no turn": _list,
    "conversation.search, no hit": _search,
}


@pytest.mark.parametrize("name", sorted(OPS))
async def test_an_op_that_finds_nothing_answers_the_figures_of_no_turn(
    name: str,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    stores: Callable[[_FiguresCH], None],
) -> None:
    """Fails when an op that finds nothing answers `Server-Timing` that differs with and
    without the shadow's turn of a set its scope does not read: it answers before the reads
    of who may delete a session, so the conversation reads it made decide alone."""
    org_labels(False)
    scope_of(READS_A_SET)
    timings = []
    for hidden in (False, True):
        ch = _FiguresCH(hidden)
        stores(ch)
        with _request():
            await OPS[name]()
            timings.append(server_timing_header(1, narrowed=False))
        assert ch.statements > 0
    assert timings == ["app;dur=1", "app;dur=1"]


# Turns of other sessions of the namespace, a part each, and one turn of the session asked.
_TURNS = [
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    "ts, writer) SELECT "
    f"'{ORG}', '{NS}', 'a', concat('o', toString(number * 4 + {part})), 'm', 'user', "
    "repeat('x', 300), now64(3), 'human:bo' FROM numbers(2000)"
    for part in range(4)
] + [
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    f"ts, writer) VALUES ('{ORG}', '{NS}', 'a', '{SID}', 'm1', 'user', 'hello', now64(3), "
    "'human:ana')"
]
# The shadow's turn of label set 2 in the session asked.
_HIDDEN = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    "ts, writer, label_set_id, input_namespaces) VALUES "
    f"('{ORG}', '{SHADOW}', 'a', '{SID}', 'm2', 'user', 'kept for one reader', now64(3), "
    f"'human:bo', 2, ['{NS}'])"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_thread_count_reads_more_rows_beside_a_turn_the_scope_leaves_out(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Why the figures are held back: run on clickhouse-local over the production table,
    the count of a thread's turns under a scope that reads the shadow's set 1 reads more
    rows with the shadow's turn of set 2 than without it, and counts the one turn the
    caller is served either way."""
    org_labels(False)
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    await conversations.count_thread_msgs(ORG, NS, None, SID, reach=REACH, ch=ch)
    (call,) = ch.calls
    read = {}
    for case, rows in {"no turn": [], "a hidden turn": [_HIDDEN]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("conversations"), *_TURNS, *rows]
            answer, read[case] = rows_read(call.sql, call.params, path=Path(path), setup=setup)
        assert [int(r["n"]) for r in answer] == [1], case
    assert read["a hidden turn"] > read["no turn"], read

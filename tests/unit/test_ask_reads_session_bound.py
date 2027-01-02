"""The reads memory.ask runs beside its searches keep to the ask's session bound.

The exact-identifier, session-date, key-facet, key-prefix and content-term finders
(`server.memory.store.lookups`) and the read of an added chunk's parent classes take the
read's user, session and session set from `search_sql.user_session_bounds`, as the fact
leg does; the ask hands each of them the bound of its search, and its not-recorded
reading and its ordering window recall turns of that session only."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.recall as recall
import server.memory.store as memory_repo
from server.core import pg
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import ask_when_evidence as awe
from server.memory.app.ask import completion, identifiers, retrieval_legs, synthesis
from server.memory.store import lookups, pg_memory
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl_less_vector_codec


class _Statements:
    """A client that keeps each statement with its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


# Each finder with the arguments that say what it looks for, and the alias its statement
# reads the row by.
_Finder = Callable[..., Awaitable[list[dict[str, Any]]]]
_FINDERS: list[tuple[_Finder, dict[str, Any], str]] = [
    (lookups.find_by_identifier, {"identifiers": ["PR-1"]}, ""),
    (lookups.find_by_identifier, {"identifiers": ["PR-1"], "query_embedding": [0.1]}, ""),
    (lookups.find_chunks_by_identifier, {"identifiers": ["PR-1"]}, ""),
    (
        lookups.find_chunks_by_session_date,
        {"start_date": "2026-01-01", "end_date": "2026-01-31"},
        "c.",
    ),
    (lookups.find_by_key_facet, {"facets": ["age"]}, ""),
    (lookups.find_by_key_prefix, {"prefixes": ["user_mom"]}, ""),
    (lookups.find_by_content_terms, {"terms": ["italy"]}, ""),
]
_FINDER_IDS = [
    "identifier",
    "identifier_by_cosine",
    "chunks_by_identifier",
    "chunks_by_session_date",
    "key_facet",
    "key_prefix",
    "content_terms",
]


async def _statement(
    finder: _Finder, asked: dict[str, Any], *, run_id: str | None = None, **bound: Any
) -> tuple[str, dict]:
    ch = _Statements()
    await finder(
        org="o", namespace="n", agent="a", user_id="u1", run_id=run_id, ch=ch, **asked, **bound
    )
    ((sql, params),) = ch.calls
    return sql, params


_BOUNDS = [
    {"session_id": "s1", "session_ids": []},
    {"session_id": None, "session_ids": ["s1", "s2"]},
    {"session_id": "s1", "session_ids": ["s1", "s2"]},
]


@pytest.mark.parametrize(("finder", "asked", "col"), _FINDERS, ids=_FINDER_IDS)
@pytest.mark.parametrize("bound", _BOUNDS, ids=["session", "session_set", "both"])
async def test_a_finder_binds_the_reads_session_wherever_it_binds_its_user(
    finder: _Finder, asked: dict[str, Any], col: str, bound: dict[str, Any]
) -> None:
    """Fails when a finder's statement, or the keyed subquery inside it, reads rows of the
    user outside the session or the session set the read is bounded to."""
    sql, params = await _statement(finder, asked, **bound)
    users = sql.count(f"{col}user_id = {{user_id:String}}")
    assert users >= 1 and params["user_id"] == "u1"
    one = sql.count(f"{col}session_id = {{session_id:String}}")
    several = sql.count(f"{col}session_id IN {{session_ids:Array(String)}}")
    assert one == (users if bound["session_id"] else 0)
    assert several == (users if bound["session_ids"] else 0)
    assert params.get("session_id") == bound["session_id"]
    assert params.get("session_ids", []) == bound["session_ids"]


@pytest.mark.parametrize(("finder", "asked", "col"), _FINDERS, ids=_FINDER_IDS)
async def test_a_finder_with_no_session_bound_adds_no_session_term(
    finder: _Finder, asked: dict[str, Any], col: str
) -> None:
    """A read bounded to no session issues the statement it issued without the bound: the
    session terms are the only difference a bound makes."""
    plain, plain_params = await _statement(finder, asked, session_id=None, session_ids=[])
    assert "session_id = {" not in plain and "session_id IN {" not in plain
    assert not {"session_id", "session_ids"} & plain_params.keys()
    bounded, params = await _statement(finder, asked, session_id="s1", session_ids=["s1", "s2"])
    for term in (
        f" AND {col}session_id = {{session_id:String}}",
        f" AND {col}session_id IN {{session_ids:Array(String)}}",
    ):
        bounded = bounded.replace(term, "")
    assert bounded == plain
    assert {k: v for k, v in params.items() if not k.startswith("session_id")} == plain_params


@pytest.mark.parametrize(("finder", "asked", "col"), _FINDERS, ids=_FINDER_IDS)
async def test_a_finder_refuses_a_call_that_names_no_session_bound(
    finder: _Finder, asked: dict[str, Any], col: str
) -> None:
    """The session and the session set are required: a caller that names neither fails
    instead of reading every session."""
    ch = _Statements()
    with pytest.raises(TypeError, match="session_id"):
        await finder(org="o", namespace="n", ch=ch, **asked)
    assert ch.calls == []


def test_the_asks_reads_are_handed_the_bound_of_its_search() -> None:
    search = MemorySearchInput(
        org="o", namespace="n", agent="a", query="q", user_id="u1", session_id="s1"
    )
    assert completion._identity_kwargs(search) == {
        "org": "o",
        "namespace": "n",
        "scope": "private",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "session_ids": [],
        "run_id": None,
    }
    several = search.model_copy(update={"session_id": None, "session_ids": ["s1", "s2"]})
    bound = completion._identity_kwargs(several)
    assert (bound["session_id"], bound["session_ids"]) == (None, ["s1", "s2"])


async def test_an_input_that_holds_no_session_field_is_refused() -> None:
    """The session and the session set are read off the search input itself: an input
    that holds neither field fails instead of reading every session."""
    bare = SimpleNamespace(org="o", namespace="n", scope="private", agent="a", user_id="u1")
    with pytest.raises(AttributeError, match="session_id"):
        completion._identity_kwargs(bare)
    with pytest.raises(AttributeError, match="session_id"):
        await synthesis._not_recorded_turns(
            bare, "When did the rollout move?", "The memories do not record that.", held_out=False
        )


# ------------------------------------------------ the reads as the ask runs them

_QUESTION = "what did I say on 2024-05-02?"


async def _injection(search: MemorySearchInput) -> None:
    await identifiers._inject_identifier_memories(search, ["107091"], [])


async def _mention_window(search: MemorySearchInput) -> None:
    await identifiers._mention_window_chunks(search, _QUESTION, [])


async def _bridge(search: MemorySearchInput) -> None:
    await completion._bridge_complete_memories(search, ["soviet_union"], [], limit=24)


async def _facets(search: MemorySearchInput) -> None:
    await completion._facet_complete_memories(search, ["age"], [], limit=60)


_ASK_READS = [(_injection, 5), (_mention_window, 1), (_bridge, 2), (_facets, 1)]


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> _Statements:
    """The statements the ask's reads issue, with every read of the injection open and no
    embedder, so each read is in length or recency order."""
    ch = _Statements()

    def no_embedder() -> Any:
        raise RuntimeError("no embedder")

    monkeypatch.setattr(lookups, "_default_client", lambda: ch)
    monkeypatch.setattr("server.embedding.get_embedder", no_embedder)
    monkeypatch.setattr(settings, "memory_ask_identifier_inject_chunks", 4)
    monkeypatch.setattr(identifiers, "is_decisive_question", lambda q: True)
    monkeypatch.setattr(identifiers, "is_latest_word_question", lambda q: True)
    monkeypatch.setattr(identifiers, "is_mention_time_question", lambda q: True)
    return ch


def _bound(sql: str, params: dict[str, Any], test: str) -> Any:
    """The value `sql` binds in its `test` of a row column (`session_id =`)."""
    found = re.search(r"\b" + re.escape(test) + r" \{(\w+):", sql)
    assert found, f"the statement holds no `{test}` term"
    return params[found[1]]


@pytest.mark.parametrize(("read", "issued"), _ASK_READS)
async def test_each_read_beside_the_asks_search_carries_its_session(
    read: Callable[[MemorySearchInput], Awaitable[None]], issued: int, statements: _Statements
) -> None:
    """Fails when a read the ask runs beside its search (identifier injection and the
    chase, which issue the same reads, the mention window, bridge and facet completion)
    issues a statement without the session, the session set or the user of that search:
    its rows go ahead of the pool the answer is written from."""
    search = MemorySearchInput(
        org="o",
        namespace="n",
        agent="a",
        query="who fixed PR 107091",
        user_id="u1",
        session_id="s1",
        session_ids=["s1", "s2"],
        observation_date="2024-05-10",
    )
    await read(search)
    assert len(statements.calls) == issued
    for sql, params in statements.calls:
        assert _bound(sql, params, "session_id =") == "s1"
        assert _bound(sql, params, "session_id IN") == ["s1", "s2"]
        assert _bound(sql, params, "user_id =") == "u1"


# ------------------------------------------------ the rows a bounded finder reads


def _fact(key: str, session: str, user: str = "u1") -> str:
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding, embedding_model, "
        "embedding_dim, status) VALUES "
        f"('o', 'n', 'a', '{user}', '{session}', '{key}', 'semantic', 'private', "
        f"'PR-1 as {key} said it', [0.1, 0.2], 'm', 2, 'active')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_bounded_identifier_read_serves_rows_of_its_session_alone() -> None:
    """On the table: a user's rows in three sessions all cite the identifier. Bounded to a
    session the read serves that session's row, bounded to a set the rows of the set, and
    with no bound every row of the user."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_embeddings"),
        _fact("in_s1", "s1"),
        _fact("in_s2", "s2"),
        _fact("in_s3", "s3"),
        _fact("other_user", "s1", user="u2"),
    )

    async def served(**bound: Any) -> list[str]:
        rows = await lookups.find_by_identifier(
            org="o",
            namespace="n",
            identifiers=["PR-1"],
            agent="*",
            user_id="u1",
            run_id=None,
            ch=ch,
            **bound,
        )
        return sorted(r["memory_key"] for r in rows)

    assert await served(session_id="s1", session_ids=[]) == ["in_s1"]
    assert await served(session_id=None, session_ids=["s1", "s2"]) == ["in_s1", "in_s2"]
    assert await served(session_id="s3", session_ids=["s1", "s2"]) == []
    assert await served(session_id=None, session_ids=[]) == ["in_s1", "in_s2", "in_s3"]


# ------------------------------------------------ the not-recorded reading's turns


async def test_the_not_recorded_reading_recalls_turns_of_the_asks_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the turns recalled for a second reading are read with the ask's user
    alone: a search bounded to a session would be answered from another session's turn."""
    asked: list[dict[str, Any]] = []

    async def dated_turns(**kwargs: Any) -> list[Any]:
        asked.append(kwargs)
        return []

    monkeypatch.setattr(awe, "fetch_dated_turns", dated_turns)
    search = MemorySearchInput(
        org="o", namespace="n", agent="a", query="q", user_id="u1", session_id="s1"
    )
    await synthesis._not_recorded_turns(
        search, "When did the rollout move?", "The memories do not record that.", held_out=False
    )
    (kwargs,) = asked
    assert (kwargs["user_id"], kwargs["session_id"], kwargs["session_ids"]) == ("u1", "s1", [])


@pytest.fixture
def recalls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The inputs of the recalls `fetch_dated_turns` makes; each answers no turn."""
    made: list[Any] = []

    async def recalled(inp: Any, *, exclude_class: str | None) -> Any:
        made.append(inp)
        return SimpleNamespace(turns=[])

    monkeypatch.setattr(recall, "handle_memory_recall", recalled)
    return made


async def _dated(**bound: Any) -> list[Any]:
    return await awe.fetch_dated_turns(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        question="When did Deborah start the yoga class?",
        top_k=6,
        held_out=False,
        **bound,
    )


async def test_dated_turns_are_recalled_under_the_reads_session(recalls: list[Any]) -> None:
    """The recall is the request's session's: memory.recall reads the turns of the session
    its input names, and those of every session when it names none."""
    await _dated(session_id="s1", session_ids=[])
    assert [r.session_id for r in recalls] == ["s1"]
    await _dated(session_id="s1", session_ids=["s1", "s2"])
    assert [r.session_id for r in recalls] == ["s1", "s1"]
    await _dated(session_id=None, session_ids=[])
    assert [r.session_id for r in recalls] == ["s1", "s1", "-"]


@pytest.mark.parametrize("session_id", [None, "s3"])
async def test_no_dated_turn_is_recalled_for_a_session_set_the_recall_cannot_bind(
    recalls: list[Any], session_id: str | None
) -> None:
    """memory.recall reads one session or every session, so a read bounded to a set of
    sessions, with no session of the set named, recalls no turn."""
    assert await _dated(session_id=session_id, session_ids=["s1", "s2"]) == []
    assert recalls == []


async def test_the_recall_reads_the_session_its_input_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session `fetch_dated_turns` hands the recall is the one its statement reads."""
    from server.memory.api.models_temporal import MemoryRecallInput

    read: list[Any] = []

    async def page(**kwargs: Any) -> tuple[list[Any], int]:
        read.append(kwargs["session_id"])
        return [], 0

    async def reach(*_a: Any, **_kw: Any) -> Any:
        return None

    monkeypatch.setattr(recall, "recall_page", page)
    monkeypatch.setattr(recall, "session_reach", reach)
    request = MemoryRecallInput(org="o", namespace="n", agent="a", query="rollout", session_id="s1")
    await recall.handle_memory_recall(request)
    assert read == ["s1"]


# ------------------------------------------------ the ordering window's turns

_ORDER_QUESTION = "What is the order of the sports events I watched in January?"


async def _window(**bound: Any) -> list[Any]:
    return await awe.window_turns(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        question=_ORDER_QUESTION,
        bounds=("2023-01-01", "2023-01-31"),
        held_out=False,
        **bound,
    )


async def test_the_ordering_windows_turns_are_recalled_under_the_reads_session(
    recalls: list[Any],
) -> None:
    """Fails when the turns an ordering question reads from its time window are recalled
    with the ask's user alone: an ask bounded to a session would order turns of another.
    A set that does not hold the named session recalls no turn, as the dated turns do."""
    await _window(session_id="s1", session_ids=[])
    await _window(session_id="s1", session_ids=["s1", "s2"])
    await _window(session_id=None, session_ids=[])
    assert [r.session_id for r in recalls] == ["s1", "s1", "-"]
    assert await _window(session_id=None, session_ids=["s1", "s2"]) == []
    assert await _window(session_id="s3", session_ids=["s1", "s2"]) == []
    assert len(recalls) == 3


async def test_the_ordering_window_refuses_a_call_that_names_no_session_bound(
    recalls: list[Any],
) -> None:
    with pytest.raises(TypeError, match="session_id"):
        await awe.window_turns(
            org="o",
            namespace="n",
            agent="a",
            user_id="u1",
            question=_ORDER_QUESTION,
            bounds=("2023-01-01", "2023-01-31"),
            held_out=False,
        )
    assert recalls == []


async def test_the_ordering_window_is_handed_the_session_of_the_asks_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def window_turns(**kwargs: Any) -> list[Any]:
        asked.append(kwargs)
        return []

    monkeypatch.setattr(awe, "window_turns", window_turns)
    search = MemorySearchInput(
        org="o",
        namespace="n",
        agent="a",
        query="q",
        user_id="u1",
        session_id="s1",
        observation_date="2023-01-30",
    )
    ask_settings = SimpleNamespace(
        memory_ask_order_window_max_days=95, memory_ask_cue_window_turns_top_k=24
    )
    await retrieval_legs._order_window_turns(search, _ORDER_QUESTION, ask_settings, held_out=False)
    (kwargs,) = asked
    assert (kwargs["user_id"], kwargs["session_id"], kwargs["session_ids"]) == ("u1", "s1", [])


# ------------------------------------------------ the parents of the chunks an ask adds

_CHUNK = {
    "namespace": "n",
    "agent": "a",
    "user_id": "u1",
    "memory_key": "chunk:s1:0",
    "parent_memory_key": "refunds",
    "source_class": "asserted",
}
_REACH: dict[str, Any] = {
    "agent": "a",
    "user_id": "u1",
    "session_id": "s1",
    "session_ids": ["s1", "s2"],
    "run_id": "r1",
}


async def _parent_classes(**reach: Any) -> tuple[str, dict[str, Any]]:
    ch = _Statements()
    await lookups.with_parent_classes([dict(_CHUNK)], org="o", namespace="n", ch=ch, **reach)
    ((sql, params),) = ch.calls
    return sql, params


async def test_an_added_chunks_parent_classes_are_read_inside_the_reads_bounds() -> None:
    """Fails when a chunk the ask adds is classed, or held, by a row of its parent key
    under another agent, user, session or run than the read's. A read that names none of
    them issues the statement without their terms."""
    sql, params = await _parent_classes(**_REACH)
    terms = (
        ("agent = {agent:String}", "agent"),
        ("user_id = {user_id:String}", "user_id"),
        ("session_id = {session_id:String}", "session_id"),
        ("session_id IN {session_ids:Array(String)}", "session_ids"),
        ("run_id = {run_id:String}", "run_id"),
    )
    for term, name in terms:
        assert sql.count(f" AND {term}") == 1 and params[name] == _REACH[name]
        sql = sql.replace(f" AND {term}", "")
    plain, plain_params = await _parent_classes(
        agent="*", user_id=None, session_id=None, session_ids=[], run_id=None
    )
    assert sql == plain
    assert plain_params == {k: v for k, v in params.items() if k not in _REACH}
    # shared rows carry no writer's agent: a shared read names none
    shared, shared_params = await _parent_classes(**{**_REACH, "scope": "shared"})
    assert "agent = {agent:String}" not in shared and "agent" not in shared_params


async def test_the_parent_classes_read_refuses_a_call_that_names_no_session_bound() -> None:
    ch = _Statements()
    with pytest.raises(TypeError, match="session_id"):
        await lookups.with_parent_classes(
            [dict(_CHUNK)], org="o", namespace="n", ch=ch, agent="*", user_id=None
        )
    assert ch.calls == []


@pytest.mark.parametrize(
    ("named", "agent"),
    [({}, "a"), ({"agent": "*"}, None), ({"scope": "shared"}, None)],
    ids=["private_agent", "every_agent", "shared"],
)
async def test_under_postgres_the_parent_classes_take_the_same_bounds(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Any], agent: str | None
) -> None:
    asked: list[dict[str, Any]] = []

    async def parent_heads(org: str, namespace: str, keys: Any, memory_keys: Any, **reach: Any):
        asked.append(reach)
        return pg_memory.ParentRead({}, {})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "parent_heads", parent_heads)
    reach = {**_REACH, **named}
    await lookups.with_parent_classes(
        [dict(_CHUNK)], org="o", namespace="n", ch=_Statements(), **reach
    )
    assert asked == [{**_REACH, "agent": agent}]


async def test_the_ask_reads_its_added_chunks_parents_under_the_bound_of_its_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def parents(rows: list[Any], **bound: Any) -> list[Any]:
        asked.append(bound)
        return rows

    monkeypatch.setattr(memory_repo, "with_parent_classes", parents)
    search = MemorySearchInput(
        org="o", namespace="n", agent="a", query="q", user_id="u1", session_id="s1"
    )
    await identifiers._with_chunk_parents(search, [dict(_CHUNK)])
    assert asked == [completion._identity_kwargs(search)]


# ------------------------------------------------ the turns still waiting for extraction


async def test_the_pending_stage_reads_the_batches_of_the_session_of_the_asks_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pending-evidence stage hands the read of the waiting batches the session and
    the session set of the ask's search input, read off the input itself: an input that
    holds neither field reads no batch. Fails when the stage reads the waiting turns of
    every session for an ask bounded to one."""
    asked: list[dict[str, Any]] = []

    async def waiting(**_: Any) -> int:
        return 1

    async def hits(question: str, **kwargs: Any) -> list[Any]:
        asked.append(kwargs)
        return []

    monkeypatch.setattr("server.memory.app.pending_disclosure.pending_extraction", waiting)
    monkeypatch.setattr("server.memory.app.pending_evidence.pending_evidence_for", hits)
    search = MemorySearchInput(
        org="o", namespace="n", agent="a", query="q", session_id="s1", session_ids=["s1", "s2"]
    )
    assert await retrieval_legs._pending_evidence_stage(search, "q", held_out=True) == []
    (bound,) = asked
    assert (bound["session_id"], bound["session_ids"]) == ("s1", ["s1", "s2"])
    bare = SimpleNamespace(org="o", namespace="n", agent="a", user_id="u1")
    assert await retrieval_legs._pending_evidence_stage(bare, "q", held_out=True) == []
    assert len(asked) == 1


# ------------------------------------------------ the answer an ask stores


async def test_a_stored_answer_is_keyed_apart_from_one_whose_ask_read_outside_its_bounds() -> None:
    """Every shape a stored answer is keyed by carries the mark that its ask read the rows
    beside its searches inside the bounds of the read. A build whose ask read them
    outside those bounds hashes the same shape without the mark, so its stored answers
    are served to no ask of this build, and this build's to none of its asks. Fails when
    the shape of an ask is the one such a build hashes for it."""
    import hashlib
    import json

    from server.core.label_scope import LabelScope
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask.handler import ask_shape_sha256
    from server.settings import Settings

    def digest(shape: dict[str, Any]) -> str:
        canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    asked = MemoryAskInput(org="o", namespace="ns", agent="a", query="what did we decide?")
    scopes = {"ns": LabelScope(targets=("ns",))}
    live = Settings(_env_file=None)
    excluded = {"query", "org", "namespace", "run_id", "precedents", "user_id", "session_id"}
    unmarked = asked.model_dump(exclude=excluded, exclude_defaults=True)
    unmarked["label_scope"] = {"beside": []}
    unmarked["held_turns"] = True
    unmarked["read_no_turn"] = True
    unmarked["side_reads_in_every_bound"] = True
    unmarked["ranked_rows_in_scope"] = True
    hashed = await ask_shape_sha256(asked, live, scopes, held_out=True)
    assert hashed == digest({**unmarked, "side_reads_in_bounds": True})
    assert hashed != digest(unmarked)

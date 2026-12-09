"""`memory.search` with `namespace_scope: taken_up`, through the real handler: the
vector leg, the take-up helper and the row read are faked. The home results are those of
scope `this`, and `taken_up_results` holds at most three hits of at most three taken-up
namespaces, each read once."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search import taken_up
from server.memory.domain.search_types import SearchHit, rows_of_hit
from server.observability import degradations
from tests.unit.memory_search_fakes import install_search_fakes

HOME = "ns"
ADA = "human:ada@example.com"


def _leg_hit(key: str, sim: float, *, agent: str | None = "a") -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - sim,
        rank_score=sim,
        version=1,
        identity=(agent, "-", "-") if agent else None,
    )


def _row(digest: str, *, actor: str = ADA, agent: str = "a", sensitivity: str = "") -> dict:
    return {
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "sensitivity": sensitivity,
        "content_sha256": digest,
    }


class _World:
    """The home namespace with two rows, and what the fakes answer and record."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = install_search_fakes(monkeypatch)
        # A home hit names no row: the pass would read its head, which no fake holds.
        self.env.hits_by_ns[HOME] = [
            _leg_hit("home-1", 0.9, agent=None),
            _leg_hit("home-2", 0.8, agent=None),
        ]
        self.taken: list[str] = []
        self.take_up_reads = 0
        self.rows: dict[tuple[str, str], list[dict]] = {
            (HOME, "home-1"): [_row("h1")],
            (HOME, "home-2"): [_row("h2")],
        }
        self.row_reads: list[list[tuple[str, str]]] = []

        async def _taken_up(org: str, home: str) -> list[str]:
            self.take_up_reads += 1
            return list(self.taken)

        async def _rows(org: str, keys: Any, *, scope: Any, ch: Any = None) -> dict:
            self.row_reads.append(list(keys))
            return {k: v for k, v in self.rows.items() if k in set(keys)}

        monkeypatch.setattr(
            "server.identity.app.namespace_membership.taken_up_memory_namespaces", _taken_up
        )
        monkeypatch.setattr("server.memory.store.live_rows_by_key", _rows)

    def namespace(self, ns: str, *hits: tuple[str, float], digest: str | None = None) -> None:
        """A taken-up namespace whose leg answers `hits`, each with one live row."""
        self.taken.append(ns)
        self.env.hits_by_ns[ns] = [_leg_hit(key, sim) for key, sim in hits]
        for key, _ in hits:
            self.rows[(ns, key)] = [_row(digest or f"{ns}/{key}")]

    def queries(self, ns: str) -> list[Any]:
        return [q for q in self.env.search_queries if q.namespace == ns]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def _search(scope: str = "taken_up", **more: Any) -> Any:
    from server.memory.app.search import handle_memory_search

    base: dict[str, Any] = {
        "org": "o",
        "namespace": HOME,
        "agent": "a",
        "query": "what is my favorite color",
        "namespace_scope": scope,
        "top_k": 5,
        "auto_touch": False,
    }
    degradations.begin()
    return await handle_memory_search(MemorySearchInput(**{**base, **more}))


def _home(out: Any) -> list[tuple[str, str, float]]:
    """The home answer a taken-up read must leave as it is."""
    return [(r.namespace, r.memory_key, round(r.rank_score, 9)) for r in out.results]


def _keys(out: Any) -> list[tuple[str, str]]:
    return [(h.namespace, h.memory_key) for h in out.taken_up_results]


async def test_at_most_three_namespaces_and_three_hits(world: _World) -> None:
    """Fails when a namespace is asked for more than three rows or read by another leg
    than the dense one, when more than three hits are answered or in another order than
    similarity, or when the home results differ from those of scope `this`."""
    world.namespace("t1", ("a", 0.70), ("b", 0.60), ("c", 0.50))
    world.namespace("t2", ("d", 0.75), ("e", 0.65))
    world.namespace("t3", ("f", 0.72))
    this = await _search("this")
    assert this.taken_up_results == [] and world.take_up_reads == 0
    assert "taken_up_namespaces" not in this.retrieval_work
    assert [r.memory_key for r in this.results] == ["home-1", "home-2"]

    out = await _search()
    assert _keys(out) == [("t2", "d"), ("t3", "f"), ("t1", "a")]
    assert [h.author for h in out.taken_up_results] == [ADA] * 3
    assert all(h.score_components == {"foreign": 1.0} for h in out.taken_up_results)
    assert _home(out) == _home(this)
    assert (out.abstain, out.retrieval_risk, out.candidates_total) == (
        this.abstain,
        this.retrieval_risk,
        this.candidates_total,
    )
    assert out.namespaces_searched == [HOME, "t1", "t2", "t3"]
    assert out.namespaces_skipped == []
    assert out.retrieval_work["taken_up_namespaces"] == 3
    assert out.retrieval_work["vector_queries"] == this.retrieval_work["vector_queries"] + 3
    for ns in ("t1", "t2", "t3"):
        [q] = world.queries(ns)
        assert (q.top_k, q.search_mode, q.include_top_n_unmatched) == (3, "semantic", 0)
        assert q.execution_planes == ["fact"]
    # no hit of `results` carries the writer's key on the wire, every taken-up hit does
    wire = out.model_dump()
    assert all("author" not in h for h in wire["results"])
    assert [h["author"] for h in wire["taken_up_results"]] == [ADA] * 3


async def test_four_taken_up_namespaces_name_the_fourth(world: _World) -> None:
    """Fails when a fourth taken-up namespace is read, or is not named as skipped."""
    for ns in ("t1", "t2", "t3", "t4"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    out = await _search()
    assert out.namespaces_skipped == ["t4"]
    assert out.namespaces_searched == [HOME, "t1", "t2", "t3"]
    assert world.queries("t4") == []
    assert all(ns != "t4" for ns, _ in _keys(out))


async def test_a_weak_hit_is_not_shown(world: _World) -> None:
    """Fails when a namespace whose own verdict abstains still answers a hit, or when a
    hit under the threshold of a namespace that answers is shown."""
    world.namespace("weak", ("w1", 0.10), ("w2", 0.05))
    world.namespace("mixed", ("strong", 0.80), ("tail", 0.10))
    out = await _search()
    assert _keys(out) == [("mixed", "strong")]
    # a namespace that abstained was still read
    assert out.namespaces_searched == [HOME, "weak", "mixed"]


async def test_a_narrowed_token_gets_none(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a token bounded to one user or session is served another namespace's
    rows, or the take-up read is made for it."""
    world.namespace("t1", ("a", 0.9))
    monkeypatch.setattr(taken_up, "request_narrowed", lambda: True)
    out = await _search()
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.take_up_reads == 0 and world.queries("t1") == []


async def test_a_narrowed_read_scope_gets_none(world: _World) -> None:
    """Fails when a request that narrows itself below the namespace is served the
    taken-up namespaces' rows."""
    world.namespace("t1", ("a", 0.9))
    out = await _search(read_scope="own_user", user_id="u1")
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.take_up_reads == 0 and world.queries("t1") == []


async def test_a_merged_pass_and_a_page_request_get_none(world: _World) -> None:
    """Fails when a pass its parent merges, or a request for a parked page, starts the
    read: the parent serves the first, and the parked list is the home pool's."""
    from server.memory.app.search import handle_memory_search

    world.namespace("t1", ("a", 0.9))
    merged = MemorySearchInput(
        org="o", namespace=HOME, agent="a", query="q", namespace_scope="taken_up", auto_touch=False
    )
    merged._merged_into_parent = True
    out = await handle_memory_search(merged)
    assert out.taken_up_results == [] and world.take_up_reads == 0

    paged = SimpleNamespace(
        namespace_scope="taken_up", read_scope="namespace", page="p1", _merged_into_parent=False
    )
    ctx = SimpleNamespace(input=paged, taken_up_task=None)
    assert taken_up.launch(ctx) is None and ctx.taken_up_task is None  # type: ignore[arg-type]
    assert world.take_up_reads == 0


async def test_taken_up_under_an_all_mine_default_is_settled_to_all_mine(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a deployment whose default reads every namespace of the caller serves
    a `taken_up` request less than its default, or when the value is rewritten on a
    deployment whose default is `this`."""
    from server.memory.app.search.request import _resolve_search_input
    from server.settings import settings

    asked = MemorySearchInput(org="o", namespace=HOME, query="q", namespace_scope="taken_up")
    settled, *_ = await _resolve_search_input(asked)
    assert settled.namespace_scope == "taken_up"
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    settled, *_ = await _resolve_search_input(asked)
    assert settled.namespace_scope == "all_mine"
    unset, *_ = await _resolve_search_input(asked.model_copy(update={"namespace_scope": None}))
    assert unset.namespace_scope == "all_mine"


async def test_a_hit_with_two_writers_names_none(world: _World) -> None:
    """Fails when a hit whose rows were written by two people names one of them, or a
    hit that names its own row is not labelled with that row's writer."""
    world.namespace("t1", ("shared-key", 0.9), ("own-row", 0.8))
    world.env.hits_by_ns["t1"][0] = _leg_hit("shared-key", 0.9, agent=None)
    world.rows[("t1", "shared-key")] = [
        _row("same", actor=ADA, agent="a"),
        _row("same", actor="human:bob@example.com", agent="b"),
    ]
    world.rows[("t1", "own-row")] = [
        _row("x", actor=ADA, agent="a"),
        _row("y", actor="human:bob@example.com", agent="b"),
    ]
    out = await _search()
    assert [(h.memory_key, h.author) for h in out.taken_up_results] == [
        ("shared-key", ""),
        ("own-row", ADA),
    ]
    # a row with no recorded writer names none either
    world.rows[("t1", "own-row")] = [_row("x", actor="")]
    out = await _search()
    assert out.taken_up_results[1].author == ""


async def test_a_copy_among_taken_up_hits_is_dropped(world: _World) -> None:
    """Fails when the same text is answered twice (from two taken-up namespaces, or
    from one of them and the home results), or when a hit whose rows carry two hashes is
    treated as a copy."""
    world.namespace("t1", ("guide", 0.70), digest="same-text")
    world.namespace("t2", ("guide-copy", 0.90), digest="same-text")
    world.namespace("t3", ("home-copy", 0.95), ("two-hashes", 0.60))
    world.rows[("t3", "home-copy")] = [_row("h1")]  # the hash of the home hit `home-1`
    world.env.hits_by_ns["t3"][1] = _leg_hit("two-hashes", 0.60, agent=None)
    world.rows[("t3", "two-hashes")] = [_row("same-text", agent="a"), _row("other", agent="b")]
    out = await _search()
    assert _keys(out) == [("t2", "guide-copy"), ("t3", "two-hashes")]
    # the one read covers the rows of the taken-up hits and of the home hits
    [keys] = world.row_reads
    assert {(HOME, "home-1"), (HOME, "home-2"), ("t1", "guide")} <= set(keys)


async def test_a_high_sensitivity_row_and_a_hit_with_no_live_row_are_dropped(
    world: _World,
) -> None:
    """Fails when a hit whose row is graded high, or whose row the read did not return,
    is answered."""
    world.namespace("t1", ("secret", 0.9), ("gone", 0.8), ("plain", 0.7))
    world.rows[("t1", "secret")] = [_row("s", sensitivity="high")]
    del world.rows[("t1", "gone")]
    out = await _search()
    assert _keys(out) == [("t1", "plain")]


async def test_a_stale_hit_is_dropped_under_the_postgres_authority(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up hit the Postgres authority no longer serves is answered."""
    from server.memory.app.search import pg_validation

    world.namespace("t1", ("current", 0.9), ("replaced", 0.8))
    judged: list[tuple[str, list[str]]] = []

    async def _stale(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        judged.append((namespace, [h.memory_key for h in hits]))
        return [h.memory_key == "replaced" for h in hits]

    monkeypatch.setattr(pg_validation, "stale_flags", _stale)
    out = await _search()
    assert judged == [("t1", ["current", "replaced"])]
    assert _keys(out) == [("t1", "current")]


async def test_search_items_and_search_keys_include_the_taken_up_hits(world: _World) -> None:
    """Fails when a taken-up hit is not receipted or recorded as served, or is recorded
    under the home namespace, or when a search with `auto_touch` false records a served
    row."""
    from server.memory.app import read_receipts, served_reads

    world.namespace("t1", ("a", 0.9))
    out = await _search()
    asked = SimpleNamespace(namespace=HOME, auto_touch=True)
    items = read_receipts.search_items(asked, out)
    assert [(i.namespace, i.key, i.version) for i in items] == [
        (HOME, "home-1", 1),
        (HOME, "home-2", 1),
        ("t1", "a", 1),
    ]
    assert served_reads.search_keys(asked, out) == [
        (HOME, "home-1"),
        (HOME, "home-2"),
        ("t1", "a"),
    ]
    assert served_reads.search_keys(SimpleNamespace(namespace=HOME, auto_touch=False), out) == []
    # memory.ask shares the extractor, and its answer has no such list
    ask = SimpleNamespace(results=out.results)
    assert len(read_receipts.search_items(asked, ask)) == 2


def test_rows_of_hit_narrows_as_the_pack_did() -> None:
    """Fails when a hit is given the rows of another writer or session under its key:
    a hit names its own row, a chunk and a shared hit narrow by their own fields, and a
    hit that says nothing keeps every row."""
    alice = {"agent": "a", "user_id": "alice", "session_id": "s-a", "actor": "alice"}
    mallory = {"agent": "a", "user_id": "mallory", "session_id": "s-m", "actor": "mallory"}
    rows = {("ns", "k"): [alice, mallory]}

    def hit(**kw: Any) -> Any:
        return _MemorySearchHit(
            memory_key="k",
            memory_type="semantic",
            content_excerpt="x",
            distance=0.1,
            similarity=0.9,
            **kw,
        )

    assert rows_of_hit(rows, hit(session_id="s-m"), "ns") == [mallory]
    assert rows_of_hit(rows, hit(user_id="alice"), "ns") == [alice]
    assert rows_of_hit(rows, hit(), "ns") == [alice, mallory]
    assert rows_of_hit({}, hit(session_id="s-m"), "ns") == []
    assert rows_of_hit(rows, hit(namespace="other"), "ns") == []
    named = hit()
    named._row_identity = ("a", "alice", "s-a")
    assert rows_of_hit(rows, named, "ns") == [alice]
    chunk = hit(session_id="s-m", source="chunk")
    chunk._row_identity = ("transcript-agent", "mallory", "s-m")
    assert rows_of_hit(rows, chunk, "ns") == [mallory]
    shared = hit(session_id="s-m")
    shared._row_identity = ("_shared", "-", "-")
    assert rows_of_hit(rows, shared, "ns") == [mallory]


# --- chaos: each fails when the search raises or `results` change -------------------


async def test_one_failing_namespace_is_dropped_and_reported(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one namespace's failed read fails the search, takes the other
    namespaces' hits with it, or is not named in `degraded`."""
    import server.memory.app.retrieval as retrieval

    for ns in ("t1", "t2", "t3"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    this = await _search("this")
    answer = retrieval.vector_search

    async def _failing(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "t2":
            raise RuntimeError("the read of t2 failed")
        return await answer(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _failing)
    out = await _search()
    assert _home(out) == _home(this)
    assert _keys(out) == [("t1", "t1-key"), ("t3", "t3-key")]
    assert out.namespaces_searched == [HOME, "t1", "t3"]
    assert out.namespaces_skipped == []
    assert out.retrieval_work["taken_up_namespaces"] == 2
    assert "memory.search: taken_up_namespace_dropped (t2)" in degradations.current()


async def test_a_namespace_past_300_ms_is_dropped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace whose read outruns its bound holds the search, or when its
    bound is not 300 ms."""
    import server.memory.app.retrieval as retrieval

    assert taken_up.READ_TIMEOUT_S == 0.3
    for ns in ("t1", "t2"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    this = await _search("this")
    answer = retrieval.vector_search
    never = asyncio.Event()

    async def _stuck(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "t2":
            await never.wait()
        return await answer(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _stuck)
    monkeypatch.setattr(taken_up, "READ_TIMEOUT_S", 0.05)
    out = await _search()
    assert _home(out) == _home(this)
    assert _keys(out) == [("t1", "t1-key")]
    assert out.namespaces_searched == [HOME, "t1"]
    assert "memory.search: taken_up_namespace_dropped (t2)" in degradations.current()


async def test_a_failed_take_up_read_answers_none_and_degrades(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed take-up read fails the search, or reads any other namespace
    instead of answering no taken-up hit."""
    world.namespace("t1", ("a", 0.9))
    this = await _search("this")

    async def _unread(org: str, home: str) -> list[str]:
        raise RuntimeError("grants unread")

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", _unread
    )
    out = await _search()
    assert _home(out) == _home(this)
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.queries("t1") == []
    assert any(n.startswith("memory.search: taken_up_unread") for n in degradations.current())


async def test_a_failed_row_read_answers_none_and_degrades(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed or slow row read fails the search or still answers a hit:
    without its row a hit's sensitivity is not known."""
    world.namespace("t1", ("a", 0.9))
    this = await _search("this")

    async def _unread(org: str, keys: Any, *, scope: Any, ch: Any = None) -> dict:
        raise RuntimeError("rows unread")

    monkeypatch.setattr("server.memory.store.live_rows_by_key", _unread)
    out = await _search()
    assert _home(out) == _home(this)
    assert out.taken_up_results == []
    assert out.namespaces_searched == [HOME, "t1"]
    noted = "memory.search: taken_up_rows_unread"
    assert any(n.startswith(noted) for n in degradations.current())

    never = asyncio.Event()

    async def _slow(org: str, keys: Any, *, scope: Any, ch: Any = None) -> dict:
        await never.wait()
        return {}

    monkeypatch.setattr("server.memory.store.live_rows_by_key", _slow)
    monkeypatch.setattr(taken_up, "READ_TIMEOUT_S", 0.05)
    out = await _search()
    assert _home(out) == _home(this) and out.taken_up_results == []
    assert any(n.startswith(noted) for n in degradations.current())

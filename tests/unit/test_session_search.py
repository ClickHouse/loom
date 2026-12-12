"""Session search over recorded turns (server.knowledge.app.session_search)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import bm25 as kb
from server.knowledge.app import session_search as ss
from server.knowledge.app.conversation_search import ConversationHit
from server.knowledge.store import session_lexical as S
from server.observability import degradations
from server.settings import settings
from tests.unit._fake_credentials import OPENAI_KEY
from tests.unit.session_reach_fakes import every_session, everyone

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _at(day: int) -> datetime:
    return T0.replace(day=day)


@dataclass
class World:
    """The stores a search reads: turns (namespace, thread, msg_id, said, day, text) and the
    statistics it is given."""

    turns: list[tuple[str, str, str, str, int, str]] = field(default_factory=list)
    stats: kb.SessionStats | None = None
    partitions: list[tuple[str, int]] = field(default_factory=list)
    semantic: list[tuple[str, str, float]] = field(default_factory=list)  # thread, msg, distance
    # A turn's writer by its text, and a meaning hit's by its (thread, msg); '' when absent.
    writer_of: dict[str, str] = field(default_factory=dict)
    semantic_writer: dict[tuple[str, str], str] = field(default_factory=dict)
    embed_fails: bool = False
    ranked: list[S.TurnFilter] = field(default_factory=list)
    counted: list[S.TurnFilter] = field(default_factory=list)
    vector_keys: list[Any] = field(default_factory=list)
    vector_namespaces: list[str] = field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    def row(t: tuple[str, str, str, str, int, str]) -> dict[str, Any]:
        ns, tid, msg, said, day, text = t
        return {
            "namespace": ns,
            "session_id": tid,
            "thread_id": tid,
            "msg_id": msg,
            "h": hash(text) & 0xFFFF,
            "said": said,
            "ts": _at(day),
            "writer": w.writer_of.get(text, ""),
            "content": text,
        }

    async def stats(*_a: Any, **_k: Any) -> kb.SessionStats | None:
        return w.stats

    async def rank(f: S.TurnFilter, scoring: Any, *, window: int, order: str) -> list[dict]:
        w.ranked.append(f)
        words = [*f.narrow_tokens, *f.phrase_tokens]
        held = {"any": any, "all": all, "none": lambda _: True}[f.narrow]

        def kept(text: str) -> bool:
            text = text.lower()
            return all(x in text for x in f.phrase_tokens) and (
                not f.narrow_tokens or held(x in text for x in f.narrow_tokens)
            )

        rows = [
            {**row(t), "lexical": float(sum(t[5].lower().count(x) for x in words))}
            for t in w.turns
            if kept(t[5])
        ]
        key = (lambda r: (-r["lexical"], -r["ts"].timestamp())) if order == "relevance" else None
        rows.sort(key=key or (lambda r: -r["ts"].timestamp()))
        return rows[:window]

    async def partitions(f: S.TurnFilter) -> list[tuple[str, int]]:
        w.counted.append(f)
        return w.partitions

    async def numbers(_org: str, keys: list[tuple[str, str, str]]) -> list[dict]:
        out = []
        for n, t in enumerate(w.turns, 1):
            if (t[0], t[1], t[2]) in keys:
                out.append({**row(t), "n": n, "turn_text": t[5], "writers": [row(t)["writer"]]})
        return out

    async def titles(_org: str, pairs: list[tuple[str, str]]) -> dict:
        return {p: f"title {p[1]}" for p in pairs}

    async def creators(_org: str, _writers: Any) -> dict:
        return {}

    class Embedder:
        model_name = "m"

        async def embed(self, _text: str) -> list[float]:
            if w.embed_fails:
                raise RuntimeError("embedder down")
            return [0.1]

    async def vectors(q: Any) -> list[ConversationHit]:
        w.vector_keys.append(q.keys)
        w.vector_namespaces.append(q.namespace)
        said = {(t[1], t[2]): (t[3], t[4]) for t in w.turns}
        return [
            ConversationHit(
                thread_id=tid,
                msg_id=msg,
                role=said[tid, msg][0],
                ts=_at(said[tid, msg][1]),
                writer=w.semantic_writer.get((tid, msg), ""),
                distance=d,
            )
            for tid, msg, d in w.semantic
            if q.keys is None or (tid, msg) in q.keys
        ]

    monkeypatch.setattr(ss, "session_reach", every_session)
    monkeypatch.setattr(ss, "token_creators", creators)
    monkeypatch.setattr(ss, "get_client", lambda: None)
    monkeypatch.setattr(ss, "get_embedder", lambda: Embedder())
    monkeypatch.setattr(ss, "vector_search", vectors)
    monkeypatch.setattr(kb, "session_stats", stats)
    monkeypatch.setattr(S, "rank_conversations", rank)
    monkeypatch.setattr(S, "candidate_partitions", partitions)
    monkeypatch.setattr(S, "conversation_turn_numbers", numbers)
    monkeypatch.setattr(S, "thread_titles", titles)
    return w


def _q(query: str = "", **kw: Any) -> ss.SessionQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "namespaces": ["ns"],
        "query": query,
        "phrase": None,
        "mode": "lexical",
        "order": "relevance",
        "since": None,
        "until": None,
        "mine": False,
        "thread_id": None,
        "role": None,
        "run_id": None,
        "user_id": None,
        "top_k": 5,
        "lexical_weight": 1.0,
        "scope": WHOLE_NAMESPACE,
    }
    base.update(kw)
    return ss.SessionQuery(**base)


def _stats(n: int, **df: int) -> kb.SessionStats:
    return kb.SessionStats(n=n, avgdl=10.0, df=df)


async def test_a_rare_word_narrows_to_turns_holding_any_rare_word(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "the deploy hit ECONNRESET"),
        ("ns", "t2", "m1", "assistant", 2, "the deploy went fine"),
    ]
    world.stats = _stats(100, deploy=50, econnreset=2)
    page = await ss.search(_q("deploy ECONNRESET"))
    [f] = world.ranked
    assert (f.narrow, f.narrow_tokens) == ("any", ["econnreset"])
    [hit] = page.hits
    assert (hit.session_id, hit.turn, hit.ref, hit.said) == ("t1", 1, "session:t1#1", "user")
    assert hit.title == "title t1" and hit.by == "" and hit.match == "lexical"
    assert "ECONNRESET" in hit.excerpt and page.lexical_truncated is False


async def test_common_words_alone_need_a_turn_holding_all_of_them(world: World) -> None:
    world.stats = _stats(100, deploy=50, the=90)
    await ss.search(_q("the deploy"))
    [f] = world.ranked
    assert (f.narrow, sorted(f.narrow_tokens)) == ("all", ["deploy", "the"])


async def test_without_statistics_the_words_still_answer_newest_first(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "deploy failed"),
        ("ns", "t2", "m1", "user", 3, "deploy again"),
    ]
    page = await ss.search(_q("deploy"))
    assert [h.session_id for h in page.hits] == ["t2", "t1"]
    assert world.ranked[0].narrow_tokens == ["deploy"]


async def test_words_too_short_to_index_match_nothing(world: World) -> None:
    world.turns = [("ns", "t1", "m1", "user", 1, "go to it")]
    assert (await ss.search(_q("go to"))).hits == []
    assert world.ranked == []


async def test_an_estimate_over_the_cap_whose_count_fits_truncates_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_max_candidates", 1_000)
    world.stats = _stats(100_000, deploy=5_000)
    world.partitions = [("202611", 600), ("202610", 300)]
    page = await ss.search(_q("deploy"))
    assert page.lexical_truncated is False and world.ranked[0].partition_floor == ""


async def test_a_count_over_the_cap_reads_the_newest_partitions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_max_candidates", 1_000)
    world.stats = _stats(100_000, deploy=5_000)
    world.partitions = [("202612", 400), ("202611", 500), ("202610", 300)]
    page = await ss.search(_q("deploy"))
    assert page.lexical_truncated is True and world.ranked[0].partition_floor == "202611"
    # the newest partition alone when it does not fit by itself
    world.ranked.clear()
    world.partitions = [("202612", 4_000), ("202611", 500)]
    await ss.search(_q("deploy"))
    assert world.ranked[0].partition_floor == "202612"


async def test_a_search_inside_one_thread_is_never_cut(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_max_candidates", 1_000)
    world.stats = _stats(100_000, deploy=5_000)
    page = await ss.search(_q("deploy", thread_id="t1"))
    assert page.lexical_truncated is False and world.counted == []


async def test_a_phrase_and_the_querys_rare_words_both_narrow(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "connection reset by peer"),
        ("ns", "t2", "m1", "user", 2, "reset the connection"),
    ]
    world.stats = _stats(100, peer=1)
    world.semantic = [("t2", "m1", 0.1), ("t1", "m1", 0.2)]
    await ss.search(_q("peer", phrase="connection reset", mode="hybrid"))
    [f] = world.ranked
    assert (f.narrow, f.narrow_tokens) == ("any", ["peer"])
    assert f.phrase_tokens == ["connection", "reset"]
    assert f.phrase_re == r"\bconnection\s+reset\b"
    # the meaning leg reads only the turns the words leg found
    assert world.vector_keys == [[("t1", "m1")]]
    # in semantic mode only the phrase narrows: the meaning leg finds turns without the words
    world.ranked.clear()
    await ss.search(_q("peer", phrase="connection reset", mode="semantic"))
    assert world.ranked[0].narrow == "none"


async def test_a_phrase_of_common_words_is_capped_by_its_rarest_word(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_max_candidates", 1_000)
    world.stats = _stats(100_000, the=90_000, error=60_000, econnreset=2)
    world.partitions = [("202612", 800), ("202611", 700)]
    page = await ss.search(_q(phrase="the error"))
    assert page.lexical_truncated is True
    [counted] = world.counted
    assert counted.phrase_tokens == ["the", "error"]
    assert world.ranked[0].partition_floor == "202612"
    # a rare query word bounds the candidates below the cap: nothing is counted or cut
    world.ranked.clear()
    world.counted.clear()
    page = await ss.search(_q("econnreset", phrase="the error"))
    assert page.lexical_truncated is False and world.counted == []
    assert world.ranked[0].partition_floor == ""


async def test_a_phrase_bounds_the_meaning_leg_to_each_namespaces_own_turns(
    world: World,
) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "connection reset by peer"),
        ("team", "t2", "m1", "user", 2, "lunch at noon"),
    ]
    world.stats = _stats(100, peer=1)
    await ss.search(_q("peer", phrase="connection reset", mode="hybrid", namespaces=["ns", "team"]))
    # no turn of "team" holds the phrase: its embeddings are not read
    assert world.vector_namespaces == ["ns"] and world.vector_keys == [[("t1", "m1")]]


async def test_a_phrase_no_turn_holds_skips_the_meaning_leg(world: World) -> None:
    world.semantic = [("t1", "m1", 0.1)]
    world.turns = [("ns", "t1", "m1", "user", 1, "other words")]
    page = await ss.search(_q("words", phrase="absent phrase", mode="hybrid"))
    assert page.hits == [] and world.vector_keys == []


async def test_hybrid_fuses_a_turn_both_legs_found_into_one_hit(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "deploy failed with ECONNRESET"),
        ("ns", "t2", "m1", "assistant", 2, "the network was flaky"),
    ]
    world.stats = _stats(100, econnreset=1)
    world.semantic = [("t2", "m1", 0.1), ("t1", "m1", 0.3)]
    page = await ss.search(_q("econnreset", mode="hybrid"))
    assert [(h.session_id, h.match) for h in page.hits] == [("t1", "both"), ("t2", "semantic")]
    # the meaning hit takes its turn's number and text from the page read
    assert page.hits[1].turn == 2 and page.hits[1].excerpt == "the network was flaky"


async def test_a_meaning_hit_serves_only_its_own_writers_turn(world: World) -> None:
    # two writers gave different turns of one thread the same msg_id
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "writer a private text"),
        ("ns", "t1", "m1", "user", 2, "writer b own text"),
    ]
    world.writer_of = {"writer a private text": "a", "writer b own text": "b"}
    world.semantic = [("t1", "m1", 0.1)]
    world.semantic_writer = {("t1", "m1"): "b"}
    [hit] = (await ss.search(_q("text", mode="semantic"))).hits
    assert (hit.content, hit.turn, hit.writer) == ("writer b own text", 2, "b")
    # a meaning hit no live row of its writer backs is dropped
    world.semantic_writer = {("t1", "m1"): "c"}
    assert (await ss.search(_q("text", mode="semantic"))).hits == []


async def test_recent_orders_the_page_newest_first(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 1, "deploy deploy deploy"),
        ("ns", "t2", "m1", "user", 9, "deploy"),
    ]
    world.stats = _stats(100, deploy=2)
    world.semantic = [("t1", "m1", 0.1)]
    page = await ss.search(_q("deploy", mode="hybrid", order="recent"))
    assert [h.session_id for h in page.hits] == ["t2", "t1"]


async def test_an_embedder_failure_leaves_the_words_to_answer(world: World) -> None:
    world.turns = [("ns", "t1", "m1", "user", 1, "deploy")]
    world.embed_fails = True
    degradations.begin()  # as a request does; the legs run as tasks sharing its notes
    page = await ss.search(_q("deploy", mode="hybrid"))
    assert [h.session_id for h in page.hits] == ["t1"]
    assert degradations.current() == ["embedder: conversation_semantic_dropped (RuntimeError)"]


async def test_a_turn_that_reads_as_a_credential_is_held_and_the_page_still_fills(
    world: World,
) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 3, "deploy with " + OPENAI_KEY),
        ("ns", "t2", "m1", "user", 2, "deploy"),
        ("ns", "t3", "m1", "user", 1, "deploy again"),
    ]
    page = await ss.search(_q("deploy", top_k=2))
    assert [h.session_id for h in page.hits] == ["t2", "t3"]


async def test_no_reachable_namespace_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nobody(_org: str, _nss: list[str]):
        return everyone()

    monkeypatch.setattr(ss, "session_reach", nobody)
    assert (await ss.search(_q("deploy"))).hits == [] and world.ranked == []


async def test_a_live_excerpt_length_is_read_per_search(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_excerpt_chars", 12)
    world.turns = [("ns", "t1", "m1", "user", 1, "x " * 50 + "deploy " + "y " * 50)]
    [hit] = (await ss.search(_q("deploy"))).hits
    assert "deploy" in hit.excerpt and len(hit.excerpt) == 14

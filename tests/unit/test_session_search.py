"""Session search over recorded and kept turns (server.knowledge.app.session_search)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core import cut_deadline
from server.core.read_envelope import RerankLeg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_conversations import ConversationSearchSavedMessagesInput
from server.knowledge.app import bm25 as kb
from server.knowledge.app import conversations, session_rerank
from server.knowledge.app import session_search as ss
from server.knowledge.app.conversation_search import ConversationHit
from server.knowledge.app.session_reach import session_reach
from server.knowledge.store import session_lexical as S
from server.memory.app import rerank as rerank_mod
from server.observability import degradations
from server.settings import settings
from tests.unit._fake_credentials import OPENAI_KEY
from tests.unit.session_reach_fakes import every_session, everyone, read_for_a_group, reader_of

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _at(day: int) -> datetime:
    return T0.replace(day=day)


@dataclass
class World:
    """The stores a search reads: recorded turns (namespace, thread, msg_id, said, day, text),
    kept evidence turns (namespace, session, said, day, text) and the statistics it is
    given."""

    turns: list[tuple[str, str, str, str, int, str]] = field(default_factory=list)
    evidence: list[tuple[str, str, str, int, str]] = field(default_factory=list)
    stats: kb.SessionStats | None = None
    partitions: list[tuple[str, int]] = field(default_factory=list)
    semantic: list[tuple[str, str, float]] = field(default_factory=list)  # thread, msg, distance
    # A turn's writer by its text, and a meaning hit's by its (thread, msg); '' when absent.
    writer_of: dict[str, str] = field(default_factory=dict)
    semantic_writer: dict[tuple[str, str], str] = field(default_factory=dict)
    embed_fails: bool = False
    ranked: list[S.TurnFilter] = field(default_factory=list)
    ranked_evidence: list[S.TurnFilter] = field(default_factory=list)
    counted: list[S.TurnFilter] = field(default_factory=list)
    vector_keys: list[Any] = field(default_factory=list)
    vector_namespaces: list[str] = field(default_factory=list)
    vector_queries: list[Any] = field(default_factory=list)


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

    def kept_row(e: tuple[str, str, str, int, str]) -> dict[str, Any]:
        ns, sid, said, day, text = e
        sha = str(hash(text) & 0xFFFF)
        return {
            "namespace": ns,
            "session_id": sid,
            "said": said,
            "sha": sha,
            "ts": _at(day),
            "writer": w.writer_of.get(text, ""),
            "content": text,
        }

    def ranked(
        rows: list[dict], f: S.TurnFilter, *, window: int, order: str, counted: Any
    ) -> list[dict]:
        words = [*f.narrow_tokens, *f.phrase_tokens]
        held = {"any": any, "all": all, "none": lambda _: True}[f.narrow]

        def kept(text: str) -> bool:
            text = text.lower()
            return all(x in text for x in f.phrase_tokens) and (
                not f.narrow_tokens or held(x in text for x in f.narrow_tokens)
            )

        out = [
            {
                **r,
                "lexical": float(sum(r["content"].lower().count(x) for x in words)),
                "matched": sum(x in r["content"].lower() for x in counted),
            }
            for r in rows
            if kept(r["content"])
        ]
        key = (lambda r: (-r["lexical"], -r["ts"].timestamp())) if order == "relevance" else None
        out.sort(key=key or (lambda r: -r["ts"].timestamp()))
        return out[:window]

    async def rank(f: S.TurnFilter, _scoring: Any, **kw: Any) -> list[dict]:
        w.ranked.append(f)
        return ranked([row(t) for t in w.turns], f, **kw)

    async def rank_evidence(f: S.TurnFilter, _scoring: Any, **kw: Any) -> list[dict]:
        w.ranked_evidence.append(f)
        return ranked([kept_row(e) for e in w.evidence], f, **kw)

    async def recorded(_org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return {(t[0], t[1]) for t in w.turns} & set(pairs)

    async def partitions(f: S.TurnFilter, *, table: S.TurnTable) -> list[tuple[str, int]]:
        if table is S.CONVERSATIONS:
            w.counted.append(f)
            return w.partitions
        return []

    async def numbers(_org: str, keys: list[tuple[str, str, str]]) -> list[dict]:
        out = []
        for n, t in enumerate(w.turns, 1):
            if (t[0], t[1], t[2]) in keys:
                out.append({**row(t), "n": n, "turn_text": t[5], "writers": [row(t)["writer"]]})
        return out

    async def kept_numbers(_org: str, keys: list[tuple[str, str, str, str]]) -> list[dict]:
        out = []
        for i, e in enumerate(w.evidence):
            r = kept_row(e)
            if (r["namespace"], r["session_id"], r["said"], r["sha"]) in keys:
                # a turn's place among its session's kept turns
                n = 1 + sum(x[:2] == e[:2] for x in w.evidence[:i])
                out.append({**r, "n": n, "turn_text": e[4]})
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
        w.vector_queries.append(q)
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
    monkeypatch.setattr(S, "rank_evidence", rank_evidence)
    monkeypatch.setattr(S, "sessions_with_conversations", recorded)
    monkeypatch.setattr(S, "candidate_partitions", partitions)
    monkeypatch.setattr(S, "conversation_turn_numbers", numbers)
    monkeypatch.setattr(S, "evidence_turn_numbers", kept_numbers)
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


async def test_in_semantic_mode_kept_turns_holding_the_phrase_crowd_out_no_recorded_one(
    world: World,
) -> None:
    window = ss.leg_window(1)
    # more kept turns than the words leg ranks, each holding the phrase twice and newer
    world.evidence = [
        ("ns", f"s{i}", "user", 10 + i, "connection reset, connection reset") for i in range(window)
    ]
    world.turns = [("ns", "t1", "m1", "user", 1, "connection reset by peer")]
    world.stats = _stats(100, peer=1, connection=window + 1, reset=window + 1)
    world.semantic = [("t1", "m1", 0.1)]
    page = await ss.search(_q("peer", phrase="connection reset", mode="semantic", top_k=1))
    assert world.ranked_evidence == [] and world.vector_keys == [[("t1", "m1")]]
    assert [(h.session_id, h.match) for h in page.hits] == [("t1", "semantic")]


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


async def test_kept_turns_are_found_with_recording_off(world: World) -> None:
    world.evidence = [
        ("ns", "s1", "user", 1, "where is the retry budget"),
        ("ns", "s1", "assistant", 2, "the retry budget lives in settings"),
    ]
    world.stats = _stats(100, retry=2, budget=2)
    page = await ss.search(_q("retry budget"))
    # equal scores: the newer turn first
    assert [(h.source, h.ref, h.said) for h in page.hits] == [
        ("evidence", "session:s1#2", "assistant"),
        ("evidence", "session:s1#1", "user"),
    ]
    # only a recorded session has a thread title
    assert {h.title for h in page.hits} == {""}
    assert page.hits[0].rare_matched == 2


async def test_a_session_with_a_recording_is_served_from_it_alone(world: World) -> None:
    world.turns = [("ns", "t1", "m1", "user", 1, "the retry budget")]
    world.evidence = [("ns", "t1", "user", 1, "the retry budget"), ("ns", "s2", "user", 2, "retry")]
    world.stats = _stats(100, retry=3)
    page = await ss.search(_q("retry"))
    assert sorted((h.source, h.session_id) for h in page.hits) == [
        ("conversation", "t1"),
        ("evidence", "s2"),
    ]


async def test_a_session_gives_at_most_two_hits_a_page(world: World) -> None:
    world.turns = [
        ("ns", "t1", "m1", "user", 4, "deploy one"),
        ("ns", "t1", "m2", "user", 3, "deploy two"),
        ("ns", "t1", "m3", "user", 2, "deploy three"),
        ("ns", "t2", "m1", "user", 1, "deploy four"),
    ]
    page = await ss.search(_q("deploy"))
    assert [h.session_id for h in page.hits] == ["t1", "t1", "t2"]
    # inside one thread every turn counts
    page = await ss.search(_q("deploy", thread_id="t1"))
    assert len(page.hits) == 4


async def test_a_repository_search_reads_by_words_alone(world: World) -> None:
    world.evidence = [("ns", "s1", "user", 1, "deploy")]
    world.semantic = [("t1", "m1", 0.1)]
    await ss.search(_q("deploy", mode="hybrid", repo="2b36"))
    assert world.vector_queries == [] and world.ranked_evidence[0].repo == "2b36"


async def test_the_current_session_is_left_out_of_both_legs(world: World) -> None:
    world.turns = [("ns", "t1", "m1", "user", 1, "deploy")]
    await ss.search(_q("deploy", mode="hybrid", exclude_thread="now"))
    assert world.ranked[0].exclude_thread == "now"
    assert world.ranked_evidence[0].exclude_thread == "now"
    assert world.vector_queries[0].exclude_thread == "now"


async def test_saved_messages_read_the_recorded_turns_only(world: World) -> None:
    world.evidence = [("ns", "s1", "user", 1, "deploy")]
    page = await ss.search(_q("deploy", sources=("conversation",), saved_only=True))
    assert page.hits == [] and world.ranked_evidence == []


@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_the_saved_search_for_an_audience_reads_only_where_every_session_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """`conversation.search_saved_messages` under the reach `session_reach` reads for the
    request, by words and by meaning. Read for an audience that narrows it, in a
    namespace that is not the caller's own and does not record conversations, it answers
    no hit and neither leg sends a statement. Where the namespace records conversations
    both legs read every session, with no writer list. Read for the caller alone, both
    legs read with the caller's writer list in both. Fails when a saved search for an
    audience reaches the caller's own sessions."""
    monkeypatch.setattr(ss, "session_reach", session_reach)
    world.turns = [("ns", "t1", "m1", "user", 1, "deploy notes")]
    world.semantic = [("t1", "m1", 0.1)]
    asked = ConversationSearchSavedMessagesInput(
        org="o", namespace="ns", agent="*", user_id="-", query="deploy"
    )

    async def read() -> tuple[int, list[tuple[tuple[str, ...], tuple[list[str], list[str]]]]]:
        """(the hits answered, each leg's writer list and split of the namespace)."""
        world.ranked.clear()
        world.vector_queries.clear()
        out = await conversations.handle_conversation_search_saved_messages(asked)
        legs = [*world.ranked, *world.vector_queries]
        return len(out.hits), [(leg.reach.mine, leg.reach.split()) for leg in legs]

    with reader_of(monkeypatch, "o", "ns", recording=recording) as me:
        alone = await read()
        with read_for_a_group("o"):
            for_a_group = await read()
    whole, own = (["ns"], []), ([], ["ns"])
    assert alone == (1, [((me,), whole if recording else own)] * 2)
    assert for_a_group == ((1, [((), whole)] * 2) if recording else (0, []))


async def test_empty_note_causes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # recording is off in every namespace the fakes reach
    assert (await ss.search(_q("deploy", mode="semantic"))).empty_note == ss.SEMANTIC_NOTE.format(
        ns="ns"
    )
    world.stats = _stats(0, deploy=0)
    monkeypatch.setattr(settings, "extraction_queue_enabled", False)
    page = await ss.search(_q("deploy"))
    assert page.empty_note == ss.NOTHING_KEPT_WORKER_OFF_NOTE.format(ns="ns")
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    assert (await ss.search(_q("deploy"))).empty_note == ss.NOTHING_KEPT_NOTE.format(ns="ns")
    world.stats = _stats(100, deploy=1)
    assert (await ss.search(_q("deploy"))).empty_note == ss.NO_MATCH_NOTE


def _mine_only(owner_email: str) -> Any:
    async def reach(_org: str, namespaces: list[str]) -> Any:
        return replace(
            everyone(*namespaces),
            me="w",
            mine=("w",),
            by_ns={
                ns: replace(r, everyone=False, own=False, owner_email=owner_email)
                for ns, r in everyone(*namespaces).by_ns.items()
            },
        )

    return reach


async def test_empty_note_names_the_writer_list(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.stats = _stats(100, deploy=1)
    owned: list[str] = []

    async def creator_owns(_org: str, _ns: str, owner_email: str, _auth: Any) -> bool:
        owned.append(owner_email)
        return owner_email == "maker@x"

    monkeypatch.setattr(ss, "creator_owns", creator_owns)
    monkeypatch.setattr(ss, "current_auth", lambda: None)
    monkeypatch.setattr(ss, "session_reach", _mine_only("someone@x"))
    assert (await ss.search(_q("deploy"))).empty_note == ss.MINE_NOTE.format(ns="ns")
    # the token's maker owns the namespace: the token searches only what it wrote there
    monkeypatch.setattr(ss, "session_reach", _mine_only("maker@x"))
    assert (await ss.search(_q("deploy"))).empty_note == ss.TOKEN_NOTE.format(ns="ns")

    # so does a search for the caller's own sessions where every session is read
    async def own(_org: str, namespaces: list[str]) -> Any:
        reach = everyone(*namespaces)
        by_ns = {ns: replace(r, owner_email="maker@x") for ns, r in reach.by_ns.items()}
        return replace(reach, by_ns=by_ns)

    monkeypatch.setattr(ss, "session_reach", own)
    assert (await ss.search(_q("deploy", mine=True))).empty_note == ss.TOKEN_NOTE.format(ns="ns")
    assert owned == ["someone@x", "maker@x", "maker@x"]
    # a page with hits asks nothing
    world.turns = [("ns", "t1", "m1", "user", 1, "deploy")]
    monkeypatch.setattr(ss, "session_reach", _mine_only("maker@x"))
    assert (await ss.search(_q("deploy"))).hits and len(owned) == 3


# ---- the reranker --------------------------------------------------------------------


@pytest.fixture
def reranker(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A configured reranker that puts the candidates holding `best` first; `seen` keeps
    its calls. `fails` answers with that skip instead."""
    state: dict[str, Any] = {"best": "decided", "seen": [], "fails": None}

    async def outcome(**kw: Any) -> rerank_mod.RerankOutcome:
        state["seen"].append(kw)
        if state["fails"]:
            return rerank_mod.RerankOutcome(kw["candidates"], "skipped", state["fails"])
        ordered = sorted(kw["candidates"], key=lambda c: state["best"] not in c.content_excerpt)
        return rerank_mod.RerankOutcome(ordered, "applied")

    monkeypatch.setattr(rerank_mod, "rerank_outcome", outcome)
    monkeypatch.setattr(settings, "conversation_search_rerank_default", "builtin:cohere")
    return state


def _log_turns(n: int, session: str = "") -> list[tuple[str, str, str, str, int, str]]:
    """`n` turns that repeat the word, then the short turn that states the decision."""
    logs = [
        ("ns", session or f"t{i}", f"m{i}", "assistant", 20 - i, f"deploy deploy deploy log {i}")
        for i in range(n)
    ]
    return [*logs, ("ns", session or "answer", "m-answer", "user", 1, "we decided: no deploy")]


async def test_the_reranker_orders_the_fused_turns_before_the_page_is_cut(
    world: World, reranker: dict[str, Any]
) -> None:
    world.turns = _log_turns(6)
    page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert [h.session_id for h in page.hits] == ["answer", "t0"]
    assert page.rerank == RerankLeg(endpoint="builtin:cohere", state="applied")
    [call] = reranker["seen"]
    assert (call["query"], call["org"], len(call["candidates"])) == ("deploy", "o", 7)


async def test_the_reranker_picks_which_turns_of_a_session_the_page_takes(
    world: World, reranker: dict[str, Any]
) -> None:
    """Fails when the session cap is taken before the rerank: the decision is its session's
    seventh turn in fused order."""
    world.turns = _log_turns(6, session="t")
    page = await ss.search(_q("deploy", top_k=3, rerank=True))
    assert [h.msg_id for h in page.hits] == ["m-answer", "m0"]


async def test_turns_past_the_reranked_head_follow_it_in_fused_order(
    world: World, reranker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_rerank_top", 3)
    reranker["best"] = "log 2"
    world.turns = _log_turns(6)
    page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert [h.session_id for h in page.hits] == ["t2", "t0"]
    assert len(reranker["seen"][0]["candidates"]) == 3
    # one session fills the head: the page is completed from the turns after it
    world.turns = [
        *[("ns", "t", f"m{i}", "user", 20 - i, f"deploy deploy deploy log {i}") for i in range(3)],
        ("ns", "u", "m9", "user", 2, "a deploy elsewhere"),
    ]
    page = await ss.search(_q("deploy", top_k=2 + 1, thread_id=None, rerank=True))
    assert [(h.session_id, h.msg_id) for h in page.hits] == [("t", "m2"), ("t", "m0"), ("u", "m9")]


@pytest.mark.parametrize("reason", ["timeout", "error", "unavailable"])
async def test_a_reranker_that_fails_leaves_the_fused_order(
    world: World, reranker: dict[str, Any], reason: str
) -> None:
    world.turns = _log_turns(6)
    fused = await ss.search(_q("deploy", top_k=2))
    reranker["fails"] = reason
    page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert page.hits == fused.hits
    assert page.rerank is not None and (page.rerank.state, page.rerank.reason) == (
        "skipped",
        reason,
    )


async def test_an_endpoint_that_times_out_is_named_in_degraded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real rerank call over an endpoint that never answers in time."""

    async def slow(*_a: Any, **_k: Any) -> Any:
        raise httpx.ReadTimeout("no answer")

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example/v1"}')
    monkeypatch.setattr(settings, "conversation_search_rerank_default", "acme")
    monkeypatch.setattr(httpx.AsyncClient, "send", slow)
    world.turns = _log_turns(6)
    with degradations.scoped() as seen:
        page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert [h.session_id for h in page.hits] == ["t0", "t1"]
    assert page.rerank is not None and page.rerank.state == "skipped"
    assert any("input_order_kept" in str(d) for d in seen)


async def test_turns_the_session_cap_leaves_out_are_reranked_on_a_page_with_room(
    world: World, reranker: dict[str, Any]
) -> None:
    """Fails when the page's size alone decides the call: seven turns of one session fit
    twenty places, and the cap still takes two of them."""
    world.turns = _log_turns(6, session="t")
    page = await ss.search(_q("deploy", top_k=20, rerank=True))
    assert [h.msg_id for h in page.hits] == ["m-answer", "m0"]
    # A search of the one thread has no cap, and holds them all.
    page = await ss.search(_q("deploy", top_k=20, thread_id="t", rerank=True))
    assert len(page.hits) == 7 and page.rerank is None and len(reranker["seen"]) == 1


async def test_a_window_as_wide_as_the_page_is_reranked_when_more_turns_compete(
    world: World, reranker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reranked head alone decides whether every turn has a place: three
    turns fit three places, and seven compete for them."""
    monkeypatch.setattr(settings, "conversation_search_rerank_top", 3)
    reranker["best"] = "log 2"
    world.turns = _log_turns(6)
    page = await ss.search(_q("deploy", top_k=3, rerank=True))
    assert [h.session_id for h in page.hits] == ["t2", "t0", "t1"]
    assert page.rerank == RerankLeg(endpoint="builtin:cohere", state="applied")
    assert [len(call["candidates"]) for call in reranker["seen"]] == [3]


async def test_a_turn_past_the_window_that_reads_as_high_does_not_compete(
    world: World, reranker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "conversation_search_rerank_top", 3)
    held = ("ns", "secret", "m", "user", 1, f"a deploy with {OPENAI_KEY}")
    world.turns = [*_log_turns(3)[:-1], held]
    page = await ss.search(_q("deploy", top_k=3, rerank=True))
    assert [h.session_id for h in page.hits] == ["t0", "t1", "t2"]
    assert page.rerank is None and reranker["seen"] == []


async def test_a_page_that_holds_every_turn_makes_no_rerank_call(
    world: World, reranker: dict[str, Any]
) -> None:
    world.turns = _log_turns(3)
    page = await ss.search(_q("deploy", top_k=4, rerank=True))
    assert len(page.hits) == 4 and page.rerank is None and reranker["seen"] == []
    page = await ss.search(_q("deploy", top_k=3, rerank=True))
    assert len(page.hits) == 3 and len(reranker["seen"]) == 1


@pytest.mark.parametrize(
    "asked",
    [
        {"rerank": True, "order": "recent"},
        {"rerank": True, "query": "", "order": "recent"},
        {"rerank": False},
    ],
)
async def test_a_listing_and_a_search_that_asks_for_none_are_not_reranked(
    world: World, reranker: dict[str, Any], asked: dict[str, Any]
) -> None:
    world.turns = _log_turns(6)
    page = await ss.search(_q(**{"query": "deploy", "top_k": 2, **asked}))
    assert reranker["seen"] == [] and page.rerank is None


async def test_no_reranker_reads_a_turn_that_reads_as_high(
    world: World, reranker: dict[str, Any]
) -> None:
    world.turns = [
        ("ns", "secret", "m", "user", 25, f"deploy deploy deploy with {OPENAI_KEY}"),
        *_log_turns(6),
    ]
    page = await ss.search(_q("deploy", top_k=2, rerank=True))
    [call] = reranker["seen"]
    assert len(call["candidates"]) == 7
    assert not any(OPENAI_KEY in c.content_excerpt for c in call["candidates"])
    assert "secret" not in [h.session_id for h in page.hits]


async def test_the_reranker_reads_a_long_turn_around_its_match(
    world: World, reranker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_search_rerank_excerpt_chars", 100)
    long_turn = "frame " * 500 + "decided to stop the deploy"
    world.turns = [*_log_turns(5)[:-1], ("ns", "long", "m", "user", 1, long_turn)]
    page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert page.hits[0].session_id == "long"


async def test_a_section_about_to_be_cut_keeps_the_fused_order_and_calls_nothing(
    world: World, reranker: dict[str, Any]
) -> None:
    world.turns = _log_turns(6)
    with cut_deadline.cut_by(lambda: 0.01):
        page = await ss.search(_q("deploy", top_k=2, rerank=True))
    assert reranker["seen"] == [] and [h.session_id for h in page.hits] == ["t0", "t1"]
    assert page.rerank is not None and page.rerank.reason == "timeout"


def test_the_conversation_reranker_is_the_deployments_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import llm_free

    name = "conversation_search_rerank_default"
    assert settings.__class__.model_fields[name].default == ""
    for value, used in (
        ("", ""),
        ("none", ""),
        ("https://example.com/r", ""),
        ("builtin:cohere", "builtin:cohere"),
    ):
        monkeypatch.setattr(settings, name, value)
        assert session_rerank.endpoint() == used
    token = llm_free._read.set(True)
    try:
        assert session_rerank.endpoint() == ""
    finally:
        llm_free._read.reset(token)

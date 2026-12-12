"""Session search: recorded turns ranked by their words (BM25 over the whole turn), by
meaning (the conversation embeddings) or by both, fused by reciprocal rank.
`conversation.search` and `conversation.search_saved_messages` read turns through `search`.

A search waits on each step in turn:
1. the caller's reach in the namespaces searched;
2. the word statistics of the query's and the phrase's words, the narrowing, and the
   per-partition count only when the statistics estimate more candidates than one
   statement scores;
3. the words ranking and the meaning leg together; the meaning leg waits for the words
   when a phrase bounds it to the turns holding the phrase;
4. fusion;
5. the page: turn numbers and text, then the sensitivity check and the excerpts off the
   event loop, then titles and who said each turn.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, cast

from server.core import bm25
from server.core.ch import get_client
from server.embedding import get_embedder
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app import bm25 as bm25_app
from server.knowledge.app.conversation_search import ConversationVectorQuery, vector_search
from server.knowledge.app.session_reach import session_reach, token_creators
from server.knowledge.domain.conversations import EMBEDDED_EXCERPT_CHARS
from server.knowledge.domain.session_reach import Reach
from server.knowledge.domain.session_refs import (
    Said,
    SessionHit,
    by_label,
    excerpt,
    phrase_pattern,
    rrf,
)
from server.knowledge.store import session_lexical
from server.knowledge.store.session_lexical import Scoring, TurnFilter
from server.memory.domain.sensitivity import HELD_MARGIN, without_high
from server.observability import degradations, metrics
from server.observability.otel import traced
from server.settings import settings

log = logging.getLogger(__name__)

# The word statistics a search reads: those of the recorded conversations.
CORPORA = ("conversation",)
# Candidate rows a ranking statement returns, at most.
MAX_WINDOW = 200  # not a setting: bounds the rows a page is built from
# A query token held by at most this share of turns is rare: a turn holding any rare token
# is a candidate. A query with no rare token needs a turn holding all its tokens.
RARE_SHARE = 0.2  # not a setting: the narrowing's shape


@dataclass(frozen=True)
class SessionQuery:
    org: str
    # The addressed namespace.
    namespace: str
    # "*" or "-" reads every agent's turns; any other value, that one agent's.
    agent: str
    # Every namespace searched, the addressed one first (`namespaces_to_search`).
    namespaces: list[str]
    query: str
    # An exact phrase every hit holds; None for none.
    phrase: str | None
    mode: Literal["hybrid", "semantic", "lexical"]
    order: Literal["relevance", "recent"]
    since: datetime | None
    until: datetime | None
    # Only the caller's own sessions, in every namespace.
    mine: bool
    thread_id: str | None
    role: str | None
    run_id: str | None
    user_id: str | None
    top_k: int
    # The words leg's weight in hybrid fusion; the meaning leg weighs 1.
    lexical_weight: float
    # The token's read ceiling (`request_scope`).
    scope: ReadFilters
    # Only the turns a user saved through conversation.save_message.
    saved_only: bool = False


@dataclass(frozen=True)
class SessionPage:
    # At most `top_k` turns, best first, each numbered, titled and labelled.
    hits: list[SessionHit]
    # More turns matched the words than one statement scores: only the newest months were.
    lexical_truncated: bool = False


def leg_window(top_k: int) -> int:
    """The turns each leg ranks for a page of `top_k`, with spares for the ones the page
    drops (deleted since, or reading as high)."""
    return min(4 * top_k + HELD_MARGIN, MAX_WINDOW)


async def search(q: SessionQuery) -> SessionPage:
    with traced("session_search", mode=q.mode):
        reach = await session_reach(q.org, q.namespaces)
        everyone, mine_only = reach.split(mine=q.mine)
        if not everyone and not mine_only:
            return SessionPage(hits=[])
        window = leg_window(q.top_k)
        turns = _turn_filter(q, reach)
        reachable = [ns for ns in q.namespaces if ns in everyone or ns in mine_only]
        words_wanted = q.mode != "semantic" or q.phrase is not None
        meaning_wanted = q.mode != "lexical" and bool(q.query.strip())
        if meaning_wanted and q.phrase is not None:
            # The meaning leg reads only the turns that hold the phrase, in their namespace.
            lexical, truncated = await _words(q, turns, reach, window)
            keys: dict[str, list[tuple[str, str]]] = {}
            for h in lexical:
                keys.setdefault(h.namespace, []).append((h.session_id, h.msg_id))
            holding = [ns for ns in reachable if ns in keys]
            semantic = await _meaning(q, reach, holding, window, keys) if keys else []
        else:
            (lexical, truncated), semantic = await asyncio.gather(
                _words(q, turns, reach, window) if words_wanted else _no_words(),
                _meaning(q, reach, reachable, window, None) if meaning_wanted else _no_turns(),
            )
        hits = await _page(q, reach, ranked=_fused(lexical, semantic, q))
        metrics.record_session_hits(Counter((h.source, h.match) for h in hits))
        return SessionPage(hits=hits, lexical_truncated=truncated)


def _turn_filter(q: SessionQuery, reach: Reach) -> TurnFilter:
    phrase = q.phrase or ""
    return TurnFilter(
        org=q.org,
        namespaces=q.namespaces,
        reach=reach,
        mine=q.mine,
        phrase_tokens=bm25.query_tokens(phrase, min_len=1),
        phrase_re=phrase_pattern(phrase),
        since=q.since,
        until=q.until,
        agent=None if q.agent in ("*", "-") else q.agent,
        thread_id=q.thread_id,
        role=q.role,
        run_id=q.run_id,
        user_id=q.user_id,
        saved_only=q.saved_only,
        scope=q.scope,
        named_session=True,
    )


async def _no_words() -> tuple[list[SessionHit], bool]:
    return [], False


async def _no_turns() -> list[SessionHit]:
    return []


async def _words(
    q: SessionQuery, turns: TurnFilter, reach: Reach, window: int
) -> tuple[list[SessionHit], bool]:
    """The words leg: the turns ranked by BM25 over the query's rarest tokens (newest first
    under `recent`, or when no statistics could be read), and whether the candidate cap
    left older months out. The query's words narrow the read (in semantic mode only the
    phrase does) and a phrase narrows it too. A query whose words are all too short to
    index matches nothing."""
    tokens = bm25.query_tokens(q.query, min_len=bm25.MIN_TERM_LEN)[: bm25_app.MAX_STAT_TOKENS]
    if q.query.strip() and not tokens and q.phrase is None:
        return [], False
    # The phrase's indexed words, whose statistics bound the turns holding the phrase.
    phrase_words = bm25.query_tokens(q.phrase or "", min_len=bm25.MIN_TERM_LEN)
    stat_tokens = list(dict.fromkeys([*tokens, *phrase_words]))[: bm25_app.MAX_STAT_TOKENS]
    stats = None
    if stat_tokens:
        with traced("ch.query.session_term_freq", tokens=len(stat_tokens)):
            stats = await bm25_app.session_stats(
                get_client(),
                org=q.org,
                namespaces=q.namespaces,
                corpora=CORPORA,
                floor_months=reach.floor_months(),
                tokens=stat_tokens,
            )
    tokens = bm25_app.rarest(tokens, stats)
    scoring = None
    if stats is not None and tokens:
        scoring = Scoring(
            tokens=tokens,
            idfs=[bm25.idf(stats.df[t], stats.n) for t in tokens],
            avgdl=stats.avgdl,
        )
    # In semantic mode the words leg only lists the phrase's turns for the meaning leg,
    # which finds turns by meaning: the query's words do not narrow them.
    if tokens and q.mode != "semantic":
        rare = [t for t in tokens if stats is None or stats.df[t] <= RARE_SHARE * stats.n]
        turns = replace(turns, narrow="any" if rare else "all", narrow_tokens=rare or tokens)
    turns, truncated = await _capped(turns, _estimate(turns, stats, phrase_words))
    order = q.order if scoring is not None else "recent"
    with traced("ch.query.session_lexical", stmt="rank_conversations"):
        rows = await session_lexical.rank_conversations(turns, scoring, window=window, order=order)
    hits = [
        SessionHit(
            namespace=str(r["namespace"]),
            session_id=str(r["session_id"]),
            msg_id=str(r["msg_id"]),
            content_hash=int(r["h"]),
            said=r["said"],
            ts=r["ts"],
            writer=str(r["writer"] or ""),
            source="conversation",
            match="lexical",
            score=float(r["lexical"]),
        )
        for r in rows
    ]
    return hits, truncated


def _estimate(
    turns: TurnFilter, stats: bm25_app.SessionStats | None, phrase_words: list[str]
) -> int | None:
    """At most how many turns `turns` reads, from the statistics: the summed frequency of
    the rare words a turn holds any of, the lowest of the words a turn holds all of, and
    the lowest of the phrase's words read. None without statistics or an indexed word."""
    if stats is None:
        return None
    bounds = []
    if turns.narrow == "any":
        bounds.append(sum(stats.df[t] for t in turns.narrow_tokens))
    elif turns.narrow == "all":
        bounds.append(min(stats.df[t] for t in turns.narrow_tokens))
    bounds += [stats.df[t] for t in phrase_words if t in stats.df]
    return min(bounds) if bounds else None


async def _capped(turns: TurnFilter, estimate: int | None) -> tuple[TurnFilter, bool]:
    """`turns`, read from the newest partitions only when more turns match than
    `conversation_search_max_candidates`, and whether it was cut. The statistics' estimate
    decides whether to count; the count decides the cut. No estimate (no statistics, or no
    word long enough to index) and a search inside one thread are never cut."""
    cap = settings.conversation_search_max_candidates
    if estimate is None or estimate <= cap or turns.thread_id:
        return turns, False
    with traced("ch.query.session_lexical", stmt="candidate_partitions"):
        partitions = await session_lexical.candidate_partitions(turns)
    if sum(n for _, n in partitions) <= cap:
        return turns, False
    # From the newest partition back, the oldest one whose running total still fits; the
    # newest alone when it does not fit by itself.
    floor, total = partitions[0][0], 0
    for partition, n in partitions:
        total += n
        if total > cap:
            break
        floor = partition
    metrics.record_session_truncated(source="conversation")
    return replace(turns, partition_floor=floor), True


async def _meaning(
    q: SessionQuery,
    reach: Reach,
    namespaces: list[str],
    window: int,
    keys: dict[str, list[tuple[str, str]]] | None,
) -> list[SessionHit]:
    """The meaning leg: the `window` nearest turns over `namespaces`, by cosine
    similarity; when a phrase bounds it, only each namespace's `keys` (thread_id, msg_id).
    An embedder that fails leaves the words leg to answer alone."""
    embedder = get_embedder()
    try:
        vector = await embedder.embed(q.query[:EMBEDDED_EXCERPT_CHARS])
    except Exception as e:  # noqa: BLE001 — the words leg answers without the meaning leg
        log.warning("conversation search: query embedding failed: %s", type(e).__name__)
        degradations.partial("embedder", "conversation_semantic_dropped", e)
        return []
    max_distance = 1.0 - settings.conversation_search_min_similarity

    def query_in(namespace: str) -> ConversationVectorQuery:
        return ConversationVectorQuery(
            org=q.org,
            namespace=namespace,
            agent=q.agent,
            embedding_model=embedder.model_name,
            query_vec=vector,
            top_k=window,
            scope=q.scope,
            reach=reach,
            mine=q.mine,
            thread_id=q.thread_id,
            role=q.role,
            run_id=q.run_id,
            user_id=q.user_id,
            saved_only=q.saved_only,
            max_distance=max_distance,
            named_session=True,
            since=q.since,
            until=q.until,
            keys=None if keys is None else keys[namespace],
        )

    found = await asyncio.gather(*(vector_search(query_in(ns)) for ns in namespaces))
    hits = [
        SessionHit(
            namespace=ns,
            session_id=h.thread_id,
            msg_id=h.msg_id,
            content_hash=None,
            # The statement reads user and assistant turns only.
            said=cast(Said, h.role),
            ts=h.ts,
            writer=h.writer,
            source="conversation",
            match="semantic",
            score=1.0 - h.distance,
        )
        for ns, ns_hits in zip(namespaces, found, strict=True)
        for h in ns_hits
    ]
    # Across namespaces by similarity; within one, the statement's order breaks a tie.
    hits.sort(key=lambda h: -h.score)
    return hits[:window]


def _fused(
    lexical: list[SessionHit], semantic: list[SessionHit], q: SessionQuery
) -> list[SessionHit]:
    """One ranked list: the words leg's order in `lexical` mode, the meaning leg's in
    `semantic` mode, and in `hybrid` both fused by reciprocal rank, the words leg weighted
    `lexical_weight`. A turn both legs found is one hit, labelled `both`. Under `recent`
    the list is newest first."""
    if q.mode == "lexical":
        ranked = list(lexical)
    elif q.mode == "semantic":
        ranked = list(semantic)
    else:
        ranked = _rrf_merge(lexical, semantic, q.lexical_weight)
    if q.order == "recent":
        ranked.sort(key=lambda h: h.ts, reverse=True)
    return ranked


def _rrf_merge(
    lexical: list[SessionHit], semantic: list[SessionHit], weight: float
) -> list[SessionHit]:
    """The two legs fused by weighted reciprocal rank. A meaning hit is the words hit of
    the same turn when the words leg found it: the embeddings key a turn by its msg_id
    alone, the words leg by its text's hash too. Ties keep the words leg first."""
    hits = {h.key: h for h in lexical}
    words_key: dict[tuple[str, str, str, str], tuple[str, str, str, str, int | None]] = {}
    for h in lexical:
        words_key.setdefault(h.turn_id, h.key)
    semantic_keys = []
    for h in semantic:
        key = words_key.get(h.turn_id)
        if key is None:
            key = h.key
            hits[key] = h
        else:
            hits[key] = replace(hits[key], match="both")
        semantic_keys.append(key)
    scores = rrf([([h.key for h in lexical], weight), (semantic_keys, 1.0)])
    return sorted(hits.values(), key=lambda h: -scores[h.key])


async def _page(q: SessionQuery, reach: Reach, ranked: list[SessionHit]) -> list[SessionHit]:
    """The first `top_k` of `ranked` that still exist and do not read as high, each with
    its turn number, its excerpt, its thread's title and who said it."""
    numbered = await _numbered(q.org, ranked[: q.top_k + HELD_MARGIN])
    words = bm25.query_tokens(q.query, min_len=bm25.MIN_TERM_LEN)[: bm25_app.MAX_STAT_TOKENS]
    needles = [q.phrase or "", *words]
    chars = settings.conversation_search_excerpt_chars
    # Both read whole turns, which can be long: off the event loop.
    kept = await asyncio.to_thread(_finish, numbered, needles, q.top_k, chars)
    others = {h.writer for h in kept if h.writer not in reach.mine}
    titles, creators = await asyncio.gather(
        session_lexical.thread_titles(q.org, [(h.namespace, h.session_id) for h in kept]),
        token_creators(q.org, others),
    )
    return [
        replace(
            h,
            title=titles.get((h.namespace, h.session_id), ""),
            by=by_label(h.writer, reach.mine, own=reach.by_ns[h.namespace].own, creators=creators),
        )
        for h in kept
    ]


async def _numbered(org: str, hits: list[SessionHit]) -> list[SessionHit]:
    """`hits` with their turn numbers and whole text, in order. A hit whose turn is gone
    (deleted between the reads) is dropped. A meaning hit, keyed by msg_id alone, takes the
    first turn of its session with that msg_id that its own writer logged: another writer
    may have given a different turn the same msg_id."""
    with traced("ch.query.session_lexical", stmt="turn_numbers"):
        rows = await session_lexical.conversation_turn_numbers(
            org, [(h.namespace, h.session_id, h.msg_id) for h in hits]
        )
    by_hash: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    first: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for r in sorted(rows, key=lambda r: int(r["n"])):
        turn = (str(r["namespace"]), str(r["thread_id"]), str(r["msg_id"]))
        by_hash[(*turn, int(r["h"]))] = r
        for writer in r["writers"]:
            first.setdefault((*turn, str(writer)), r)
    out = []
    for h in hits:
        turn = (h.namespace, h.session_id, h.msg_id)
        if h.content_hash is None:
            row = first.get((*turn, h.writer))
        else:
            row = by_hash.get((*turn, h.content_hash))
        if row is not None:
            out.append(
                replace(
                    h,
                    turn=int(row["n"]),
                    content=str(row["turn_text"]),
                    content_hash=int(row["h"]),
                )
            )
    return out


def _finish(hits: list[SessionHit], needles: list[str], top_k: int, chars: int) -> list[SessionHit]:
    """The first `top_k` of `hits` whose text does not read as high, each with its excerpt
    centred on the first needle it holds."""
    kept = without_high(hits, lambda h: h.content, top_k)
    return [replace(h, excerpt=excerpt(h.content, needles, chars)) for h in kept]

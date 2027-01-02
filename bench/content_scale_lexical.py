"""Rung H2's lexical leg (`bench/content_scale.py run --rung H2 --leg lexical`), run last by
`content_scale_hosted` on the first namespace's full shard: the leg's recall against the
exact BM25 top over what the reader reads and its cost, each with the query's kept-term
pairs read and without, and the labelled check the pairs were adopted on.

One more than half as many namespaces as a statement may hold pair reads
(`knowledge_content_lexical_pair_reads`) are placed on the first namespace's shard
(`placed_beside`), and a labelled set (`--labelled`, a BEIR set) is written among the first
namespace's real text and dealt over them, each passage into one (`write_labelled`); then
the shard's term statistics are refreshed as the hourly worker refreshes them. At each share
of `gates.LEXICAL_JUDGED` and `gates.LEXICAL_RECORDED`, a reader granted groups as the
filtered leg grants them (every group at f = 1) searches each of the first
`--latency-queries` queries with the pair reads at their setting and at 0, and each lexical
top 10 is held to the exact BM25 top 10 over what the reader reads, scored on the search
service with the IDFs and average length the leg completed with (`exact_lexical_top`). A
share no grant of whole groups reaches is recorded as such. Then the leg's cost, from the
query log's figures of the statements of searches with no query vector (`lexical_cost`).
Then `--labelled-questions` of the set's questions that have a relevant passage, each
searched by a reader of every group, first of the first namespace alone, then of the
namespaces the set is dealt over. There a word whose postings in a namespace's share of the
set outrun a read is cut in each, so a question of two pairs or more that holds one needs
more pair reads than a statement holds, and the namespaces served last lose theirs, each
holding passages no other one holds. In each: nDCG@10 of each fused result with pairs and
without, and of the fused result with the exact lexical top in the leg's place, the paired
bootstrap of each against that one over the questions, and whether a namespace holding a
relevant passage read fewer pair reads than it needed (`labelled_arm`).

The searches are unhedged and uncut. A query whose search failed or lost a part, or whose
exact statement failed, is counted and left out, so one failure costs one query of a run
that never resumes. The section is saved as each share is measured and every `SAVE_EVERY`
labelled questions, with each question's figures.
"""

from __future__ import annotations

import contextlib
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import numpy as np

from bench import beir_knowledge as beir
from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench.bootstrap import paired_bootstrap
from server.core import bm25, ch, content_directory
from server.embedding import content as content_embedding
from server.embedding.normalize import query_text
from server.knowledge.app import content_bm25, content_search
from server.knowledge.domain import chunking
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.content_postings import LexicalPlan
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.content_search import ChunkKey, Fused, Ranked
from server.knowledge.store import vector_codes
from server.settings import settings

# The first labelled passage's document index: past any line of a corpus file, so no passage
# shares a corpus document's address.
LABELLED_FROM = 1 << 40
SAVE_EVERY = 50  # labelled questions between two saves of the section
# The decimals a leg's scores and the exact truth's are ordered at: the statement sums a
# chunk's weights in another order than completion does, so two chunks of one text would
# otherwise order by a last bit rather than by key.
SCORE_DIGITS = 9
# The exact top's first read ranks this many times the depth asked for.
DRAWN_WIDTH = 10
# A reader's BM25 scores of the chunk versions of a scope on one shard: each posting of
# `x_terms` whose group the reader reads, weighed with its term's IDF, summed a chunk
# version; with `keys`, of the chunk versions `x_keys` names alone.
_SCORES = (
    "/* content:ladder_lexical_exact */ WITH {readable} SELECT ns_id, doc_key8, "
    "content_version, chunk, round(sum({weight}), {digits}) AS score FROM postings "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{x_ns:Array(UInt64)}} "
    "AND term IN {{x_terms:Array(UInt64)}} AND {term}{keys} "
    "GROUP BY ns_id, doc_key8, content_version, chunk HAVING score > 0 "
    "ORDER BY score DESC, ns_id, doc_key8, content_version, chunk LIMIT {{x_depth:UInt32}}"
)
_KEYS = (
    " AND (ns_id, doc_key8, content_version, chunk) IN "
    "{x_keys:Array(Tuple(UInt64, UInt64, UInt64, UInt32))}"
)
# Its grouping spills to disk past this many bytes: a common term's postings at 10^9 rows a
# shard are more chunk versions than one statement's memory holds.
_SCORES_SETTINGS = {"max_bytes_before_external_group_by": 1 << 28}


def key8(key: ChunkKey) -> ChunkKey:
    """A chunk version's key with its document's first 8 bytes, as a posting holds it."""
    ns_id, doc_key, version, chunk = key
    return ns_id, doc_key[:8], version, chunk


@dataclass(frozen=True)
class Legs:
    """A search's two legs as it fused them, each row keyed by `key8`, with the fusion's
    depth, k and weights, and the plan its lexical leg read and completed with."""

    vector: list[Ranked]
    lexical: list[Ranked]
    depth: int
    k: float
    weights: dict[str, float]
    plan: LexicalPlan

    @property
    def idfs(self) -> Mapping[int, float]:
        """Each query word's IDF, a word that drew no candidates included."""
        return self.plan.summed.idfs

    @property
    def avgdl(self) -> float:
        return self.plan.summed.avgdl

    @property
    def drawn(self) -> frozenset[int]:
        """The words the leg drew candidates from."""
        return frozenset(r.term for r in self.plan.reads)

    def fused(self, lexical: Sequence[Ranked] | None = None) -> list[Fused]:
        """The legs fused as the search fused them, or with `lexical` in the leg's place."""
        rows = self.lexical if lexical is None else lexical
        return search_domain.fuse(
            self.vector, rows, depth=self.depth, k=self.k, weights=self.weights
        )


def top_keys(rows: Sequence[Ranked], n: int) -> list[ChunkKey]:
    """The keys of the best `n` of `rows` scoring above 0, equal scores at `SCORE_DIGITS`
    by key."""
    ranked = sorted(
        (r for r in rows if r.score > 0), key=lambda r: (-round(r.score, SCORE_DIGITS), r.key)
    )
    return [r.key for r in ranked[:n]]


@contextlib.contextmanager
def captured_legs() -> Iterator[list[Legs]]:
    """Each search's `Legs` while the block runs: the lexical leg's plan as completion takes
    it, held until fusion takes both legs. RuntimeError from a search that completes twice
    before it fuses, or fuses with nothing completed. The searches run one at a time."""
    found: list[Legs] = []
    taken: LexicalPlan | None = None
    complete, fuse = content_search._complete, search_domain.fuse

    async def completing(org_id: int, hits: Any, plan: LexicalPlan, *rest: Any) -> Any:
        nonlocal taken
        if taken is not None:
            raise RuntimeError("a search completed its lexical leg twice before fusing")
        taken = plan
        return await complete(org_id, hits, plan, *rest)

    def fusing(
        vector: Sequence[Ranked],
        lexical: Sequence[Ranked],
        *,
        depth: int,
        k: float,
        weights: Mapping[str, float],
    ) -> list[Fused]:
        nonlocal taken
        if taken is None:
            raise RuntimeError("a search fused with no lexical leg completed")
        plan, taken = taken, None
        found.append(
            Legs(
                [r._replace(key=key8(r.key)) for r in vector],
                [r._replace(key=key8(r.key)) for r in lexical],
                depth,
                k,
                dict(weights),
                plan,
            )
        )
        return fuse(vector, lexical, depth=depth, k=k, weights=weights)

    with (
        mock.patch.object(content_search, "_complete", completing),
        mock.patch.object(search_domain, "fuse", fusing),
    ):
        yield found


async def searched_legs(
    namespaces: Sequence[str], caller: frozenset[bytes], text: str
) -> tuple[content_search.ContentAnswer, Legs]:
    """One search of `namespaces` for `text`, read by `caller`: its answer and its legs.
    RuntimeError when it fused none."""
    with captured_legs() as found:
        answer = await content_search.search(
            load.ORG,
            list(namespaces),
            text,
            caller,
            limit=rig.TOP,
            lexical_weight=rig.LEXICAL_WEIGHT,
        )
    if len(found) != 1:
        raise RuntimeError("a search of the lexical leg fused no legs")
    return answer, found[0]


async def lexical_legs(namespaces: Sequence[str], caller: frozenset[bytes], text: str) -> Legs:
    """One search's legs (`searched_legs`). RuntimeError when its answer lost a part."""
    answer, legs = await searched_legs(namespaces, caller, text)
    why = hosted.partial_of(answer)
    if why is not None:
        raise RuntimeError(f"a search of the lexical leg lost a part: {why}")
    return legs


async def with_and_without_pairs(
    namespaces: Sequence[str], caller: frozenset[bytes], text: str
) -> tuple[Legs, Legs]:
    """`text` searched by `caller` with the pair reads at their setting, then at 0."""
    with_pairs = await lexical_legs(namespaces, caller, text)
    with hosted.overridden("knowledge_content_lexical_pair_reads", 0):
        without = await lexical_legs(namespaces, caller, text)
    return with_pairs, without


async def exact_lexical_top(
    client: ch.ContentShardClient,
    entries: Sequence[content_directory.Entry],
    caller: frozenset[bytes],
    legs: Legs,
    depth: int,
) -> list[Ranked]:
    """The exact BM25 top `depth` of `entries`' namespaces, all on one shard, for `caller`,
    on the search service: every query term's postings the caller reads, weighed with
    `legs`' IDFs and average length as completion weighs a candidate; keyed as `Legs` keys
    them.

    A common word's postings are nearly every chunk's, so the top is read in two steps when
    they decide it: the best `DRAWN_WIDTH` times `depth` chunk versions by the weights of
    the terms the leg drew candidates from, then every term's weight of those alone. A term
    weighs less than its IDF times k1 + 1, so a chunk version left out scores below the
    last one read's drawn weight plus the other terms' most, or below the other terms' most
    when every chunk version holding a drawn term was read. The top is exact when its last
    score is above that; else every posting of every term is read."""
    if not legs.idfs:
        return []
    many = DRAWN_WIDTH * depth
    drawn = {t: idf for t, idf in legs.idfs.items() if t in legs.drawn}
    found = await _scores(client, entries, caller, legs, drawn, many) if drawn else []
    most = sum(idf for t, idf in legs.idfs.items() if t not in drawn) * (bm25.K1 + 1)
    if len(found) == many:
        most += found[-1].score
    if found:
        keys = [r.key for r in found]
        ranked = (await _scores(client, entries, caller, legs, legs.idfs, many, keys))[:depth]
        # Each score is rounded, so the last one clears the bound by a rounding step.
        if most == 0 or (len(ranked) == depth and ranked[-1].score > most + 10.0**-SCORE_DIGITS):
            return ranked
    return await _scores(client, entries, caller, legs, legs.idfs, depth)


async def _scores(
    client: ch.ContentShardClient,
    entries: Sequence[content_directory.Entry],
    caller: frozenset[bytes],
    legs: Legs,
    idfs: Mapping[int, float],
    depth: int,
    keys: Sequence[ChunkKey] | None = None,
) -> list[Ranked]:
    """The best `depth` chunk versions of `entries`' namespaces by the BM25 weights of the
    terms of `idfs` that `caller` reads, of those of `keys` alone when given (`_SCORES`)."""
    ns_ids = [e.ns_id for e in entries]
    params: dict[str, Any] = {
        "org_id": entries[0].org_id,
        "x_ns": ns_ids,
        "x_terms": list(idfs),
        "x_idfs": [float(v) for v in idfs.values()],
        "x_avgdl": legs.avgdl or 1.0,
        "x_depth": depth,
    }
    if keys is not None:
        params["x_keys"] = [(ns, int.from_bytes(k, "big"), v, c) for ns, k, v, c in keys]
    readable = vector_codes.readable_sql(
        params, AccessScope(caller, ordinary=frozenset(ns_ids)), ns_ids
    )
    idf = "transform(term, {x_terms:Array(UInt64)}, {x_idfs:Array(Float64)}, toFloat64(0))"
    weight = bm25.bm25_term_sql("term_count", idf, dl="chunk_length", avgdl="{x_avgdl:Float64}")
    sql = _SCORES.format(
        readable=", ".join(readable),
        weight=weight,
        digits=SCORE_DIGITS,
        term=vector_codes.readable_term(ns_ids),
        keys="" if keys is None else _KEYS,
    )
    shard = entries[0].shard_ids()[0]
    return [
        Ranked(
            shard,
            (
                int(r["ns_id"]),
                int(r["doc_key8"]).to_bytes(8, "big"),
                int(r["content_version"]),
                int(r["chunk"]),
            ),
            float(r["score"]),
            False,
            0,
        )
        for r in await client.query_all(sql, params, settings=_SCORES_SETTINGS)
    ]


def lexical_grant(run: hosted.Run, share: float, rng: np.random.Generator) -> list[int] | None:
    """The first namespace's groups a reader of `share` of its rows is granted: every one at
    f = 1, else a draw as the filtered leg draws one; None when no grant reaches f."""
    fixed = hosted.FIXED
    if share == 1.0:
        return list(range(run.layouts[fixed].groups))
    return corpus.grant(run.group_rows[fixed], share, rng, held=run.wide_rows[fixed])


class Recall(NamedTuple):
    """The lexical leg's mean recall@10 with the query's pairs and without, None where no
    query's exact top held a row, and the queries that failed."""

    with_pairs: float | None
    without_pairs: float | None
    failed: int


async def lexical_recall(
    run: hosted.Run, client: ch.ContentShardClient, groups: Sequence[int]
) -> Recall:
    """The lexical leg's recall@10 against the exact BM25 top 10 over what a reader of
    `groups` reads, over the first `--latency-queries` queries."""
    entry = run.entries[hosted.FIXED]
    caller = load.reader(groups)
    found: tuple[list[float], list[float]] = ([], [])
    failed = 0
    for text in run.query_texts:
        try:
            with_pairs, without = await with_and_without_pairs([hosted.FIXED], caller, text)
            truth = await exact_lexical_top(client, [entry], caller, with_pairs, rig.TOP)
        except Exception as e:  # noqa: BLE001 — one query's failure must not end the leg
            failed += 1
            print(f"lexical: a query failed: {e!r}", flush=True)
            continue
        want = set(top_keys(truth, rig.TOP))
        if want:
            for out, legs in zip(found, (with_pairs, without), strict=True):
                out.append(len(want.intersection(top_keys(legs.lexical, rig.TOP))) / len(want))
    recall_with, recall_without = (float(np.mean(f)) if f else None for f in found)
    return Recall(recall_with, recall_without, failed)


# The active parts of each posting table's partition that holds a namespace.
_PARTS = (
    "/* content:ladder_lexical_parts */ SELECT table, count() AS parts FROM system.parts "
    "WHERE database = currentDatabase() AND table IN ('postings', 'pair_postings') AND active "
    "AND partition_id = toString({ns_id:UInt64} % 64) GROUP BY table"
)
# A df cap under one chunk in 10^12: every word the shard holds is above it and draws no
# candidates, so a search's statement reads what it reads beside its reads of postings.
NO_DRAW_CAP = 1e-12


async def posting_parts(client: ch.ContentShardClient, ns_id: int) -> dict[str, int]:
    """The active parts of `postings` and of `pair_postings` in namespace `ns_id`'s
    partition."""
    found = {"postings": 0, "pair_postings": 0}
    for r in await client.query_all(_PARTS, {"ns_id": ns_id}):
        found[str(r["table"])] = int(r["parts"])
    return found


async def lexical_cost(run: hosted.Run, client: ch.ContentShardClient) -> dict[str, Any]:
    """The lexical leg's cost on the first namespace for a reader of every group, each
    search with no query vector, so its candidate statement reads the lexical leg alone,
    and each statement's figures from every replica's query log: for the first
    `--latency-queries` queries with the pair reads at their setting and at 0, each arm's
    mean statement CPU beside its mean (part, term) ranges, a part of `postings` for each
    word read and of `pair_postings` for each pair read; and, each query word searched
    alone, the most rows a word's read cut at a level read, less those of a search whose
    word draws nothing (`NO_DRAW_CAP`), beside the parts of `postings`. A search that failed
    is left out."""
    fixed = hosted.FIXED
    entry = run.entries[fixed]
    caller = load.reader(range(run.layouts[fixed].groups))
    parts = await posting_parts(client, entry.ns_id)
    pass_id = uuid.uuid4().hex
    sent: list[Legs | None] = []

    async def search(text: str, pair_reads: int) -> int:
        """`text` searched with `pair_reads`, tagged as the pass's next search: its index in
        `sent`, which holds its legs, None where it failed."""
        legs = None
        try:
            with hosted.overridden("knowledge_content_lexical_pair_reads", pair_reads):
                with ch.query_tag(hosted.tag_of(pass_id, len(sent))):
                    _, legs = await searched_legs([fixed], caller, text)
        except Exception as e:  # noqa: BLE001 — one search's failure must not end the leg
            print(f"lexical cost: a search failed: {e!r}", flush=True)
        sent.append(legs)
        return len(sent) - 1

    words = dict.fromkeys(
        w for t in run.query_texts for w in bm25.query_tokens(t, min_len=bm25.MIN_TERM_LEN)
    )
    arms: dict[str, list[int]] = {"pairs": [], "without_pairs": []}
    cut: dict[int, str] = {}  # each word searched alone whose read was cut, by its search
    nothing: int | None = None
    with load.answered_embeds({}):
        for text in run.query_texts:
            arms["pairs"].append(await search(text, settings.knowledge_content_lexical_pair_reads))
            arms["without_pairs"].append(await search(text, 0))
        for word in words:
            i = await search(word, 0)
            if (legs := sent[i]) is not None and legs.plan.cut:
                cut[i] = word
        if cut:
            with hosted.overridden("knowledge_content_lexical_df_share_cap", NO_DRAW_CAP):
                nothing = await search(next(iter(cut.values())), 0)
    by = await hosted.statements(client, pass_id)

    def answered(i: int) -> tuple[Legs, int, float] | None:
        """Search `i`'s legs, and the rows and CPU ms of its candidate statements that
        answered; None where it failed or none of them reached the log."""
        legs = sent[i]
        found = [s for s in by.get(i, []) if s.round == "candidates" and not s.failed]
        if legs is None or not found:
            return None
        return legs, sum(s.rows for s in found), 1000 * sum(s.cpu_s for s in found)

    def ranges(legs: Legs) -> int:
        """A part of `postings` a word read, of `pair_postings` a pair read."""
        pairs = len(legs.plan.pair_reads)
        return len(legs.drawn) * parts["postings"] + pairs * parts["pair_postings"]

    cpu = []
    for arm, searches in arms.items():
        found = [got for i in searches if (got := answered(i))]
        if found:
            cpu.append(
                {
                    "arm": arm,
                    "searches": len(found),
                    "ranges": float(np.mean([ranges(legs) for legs, _, _ in found])),
                    "cpu_ms": float(np.mean([ms for _, _, ms in found])),
                }
            )
    rows = [got[1] for i in cut if (got := answered(i))]
    drew = None if nothing is None else answered(nothing)
    most = []
    if rows and drew is not None and not drew[0].plan.reads:
        most.append({"parts": parts["postings"], "rows": max(rows) - drew[1], "words": len(rows)})
    return {"cpu": cpu, "rows_a_term": most}


@dataclass(frozen=True)
class Labelled:
    """A labelled set written into the first namespace and dealt over those beside it: each
    passage's id by its document's first 8 key bytes, the questions drawn by id, their
    judgements, each question's vector by its text, and the namespaces that hold each
    relevant passage of a drawn question, by id."""

    name: str
    passages: dict[bytes, str]
    questions: dict[str, str]
    qrels: dict[str, dict[str, int]]
    vectors: dict[str, list[float]]
    homes: dict[str, frozenset[int]]

    def holding(self, qid: str) -> set[int]:
        """The namespaces that hold a relevant passage of question `qid`."""
        return {ns for d, g in self.qrels[qid].items() if g > 0 for ns in self.homes.get(d, ())}

    def ndcg(self, qid: str, fused: Sequence[Fused]) -> float:
        """nDCG@10 of `fused` for question `qid`, each row its passage or its corpus
        document, each document once at its first row (`beir.ranked_docs`)."""
        ids = [self.passages.get(f.key[1], f"corpus:{f.key[1].hex()}") for f in fused]
        hits = [{"source_uri": beir.URI_PREFIX + d} for d in ids]
        return beir.score(beir.ranked_docs(hits, qid), self.qrels[qid])["ndcg@10"]


async def write_labelled(
    run: hosted.Run, rng: np.random.Generator, beside: Sequence[content_directory.Entry]
) -> Labelled:
    """The set `--labelled` names written into the first namespace among its real text: each
    passage a document past the corpus's (`LABELLED_FROM`), dealt by the namespace's layout,
    chunked as a write chunks it with its title as each chunk's context and embedded by the
    content embedder, `--in-flight` batches of `--batch` at once; each passage, vector and
    all, written into one namespace of `beside` too, dealt in turn, so no two of them hold
    one passage; and `--labelled-questions` of its questions that have a relevant passage,
    drawn at random, each embedded as a search embeds its query. RuntimeError for a set with
    no such question, and when a passage was refused or a vector dropped."""
    root = Path(run.args.labelled)
    docs, queries, qrels = beir.load(root)
    relevant = sorted(q for q in queries if any(g > 0 for g in qrels[q].values()))
    if not relevant:
        raise RuntimeError(f"{root}: no question has a relevant passage")
    take = min(run.args.labelled_questions, len(relevant))
    drawn = sorted(relevant[int(i)] for i in rng.choice(len(relevant), take, replace=False))
    judged = {d for q in drawn for d, g in qrels[q].items() if g > 0}
    fixed = hosted.FIXED
    entry = run.entries[fixed]
    model = entry.models[0]
    embedder = content_embedding.content_embedder(model)
    passages: dict[bytes, str] = {}
    homes: dict[str, set[int]] = {}

    async def write(first: int, part: Sequence[Mapping[str, Any]]) -> None:
        chunks = [hosted.chunk_texts(d["content"], embedder) for d in part]
        inputs = [
            chunking.embedding_text(d["title"], c)
            for d, found in zip(part, chunks, strict=True)
            for c in found
        ]
        if not inputs:
            return
        vectors = await hosted.embedded(embedder, inputs, run.args.embed_concurrency)
        written: list[corpus.Document] = []
        ids: dict[int, str] = {}
        at = 0
        for j, (d, found) in enumerate(zip(part, chunks, strict=True)):
            if not found:
                continue
            doc = corpus.Document(
                LABELLED_FROM + first + j,
                -1,
                vectors[at : at + len(found)],
                tuple(found),
                (d["title"],) * len(found),
            )
            at += len(found)
            written.append(doc)
            ids[doc.index] = d["source_uri"].removeprefix(beir.URI_PREFIX)
            passages[doc_address(doc.uri)[:8]] = ids[doc.index]
        dealt = [
            (target, [doc for doc in written if (doc.index - LABELLED_FROM) % len(beside) == i])
            for i, target in enumerate(beside)
        ]
        for target, share in ((entry, written), *dealt):
            # As a resumed load writes: a passage a killed run wrote is not written again.
            got = await load.write_again(target, share, run.layouts[fixed])
            if got.refused or got.vectors_dropped:
                raise RuntimeError(
                    f"{target.namespace}: {got.refused} passages refused and "
                    f"{got.vectors_dropped} vectors dropped"
                )
            if target is entry:
                run.rows[fixed] += got.chunks
            for doc in share:
                if ids[doc.index] in judged:
                    homes.setdefault(ids[doc.index], set()).add(target.ns_id)
        run.count_rows(fixed, written)

    step = run.args.batch
    await load.bounded(
        (write(i, docs[i : i + step]) for i in range(0, len(docs), step)), run.args.in_flight
    )
    questions = {q: query_text(queries[q]) for q in drawn}
    texts = list(dict.fromkeys(questions.values()))
    vectors = await hosted.embedded(
        content_embedding.query_embedder(model), texts, run.args.embed_concurrency
    )
    print(f"{root.name}: {len(passages):,} passages written, {take} questions", flush=True)
    return Labelled(
        root.name,
        passages,
        questions,
        {q: qrels[q] for q in drawn},
        {t: [float(x) for x in v] for t, v in zip(texts, vectors, strict=True)},
        {d: frozenset(found) for d, found in homes.items()},
    )


async def placed_beside(run: hosted.Run) -> list[content_directory.Entry]:
    """One more than half as many namespaces as a statement holds pair reads placed on the
    first namespace's shard, over which `write_labelled` deals the labelled set. A word
    whose postings in a namespace's share outrun a read is cut there, so a question of two
    pairs or more that holds one in each needs more pair reads than the statement holds:
    the namespaces served last read fewer than all their pairs, and the passages they hold
    are in no other namespace searched."""
    count = settings.knowledge_content_lexical_pair_reads // 2 + 1
    names = [f"lexical-{i}" for i in range(count)]
    placed = await load.place(run.entries[hosted.FIXED].shard_ids()[0], names)
    return [placed[name] for name in names]


def _pair_count(text: str) -> int:
    """How many pairs of query `text` a namespace whose read of a word is cut reads with no
    cap on them (`content_postings.plan`)."""
    return len({p.term for p in content_bm25.query_pairs(text)})


def pair_reads_needed(legs: Legs, text: str) -> int:
    """The pair reads a search of `text` needs with no cap on them: each of the query's
    pairs in each namespace whose read of a word was cut."""
    return len(legs.plan.cut) * _pair_count(text)


def capped(legs: Legs, text: str, holding: set[int]) -> bool:
    """Whether a namespace of `holding` read fewer pair reads in a search of `text` than it
    needed: each of the query's pairs where its read of a word was cut."""
    read = Counter(r.ns_id for r in legs.plan.pair_reads)
    return any(read[ns] < _pair_count(text) for ns in holding & legs.plan.cut)


def labelled_summary(by_question: Mapping[str, Mapping[str, float]]) -> dict[str, Any]:
    """The questions measured, each fused result's mean nDCG@10, the paired difference of
    the fused result with pairs and of the one without from the exact leg's, bootstrapped
    over the questions, and the questions the cap on pair reads bound on: those where a
    namespace holding a relevant passage read fewer than it needed (`capped`)."""
    found = list(by_question.values())
    if not found:
        return {"questions": 0, "ndcg@10": {}, "against_exact": {}, "capped": 0}

    def against_exact(arm: str) -> dict[str, float]:
        b = paired_bootstrap([q[arm] - q["exact"] for q in found])
        return {"mean": b.mean, "lower": b.lb, "upper": b.ub}

    return {
        "questions": len(found),
        "ndcg@10": {
            arm: float(np.mean([q[arm] for q in found]))
            for arm in ("pairs", "without_pairs", "exact")
        },
        "against_exact": {
            "pairs": against_exact("pairs"),
            "without_pairs": against_exact("without_pairs"),
        },
        "capped": sum(bool(q["capped"]) for q in found),
    }


async def labelled_arm(
    run: hosted.Run,
    client: ch.ContentShardClient,
    labelled: Labelled,
    entries: Sequence[content_directory.Entry],
    name: str,
) -> None:
    """Each labelled question searched of `entries`' namespaces, with pairs and without, by
    a reader of every group of the first namespace's layout, which the placed namespaces
    are written with: each fused result's nDCG@10, the fused result's with the exact
    lexical top in the leg's place, as deep as the search fuses the leg, the pair reads the
    search with pairs needed (`pair_reads_needed`) beside those it read under the cap, and
    whether the cap bound on a namespace that holds a relevant passage (`capped`). Each
    question's figures are kept in the lexical section's `name` and summed up
    (`labelled_summary`) and saved every `SAVE_EVERY` questions and at the end; a question
    that failed is counted and left out."""
    namespaces = [e.namespace for e in entries]
    caller = load.reader(range(run.layouts[hosted.FIXED].groups))
    arm: dict[str, Any] = {
        "set": labelled.name,
        "passages": len(labelled.passages),
        "namespaces": len(entries),
        "pair_reads": settings.knowledge_content_lexical_pair_reads,
        "failed": 0,
        "by_question": {},
    }
    run.results["lexical"][name] = arm
    for i, (qid, text) in enumerate(labelled.questions.items(), 1):
        try:
            with_pairs, without = await with_and_without_pairs(namespaces, caller, text)
            truth = await exact_lexical_top(client, entries, caller, with_pairs, with_pairs.depth)
        except Exception as e:  # noqa: BLE001 — one question's failure must not end the leg
            arm["failed"] += 1
            print(f"lexical {name}: question {qid} failed: {e!r}", flush=True)
        else:
            arm["by_question"][qid] = {
                "pairs": labelled.ndcg(qid, with_pairs.fused()),
                "without_pairs": labelled.ndcg(qid, without.fused()),
                "exact": labelled.ndcg(qid, with_pairs.fused(truth)),
                "pairs_needed": pair_reads_needed(with_pairs, text),
                "pairs_read": len(with_pairs.plan.pair_reads),
                "capped": capped(with_pairs, text, labelled.holding(qid)),
            }
        if i % SAVE_EVERY == 0 or i == len(labelled.questions):
            arm.update(labelled_summary(arm["by_question"]))
            run.save(run.results)
    print(
        f"lexical {name}: {arm['questions']} questions measured, {arm['failed']} failed, "
        f"the cap bound on {arm['capped']}",
        flush=True,
    )


def _figure(found: float | None) -> str:
    return "none" if found is None else f"{found:.4f}"


async def leg(run: hosted.Run, rng: np.random.Generator) -> None:
    """Rung H2's lexical leg (the module docstring), its section in the results."""
    beside = await placed_beside(run)
    labelled = await write_labelled(run, rng, beside)
    entry = run.entries[hosted.FIXED]
    await load.term_statistics(entry.shard_ids()[0])
    search = await content_directory.search_client(entry.shard_ids()[0])
    section: dict[str, Any] = {
        "queries": len(run.query_texts),
        "recall": {},
        "recall_without_pairs": {},
        "failed": {},
        "ungranted": [],
    }
    run.results["lexical"] = section
    with hosted.unhedged(), hosted.uncut():
        with load.generator_embeds(run.source.queries):
            for share in (*gates.LEXICAL_JUDGED, *gates.LEXICAL_RECORDED):
                groups = lexical_grant(run, share, rng)
                if groups is None:
                    section["ungranted"].append(str(share))
                    run.save(run.results)
                    print(f"lexical f={share:g}: no grant reaches f", flush=True)
                    continue
                found = await lexical_recall(run, search, groups)
                for key, got in (
                    ("recall", found.with_pairs),
                    ("recall_without_pairs", found.without_pairs),
                ):
                    if got is not None:
                        section[key][str(share)] = got
                section["failed"][str(share)] = found.failed
                run.save(run.results)
                print(
                    f"lexical f={share:g}: recall {_figure(found.with_pairs)}, "
                    f"{_figure(found.without_pairs)} without pairs, {found.failed} queries failed",
                    flush=True,
                )
        try:
            section.update(await lexical_cost(run, search))
        except Exception as e:  # noqa: BLE001 — a failed cost read must not end the leg
            print(f"lexical cost: not measured: {e!r}", flush=True)
        run.save(run.results)
        with load.answered_embeds(labelled.vectors):
            await labelled_arm(run, search, labelled, [entry], "labelled")
            await labelled_arm(run, search, labelled, beside, "labelled_beside")

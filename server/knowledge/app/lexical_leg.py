"""knowledge.search's ranked lexical leg: rank first, read rows second.

The ranking statement orders the candidates by BM25 over the two lower-case text
columns and returns keys (`store.lexical.ranked`); it reads no vector and no stored
text. The page rule (`domain.ranked_page`) then says which keys make the page, and
their hit columns and exact distances are read at those keys
(`source_candidates.chunks_at`). Two rows of one score are ordered by distance, so
only a tie group the page's cut splits needs distances to pick its rows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.core.repo_base import _default_client
from server.knowledge.app import search
from server.knowledge.domain import ranked_page
from server.knowledge.store import lexical, source_candidates

# The ranking returns this many times the page: a tie group that ends inside it is
# ordered by exact distance, and it bounds the row read at that many keys.
_PAGES_RANKED = 2
# What the row read returns beside a hit's columns.
_FIELDS = (
    source_candidates.HIT_FIELDS + ", cosineDistance(embedding, {q:Array(Float32)}) AS distance"
)


@dataclass(frozen=True)
class LexicalPage:
    hits: list[search.ChunkHit]
    # The tie group at the page's cut ran past the ranked rows and was ordered through
    # the compact-code read's short list: exact when the group fits in it.
    shortlisted: bool = False


def _key(row: dict[str, Any]) -> source_candidates.VersionKey:
    return (row["namespace"], row["source_uri"], int(row["chunk_idx"]), int(row["doc_version"]))


async def rank(q: search.HybridSearchQuery, *, ch: search._CHClient | None = None) -> LexicalPage:
    """The `q.top_k` best chunks by `(BM25 DESC, distance ASC, key)` among those in
    which a query token has a positive count. One ranking statement and one row read
    when the cut splits no tie group; a group that runs past the ranked rows adds one
    statement that orders it by distance. A key the ranking returned that the row read
    does not (a chunk retired between the two) is dropped. Nothing without tokens or
    corpus statistics.

    A key that holds several rows is one hit: the ranking keeps one row of a key, with
    the best of its scores, and the row read returns one row of it. The group
    statement returns rows, so a key repeated among a group's nearest rows fills its
    places once and the page is shorter by the repeats."""
    if not q.tokens or not q.idfs or len(q.idfs) != len(q.tokens) or q.avgdl <= 0:
        return LexicalPage([])
    ch = ch or _default_client()
    where, common = await search._where(q, ch)
    scored = {
        **common,
        "toks": q.tokens,
        "idfs": [float(x) for x in q.idfs],
        "avgdl": float(q.avgdl),
    }
    window = _PAGES_RANKED * int(q.top_k)
    ranking = await lexical.ranked(ch, where, scored, window=window)
    page = ranked_page.plan(
        [int(r["lexical_bits"]) for r in ranking], top_k=int(q.top_k), window=window
    )
    _count(page.resolution)
    scores = {_key(r): float(r["lexical"]) for r in ranking}
    head = [_key(r) for r in ranking[: page.head]]
    tied = [_key(r) for r in ranking[page.start : page.end]]
    if page.resolution == "shortlist":
        group = await lexical.tie_group(ch, where, scored, bits=page.bits, places=page.places)
        tied = [_key(r) for r in group]
        # A key the ranking returned keeps the score it has there: the best of its
        # rows, which is above the group's when another row of it is in the group.
        scores = dict.fromkeys(tied, float(ranking[page.start]["lexical"])) | scores
    rows = await _rows(ch, list(dict.fromkeys([*head, *tied])), where, common)
    if page.resolution == "rows":
        # The whole group was read: its nearest rows fill its places.
        distances = [(float(rows[key]["distance"]), key) for key in tied if key in rows]
        tied = ranked_page.nearest(distances, page.places)
    hits = [
        _hit(key, rows[key], scores[key]) for key in dict.fromkeys([*head, *tied]) if key in rows
    ]
    hits.sort(
        key=lambda h: (
            -h.lexical_score,
            h.distance,
            h.namespace,
            h.source_uri,
            h.chunk_idx,
            h.doc_version,
        )
    )
    return LexicalPage(hits, shortlisted=page.resolution == "shortlist")


async def _rows(
    ch: search._CHClient,
    keys: list[source_candidates.VersionKey],
    where: list[str],
    common: dict[str, Any],
) -> dict[source_candidates.VersionKey, dict[str, Any]]:
    """The hit columns and the exact distance of each of `keys` the leg's scope still
    holds, 64 keys a statement."""
    params = {name: value for name, value in common.items() if name != "top_k"}
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = {}
    for at in range(0, len(keys), 64):
        batch = keys[at : at + 64]
        for row in await source_candidates.chunks_at(batch, _FIELDS, where, params, ch=ch):
            rows.setdefault(_key(row), row)
    return rows


def _hit(key: source_candidates.VersionKey, row: dict[str, Any], score: float) -> search.ChunkHit:
    return search.ChunkHit(
        namespace=key[0],
        source_uri=key[1],
        chunk_idx=key[2],
        doc_version=key[3],
        content=row["content"],
        context=row["context"],
        tags=list(row["tags"] or []),
        distance=float(row["distance"]),
        **search._structure(row.get("chunk_metadata")),
        lexical_score=score,
        ingested_at=row.get("ingested_at"),
        score=score,
        **search._provenance(row),
    )


_TIE_GROUPS: Any = None


def _count(resolution: ranked_page.Resolution) -> None:
    """One `loom.knowledge.lexical_tie_group` count for a ranked page, by how the tie
    group at its cut was ordered. Never raises."""
    global _TIE_GROUPS
    try:
        if _TIE_GROUPS is None:
            from opentelemetry import metrics as _metrics

            _TIE_GROUPS = _metrics.get_meter("loom.knowledge").create_counter(
                name="loom.knowledge.lexical_tie_group",
                description="Ranked lexical pages of knowledge.search, by how the tie "
                "group at the page's cut was ordered (none|rows|shortlist)",
                unit="1",
            )
        _TIE_GROUPS.add(1, attributes={"resolution": resolution})
    except Exception:  # noqa: BLE001 — telemetry must never fail the search
        pass

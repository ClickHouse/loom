"""`order: "recent"` on knowledge.search against a running server and its ClickHouse:
the documents that hold a word of the query come back newest first by their date, one
hit per document, the date range narrows the same page, the three refusals carry their
codes, and while documents are rewritten with new dates no page holds one address twice
or is out of order."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"

# Every chunk row of the org, live or retired: the revision it was written as and the
# date the order statement sorts by.
_CHUNK_DATES = (
    "SELECT DISTINCT source_uri, JSONExtractUInt(chunk_metadata, 'revision'), dated_at"
    " FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
)


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await _post(c, op, org, **body)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _day(n: int) -> str:
    return f"2024-03-{n:02d}T09:00:00+00:00"


def _entry(uri: str, at: str | None, text: str = "") -> dict[str, Any]:
    """A document of two sections that both hold the word `harbour`, dated `at` by its
    source (None: by its write time)."""
    content = text or (
        f"# Arrival\n\nThe harbour pilot boards vessel {uri} at the outer buoy.\n\n"
        f"# Berth\n\nThe harbour master assigns vessel {uri} a berth on the north quay."
    )
    entry: dict[str, Any] = {"source_uri": uri, "title": uri, "content": content}
    if at is not None:
        entry["source_modified_at"] = at
    return entry


async def _write(c: httpx.AsyncClient, org: str, entries: list[dict[str, Any]]) -> None:
    answer = await _op(c, "knowledge.bulk_add", org, entries=entries, replace=True)
    assert "ignored_args" not in answer, answer["ignored_args"]


async def _recent(c: httpx.AsyncClient, org: str, **body: Any) -> list[dict[str, Any]]:
    answer = await _op(
        c,
        "knowledge.search",
        org,
        **{
            "query": "harbour",
            "search_mode": "lexical",
            "order": "recent",
            "namespace_scope": "this",
            **body,
        },
    )
    assert "ignored_args" not in answer, answer["ignored_args"]
    return list(answer["results"])


def _dated(hit: dict[str, Any]) -> datetime:
    """The date the hit was ordered by: its source date, else its write time."""
    return datetime.fromisoformat(hit["source_modified_at"] or hit["ingested_at"])


@pytest.mark.asyncio
async def test_recent_returns_the_newest_matching_documents_one_hit_each(
    control_plane_url: str,
) -> None:
    """Fails when the page is the newest of the most relevant instead of the newest that
    match, when a document with two matching chunks answers twice, when a document that
    lacks the word is returned, when a hit carries a score, or when the date range does
    not narrow the same page."""
    org = unique_org("order-recent")
    # Twelve dated documents hold the word; the oldest repeats it, so BM25 ranks it first.
    dated = {f"vessel-{n:02d}": _day(n) for n in range(1, 13)}
    wordy = "harbour " * 40 + "pilots log every harbour movement in the harbour ledger."
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(
            c,
            org,
            [
                *(
                    _entry(uri, at, wordy if uri == "vessel-01" else "")
                    for uri, at in dated.items()
                ),
                _entry("undated", None),
                _entry("off-topic", _day(28), "The lighthouse keeper trims the lamp at dusk."),
            ],
        )
        hits = await _recent(c, org, top_k=5)
        # The undated document was written now, after every March date.
        assert [h["source_uri"] for h in hits] == [
            "undated",
            "vessel-12",
            "vessel-11",
            "vessel-10",
            "vessel-09",
        ]
        for hit in hits:
            assert (hit["score"], hit["lexical_score"], hit["similarity"]) == (0, 0, 0)
            assert hit["source"] == "knowledge_recent"
            assert "harbour" in hit["content"].lower()
            # The first matching chunk of the document, with its document's fields.
            assert hit["chunk_idx"] == 0 and hit["title"] == hit["source_uri"]
        assert _dated(hits[1]) == datetime.fromisoformat(_day(12))

        # The whole match set, each document once, in date order.
        everything = await _recent(c, org, top_k=50)
        assert [h["source_uri"] for h in everything] == [
            "undated",
            *(f"vessel-{n:02d}" for n in range(12, 0, -1)),
        ]
        # Relevance order puts the wordy oldest document first: the two orders differ.
        relevant = await _recent(c, org, top_k=5, order="relevance", rerank="none")
        assert relevant[0]["source_uri"] == "vessel-01"

        # The date range narrows the page before the limit.
        ranged = await _recent(c, org, top_k=3, since=_day(3), until=_day(8))
        assert [h["source_uri"] for h in ranged] == ["vessel-08", "vessel-07", "vessel-06"]
        # No match: an empty page.
        assert await _recent(c, org, query="zeppelin") == []


@pytest.mark.asyncio
async def test_recent_refusals_carry_their_codes_and_name_the_fix_first(
    control_plane_url: str,
) -> None:
    """Fails when a refusal answers 200 with relevance order, carries another code, or
    refuses the empty `rerank` and the default `narrow_spans`."""
    org = unique_org("order-recent-refused")
    refused = {
        "ORDER_RECENT_NEEDS_LEXICAL": ({"search_mode": "hybrid"}, "Set search_mode"),
        "ORDER_RECENT_NO_RERANK": ({"rerank": "builtin:cohere"}, "Leave out rerank"),
        "ORDER_RECENT_NEEDS_A_WORD": ({"query": "? !"}, "Put a word"),
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for code, (body, fix) in refused.items():
            request = {"query": "harbour", "search_mode": "lexical", "order": "recent", **body}
            r = await _post(c, "knowledge.search", org, **request)
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["code"] == code and detail["message"].startswith(fix), detail
        spans = await _post(
            c,
            "knowledge.search",
            org,
            query="harbour",
            search_mode="lexical",
            order="recent",
            narrow_spans=True,
        )
        assert spans.status_code == 422, spans.text
        assert spans.json()["detail"]["code"] == "ORDER_RECENT_NO_RERANK"
        # The default mode is hybrid: `order` alone is refused, not served by relevance.
        alone = await _post(c, "knowledge.search", org, query="harbour", order="recent")
        assert alone.json()["detail"]["code"] == "ORDER_RECENT_NEEDS_LEXICAL"
        assert await _recent(c, org, rerank="", narrow_spans=False) == []
        assert await _recent(c, org, rerank="none") == []


@pytest.mark.asyncio
async def test_a_search_during_rewrites_serves_each_document_once_newest_first(
    control_plane_url: str, ch_client: Any
) -> None:
    """Ten documents are rewritten four times, each write giving every document a new
    date, while eight searches ordered by date start one after another beside the
    writes. Each hit names the revision its chunk was written as, and that chunk's date
    is read back from the table, since a hit's `source_modified_at` is its live
    document's and may be a later write's: fails when a page holds one address twice or
    is out of order by the dates of the chunks it serves."""
    org = unique_org("order-recent-rewrite")
    uris = [f"vessel-{i:02d}" for i in range(10)]

    def entries(round_: int) -> list[dict[str, Any]]:
        """Each round moves every document to another day, in another order."""
        return [_entry(uri, _day(1 + (i * 7 + round_ * 3) % 27)) for i, uri in enumerate(uris)]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write(c, org, entries(0))

        async def rewrite() -> None:
            for round_ in range(1, 5):
                await _write(c, org, entries(round_))

        async def search(nth: int) -> list[dict[str, Any]]:
            await asyncio.sleep(nth * 0.15)
            return await _recent(c, org, top_k=10)

        answers = await asyncio.gather(rewrite(), *(search(nth) for nth in range(8)))
        settled = await _recent(c, org, top_k=10)

    dates = {
        (uri, int(revision)): at.replace(tzinfo=None)
        for uri, revision, at in ch_client.query(
            _CHUNK_DATES, parameters={"org": org, "ns": NS}
        ).result_rows
    }
    assert len(dates) == 10 * 5, "every write of every document left its own chunk rows"
    pages = [*answers[1:], settled]
    assert any(pages[:-1]), "the searches beside the writes returned hits"
    for page in pages:
        addresses = [(hit["namespace"], hit["source_uri"]) for hit in page]
        assert len(addresses) == len(set(addresses)), addresses
        keys = [
            (dates[(hit["source_uri"], hit["revision"])], hit["namespace"], hit["source_uri"])
            for hit in page
        ]
        assert keys == sorted(keys, reverse=True), keys
    # After the last round every document answers once, by its last date.
    last = {e["source_uri"]: e["source_modified_at"] for e in entries(4)}
    assert {h["source_uri"]: _dated(h).isoformat() for h in settled} == last

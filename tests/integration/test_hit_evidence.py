"""The evidence fields of a search hit, against a running server and its ClickHouse: every
`knowledge.search` hit and every document hit of `search.query` carries each field, no
served time is earlier than 1971, a hit says which legs matched it and what ranked it, a
chat hit names the author of each passage it cites, a copy a source's worker uploaded
names its origin, and an admin's grade of a source shows on the next search without
writing any chunk again."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
FIELDS = {
    "ref",
    "created_at",
    "authority",
    "evidence",
    "matched_by",
    "text_range",
    "rerank_score",
    "ranked_by",
    "synced_from",
    "next",
}
ROTA = "The quillfeather lamp is trimmed at dusk by the keeper on watch."
TIDES = "The marrowgate sluice opens two hours before the spring tide."
EPOCH = "Nobody recorded when the bellstone ledger was first opened."
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _post(base: str, op: str, body: dict[str, Any], token: str = "") -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=120)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _times(value: Any) -> Iterator[str]:
    """Every string in `value` that reads as an ISO 8601 time."""
    if isinstance(value, dict):
        for v in value.values():
            yield from _times(v)
    elif isinstance(value, list):
        for v in value:
            yield from _times(v)
    elif isinstance(value, str) and ISO.match(value):
        yield value


def _written(base: str, org: str) -> None:
    """Three documents of the caller's own: one whose source names when it was created,
    one whose source sent the epoch for that time, one that names none."""
    at = {"org": org, "namespace": NS}
    created = {"source_created_at": "2030-03-04T05:06:07Z"}
    _post(
        base,
        "knowledge.add",
        {**at, "source_uri": "docs/rota.md", "content": ROTA, "metadata": created},
    )
    epoch = {"source_created_at": "1970-01-01T00:00:00Z"}
    _post(
        base,
        "knowledge.add",
        {**at, "source_uri": "docs/ledger.md", "content": EPOCH, "metadata": epoch},
    )
    _post(base, "knowledge.add", {**at, "source_uri": "docs/tides.md", "content": TIDES})


def _hits(base: str, org: str, **body: Any) -> dict[str, dict[str, Any]]:
    request = {"org": org, "namespace": NS, "namespace_scope": "this", "top_k": 10, **body}
    found = _post(base, "knowledge.search", request)
    return {hit["source_uri"]: hit for hit in found["results"]}


def test_every_hit_carries_every_evidence_field(control_plane_url: str) -> None:
    """Fails when a hit lacks a field, when its ref changes between two searches, when
    `created_at` is not the source's time in UTC, when an epoch or anything before 1971
    is served as a time, when the range does not place the hit's text in what
    `knowledge.get` serves, or when `search.query`'s document hits drop the fields."""
    org = unique_org("hit-evidence")
    _written(control_plane_url, org)
    query = "quillfeather lamp bellstone ledger marrowgate sluice"
    hits = _hits(control_plane_url, org, query=query)
    assert set(hits) == {"docs/rota.md", "docs/ledger.md", "docs/tides.md"}
    for uri, hit in hits.items():
        assert FIELDS <= set(hit), (uri, sorted(FIELDS - set(hit)))
        assert hit["evidence"] == "discovery" and hit["authority"] == "unrated"
        assert hit["ref"].startswith("doc:") and hit["synced_from"] is None
        assert hit["next"] == {
            "op": "knowledge.get",
            "arguments": {"source_uri": uri, "namespace": NS},
        }
        assert hit["ranked_by"] == "fusion" and hit["rerank_score"] is None
        assert all(t >= "1971" for t in _times(hit)), (uri, list(_times(hit)))
        whole = _post(
            control_plane_url, "knowledge.get", {"org": org, "namespace": NS, "source_uri": uri}
        )
        span = hit["text_range"]
        assert whole["content"][span["char_start"] : span["char_end"]] == hit["content"]
        assert (span["line_start"], span["line_end"]) == (1, 1)
    created = {uri: hit["created_at"] for uri, hit in hits.items()}
    assert created == {
        "docs/rota.md": "2030-03-04T05:06:07+00:00",
        "docs/ledger.md": None,
        "docs/tides.md": None,
    }
    again = _hits(control_plane_url, org, query=query)
    assert {u: h["ref"] for u, h in again.items()} == {u: h["ref"] for u, h in hits.items()}

    both = _post(
        control_plane_url,
        "search.query",
        {"org": org, "namespace": NS, "query": query, "namespace_scope": "this"},
    )
    documents = both["knowledge"]["results"]
    assert documents and all(FIELDS <= set(hit) for hit in documents)
    assert {h["ref"] for h in documents} <= {h["ref"] for h in hits.values()}


def test_a_hit_says_which_legs_matched_it_and_what_ranked_it(control_plane_url: str) -> None:
    """Fails when a word match claims its meaning matched or the other way round, when a
    literal request does not list `literal` first, when a hit ranked without a reranker
    names one, or when a search ordered by date claims a ranking."""
    org = unique_org("hit-matched-by")
    _written(control_plane_url, org)
    words = _hits(control_plane_url, org, query="quillfeather", search_mode="lexical")
    assert words["docs/rota.md"]["matched_by"] == ["words"]
    meaning = _hits(control_plane_url, org, query=ROTA, search_mode="semantic")
    assert meaning["docs/rota.md"]["matched_by"] == ["meaning"]
    literal = _hits(control_plane_url, org, query="quillfeather", contains="trimmed at dusk")
    assert set(literal) == {"docs/rota.md"}
    assert literal["docs/rota.md"]["matched_by"][0] == "literal"
    plain = _hits(control_plane_url, org, query="sluice spring tide", rerank="none")
    assert plain and {h["ranked_by"] for h in plain.values()} == {"fusion"}
    dated = _hits(control_plane_url, org, query="sluice", order="recent", search_mode="lexical")
    assert set(dated) == {"docs/tides.md"}
    assert (dated["docs/tides.md"]["ranked_by"], dated["docs/tides.md"]["matched_by"]) == (
        None,
        ["words"],
    )


@pytest.mark.asyncio
async def test_a_chat_hit_names_the_author_of_each_passage_it_cites(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a hit of a thread two members wrote does not name each passage's
    author, when it was said and its message link, or does not count them; or when the
    thread's hit does not name the chat source and kind it was synced from."""
    from tests.integration._in_process import stores
    from tests.integration.test_discussion_turns import _write_alert

    org, ns = unique_org("hit-authors"), f"ha-{uuid.uuid4().hex[:8]}"
    async with stores():
        uri = await _write_alert(org, ns)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    search = {"org": org, "namespace": ns, "query": "disk usage looking into it"}
    found = _post(control_plane_url, "knowledge.search", search, viewer)
    (hit,) = [h for h in found["results"] if h["source_uri"] == uri]
    authors = hit["locator"]["authors"]
    assert [a["name"] for a in authors] == ["Monitor", "Ana Lima"]
    assert hit["locator"]["authors_total"] == 2
    said = [datetime.fromisoformat(a["at"]) for a in authors]
    assert said == [
        datetime(2026, 12, 3, 14, 2, tzinfo=UTC),
        datetime(2026, 12, 3, 14, 9, tzinfo=UTC),
    ]
    links = [t["permalink"] for t in hit["discussion"]["turns"]]
    assert [a["permalink"] for a in authors] == links and all(links)
    assert (hit["synced_from"]["name"], hit["synced_from"]["kind"]) == ("chat", "slack")
    assert hit["synced_from"]["synced_at"] == ""


def test_a_worker_copy_names_its_origin_and_its_grade_shows_on_the_next_search(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy a source's worker uploaded does not name its source, the reader
    that read it, the host's id and the time its source was last verified; or when an
    admin's grade of the source does not show on the next search, or costs any chunk or
    vector row written again."""
    from tests.integration.test_source_worker_turn_ch import (
        HOME,
        HOST,
        _assigned,
        _claimed,
        _hit,
        _shown,
        _upload,
    )
    from tests.integration.test_source_worker_turn_ch import _post as post

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "hit-origin"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    text = "# Tide tables\n\nThe marrowgate sluice opens two hours before the spring tide."
    put = post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text)},
    )
    assert put.status_code == 200, put.text[:300]
    uri = put.json()["source_uri"]
    done = {**mine, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}}
    committed = post(control_plane_url, worker, "knowledge.source.worker.commit", done)
    assert committed.status_code == 200, committed.text[:300]
    verified = _shown(control_plane_url, member, org)["verified_at"]
    query = "marrowgate sluice spring tide"
    hit = _hit(control_plane_url, member, org, query, uri)
    assert hit["synced_from"]["kind"] == "pages"
    assert (hit["synced_from"]["document_id"], hit["synced_from"]["synced_at"]) == (
        "page-1",
        verified,
    )
    assert hit["authority"] == "unrated"

    def rows(table: str) -> int:
        statement = (
            f"SELECT count() FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        )
        return int(
            ch_client.query(statement, parameters={"org": org, "ns": HOME}).result_rows[0][0]
        )

    before = (rows("loom.chunks"), rows("loom.chunk_vectors"))
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    graded = post(
        control_plane_url,
        admin,
        "knowledge.source.update",
        {**at, "name": "notes", "authority": "primary"},
    )
    assert graded.status_code == 200, graded.text[:300]
    assert _hit(control_plane_url, member, org, query, uri)["authority"] == "primary"
    assert (rows("loom.chunks"), rows("loom.chunk_vectors")) == before

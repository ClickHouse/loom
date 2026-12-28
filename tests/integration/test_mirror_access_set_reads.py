"""An access mirror's semantic search through `knowledge.search` on a real ClickHouse,
read over the key ranges of the reader's access sets (`source_search._ranged`) and read
whole, with the rows each read takes from `system.query_log`.

The mirror holds 20,000 one-chunk documents in five access lists; four people read 1, 5,
15 and 50 percent of it. The first `NEAR` documents of each list lie near the query, each
at an angle of its own, and the rest lie square to it, so every reader's answer is known
in advance. A defect these fail on: a ranged read whose answer is not the whole read's,
document for document and in order; one that reads as many rows as the whole read; a
reader past `vector_access_set_fallback_share` read over the ranges, or one inside it read
whole; a person taken off a list still served the document, or one put on it not served
it once the write moved its copy rows.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from math import sqrt
from typing import Any

import httpx
import pytest

from tests.integration import _access_set_mirror as world
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

QUERY = "harbour tide tables"
NAMESPACE = "team"
# Each access list, the people it names and its documents, in the order they are numbered.
LISTS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("ana", "bo", "cy", "di"), 200),
    (("bo", "cy", "di"), 800),
    (("cy", "di"), 2_000),
    (("di",), 7_000),
    (("ed",), 10_000),
)
DOCUMENTS = sum(n for _names, n in LISTS)
STARTS = tuple(sum(n for _names, n in LISTS[:g]) for g in range(len(LISTS)))
READERS = ("ana", "bo", "cy", "di")
# The documents of each list near the query, at angles 0.05 radians apart.
NEAR = 5
_COMMITTED = {"async_insert": 0, "wait_for_async_insert": 1}
# A block of 1,024-wide vectors is held whole several times over: small blocks keep the
# seed statements inside a test server's memory.
_SMALL_BLOCKS = {**_COMMITTED, "max_block_size": 512, "max_threads": 2}

# Each chunk's vector: at its angle from the query's unit vector `q` (a right angle unless
# `near` names it), toward a direction of its own square to `q`.
_CHUNKS = """
INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,
    chunk_metadata, doc_version, embedding_model, embedding_dim, embedding)
SELECT {org:String}, {mirror:String},
    concat('gdrive:note-', toString(number), '#', {source:String}), 0,
    concat('Harbour note ', toString(number)), [{tag:String}], {meta:String}, 10,
    {model:String}, {dim:UInt16},
    arrayMap((x, e) -> cos(angle) * x + sin(angle) * e, {q:Array(Float64)}, square)
FROM (
    SELECT number,
        transform(number, {near:Array(UInt64)}, {angles:Array(Float64)}, pi() / 2) AS angle,
        arrayMap(j -> sin((number + 1) * (j + 1) * 0.618034), range({dim:UInt16})) AS raw,
        arraySum(arrayMap((x, y) -> x * y, raw, {q:Array(Float64)})) AS along,
        arrayMap((x, y) -> x - along * y, raw, {q:Array(Float64)}) AS orth,
        arrayMap(x -> x / L2Norm(orth), orth) AS square
    FROM numbers({n:UInt64})
)
"""
# Each chunk's copy row in its document's access set, by the list its number falls in.
_COPY = """
INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, set_id, cid, band, source_uri,
    chunk_idx, doc_version, hidden, agent, user_id, session_id, label_set_id, reach_removed,
    embed_input_sha256, embedding, created_at)
SELECT org, namespace, embedding_model,
    {ids:Array(UInt64)}[arrayCount(
        s -> s <= toUInt64(extract(source_uri, 'note-([0-9]+)#')), {starts:Array(UInt64)})],
    0, 0, source_uri, chunk_idx, doc_version, hidden, agent, user_id, session_id,
    label_set_id, reach_removed, embed_input_sha256, embedding, created_at
FROM loom.chunks WHERE org = {org:String} AND namespace = {mirror:String}
"""


def public(n: int) -> str:
    return f"gdrive:note-{n}"


def angle(g: int, j: int) -> float:
    return 0.2 + 0.05 * (NEAR * g + j)


def expected(name: str) -> list[str]:
    """The answer of `name`: the near documents of each list naming them, nearest first."""
    held = [g for g, (names, _n) in enumerate(LISTS) if name in names]
    return [public(STARTS[g] + j) for g in held for j in range(NEAR)]


@dataclass(frozen=True)
class Cost:
    read_rows: int
    read_bytes: int
    ranged: int  # the statements that read the ranges of the reader's sets


@dataclass
class Seeded:
    client: httpx.AsyncClient
    mirror: world.Mirror
    tokens: dict[str, str]
    monkeypatch: pytest.MonkeyPatch
    probe: list[str]  # the query id prefix of the statements of the request being sent


async def _seed(m: world.Mirror) -> None:
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.app import mirror_access_sets
    from server.knowledge.store import access_sets as store
    from server.knowledge.store import documents as documents_repo

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This test uses only fake embeddings"
    vector = await embedder.embed(QUERY)
    norm = sqrt(sum(x * x for x in vector))
    ch = get_client()
    lists = [world.access(names) for names, _n in LISTS]
    sets = [mirror_access_sets.set_of(a) for a in lists]
    await store.ensure(m.org, m.mirror, dict(sets))
    rows = [
        documents_repo.build_document_row(
            prior=None,
            org=m.org,
            namespace=m.mirror,
            source_uri=m.uri(public(STARTS[g] + i)),
            title=f"Note {STARTS[g] + i}",
            content=f"Harbour note {STARTS[g] + i}",
            tags=[m.tag],
            version=10,
            revision=0,
            access_json=lists[g],
        )
        for g, (_names, n) in enumerate(LISTS)
        for i in range(n)
    ]
    await ch.insert("loom.documents", [dict(r) for r in rows], settings=_COMMITTED)
    near = [(STARTS[g] + j, angle(g, j)) for g in range(len(LISTS)) for j in range(NEAR)]
    await ch.execute(
        _CHUNKS,
        params={
            "org": m.org,
            "mirror": m.mirror,
            "source": m.source,
            "tag": m.tag,
            "meta": '{"revision": 0, "char_start": 0, "line_start": 1}',
            "model": embedder.model_name,
            "dim": len(vector),
            "q": [x / norm for x in vector],
            "near": [n for n, _a in near],
            "angles": [a for _n, a in near],
            "n": DOCUMENTS,
        },
        settings=_SMALL_BLOCKS,
    )
    await ch.execute(
        _COPY,
        params={
            "org": m.org,
            "mirror": m.mirror,
            "ids": [set_id for set_id, _keys in sets],
            "starts": list(STARTS),
        },
        settings=_SMALL_BLOCKS,
    )
    await store.refresh(m.org, m.mirror, model=embedder.model_name)


@pytest.fixture
async def seeded(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Seeded]:
    from server.core import ch as ch_module
    from server.core import pg

    if pg.enabled():
        pytest.skip("under the Postgres authority a mirror is read whole")
    probe = [""]

    def query_id(tag: str) -> str | None:
        return f"{probe[0]}:{uuid.uuid4().hex}" if probe[0] else None

    async with _in_process.served(monkeypatch) as client:
        # Each statement of a probed request takes an id under its probe, so its rows are
        # read back from the query log whatever its tag.
        monkeypatch.setattr(ch_module, "request_query_id", query_id)
        org = unique_org("access-set-reads")
        await world.people(org, NAMESPACE, READERS)
        m = await world.registered(org, NAMESPACE)
        await _seed(m)
        tokens = {r: world.person(mint_test_token, org, NAMESPACE, r) for r in READERS}
        yield Seeded(client, m, tokens, monkeypatch, probe)


async def _cost(prefix: str) -> Cost:
    """The rows the statements under `prefix` read, once every one of them has ended: a
    stream the search closed early ends after its answer."""
    from server.core.ch import get_client

    ch = get_client()

    async def ended() -> dict[str, Any] | None:
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        row = await ch.query_one(
            "SELECT countIf(type = 'QueryStart') AS started, "
            "countIf(type != 'QueryStart') AS ended, "
            "sumIf(read_rows, type != 'QueryStart') AS read_rows, "
            "sumIf(read_bytes, type != 'QueryStart') AS read_bytes, "
            # The log holds the statement with its parameters bound.
            "countIf(type != 'QueryStart' AND position(query, '(namespace, set_id) IN') > 0) "
            "AS ranged "
            "FROM system.query_log WHERE startsWith(query_id, {prefix:String})",
            {"prefix": prefix + ":"},
        )
        done = row is not None and int(row["started"]) == int(row["ended"]) > 0
        return row if done else None

    row = await eventually(ended, description="every statement of the search ended")
    assert row is not None
    return Cost(int(row["read_rows"]), int(row["read_bytes"]), int(row["ranged"]))


async def _search(s: Seeded, name: str, *, share: float, top_k: int = 0) -> tuple[list[str], Cost]:
    """`name`'s semantic search of the owner namespace at the fallback `share`: the
    documents served, nearest first, and what its statements read."""
    from server.settings import settings

    s.monkeypatch.setattr(settings, "vector_access_set_fallback_share", share)
    body = {
        "org": s.mirror.org,
        "namespace": NAMESPACE,
        "query": QUERY,
        "namespace_scope": "this",
        "search_mode": "semantic",
        "collapse_sections": False,
        "top_k": top_k or len(expected(name)),
    }
    headers = {"Authorization": f"Bearer {s.tokens[name]}"}

    async def send() -> httpx.Response:
        s.probe[0] = uuid.uuid4().hex
        return await s.client.post("/v1/knowledge.search", json=body, headers=headers)

    try:
        r = await past_rate_limit(send)
    finally:
        prefix, s.probe[0] = s.probe[0], ""
    assert r.status_code == 200, r.text[:400]
    return [hit["source_uri"] for hit in r.json()["results"]], await _cost(prefix)


async def _relist(m: world.Mirror, n: int, names: tuple[str, ...]) -> Any:
    """Store document `n` again with the list that names `names` and its text unchanged,
    as a sync does: its chunks stay. The write's context, whose effects move its copy
    rows (`mirror_access_sets.after_lists`)."""
    from server.core.ch import get_client
    from server.knowledge.app.document_effects import WriteContext
    from server.knowledge.store import documents as documents_repo

    prior = await documents_repo.get_one(m.org, m.mirror, m.uri(public(n)))
    assert prior is not None
    row = documents_repo.build_document_row(
        prior,
        version=documents_repo.version_past(prior.version),
        access_json=world.access(names),
    )
    await get_client().insert("loom.documents", [dict(row)], settings=_COMMITTED)
    return WriteContext.stored(row, route="test", actor="sync", prior=prior)


async def test_each_readers_ranged_search_answers_as_the_whole_read_from_fewer_rows(
    seeded: Seeded,
) -> None:
    read: dict[str, tuple[Cost, Cost]] = {}
    for name in READERS:
        ranged, by_ranges = await _search(seeded, name, share=1.0)
        whole, by_whole = await _search(seeded, name, share=0.01)
        assert ranged == whole == expected(name), (name, ranged, whole)
        assert by_ranges.ranged > 0 and by_whole.ranged == 0, (name, by_ranges, by_whole)
        assert by_ranges.read_rows < by_whole.read_rows, (name, by_ranges, by_whole)
        assert by_ranges.read_bytes < by_whole.read_bytes, (name, by_ranges, by_whole)
        read[name] = (by_ranges, by_whole)
    for name, (by_ranges, by_whole) in read.items():
        print(f"{name}: ranged {by_ranges}, whole {by_whole}")


async def test_a_reader_past_the_share_reads_the_whole_mirror(seeded: Seeded) -> None:
    """At a share of 0.25, ana's ranges hold 3 of the copy's 79 granules and di's 46."""
    inside, by_inside = await _search(seeded, "ana", share=0.25)
    past, by_past = await _search(seeded, "di", share=0.25)
    assert inside == expected("ana") and by_inside.ranged > 0, by_inside
    assert past == expected("di") and by_past.ranged == 0, by_past


async def test_a_list_rewrite_serves_its_document_to_the_people_it_names_now(
    seeded: Seeded,
) -> None:
    """Ana's nearest document drops her from its list, and ed's nearest adds her. The one
    she left is gone from her answer at once, read by ranges or whole; the one she joined
    is in the whole read at once and in the ranged read once the write moved its copy row
    into the new list's set. Bo still reads the first."""
    from server.knowledge.app import mirror_access_sets

    left, joined = STARTS[0], STARTS[4]
    moved = [
        await _relist(seeded.mirror, left, ("bo", "cy", "di")),
        await _relist(seeded.mirror, joined, ("ed", "ana")),
    ]
    # Her four near documents, then one that lies square to the query.
    unmoved, _ = await _search(seeded, "ana", share=1.0)
    assert unmoved[:4] == expected("ana")[1:] and public(joined) not in unmoved, unmoved
    want = [*expected("ana")[1:], public(joined)]
    assert (await _search(seeded, "ana", share=0.01))[0] == want

    await mirror_access_sets.after_lists(moved)
    for share in (1.0, 0.01):
        assert (await _search(seeded, "ana", share=share))[0] == want, share
    kept, by_ranges = await _search(seeded, "bo", share=1.0)
    assert kept == expected("bo") and by_ranges.ranged > 0, by_ranges

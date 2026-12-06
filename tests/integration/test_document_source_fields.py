"""A document's source link and source date, against a running server and its
ClickHouse: the four write ops store the two fields in the document's metadata, the
`source_link` and `dated_at` columns read them there on the document row and on its
chunks, a write that omits a field stores a document without it, a refused field
writes nothing, and eight concurrent upserts of one address leave the link of the
version that is live."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
LINK = "https://pages.example.com/page-1?tab=2"
SENT = "2024-05-01T12:00:00+02:00"
STORED = "2024-05-01T10:00:00+00:00"
DATED = "2024-05-01 10:00:00"

_DOCUMENT = (
    "SELECT doc_id, version, metadata, source_link, toString(dated_at), toString(ingested_at)"
    " FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}"
    " AND source_uri = {uri:String} AND superseded_at IS NULL"
)
_CHUNKS = (
    "SELECT DISTINCT JSONExtractString(doc_metadata, 'source_link'), toString(dated_at),"
    " toString(ingested_at) FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
    " AND source_uri = {uri:String} AND doc_version = {version:UInt64}"
)


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await _post(c, op, org, **body)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _stored(ch_client: Any, org: str, uri: str) -> dict[str, Any]:
    """The live document row of `uri`, and what its version's chunks read."""
    scope = {"org": org, "ns": NS, "uri": uri}
    [row] = ch_client.query(_DOCUMENT, parameters=scope).result_rows
    doc_id, version, metadata, link, dated, written = row
    chunks = ch_client.query(_CHUNKS, parameters={**scope, "version": version}).result_rows
    assert len(chunks) == 1, "every chunk of a version reads one link and one date"
    return {
        "doc_id": str(doc_id),
        "metadata": json.loads(metadata),
        "source_link": link,
        "dated_at": dated,
        "written": written,
        "chunk": {"source_link": chunks[0][0], "dated_at": chunks[0][1], "written": chunks[0][2]},
    }


async def _end(c: httpx.AsyncClient, ch_client: Any, org: str) -> None:
    """Cancel every ingestion job of the org and run each once in this process, as a
    worker pass that took it does, which ends it. The queue is shared by every test,
    and a cancelled pending job stays pending until a run ends it."""
    from server.core.ch import get_client
    from server.knowledge.app import ingest_run
    from server.knowledge.store import ingestions

    job_ids = [
        str(i)
        for (i,) in ch_client.query(
            "SELECT ingestion_id FROM loom.knowledge_ingestions FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": NS},
        ).result_rows
    ]
    for job_id in job_ids:
        await _op(c, "knowledge.ingest_cancel", org, ingestion_id=job_id)
    ch = get_client()
    await ch.connect()
    try:
        for job_id in job_ids:
            job = await ingestions.get_ingestion(org, NS, job_id)
            assert job is not None, job_id
            await ingest_run.take_and_run(job)
    finally:
        await ch.disconnect()


@pytest.mark.asyncio
async def test_a_write_stores_the_fields_and_the_columns_read_them(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when an op drops a field, stores the date as sent, a column reads another
    value than the metadata holds, or an upsert that omits a field keeps the old one."""
    org = unique_org("source-fields")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _op(
            c,
            "knowledge.add",
            org,
            source_uri="plan",
            content="The retention plan.",
            metadata={"team": "db"},
            source_link=LINK,
            source_modified_at=SENT,
        )
        added = _stored(ch_client, org, "plan")
        assert added["metadata"] == {
            "team": "db",
            "source_link": LINK,
            "source_modified_at": STORED,
        }
        assert (added["source_link"], added["dated_at"]) == (LINK, DATED)
        assert (added["chunk"]["source_link"], added["chunk"]["dated_at"]) == (LINK, DATED)
        # `knowledge.get` answers the metadata, so a reader sees both today.
        got = await _op(c, "knowledge.get", org, source_uri="plan")
        assert got["metadata"]["source_link"] == LINK

        # An upsert replaces the metadata whole: the link is cleared and the date is
        # the write time again, on the document and on its chunks.
        await _op(c, "knowledge.upsert", org, source_uri="plan", content="The retention plan, v2.")
        cleared = _stored(ch_client, org, "plan")
        assert cleared["metadata"] == {} and cleared["source_link"] == ""
        assert cleared["dated_at"] == cleared["written"]
        assert cleared["chunk"] == {
            "source_link": "",
            "dated_at": cleared["chunk"]["written"],
            "written": cleared["chunk"]["written"],
        }

        await _op(
            c,
            "knowledge.upsert",
            org,
            source_uri="plan",
            content="The retention plan, v3.",
            source_link=LINK,
        )
        linked = _stored(ch_client, org, "plan")
        assert linked["source_link"] == LINK and linked["dated_at"] == linked["written"]

        await _op(
            c,
            "knowledge.bulk_add",
            org,
            entries=[
                {"source_uri": "a", "content": "alpha", "source_modified_at": SENT},
                {"source_uri": "b", "content": "beta", "source_link": LINK},
            ],
        )
        a, b = _stored(ch_client, org, "a"), _stored(ch_client, org, "b")
        assert (a["source_link"], a["dated_at"], a["chunk"]["dated_at"]) == ("", DATED, DATED)
        assert (b["source_link"], b["dated_at"]) == (LINK, b["written"])


@pytest.mark.asyncio
async def test_an_ingest_queues_the_fields_with_its_job(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when `knowledge.ingest` drops a field before the job that publishes the
    document is stored, or queues a job for a link it refuses."""
    org = unique_org("source-fields")
    data = b"# Plan\n\nKeep raw events for 30 days.\n"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        up = await c.post(
            "/v1/knowledge.upload",
            params={
                "org": org,
                "namespace": NS,
                "filename": "plan.md",
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            content=data,
        )
        assert up.status_code == 201, up.text
        upload_id = up.json()["upload_id"]
        try:
            refused = await _post(
                c,
                "knowledge.ingest",
                org,
                upload_id=upload_id,
                source_uri="plan",
                source_link="http://pages.example.com/page-1",
            )
            assert refused.status_code == 422, refused.text
            job = await _op(
                c,
                "knowledge.ingest",
                org,
                upload_id=upload_id,
                source_uri="plan",
                source_link=LINK,
                source_modified_at=SENT,
            )
            rows = ch_client.query(
                "SELECT ingestion_id, metadata FROM loom.knowledge_ingestions FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": org, "ns": NS},
            ).result_rows
        finally:
            # Whatever the assertions do: a job the refused call queued is ended too.
            await _end(c, ch_client, org)
    assert [(str(i), json.loads(m)) for i, m in rows] == [
        (job["ingestion_id"], {"source_link": LINK, "source_modified_at": STORED})
    ]
    still_open = ch_client.query(
        "SELECT count() FROM loom.knowledge_ingestions FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND state IN ('pending', 'processing')",
        parameters={"org": org, "ns": NS},
    ).result_rows
    assert still_open == [(0,)], "the test left its job open on the shared queue"


@pytest.mark.asyncio
async def test_a_refused_link_or_date_answers_422_and_writes_nothing(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a link that is not https, a date with no offset or outside 1970 to
    2100, or a metadata that names another value than its field is stored. The sentinel
    document shows the org's writes land, so an empty count is a refusal. Six calls: the
    namespace's write bucket holds ten."""
    org = unique_org("source-fields")
    refusals: list[tuple[str, dict[str, Any]]] = [
        ("knowledge.add", {"source_link": "http://pages.example.com/page-1"}),
        ("knowledge.upsert", {"source_link": "https://reader@pages.example.com/page-1"}),
        ("knowledge.upsert", {"source_modified_at": "2024-05-01T10:00:00"}),
        ("knowledge.bulk_add", {"source_modified_at": "2100-01-01T00:00:00+00:00"}),
        (
            "knowledge.add",
            {"source_link": LINK, "metadata": {"source_link": "https://elsewhere.example.com/x"}},
        ),
    ]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _op(c, "knowledge.add", org, source_uri="sentinel", content="written")
        for op, fields in refusals:
            body = {"source_uri": "refused", "content": "never stored", **fields}
            if op == "knowledge.bulk_add":
                entries = [{"source_uri": "other", "content": "never stored either"}, body]
                r = await _post(c, op, org, entries=entries)
            else:
                r = await _post(c, op, org, **body)
            assert r.status_code == 422, (op, fields, r.text)
    uris = ch_client.query(
        "SELECT DISTINCT source_uri FROM (SELECT source_uri FROM loom.documents"
        " WHERE org = {org:String} UNION ALL SELECT source_uri FROM loom.chunks"
        " WHERE org = {org:String})",
        parameters={"org": org},
    ).result_rows
    assert [u for (u,) in uris] == ["sentinel"]


@pytest.mark.asyncio
async def test_eight_writers_of_one_address_leave_one_link(
    control_plane_url: str, ch_client: Any
) -> None:
    """Eight concurrent upserts of one address, each with its own link and date: fails
    when the live document's stored link or date is not the one its winning version
    wrote, or when that version's chunks read another."""
    org = unique_org("source-fields")
    writers = [
        {
            "source_link": f"https://pages.example.com/writer-{i}",
            "source_modified_at": f"2024-05-0{i + 1}T00:00:00+00:00",
        }
        for i in range(8)
    ]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        answers = await asyncio.gather(
            *(
                _post(c, "knowledge.upsert", org, source_uri="plan", content=f"draft {i}", **w)
                for i, w in enumerate(writers)
            )
        )
    # A writer that lost the race under the Postgres authority is refused (409); every
    # other one wrote a version, and one of those is live.
    assert {r.status_code for r in answers} <= {200, 409}, [r.text for r in answers]
    wrote = {
        r.json()["doc_id"]: w for r, w in zip(answers, writers, strict=True) if r.status_code == 200
    }
    assert wrote
    live = _stored(ch_client, org, "plan")
    winner = wrote[live["doc_id"]]
    dated = winner["source_modified_at"].replace("T", " ").removesuffix("+00:00")
    assert live["metadata"] == winner
    assert (live["source_link"], live["dated_at"]) == (winner["source_link"], dated)
    assert (live["chunk"]["source_link"], live["chunk"]["dated_at"]) == (
        winner["source_link"],
        dated,
    )

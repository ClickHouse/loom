"""The mining worker over the documents every engine writes, on the test's own ClickHouse
through the real HTTP transport in this process: an issue thread a mapped, a table or a
push source sends is mined as an issue (as a chat where a live server does not tell the
two apart), its decision quoting the comment with its author, time and link; the sources
of one namespace each mine their own copies in one pass; a backfill larger than a pass's
batch mines the newest said first and leaves the oldest pending; an org's scan reads its
mining homes' rows alone; a machine-authored copy is skipped and never sent to the
model; and a thread waits the quiet period after its last message."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.fixtures.mining_sources import (
    assign,
    assign_each,
    decision_sources,
    mine,
    mining_owners,
    mining_rows,
    page,
    send,
    source_name,
    switch,
    thread,
)
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOME = "fleet-scout"
# A heading in the first comment opens a part of the thread the model reads as its own.
SAID = [
    (
        "2026-02-01T09:00:00+00:00",
        "## Export\n\nWe keep the nightly export in Parquet. Readers load it in one pass.",
    ),
    ("2026-02-01T10:00:00+00:00", "Compaction runs after the export."),
]
DESIGN = "# Export\n\nThe nightly export is written as Parquet. Readers load it in one pass."


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    async with _in_process.served(monkeypatch) as client:
        yield client


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Sets the deployment's quiet period, as `knowledge_mining_quiet_period_seconds` does."""
    from server.settings import settings

    def set_to(seconds: int) -> None:
        monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", seconds)

    set_to(0)
    return set_to


async def _mining(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    orgs: Any,
    label: str,
    reader: str = "pages",
) -> tuple[str, str]:
    """A fresh org whose source of `reader` mines: the org and its worker's token."""
    org = orgs(unique_org(label))
    admin, worker = await assign(served, mint_test_token, ch_client, org, HOME, reader=reader)
    assert (await switch(served, admin, org, HOME, True)).status_code == 200
    return org, worker


@pytest.mark.parametrize("widened", [True, False], ids=["issue", "chat"])
@pytest.mark.parametrize("reader", ["http_mapped", "table", "push"])
async def test_an_issue_thread_of_each_engine_is_mined_quoting_its_comment(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
    quiet: Any,
    reader: str,
    widened: bool,
) -> None:
    """Fails when an issue thread a mapped, table or push source sends is not mined, its
    decision is not of origin `issue` (`chat` before every live server tells them apart),
    or its quote does not name the comment's author, time and link."""
    from server.memory.app import decision_gates

    async def gate() -> bool:
        return widened

    monkeypatch.setattr(decision_gates, "versions_ready", gate)
    org, worker = await _mining(
        served,
        mint_test_token,
        ch_client,
        worker_source_org,
        f"mine-{reader.replace('_', '-')}",
        reader,
    )
    [put] = await send(
        served, worker, org, HOME, [thread("ENG-1", "Export format", SAID)], reader=reader
    )
    mined = await mine(org)
    assert (mined.mined, mined.failed, mined.errors) == (1, 0, [])
    uri = put["source_uri"]
    assert mining_rows(ch_client, org) == {uri: ("mined", "", "issue")}
    found = decision_sources(ch_client, org, HOME)
    assert {d["origin"] for d in found} == {"issue" if widened else "chat"}
    quotes = [q for d in found for q in json.loads(d["quotes"])]
    [quoted] = [q for q in quotes if q["text"] == "We keep the nightly export in Parquet."]
    assert (quoted["speaker"], quoted["said_at"], quoted["permalink"]) == (
        "Ben Ode",
        "2026-02-01T09:00:00+00:00",
        "https://tracker.example.com/ENG-1#c1",
    )


async def test_the_mining_sources_of_one_namespace_each_mine_their_own_copies(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    quiet: Any,
) -> None:
    """Fails when the one scan of a namespace that several mining sources share does not
    hold each copy to the source that wrote it: a copy is mined twice, under another
    source's row, or not at all."""
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("mine-shared"))
    readers = ("http_mapped", "table", "push")
    worker = await assign_each(served, mint_test_token, ch_client, org, HOME, readers)
    held: dict[str, str] = {}
    for reader in readers:
        name = source_name(reader)
        [put] = await send(
            served,
            worker,
            org,
            HOME,
            [thread("ENG-1", "Export format", SAID)],
            reader=reader,
            name=name,
        )
        src = await source_store.get_source(org, HOME, name)
        assert src is not None
        held[put["source_uri"]] = src.source_id
    mined = await mine(org)
    assert (mined.mined, mined.failed, mined.errors) == (len(readers), 0, [])
    assert mining_owners(ch_client, org) == held
    assert {state for state, _, _ in mining_rows(ch_client, org).values()} == {"mined"}


async def test_a_backfill_mines_the_newest_said_first(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    quiet: Any,
) -> None:
    """Fails when a source's first pass over a backlog of twice its batch mines any but the
    newest half by said time, or leaves the older half anything but pending."""
    from server.knowledge.app import decision_mining

    org = worker_source_org(unique_org("mine-backfill"))
    admin, worker = await assign(served, mint_test_token, ch_client, org, HOME)
    count = 2 * decision_mining.BATCH
    day = datetime(2026, 1, 1, tzinfo=UTC)
    puts = [
        page(
            f"page-{n:02d}",
            f"# Rule {n}\n\nExports keep {n} copies. Each copy is checked once.",
            modified_at=(day + timedelta(days=n)).isoformat(),
        )
        for n in range(count)
    ]
    written = await send(served, worker, org, HOME, puts)
    # Turned on after the documents were written: the source is backfilled.
    assert (await switch(served, admin, org, HOME, True)).status_code == 200
    mined = await mine(org)
    assert (mined.discovered, mined.mined, mined.failed) == (count, decision_mining.BATCH, 0)
    rows = mining_rows(ch_client, org)
    by_age = [w["source_uri"] for w in written]
    half = decision_mining.BATCH
    assert {rows[u] for u in by_age[half:]} == {("mined", "", "document")}
    assert {rows[u] for u in by_age[:half]} == {("pending", "", "document")}


async def test_an_orgs_scan_reads_its_mining_homes_alone(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    quiet: Any,
) -> None:
    """Fails when the scan for an org's new documents reads the rows of a namespace no
    mining source lives in, which may hold most of the org's documents."""
    from server.core.ch import get_client, query_tag

    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-scan")
    await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    assert (await mine(org)).mined == 1
    others = 4_000
    ch_client.command(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version) "
        "SELECT {org:String}, 'archive', concat('https://archive.example.com/', "
        "toString(number)), 'An archived note.', [], "
        "toUInt64(toUnixTimestamp64Nano(now64(9))) + number FROM numbers({n:UInt32})",
        parameters={"org": org, "n": others},
    )
    await send(served, worker, org, HOME, [page("page-2", DESIGN.replace("Parquet", "ORC"))])
    tag = f"mining-scan-{uuid.uuid4().hex}"
    with query_tag(tag):
        assert (await mine(org)).mined == 1
    ch = get_client()
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    reads = await ch.query_all(
        "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
        "AND position(log_comment, {tag:String}) > 0 "
        "AND startsWith(query, 'SELECT namespace, source_uri, version FROM loom.documents')",
        {"tag": tag},
    )
    assert reads, "no scan of the org's documents"
    # A granule of the home's range and its neighbours', never the archive's thousands.
    assert max(int(r["read_rows"]) for r in reads) < others // 10, reads


async def test_a_machine_authored_copy_is_skipped(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    quiet: Any,
) -> None:
    """Fails when the summary Loom wrote of a meeting (derived, bot-authored, of the summary
    format) or a bot's copy is mined or sent to the model, or the meeting's own copy is
    not mined beside them."""
    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-bots")
    [put] = await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    uri = put["source_uri"]
    [row] = list(
        ch_client.query(
            "SELECT * FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND source_uri = {uri:String}",
            parameters={"org": org, "ns": HOME, "uri": uri},
        ).named_results()
    )
    metadata = json.loads(row["metadata"])
    copies = {
        f"{uri}-summary": {
            "author_kind": "bot",
            "source_class": "derived",
            "metadata": {**metadata, "ingested_format": "meeting_summary"},
        },
        f"{uri}-bot": {"author_kind": "bot", "metadata": metadata},
    }
    for address, fields in copies.items():
        stored = {**row, **fields, "source_uri": address, "doc_id": uuid.uuid4()}
        stored["metadata"] = json.dumps(stored["metadata"])
        ch_client.insert("loom.documents", [list(stored.values())], column_names=list(stored))
    mined = await mine(org)
    assert (mined.mined, mined.skipped, mined.failed) == (1, 2, 0)
    assert mining_rows(ch_client, org) == {
        uri: ("mined", "", "document"),
        **{address: ("skipped", "machine_authored", "document") for address in copies},
    }
    assert {d["source_uri"] for d in decision_sources(ch_client, org, HOME)} == {uri}


async def test_a_thread_waits_the_quiet_period_after_its_last_message(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
    quiet: Any,
) -> None:
    """Fails when an issue thread whose last comment is younger than the quiet period is
    mined, or a page beside it waits, or the thread is not mined once the period passed."""
    from server.core.datetimes import as_aware_utc, utc_now
    from server.knowledge.app import decision_mining

    quiet(3600)
    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-quiet")
    now = utc_now().replace(microsecond=0)
    recent = [
        ((now - timedelta(hours=2)).isoformat(), SAID[0][1]),
        ((now - timedelta(minutes=10)).isoformat(), SAID[1][1]),
    ]
    issue, doc = await send(
        served,
        worker,
        org,
        HOME,
        [thread("ENG-2", "Export format", recent), page("page-1", DESIGN)],
    )
    first = await mine(org)
    assert first.mined == 1
    assert mining_rows(ch_client, org) == {
        issue["source_uri"]: ("pending", "", "issue"),
        doc["source_uri"]: ("mined", "", "document"),
    }
    [ripe] = ch_client.query(
        "SELECT ripe_at FROM loom.decision_mining FINAL WHERE org = {org:String} "
        "AND source_uri = {uri:String}",
        parameters={"org": org, "uri": issue["source_uri"]},
    ).result_rows[0]
    assert as_aware_utc(ripe) == now - timedelta(minutes=10) + timedelta(hours=1)
    monkeypatch.setattr(decision_mining, "utc_now", lambda: now + timedelta(hours=1))
    assert (await mine(org)).mined == 1
    assert mining_rows(ch_client, org)[issue["source_uri"]] == ("mined", "", "issue")

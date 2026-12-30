"""The reverse reads behind `derived_into`, run as real SQL on clickhouse-local against the
link table and its reverse view: a document reads on past the keys of the reverse table
whose edge `loom.document_links` no longer holds, and each read reads the keys it takes
and a few granules of each part, not the rest of the document's keys.

A defect these fail on: a reverse key whose edge is gone (an erasure between its two
deletes, a scrubbed edge, the view's lag) taking a place in a read and ending the
document's reads, so it lists fewer pages than it has, or none, and says no more exist;
a cursor that stops at the page, so a read cut between two keys of one page skips the
second; a read on that runs through every key of its document past its limit, so a
document's reads together read about the square of its keys."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import link_targets, links_read
from server.knowledge.domain.document_links import target_key
from server.knowledge.store import document_links, documents
from server.knowledge.store.documents import PageDocument
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, rows_read, run, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "o"
D = ("docs", "kb/source.md")


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The link table and its reverse view on clickhouse-local; the caller reads every page
    of `docs` and `archive`, each with a title."""
    kept = KeptCH(
        tmp_path,
        ddl("document_links"),
        ddl("document_link_targets"),
        view("document_link_targets_mv"),
    )

    async def readable(org: str, pages: Any) -> set[tuple[str, str]]:
        return set(pages)

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        return [_titled(a) for a in addresses]

    monkeypatch.setattr(document_links, "_default_client", lambda: kept)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    return kept


def _titled(address: tuple[str, str]) -> PageDocument:
    return PageDocument(
        namespace=address[0],
        source_uri=address[1],
        title=f"Title of {address[1]}",
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="sha",
        revision=1,
    )


def _edge(uri: str, edge_id: str) -> Any:
    """A live edge from the page `uri` of `docs` deriving it from D."""
    return document_links.link_row(
        org=ORG,
        namespace="docs",
        source_uri=uri,
        kind="derived_from",
        edge_id=edge_id,
        declared_by="frontmatter",
        target_namespace=D[0],
        target_uri=D[1],
        target_key=target_key(ORG, *D),
    )


async def _pages_deriving(ch: KeptCH, namespace: str, n: int) -> None:
    """`n` pages of `namespace`, `p0000.md` on, each with a live edge deriving it from D, in
    one statement: the fake's insert runs a process a row."""
    edge = document_links.link_row(
        org=ORG,
        namespace=namespace,
        source_uri="",
        kind="derived_from",
        edge_id=str(uuid.uuid4()),
        declared_by="frontmatter",
        target_namespace=D[0],
        target_uri=D[1],
        target_key=target_key(ORG, *D),
    )
    picks = {
        "source_uri": "concat('p', leftPad(toString(number), 4, '0'), '.md')",
        "edge_id": "generateUUIDv4(number)",
    }
    data = json.dumps(dict(edge), default=str)
    await ch.execute(
        f"INSERT INTO {document_links.TABLE} ({', '.join(edge)})"
        f" SELECT {', '.join(picks.get(c, c) for c in edge)}"
        f" FROM format(JSONEachRow, $${data}$$) AS edge, numbers({n}) AS copies"
    )


class _Measured:
    """`ch`, keeping each read of the reverse table: the keys it asked for of each target,
    the keys it took and the rows it read."""

    def __init__(self, ch: KeptCH) -> None:
        self.ch = ch
        self.reads: list[tuple[int, int, int]] = []

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> list:
        if f"FROM {document_links.TARGETS_TABLE}" not in sql:
            return await self.ch.query_all(sql, params, settings=settings)
        rows, read = rows_read(sql, params, path=self.ch.path, settings=settings)
        self.reads.append((int(params["each"]), len(rows), read))
        return rows


def _parts(ch: KeptCH) -> int:
    """The reverse table's active parts."""
    [row] = run(
        [],
        "SELECT count() AS n FROM system.parts"
        " WHERE database = 'loom' AND table = 'document_link_targets' AND active",
        path=ch.path,
    )
    return int(row["n"])


async def test_a_read_on_reads_about_the_keys_it_takes(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D is named by 20,000 pages of `archive` and `attic`, first by address, which the
    reader may not read, then by 101 pages of `docs`: its reads take 101 keys, then twice
    as many each time on from the last one, eight reads in all. Fails when a read runs on
    through the rest of D's keys instead of stopping near its limit: a FINAL read in key
    order merges into blocks of about 65,000 rows by default, so each read reads every
    key past its start, and a document's reads together read about the square of its
    keys over 20,000. Each read reads at most its keys and three granules of each part,
    counted before the reads: a merge only lowers it."""
    await _pages_deriving(ch, "archive", 10_000)
    await _pages_deriving(ch, "attic", 10_000)
    await _pages_deriving(ch, "docs", 101)
    slack = 3 * 1024 * _parts(ch)
    measured = _Measured(ch)

    async def readable(org: str, pages: Any) -> set[tuple[str, str]]:
        return {p for p in pages if p[0] == "docs"}

    monkeypatch.setattr(document_links, "_default_client", lambda: measured)
    monkeypatch.setattr(link_targets, "readable_rows", readable)

    listed, more = (await links_read.derived_into(ORG, [D]))[D]

    assert [(p.namespace, p.source_uri) for p in listed] == [
        ("docs", f"p{i:04}.md") for i in range(100)
    ]
    assert more is True
    asked = [each for each, _, _ in measured.reads]
    assert asked == [101, 202, 404, 808, 1616, 3232, 6464, 10_000]
    over = [(taken, read) for _, taken, read in measured.reads if read > taken + slack]
    assert over == [], (measured.reads, slack)


async def test_a_key_whose_edge_is_gone_is_read_past(ch: KeptCH) -> None:
    """D is named by 4,000 pages of `archive`, first by address, whose edges an erasure
    deleted from the link table but not yet from the reverse one, and by 1,000 pages of
    `docs`: the first read's 101 keys are all of gone edges. D lists its first 100 pages of
    `docs` and says more exist."""
    await _pages_deriving(ch, "archive", 4_000)
    await _pages_deriving(ch, "docs", 1_000)
    await ch.execute(
        f"DELETE FROM {document_links.TABLE} WHERE org = {{org:String}} AND namespace = 'archive'",
        {"org": ORG},
    )

    listed, more = (await links_read.derived_into(ORG, [D]))[D]

    assert [(p.namespace, p.source_uri) for p in listed] == [
        ("docs", f"p{i:04}.md") for i in range(100)
    ]
    assert more is True


async def test_a_read_cut_between_two_keys_of_one_page_takes_the_second_next(ch: KeptCH) -> None:
    """`docs/p.md` holds two keys under D: one of an edge an erasure deleted from the link
    table but not yet from the reverse one, and one of the edge the page declared again,
    whose id sorts after it; `docs/a.md` holds one more such deleted edge, first by
    address. Listing one page reads two keys first, `a.md`'s and `p.md`'s deleted one, and
    reads on from that key: the next read takes `p.md`'s live key, so D lists `p.md`."""
    gone_a, gone_p = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    live_p = "00000001-0000-4000-8000-000000000003"  # sorts after `gone_p` on either half
    await document_links.insert([_edge("a.md", gone_a), _edge("p.md", gone_p)], ch=ch)
    await ch.execute(
        f"DELETE FROM {document_links.TABLE} WHERE org = {{org:String}}"
        " AND edge_id IN {gone:Array(UUID)}",
        {"org": ORG, "gone": [gone_a, gone_p]},
    )
    await document_links.insert([_edge("p.md", live_p)], ch=ch)
    first = await document_links.reverse_keys(ORG, [D], kind="derived_from", per_target=2)
    assert first == {D: [("docs", "a.md", gone_a), ("docs", "p.md", gone_p)]}

    listed, more = (await links_read.derived_into(ORG, [D], limit=1))[D]

    assert [(p.namespace, p.source_uri) for p in listed] == [("docs", "p.md")]
    assert more is False

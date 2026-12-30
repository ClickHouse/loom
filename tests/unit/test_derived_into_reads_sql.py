"""The reverse reads behind `derived_into`, run as real SQL on clickhouse-local against the
link table and its reverse view: a document reads on past the keys of the reverse table
whose edge `loom.document_links` no longer holds.

A defect these fail on: a reverse key whose edge is gone (an erasure between its two
deletes, a scrubbed edge, the view's lag) taking a place in a read and ending the
document's reads, so it lists fewer pages than it has, or none, and says no more exist."""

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
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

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

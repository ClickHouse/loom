"""The document check's statements, run as real SQL on clickhouse-local: broken anchors
leave out what is muted, pending or not judged; a link holds at either of its addresses
and only a current record at the links' parse version is read; a parse row behind its
text is never current; derived_from sources gone page by edge id; and the precision
counts read one repository's closes in the window."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.check_rules import LINKS_SINCE_PARSE_VERSION as LINKS
from server.knowledge.store import document_anchors, document_links, document_marks
from server.knowledge.store import document_parses as parses
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

T0 = datetime(2026, 3, 1, 9, 0, 0)
TABLES = ("documents", "document_parses", "document_anchors", "document_links")


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(
        tmp_path,
        *(ddl(t) for t in TABLES),
        *(ddl(t) for t in ("document_mark_events", "document_open_marks")),
    )


async def _doc(
    ch: KeptCH, uri: str, *, sha: str = "", version: int = 1, gone: bool = False, user: str = "-"
) -> None:
    superseded = f"toDateTime('{T0}')" if gone else "NULL"
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " superseded_at, content_sha256, user_id) VALUES"
        f" ('acme', 'docs', '{uri}', 'text', [], {version}, {superseded}, '{sha}', '{user}')"
    )


async def _parse(
    ch: KeptCH,
    uri: str,
    *,
    sha: str = "",
    doc_version: int = 1,
    parse_version: int = LINKS,
    links: list[tuple[str, int, str, str, str, str]] | None = None,
    links_cut: int = 0,
    warnings: list[dict[str, str]] | None = None,
) -> None:
    await ch.execute(
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, parse_version, md_links, md_links_cut, anchor_warnings, version)"
        f" VALUES ('acme', 'docs', '{uri}', {doc_version}, '{sha}', {parse_version},"
        f" {list(links or [])}, {links_cut}, '{json.dumps(warnings or [])}', 1)"
    )


async def _anchor(ch: KeptCH, uri: str, key: str, **kw: Any) -> None:
    cols = {
        "code_namespace": "acme-app",
        "state": "missing",
        "reason": "",
        "muted_at": "NULL",
        "tombstoned_at": "NULL",
        "version": 1,
        **kw,
    }
    values = ", ".join(
        str(v) if isinstance(v, int) or v == "NULL" else f"'{v}'" for v in cols.values()
    )
    await ch.execute(
        "INSERT INTO loom.document_anchors (org, namespace, source_uri, anchor_key, path,"
        f" qualified_name, section_key, channel, kind, declared, {', '.join(cols)}) VALUES"
        f" ('acme', 'docs', '{uri}', '{key}', 'app.py', '{key}', 's', 'inline', 'symbol',"
        f" '#{key}', {values})"
    )


async def test_broken_anchors_exclude_muted_pending_and_repository_unknown(ch: KeptCH) -> None:
    await _anchor(ch, "a.md", "k1", repo_id="a1b2c3d4e5")
    await _anchor(ch, "a.md", "k2", state="unresolved", reason="ambiguous")
    await _anchor(ch, "a.md", "k3", state="pending")
    await _anchor(ch, "a.md", "k4", muted_at=f"{T0}")
    await _anchor(ch, "b.md", "k5", state="unresolved", reason="repository_unknown")
    await _anchor(ch, "b.md", "k6", state="unresolved", reason="not_indexed")
    await _anchor(ch, "b.md", "k7", tombstoned_at=f"{T0}")
    await _anchor(ch, "b.md", "k8")
    await _anchor(ch, "b.md", "k8", state="fresh", version=2)
    await _anchor(ch, "c.md", "k9", code_namespace="acme-other")

    async def keys(**kw: Any) -> list[tuple[str, str]]:
        args: dict[str, Any] = {"code_namespaces": ["acme-app", ""], "after": None, "limit": 10}
        rows = await document_anchors.broken("acme", "docs", **{**args, **kw}, ch=ch)  # type: ignore[arg-type]
        return [(r["source_uri"], r["anchor_key"]) for r in rows]

    assert await keys() == [("a.md", "k1"), ("a.md", "k2")]
    # the repository a row is in, '' for a target several repositories hold
    rows = await document_anchors.broken(
        "acme", "docs", code_namespaces=["acme-app"], after=None, limit=10, ch=ch
    )
    assert [r["repo_id"] for r in rows] == ["a1b2c3d4e5", ""]
    assert await keys(after=("a.md", "k1")) == [("a.md", "k2")]
    assert await keys(code_namespaces=["acme-other"]) == [("c.md", "k9")]
    # one document's rows, whatever their repository
    assert await keys(code_namespaces=[], source_uri="c.md") == [("c.md", "k9")]
    assert await keys(code_namespaces=[]) == []


async def test_unresolved_links_honour_the_alt_address_and_one_user_documents(
    ch: KeptCH,
) -> None:
    """A link holds at either address; a knowledge: link naming the namespace it is in is
    an own link; a report of one document still finds its targets among them all; links
    page by their place in the record, so the same link twice on a line is read twice."""
    await _doc(ch, "guide/intro.md", sha="i")
    await _doc(ch, "guide/setup.md", sha="s", user="bob")  # one user's: it exists for all
    await _doc(ch, "top.md", sha="t")
    await _doc(ch, "guide/old.md", sha="o", gone=True)
    links = [
        ("k", 1, "setup.md", "", "guide/setup.md", "setup.md"),
        ("k", 2, "top.md", "", "guide/top.md", "top.md"),
        ("k", 3, "old.md", "", "guide/old.md", "old.md"),
        ("k", 3, "/nowhere.md", "", "nowhere.md", ""),
        ("k", 4, "knowledge:team/x.md", "team", "x.md", ""),
        ("k", 5, "knowledge:docs/top.md", "docs", "top.md", ""),
        ("k", 5, "knowledge:docs/none.md", "docs", "none.md", ""),
        ("k", 5, "knowledge:docs/none.md", "docs", "none.md", ""),
    ]
    await _parse(ch, "guide/intro.md", sha="i", links=links)
    # a record behind its text, and one from before the links were stored: neither is read
    await _parse(ch, "top.md", sha="stale", links=links)
    await _parse(ch, "guide/setup.md", sha="s", parse_version=LINKS - 1, links=links)

    async def own(after: Any = None, source_uri: str = "") -> list[tuple[str, int, int, str]]:
        rows = await parses.unresolved_links(
            "acme",
            "docs",
            links_since=LINKS,
            after=after,
            limit=10,
            source_uri=source_uri,
            ch=ch,  # type: ignore[arg-type]
        )
        return [(r["source_uri"], r["ordinal"], r["line"], r["raw"]) for r in rows]

    broken = [
        ("guide/intro.md", 3, 3, "old.md"),
        ("guide/intro.md", 4, 3, "/nowhere.md"),
        ("guide/intro.md", 7, 5, "knowledge:docs/none.md"),
        ("guide/intro.md", 8, 5, "knowledge:docs/none.md"),
    ]
    assert await own() == broken
    assert await own(("guide/intro.md", 3)) == broken[1:]
    assert await own(("guide/intro.md", 7)) == broken[3:]
    assert await own(source_uri="guide/intro.md") == broken
    assert await own(source_uri="top.md") == []
    cross = await parses.cross_links("acme", "docs", links_since=LINKS, limit=10, ch=ch)  # type: ignore[arg-type]
    assert [(r["target_namespace"], r["target_uri"]) for r in cross] == [("team", "x.md")]


async def test_a_stale_parse_row_is_never_read_as_current(ch: KeptCH) -> None:
    warning = [{"code": "bad_syntax", "declared": "x", "channel": "", "section": "", "detail": ""}]
    await _doc(ch, "a.md", sha="a")
    await _parse(ch, "a.md", sha="a", links_cut=1, warnings=warning)
    await _doc(ch, "b.md", sha="b2")
    await _parse(ch, "b.md", sha="b1", warnings=warning)  # behind its text
    await _doc(ch, "c.md", sha="c")  # never parsed
    await _doc(ch, "d.md", sha="d")
    await _parse(ch, "d.md", sha="d", parse_version=LINKS - 1, links_cut=1)
    await _doc(ch, "e.md", sha="e", gone=True)
    await _parse(ch, "e.md", sha="e", warnings=warning)
    await _doc(ch, "f.md", version=7)  # stored before hashes: current by version
    await _parse(ch, "f.md", doc_version=7, warnings=warning)
    await _doc(ch, "g.md", sha="g", version=3)  # a record without a hash: current by version
    await _parse(ch, "g.md", doc_version=3, warnings=warning)
    coverage = await parses.parse_coverage("acme", "docs", links_since=LINKS, ch=ch)  # type: ignore[arg-type]
    assert coverage == {"live": 6, "unparsed": 2, "before_links": 1, "links_cut": 1}
    one = await parses.parse_coverage("acme", "docs", links_since=LINKS, source_uri="b.md", ch=ch)  # type: ignore[arg-type]
    assert one == {"live": 1, "unparsed": 1, "before_links": 0, "links_cut": 0}
    warned = await parses.warned("acme", "docs", after_uri="", limit=10, ch=ch)  # type: ignore[arg-type]
    assert [uri for uri, _ in warned] == ["a.md", "f.md", "g.md"]
    for uri, found in (("f.md", ["f.md"]), ("b.md", [])):
        one_warned = await parses.warned(
            "acme",
            "docs",
            after_uri="",
            limit=10,
            source_uri=uri,
            ch=ch,  # type: ignore[arg-type]
        )
        assert [u for u, _ in one_warned] == found
    assert [
        uri for uri, _ in await parses.warned("acme", "docs", after_uri="b", limit=10, ch=ch)
    ] == [  # type: ignore[arg-type]
        "f.md",
        "g.md",
    ]


async def test_gone_sources_page_by_edge_id_as_text(ch: KeptCH) -> None:
    await _doc(ch, "a.md")
    await _doc(ch, "gone.md", gone=True)
    edges = [
        ("a.md", "00000000-0000-4000-8000-000000000002", "deleted", 5),
        ("a.md", "00000000-0000-4000-8000-000000000001", "gone", 5),
        ("a.md", "00000000-0000-4000-8000-000000000003", "live", 0),  # scrubbed: gone
        ("a.md", "00000000-0000-4000-8000-000000000004", "live", 5),
        ("gone.md", "00000000-0000-4000-8000-000000000005", "deleted", 5),
    ]
    for uri, edge, state, key in edges:
        await ch.execute(
            "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
            " declared_by, state, target_key, version) VALUES"
            f" ('acme', 'docs', '{uri}', 'derived_from', '{edge}', 'field', '{state}', {key}, 1)"
        )

    async def page(after: Any = None, source_uri: str = "") -> list[tuple[str, str, str]]:
        return await document_links.gone_sources(
            "acme",
            "docs",
            after=after,
            limit=10,
            source_uri=source_uri,
            ch=ch,  # type: ignore[arg-type]
        )

    found = await page()
    assert [(e[-1:], s) for _, e, s in found] == [("1", "gone"), ("2", "deleted"), ("3", "live")]
    assert [e[-1:] for _, e, _ in await page(("a.md", found[0][1]))] == ["2", "3"]
    assert await page(source_uri="a.md") == found
    assert await page(source_uri="gone.md") == []


async def test_precision_counts_read_parts_in_the_window(ch: KeptCH) -> None:
    since = T0

    async def closed(n: int, at: datetime, **kw: Any) -> None:
        cols = {"namespace": "docs", "repo_id": "r1", "how": "confirmed", "closer": "agent", **kw}
        for _ in range(n):
            await ch.execute(
                "INSERT INTO loom.document_mark_events (org, day, source_uri, mark_id, at, cause,"
                f" event, opened_at, channel, state, {', '.join(cols)}) VALUES"
                f" ('acme', toDate('{at}'), 'a.md', generateUUIDv4(), toDateTime64('{at}', 3),"
                f" 'code', 'part_closed', toDateTime64('{at}', 3), 'automatic', 'changed', "
                + ", ".join(f"'{v}'" for v in cols.values())
                + ")"
            )

    await closed(2, T0 + timedelta(days=1))
    await closed(1, T0 + timedelta(days=2), how="text_changed", closer="person")
    await closed(1, T0 - timedelta(hours=1))  # before the window
    await closed(1, T0 + timedelta(days=1), namespace="other")  # a namespace not asked
    await closed(1, T0 + timedelta(days=1), repo_id="r2")
    await ch.execute(
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, repo_ids, opened_at, oldest_alarm_at, changed_at, version) VALUES"
        f" ('acme', 'docs', 'a.md', 's', 'code', generateUUIDv4(), ['r1'],"
        f" toDateTime64('{T0 - timedelta(days=40)}', 3), NULL, toDateTime64('{T0}', 3), 1)"
    )
    rows, open_old = await document_marks.precision_counts(
        "acme",
        "r1",
        ["docs"],
        since=since,
        ch=ch,  # type: ignore[arg-type]
    )
    assert sorted((r["how"], r["closer"], int(r["closed"])) for r in rows) == [
        ("confirmed", "agent", 2),
        ("text_changed", "person", 1),
    ]
    assert open_old == 1
    assert await document_marks.precision_counts("acme", "r1", [], since=since, ch=ch) == ([], 0)  # type: ignore[arg-type]

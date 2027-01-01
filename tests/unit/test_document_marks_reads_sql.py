"""The stale list's, worklist's, reminder's and inspect's reads of open marks, episodes,
parse records, anchors and mark events, run as real SQL on clickhouse-local: each sees a
key's newest version, filters a repository or a label after FINAL, pages by its keyset and
counts what it names."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, list_living, mark_writes, marks_read
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.document_links import target_key
from server.knowledge.domain.marks import PartChange
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec, view
from tests.unit.withheld_copies import SOURCE_ID

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

T0 = datetime(2026, 3, 1, 9, 0, 0)
MARK = "00000000-0000-4000-8000-0000000000{:02d}"
EDGE = "00000000-0000-4000-8000-0000000000e{}"
IDENTITY = DocIdentity("-", "-", "-")


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(
        tmp_path,
        *(ddl(t) for t in ("document_open_marks", "document_mark_events", "document_parses")),
        ddl("document_marks"),
        *(ddl(t) for t in ("document_anchors", "documents")),
    )


async def _mark(
    ch: KeptCH,
    n: int,
    uri: str,
    *,
    namespace: str = "docs",
    section: str = "s",
    repos: tuple[str, ...] = ("r1",),
    opened: timedelta = timedelta(0),
    alarm: timedelta | None = timedelta(0),
    sorts_last: int = 0,
    returned_only: int = 0,
    state: str = "changed",
    cause: str = "code",
    closed: bool = False,
    version: int = 1,
) -> None:
    """One version of an open mark (`closed`: its tombstone)."""
    at = T0 + opened
    alarm_sql = "NULL" if alarm is None else f"toDateTime64('{T0 + alarm}', 3)"
    tomb = f"toDateTime64('{T0 + timedelta(days=60)}', 3)" if closed else "NULL"
    await ch.execute(
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, tombstoned_at, version) VALUES"
        f" ('acme', '{namespace}', '{uri}', '{section}', '{cause}', '{MARK.format(n)}',"
        f" ['Guide', '{section}'], {list(repos)}, '{state}', {sorts_last}, {returned_only},"
        f" toDateTime64('{at}', 3), {alarm_sql}, toDateTime64('{at}', 3), {tomb}, {version})"
    )


async def test_the_stale_page_orders_by_sorts_last_then_oldest_alarm_and_pages_by_keyset(
    ch: KeptCH,
) -> None:
    await _mark(ch, 1, "doc://b.md", alarm=timedelta(days=2))
    await _mark(ch, 2, "doc://a.md", alarm=timedelta(days=3))
    await _mark(ch, 3, "doc://a.md", section="t", alarm=timedelta(days=1))
    await _mark(ch, 4, "doc://moved.md", sorts_last=1, alarm=None)
    await _mark(ch, 5, "doc://closed.md", closed=True)
    first = await document_marks.stale_page(
        "acme", ["docs"], repo_id="", after=document_marks.STALE_START, limit=2, ch=ch
    )
    assert [(k.source_uri, k.marks, k.sorts_last) for k in first] == [
        ("doc://a.md", 2, False),
        ("doc://b.md", 1, False),
    ]
    # The oldest alarm of the document, not of its first mark.
    assert first[0].since == T0 + timedelta(days=1)
    last = first[-1]
    rest = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=(last.sorts_last, last.since, last.namespace, last.source_uri),
        limit=2,
        ch=ch,
    )
    # A mark with no alarm sorts by its opening, after every document that alarms.
    assert [(k.source_uri, k.sorts_last, k.since) for k in rest] == [("doc://moved.md", True, T0)]


async def test_a_repository_filter_reads_each_keys_newest_version(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", repos=("r1", "r2"))
    await _mark(ch, 2, "doc://b.md", repos=("r1",))
    # Its newest version no longer has an open part in r1.
    await _mark(ch, 2, "doc://b.md", repos=("r2",), version=2)
    page = await document_marks.stale_page(
        "acme", ["docs"], repo_id="r1", after=document_marks.STALE_START, limit=10, ch=ch
    )
    assert [k.source_uri for k in page] == ["doc://a.md"]
    term = document_marks.open_documents_term("acme", label_scope.every_row("docs"), "r2")
    params: dict[str, Any] = {}
    sql = term(params)
    rows = await ch.query_all(
        f"SELECT DISTINCT source_uri FROM loom.document_open_marks WHERE {sql} ORDER BY source_uri",
        params,
    )
    assert [r["source_uri"] for r in rows] == ["doc://a.md", "doc://b.md"]
    assert await document_marks.repo_namespaces_page("acme", "r1", after="", ch=ch) == ["docs"]


async def test_a_repositorys_namespaces_hold_its_documents_decision_marks(ch: KeptCH) -> None:
    """A decision part names no repository: the namespace of a repository's own document
    marked only by a decision is still read for that repository, and no other's."""
    await _mark(ch, 1, "repo-doc:r1:docs/a.md", namespace="team", repos=(), cause="decision")
    await _mark(ch, 2, "repo-doc:r2:docs/b.md", namespace="other", repos=(), cause="decision")
    await _mark(ch, 3, "doc://c.md", namespace="docs")
    page = await document_marks.repo_namespaces_page("acme", "r1", after="", ch=ch)
    assert page == ["docs", "team"]


async def test_the_stale_page_takes_a_documents_term(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md")
    await _mark(ch, 2, "doc://b.md")
    term = documents_repo.addresses_term("mine", {("docs", "doc://b.md")})
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        uri_prefixes=["doc://"],
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://b.md"]


async def test_the_stale_page_keeps_the_property_filter(ch: KeptCH) -> None:
    """Fails when the stale_since page keeps a marked document whose current parse record
    lacks a pair of `property_equals`, or one whose record is behind its text, so the
    filter would keep other documents than the list by time keeps."""
    # (source_uri, the document's hash, its record's hash, the record's status)
    docs = [
        ("doc://a.md", "h-a", "h-a", "accepted"),
        ("doc://b.md", "h-b", "h-b", "draft"),
        ("doc://c.md", "h-c2", "h-c1", "accepted"),
    ]
    for n, (uri, sha, rec_sha, status) in enumerate(docs, start=1):
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
            f" content_sha256) VALUES ('acme', 'docs', '{uri}', 'text', 1, '{sha}')"
        )
        await ch.execute(
            "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
            f" content_sha256, properties, version) VALUES ('acme', 'docs', '{uri}', 1,"
            f" '{rec_sha}', map('status', '{status}'), 1)"
        )
        await _mark(ch, n, uri)
    term = await documents_repo.documents_term(
        "acme",
        ["docs"],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals={"status": "accepted"},
        exclude_replaced=False,
        exclude=None,
    )
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://a.md"]


async def test_the_stale_page_leaves_out_a_document_a_live_replaces_edge_names(
    ch: KeptCH,
) -> None:
    """Fails when the stale_since page under `exclude_replaced` keeps a document a live
    replaces edge names, or leaves out one only an ended edge names, so the filter would
    keep other documents than the list by time keeps; or when the term needs a parameter
    of the statement it is nested in, so it reads nothing on its own."""
    ch.create(ddl("document_links"), ddl("document_link_targets"), view("document_link_targets_mv"))
    for n, uri in enumerate(("doc://a.md", "doc://b.md", "doc://c.md"), start=1):
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
            f" content_sha256) VALUES ('acme', 'docs', '{uri}', 'text', 1, 'h{n}')"
        )
        await _mark(ch, n, uri)
    # A document of another namespace replaces a.md; its edge naming b.md has ended. The
    # replacer is a live plain document with no removal entry: an edge counts only when no
    # label hides its declaring document from the caller.
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        " content_sha256) VALUES ('acme', 'drafts', 'doc://new.md', 'text', 1, 'h0')"
    )
    edges = [(1, "doc://a.md", 1, False), (2, "doc://b.md", 1, False), (2, "doc://b.md", 2, True)]
    for n, uri, version, ended in edges:
        tomb = f"toDateTime64('{T0}', 3)" if ended else "NULL"
        await ch.execute(
            "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
            " declared_by, target_namespace, target_uri, target_key, state, tombstoned_at,"
            f" version) VALUES ('acme', 'drafts', 'doc://new.md', 'replaces', '{EDGE.format(n)}',"
            f" 'field', 'docs', '{uri}', {target_key('acme', 'docs', uri)}, 'live', {tomb},"
            f" {version})"
        )
    term = await documents_repo.documents_term(
        "acme",
        ["docs"],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals=None,
        exclude_replaced=True,
        exclude=None,
    )
    page = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert [k.source_uri for k in page] == ["doc://b.md", "doc://c.md"]
    params: dict[str, Any] = {}  # only what the term binds
    sql = term(params)
    rows = await ch.query_all(
        f"SELECT source_uri FROM loom.documents WHERE {sql} ORDER BY source_uri", params
    )
    assert [r["source_uri"] for r in rows] == ["doc://b.md", "doc://c.md"]


async def test_counts_summary_and_states_leave_closed_marks_out(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", alarm=timedelta(days=4))
    await _mark(ch, 2, "doc://a.md", section="t", state="moved", alarm=timedelta(days=2))
    await _mark(ch, 3, "doc://b.md", state="returned", returned_only=1, alarm=None)
    await _mark(ch, 4, "doc://c.md", closed=True)
    counts = await document_marks.open_counts("acme", "docs", ["doc://a.md", "doc://c.md"], ch=ch)
    assert counts == {"doc://a.md": 2}
    assert await document_marks.open_summary("acme", "docs", ch=ch) == (
        3,
        T0 + timedelta(days=2),
    )
    assert await document_marks.namespace_states("acme", "docs", ch=ch) == {
        "code.changed": 1,
        "code.moved": 1,
        "code.returned": 1,
    }
    # The worklist leaves out a mark whose open parts are all back to the text.
    assert await document_marks.open_count("acme", "docs", 10, ch=ch) == 2
    assert await document_marks.open_count("acme", "docs", 1, ch=ch) == 1
    oldest = await document_marks.open_oldest("acme", "docs", 10, ch=ch)
    assert [(r["section_key"], r["worst_state"]) for r in oldest] == [
        ("t", "moved"),
        ("s", "changed"),
    ]


async def test_the_reminder_summary_counts_no_mark_of_a_document_the_scope_leaves_out(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The weekly reminder reads in the scope of no principal, which leaves out a document
    that carries a removal entry whose rule lapsed. Fails when the open marks are counted
    under the namespace's name alone: that document's mark then moves the count and the
    oldest alarm, which posts a reminder by itself, so the reminder's readers would learn of
    a document some of them cannot read. Under the plain filter both marks count."""
    removal = "elsewhere#1:exclude"
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        " reach_removed) VALUES ('acme', 'docs', 'doc://a.md', 'a', 1, []),"
        f" ('acme', 'docs', 'doc://d.md', 'd', 1, ['{removal}'])"
    )
    await _mark(ch, 1, "doc://a.md", alarm=timedelta(days=9))
    await _mark(ch, 2, "doc://d.md", alarm=timedelta(days=2))
    # A mark of the shadow: the summary counts the namespace's own name alone.
    await _mark(ch, 3, "doc://a.md", namespace=SHADOW, alarm=timedelta(days=1))
    assert await document_marks.open_summary("acme", "docs", ch=ch) == (
        2,
        T0 + timedelta(days=2),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={t: (removal,) for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await document_marks.open_summary("acme", "docs", ch=ch) == (
        1,
        T0 + timedelta(days=9),
    )


async def test_the_worklist_reads_leave_withheld_copies_out_before_the_limit(
    ch: KeptCH,
) -> None:
    """Fails when a withheld copy's marks are counted or take a place of the page: here
    they are the oldest, as many as the limit."""
    copy = assigned_uri(SOURCE_ID, "doc-1")
    for n in range(2):
        await _mark(ch, n + 1, copy, section=f"c{n}", alarm=timedelta(days=n))
    await _mark(ch, 3, "doc://a.md", alarm=timedelta(days=3))
    await _mark(ch, 4, "doc://b.md", alarm=timedelta(days=4))
    held = copy_freshness.Withheld(pairs=frozenset({("docs", SOURCE_ID)}))
    oldest = await document_marks.open_oldest("acme", "docs", 2, exclude=held.sql, ch=ch)
    assert [r["source_uri"] for r in oldest] == ["doc://a.md", "doc://b.md"]
    assert await document_marks.open_count("acme", "docs", 10, exclude=held.sql, ch=ch) == 2
    # Unexcluded, the copy's marks come first and count.
    every = await document_marks.open_oldest("acme", "docs", 2, ch=ch)
    assert [r["source_uri"] for r in every] == [copy, copy]
    assert await document_marks.open_count("acme", "docs", 10, ch=ch) == 4


async def test_the_trend_reads_one_repositorys_events_per_day(ch: KeptCH) -> None:
    await _mark(ch, 1, "doc://a.md", repos=("r1",))
    await ch.execute(
        "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
        " mark_id, at, cause, event, opened_at) VALUES"
        f" ('acme', 'r1', '2026-03-02', 'docs', 'doc://a.md', '{MARK.format(1)}',"
        f" '2026-03-02 10:00:00', 'code', 'opened', '2026-03-02 10:00:00'),"
        f" ('acme', 'r1', '2026-03-03', 'docs', 'doc://z.md', '{MARK.format(9)}',"
        f" '2026-03-03 10:00:00', 'code', 'closed', '2026-03-01 10:00:00'),"
        f" ('acme', 'r2', '2026-03-03', 'docs', 'doc://y.md', '{MARK.format(8)}',"
        f" '2026-03-03 10:00:00', 'code', 'opened', '2026-03-03 10:00:00'),"
        f" ('acme', 'r1', '2026-03-03', 'other', 'doc://x.md', '{MARK.format(7)}',"
        f" '2026-03-03 10:00:00', 'code', 'opened', '2026-03-03 10:00:00')"
    )
    assert await document_marks.repo_open_count("acme", ["docs"], "r1", ch=ch) == 1
    events = await document_marks.daily_events(
        "acme", ["docs"], "r1", first=date(2026, 3, 1), last=date(2026, 3, 3), ch=ch
    )
    assert events == {date(2026, 3, 2): (1, 0), date(2026, 3, 3): (0, 1)}
    # The namespaces the trend reads: those with an event of the repository in the days.
    pages = [
        await document_marks.event_namespaces_page(
            "acme", "r1", first=date(2026, 3, 1), last=last, after=after, ch=ch
        )
        for last, after in ((date(2026, 3, 3), ""), (date(2026, 3, 3), "docs"), (T0.date(), ""))
    ]
    assert pages == [["docs", "other"], ["other"], []]
    # No namespace, no read.
    assert await document_marks.repo_open_count("acme", [], "r1", ch=None) == 0
    assert (
        await document_marks.daily_events("acme", [], "r1", first=T0.date(), last=T0.date()) == {}
    )


async def test_repos_of_namespaces_and_anchor_totals(ch: KeptCH) -> None:
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        " superseded_at) VALUES ('acme', 'docs', 'doc://a.md', 'a', 1, NULL),"
        " ('acme', 'docs', 'doc://b.md', 'b', 1, NULL),"
        " ('acme', 'docs', 'doc://c.md', 'c', 2, toDateTime('2026-03-01 09:00:00')),"
        " ('acme', 'other', 'doc://c.md', 'c', 1, NULL)"
    )
    # c.md's record in docs outlives its deleted document: its repository is not named.
    await ch.execute(
        "INSERT INTO loom.document_parses (org, namespace, source_uri, repo_ids, version)"
        " VALUES ('acme', 'docs', 'doc://a.md', ['r1', 'r2'], 1),"
        " ('acme', 'docs', 'doc://b.md', ['r1'], 1), ('acme', 'docs', 'doc://c.md', ['r0'], 1),"
        " ('acme', 'other', 'doc://c.md', ['r3'], 1)"
    )
    assert await document_parses.repos_of_namespaces("acme", ["docs"], ch=ch) == ["r1", "r2"]
    # a cut list keeps the first by id, the same at every read
    assert await document_parses.repos_of_namespaces("acme", ["docs"], limit=1, ch=ch) == ["r1"]
    await ch.execute(
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, channel, state, tracks, version) VALUES"
        " ('acme', 'widgets', 'a.py', 'f', 'docs', 'doc://a.md', 'k1', 'inline', 'fresh', 1, 1),"
        " ('acme', 'widgets', 'b.py', 'g', 'docs', 'doc://a.md', 'k2', 'inline', 'changed', 1, 1),"
        " ('acme', '', '', '*', 'docs', 'doc://b.md', 'k3', 'automatic', 'unresolved', 0, 1),"
        " ('acme', 'secret', 'c.py', 'h', 'docs', 'doc://b.md', 'k4', 'inline', 'fresh', 1, 1)"
    )
    # Only a live document's anchors count: c.md's document is deleted.
    await ch.execute(
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, channel, state, tracks, version) VALUES"
        " ('acme', 'widgets', 'd.py', 'i', 'docs', 'doc://c.md', 'k5', 'inline', 'fresh', 1, 1)"
    )
    rows = await document_anchors.totals("acme", "docs", ["widgets", ""], ch=ch)
    by = {(r["state"], r["channel"]): r for r in rows if not r["rolled"]}
    assert {k: (r["anchors"], r["tracking"]) for k, r in by.items()} == {
        ("fresh", "inline"): (1, 1),
        ("changed", "inline"): (1, 1),
        ("unresolved", "automatic"): (1, 0),
    }
    (rolled,) = [r for r in rows if r["rolled"]]
    assert (rolled["anchors"], rolled["documents"]) == (3, 2)


SHADOW = naming.shadow_of("docs")
# A removal entry the reader's scope leaves out.
LAPSED = "docs#1:user:kim:shared"


async def _episode(
    ch: KeptCH,
    n: int,
    *,
    namespace: str = SHADOW,
    uri: str = "doc://a.md",
    label: int = 0,
    removed: tuple[str, ...] = (),
    opened: timedelta = timedelta(0),
    version: int = 1,
    withheld: int = 0,
    open: bool = False,
) -> None:
    """One version of a closed episode of `uri` (`open`: an open one, at section `s<n>`)
    that carries the label `label` with the removals `removed`, withheld from every reader
    when `withheld`."""
    at = T0 + opened
    closed = "NULL, ''" if open else f"toDateTime64('{at}', 3), 'document_deleted'"
    await ch.execute(
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, open, worst_state, opened_at, changed_at, closed_at, closed_how, version,"
        " label_set_id, reach_removed, withheld) VALUES"
        f" ('acme', '{namespace}', '{uri}', 's{n}', 'code', '{MARK.format(n)}', {int(open)},"
        f" 'changed', toDateTime64('{at}', 3), toDateTime64('{at}', 3), {closed}, {version},"
        f" {label}, {list(removed)}, {withheld})"
    )


async def test_a_history_reads_each_episode_under_the_label_of_the_head_it_was_written_under(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One shadow address held in turn by documents of label sets 7, which the reader reads,
    and 9, which it does not: the reader's history of the address serves the episodes whose
    newest version carries set 7, no removal its scope leaves out and is not withheld,
    newest first, and its limit counts those alone. The target's episodes at the address
    are read under the target's name alone. Fails when an episode of set 9, of no set (an
    older build's), of a removal the reader does not hold, withheld or of the other name is
    read, or when the label is judged on an older version than the newest."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: (LAPSED,) for t in targets or ()}
        return LabelScope(targets=targets, unheld=unheld, shadows={SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    await _episode(ch, 1, label=7, opened=timedelta(hours=1))
    await _episode(ch, 2, label=9, opened=timedelta(hours=2))
    # Written under set 7, then rewritten under a head of set 9: the newest version decides.
    await _episode(ch, 3, label=7, opened=timedelta(hours=3))
    await _episode(ch, 3, label=9, opened=timedelta(hours=3), version=2)
    await _episode(ch, 4, label=9, opened=timedelta(hours=4))
    await _episode(ch, 4, label=7, opened=timedelta(hours=4), version=2)
    await _episode(ch, 5, opened=timedelta(hours=5))
    await _episode(ch, 6, label=7, removed=(LAPSED,), opened=timedelta(hours=6))
    await _episode(ch, 7, label=9, opened=timedelta(hours=7))
    await _episode(ch, 8, namespace="docs", opened=timedelta(hours=8))
    # Set 7, withheld from every reader by its newest version.
    await _episode(ch, 9, label=7, opened=timedelta(hours=9))
    await _episode(ch, 9, label=7, opened=timedelta(hours=9), version=2, withheld=1)

    async def history(namespace: str, limit: int) -> list[str]:
        reads = await document_marks.history_reads(
            "acme", namespace, "doc://a.md", limit=limit, ch=ch
        )
        return [r.mark.mark_id for r in reads]

    assert await history(SHADOW, 10) == [MARK.format(4), MARK.format(1)]
    assert await history(SHADOW, 1) == [MARK.format(4)]
    assert await history("docs", 10) == [MARK.format(8)]


async def test_a_shadow_keys_open_mark_is_served_when_its_episode_is_on_a_page_and_in_a_history(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of set 7 at a shadow address whose open marks are each the open row of an
    episode: mark 1's episode carries set 7, served; mark 2's was carried while another
    text's parse was in force, so its newest version is withheld; mark 3 was raised from a
    parse of another text, of the version of set 7 that parse was taken from, withheld;
    mark 4's episode has no stored version (an erasure took them); mark 5's carries set 9,
    which the reader does not read. A page (`open_reads`) and a history (`with_history`
    over `history_reads`) serve mark 1 alone, and the target's open mark at the address,
    whose episodes carry no label, is served as before. Fails when an open row is served
    whose episode the reader's condition does not admit on its newest version, which words
    another document's section and parts to the readers of the head."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    for n in range(1, 6):
        await _mark(ch, n, "doc://a.md", namespace=SHADOW, section=f"s{n}")
    await _mark(ch, 6, "doc://a.md", section="s6")
    await _episode(ch, 1, label=7, open=True)
    await _episode(ch, 2, label=7, open=True)
    await _episode(ch, 2, label=7, open=True, version=2, withheld=1)
    await _episode(ch, 3, label=7, open=True, withheld=1)
    await _episode(ch, 5, label=9, open=True)
    docs = [(SHADOW, "doc://a.md"), ("docs", "doc://a.md")]
    page = await document_marks.open_reads("acme", docs, ch=ch)
    assert {k: [r.mark.mark_id for r in rs] for k, rs in page.items()} == {
        (SHADOW, "doc://a.md"): [MARK.format(1)],
        ("docs", "doc://a.md"): [MARK.format(6)],
    }
    episodes = await document_marks.history_reads("acme", SHADOW, "doc://a.md", limit=10, ch=ch)
    history = marks_read.with_history(page[(SHADOW, "doc://a.md")], episodes)
    assert [(r.mark.mark_id, r.mark.open) for r in history] == [(MARK.format(1), True)]


async def test_a_stale_list_counts_a_shadows_open_mark_only_with_its_episode(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of set 7 at a shadow address whose documents are each of set 7 now: a.md
    holds mark 1, whose episode carries set 7, alarmed on day 3, and mark 2, alarmed on day
    1, whose episode was carried while another text's parse was in force and so is
    withheld; b.md holds mark 3, whose episode carries set 9; c.md holds mark 4, whose
    episode lost its stored versions. The target's d.md holds mark 5, alarmed on day 2, with
    no episode. The stale page keeps d.md, then a.md with `since` day 3 and one mark, and
    the page past d.md keeps a.md alone; the `stale` filter keeps the same two documents.
    Fails when the open row of a withheld, foreign or missing episode counts, so a listed
    document's presence, position, `since` or count depends on a mark the reader cannot
    read."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        f" label_set_id) VALUES ('acme', '{SHADOW}', 'doc://a.md', 'a', 1, 7),"
        f" ('acme', '{SHADOW}', 'doc://b.md', 'b', 1, 7),"
        f" ('acme', '{SHADOW}', 'doc://c.md', 'c', 1, 7), ('acme', 'docs', 'doc://d.md', 'd', 1, 0)"
    )
    await _mark(ch, 1, "doc://a.md", namespace=SHADOW, section="s1", alarm=timedelta(days=3))
    await _mark(ch, 2, "doc://a.md", namespace=SHADOW, section="s2", alarm=timedelta(days=1))
    await _mark(ch, 3, "doc://b.md", namespace=SHADOW, section="s3")
    await _mark(ch, 4, "doc://c.md", namespace=SHADOW, section="s4")
    await _mark(ch, 5, "doc://d.md", section="s5", alarm=timedelta(days=2))
    await _episode(ch, 1, label=7, open=True)
    await _episode(ch, 2, label=7, open=True)
    await _episode(ch, 2, label=7, open=True, version=2, withheld=1)
    await _episode(ch, 3, uri="doc://b.md", label=9, open=True)

    async def page(after: tuple[bool, datetime, str, str]) -> list[tuple[Any, ...]]:
        keys = await document_marks.stale_page(
            "acme", ["docs"], repo_id="", after=after, limit=10, ch=ch
        )
        return [(k.namespace, k.source_uri, k.since, k.marks) for k in keys]

    a = (SHADOW, "doc://a.md", T0 + timedelta(days=3), 1)
    d = ("docs", "doc://d.md", T0 + timedelta(days=2), 1)
    assert await page(document_marks.STALE_START) == [d, a]
    assert await page((False, d[2], d[0], d[1])) == [a]
    # A document filter reads the documents' label condition in place of the page's own
    # read of it; the episode term holds all the same.
    addresses = {(SHADOW, u) for u in ("doc://a.md", "doc://b.md", "doc://c.md")}
    term = documents_repo.addresses_term("listed", addresses | {d[:2]})
    keys = await document_marks.stale_page(
        "acme",
        ["docs"],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert [(k.namespace, k.source_uri, k.since, k.marks) for k in keys] == [d, a]
    stale = await list_living.Selection(stale=True).exclude("acme", ["docs"], lambda params: "")
    params: dict[str, Any] = {}
    rows = await ch.query_all(
        "SELECT namespace, source_uri FROM loom.documents FINAL"
        f" WHERE org = 'acme' AND {stale(params)} ORDER BY source_uri",
        params,
    )
    assert [(r["namespace"], r["source_uri"]) for r in rows] == [a[:2], d[:2]]


async def test_a_capped_shadows_open_marks_are_judged_by_their_episodes_label_sets(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow whose label sets the loader read short (`capped`) is judged in SQL: its
    term reads `loom.label_sets` in a subquery, here nested in the episodes' subquery.
    mark 1's episode carries a set every entry of which the reader holds, mark 2's one of
    an entry it does not. A page's open marks (`open_reads`) and the stale page keep mark
    1 alone. Fails when the nested label read does not run, or admits the other set."""
    held, other = ["docs#0"], ["fin#0"]
    read, unread = (label_scope.label_identity(e, 0) for e in (held, other))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        admit = label_scope.AdmitContext(frozenset(held))
        return LabelScope(targets=targets, capped=frozenset({SHADOW}), org=org, admit=admit)

    monkeypatch.setattr(label_scope, "_loader", load)
    ch.create(ddl("label_sets"))
    await ch.execute(
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces) VALUES"
        f" ('acme', '{SHADOW}', {read}, {held!r}), ('acme', '{SHADOW}', {unread}, {other!r})"
    )
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        f" label_set_id, input_namespaces) VALUES ('acme', '{SHADOW}', 'doc://a.md', 'a', 1,"
        f" {read}, {held!r})"
    )
    for n, label in ((1, read), (2, unread)):
        await _mark(ch, n, "doc://a.md", namespace=SHADOW, section=f"s{n}")
        await _episode(ch, n, label=label, open=True)
    page = await document_marks.open_reads("acme", [(SHADOW, "doc://a.md")], ch=ch)
    assert [r.mark.mark_id for r in page[(SHADOW, "doc://a.md")]] == [MARK.format(1)]
    keys = await document_marks.stale_page(
        "acme", ["docs"], repo_id="", after=document_marks.STALE_START, limit=10, ch=ch
    )
    assert [(k.source_uri, k.marks) for k in keys] == [("doc://a.md", 1)]


async def test_a_shadows_open_mark_whose_episode_carries_a_removal_the_reader_lacks_is_not_served(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of set 7 whose scope leaves out the removal entry LAPSED (a grant it held
    lapsed): at a shadow address of set 7, a.md holds mark 1, alarmed on day 2, whose
    episode carries no removal, mark 2, alarmed on day 1, whose episode carries LAPSED,
    and mark 3, alarmed on day 3, whose episode carries a removal the reader holds; b.md
    holds mark 4, whose episode carries LAPSED. A page's open marks (`open_reads`), the
    stale page and the `stale` filter (`served_open_rows`) serve marks 1 and 3 alone, so
    a.md is stale since day 2 with two marks and b.md is not stale, and a write's read of
    the open marks (`held_marks`) reads all four and names marks 2 and 4 unserved. Fails
    when the open-row term judges an episode's label set but not its removals."""
    kept_removal = "docs#2:user:ann:shared"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: (LAPSED,) for t in targets or ()}
        return LabelScope(targets=targets, unheld=unheld, shadows={SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        f" label_set_id) VALUES ('acme', '{SHADOW}', 'doc://a.md', 'a', 1, 7),"
        f" ('acme', '{SHADOW}', 'doc://b.md', 'b', 1, 7)"
    )
    episodes = (
        (1, "doc://a.md", 2, ()),
        (2, "doc://a.md", 1, (LAPSED,)),
        (3, "doc://a.md", 3, (kept_removal,)),
        (4, "doc://b.md", 1, (LAPSED,)),
    )
    for n, uri, day, removed in episodes:
        alarm = timedelta(days=day)
        await _mark(ch, n, uri, namespace=SHADOW, section=f"s{n}", alarm=alarm)
        await _episode(ch, n, uri=uri, label=7, removed=removed, open=True)
    docs = [(SHADOW, "doc://a.md"), (SHADOW, "doc://b.md")]
    page = await document_marks.open_reads("acme", docs, ch=ch)
    assert {k: sorted(r.mark.mark_id for r in rs) for k, rs in page.items()} == {
        docs[0]: [MARK.format(1), MARK.format(3)]
    }
    keys = await document_marks.stale_page(
        "acme", ["docs"], repo_id="", after=document_marks.STALE_START, limit=10, ch=ch
    )
    assert [(k.source_uri, k.since, k.marks) for k in keys] == [
        ("doc://a.md", T0 + timedelta(days=2), 2)
    ]
    stale = await list_living.Selection(stale=True).exclude("acme", ["docs"], lambda params: "")
    params: dict[str, Any] = {}
    rows = await ch.query_all(
        "SELECT source_uri FROM loom.documents FINAL"
        f" WHERE org = 'acme' AND {stale(params)} ORDER BY source_uri",
        params,
    )
    assert [r["source_uri"] for r in rows] == ["doc://a.md"]
    scope = await label_scope.scope("acme", ["docs"])
    held = await document_marks.held_marks("acme", docs, scope, ch=ch)
    assert {k: sorted(m.mark_id for m in ms) for k, ms in held.marks.items()} == {
        docs[0]: [MARK.format(n) for n in (1, 2, 3)],
        docs[1]: [MARK.format(4)],
    }
    assert held.unserved == {(*docs[0], MARK.format(2)), (*docs[1], MARK.format(4))}


async def test_a_writes_read_of_its_open_marks_names_those_its_request_is_not_served(
    ch: KeptCH,
) -> None:
    """The open marks a write's plans read, at a shadow address whose marks are those of
    the page case (mark 1 served to set 7; mark 2 carried, withheld; mark 3 raised from
    another text's parse, withheld; mark 4 with no stored episode; mark 5 of set 9) and at
    the target, mark 6: under the request's scope of set 7 the read (`held_marks`) holds
    all six, and names marks 2 to 5 as not served, in the one statement that reads them;
    with no scope (`open_of_documents`, a worker's wave) it reads the rows alone. Fails when
    the write's reply is judged by anything but the condition a page's read applies, or the
    plans lose a mark the reply may not name."""
    for n in range(1, 6):
        await _mark(ch, n, "doc://a.md", namespace=SHADOW, section=f"s{n}")
    await _mark(ch, 6, "doc://a.md", section="s6")
    await _episode(ch, 1, label=7, open=True)
    await _episode(ch, 2, label=7, open=True)
    await _episode(ch, 2, label=7, open=True, version=2, withheld=1)
    await _episode(ch, 3, label=7, open=True, withheld=1)
    await _episode(ch, 5, label=9, open=True)
    docs = [(SHADOW, "doc://a.md"), ("docs", "doc://a.md")]
    scope = LabelScope(targets=("docs",), shadows={SHADOW: (7,)})
    held = await document_marks.held_marks("acme", docs, scope, ch=ch)
    assert {k: sorted(m.mark_id for m in ms) for k, ms in held.marks.items()} == {
        docs[0]: [MARK.format(n) for n in range(1, 6)],
        docs[1]: [MARK.format(6)],
    }
    assert held.unserved == {(*docs[0], MARK.format(n)) for n in range(2, 6)}
    plain = await document_marks.open_rows_of_documents("acme", docs, ch=ch)
    assert len(plain) == 6 and not any("served" in r for r in plain)
    assert await document_marks.open_of_documents("acme", docs, ch=ch) == held.marks


def _open_mark(section: str, at: datetime) -> marks.Mark:
    """An open code mark of `doc://a.md` in the shadow, one part, raised at `at`."""
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c1",
        author="ada",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace="acme-billing",
        row_version=5,
    )
    opener = marks.opened_by(change)
    out = marks.raise_parts(
        None,
        [change],
        namespace=SHADOW,
        source_uri="doc://a.md",
        cause="code",
        section_key=section,
        section_path=("Guide", section),
        section_sha256="h1",
        at=at,
        mark_id=marks.episode_id("acme", SHADOW, "doc://a.md", section, "code", opener),
    )
    assert out is not None
    return out


def _parse(version: int) -> dict[str, Any]:
    """The parse record of `doc://a.md` in the shadow taken from its text of `version`."""
    at = {"org": "acme", "namespace": SHADOW, "source_uri": "doc://a.md", "tombstoned_at": None}
    return {**at, "doc_version": version, "content_sha256": f"text-{version}", "version": version}


async def test_a_wave_that_closes_another_documents_open_mark_leaves_its_episode_unread(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document of set 9 opens a mark at a shadow address; a writer who reads both sets
    then stores a document of set 7 over it, and that document's wave closes the first
    one's open mark and opens one of its own. The closed episode keeps set 9, withheld:
    neither a reader of set 7 nor one of set 9 reads it, while the reader of set 7 reads the
    new document's episode. A document of set 5 is stored last, and a pass opens an episode
    before its parse lands, from the stored parse of the set 7 document's text: that
    episode carries set 7, the label of the version its parse was taken from, read from
    that version's row, and is withheld too. Each write's wave writes its parse. Fails when
    the closed episode or the pass's is served the head's readers, which would serve
    another document's history to them for good, or loses the label of the version it
    describes."""
    head = {"label_set_id": 9, "reach_removed": [], "version": 1, "content_sha256": "text-1"}
    reader: list[int] = []

    async def mark_label_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        return {u: {"source_uri": u, **head} for u in uris}

    async def no_options(writes: Any) -> dict[str, Any]:
        return {}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: tuple(reader)})

    for module in (document_marks, document_parses, documents_repo):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    monkeypatch.setattr(documents_repo, "mark_label_heads", mark_label_heads)
    monkeypatch.setattr(mark_writes, "_wave_body_marks", no_options)
    monkeypatch.setattr(label_scope, "_loader", load)
    ch.create(ddl_less_vector_codec("chunks"))
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        " label_set_id) VALUES"
        # A month apart: no merge or insert keeps one version over another.
        f" ('acme', '{SHADOW}', 'doc://a.md', 'x', 1, '2026-01-05 00:00:00', 9),"
        f" ('acme', '{SHADOW}', 'doc://a.md', 'y', 2, '2026-02-05 00:00:00', 7),"
        f" ('acme', '{SHADOW}', 'doc://a.md', 'z', 3, '2026-03-05 00:00:00', 5)"
    )
    hidden = _open_mark("s1", T0)
    first = WavePlan(parses=[_parse(1)])  # type: ignore[list-item]
    first.marks.add("acme", IDENTITY, before=None, after=hidden, actor="human:hal")
    await mark_writes.write_wave(first, at=T0)

    head.update(label_set_id=7, version=2, content_sha256="text-2")
    later = T0 + timedelta(hours=1)
    close = marks.Close(how="text_changed", by="human:ada", by_kind="human", channel="", at=later)
    closed = marks.close_parts(hidden, {"k1"}, close)
    assert closed is not None
    own = _open_mark("s2", later)
    second = WavePlan(parses=[_parse(2)])  # type: ignore[list-item]
    second.marks.add("acme", IDENTITY, before=hidden, after=closed, actor="human:ada")
    second.marks.add("acme", IDENTITY, before=None, after=own, actor="human:ada")
    await mark_writes.write_wave(second, at=later)

    head.update(label_set_id=5, version=3, content_sha256="text-3")
    raised = _open_mark("s3", later + timedelta(hours=1))
    third = WavePlan()
    third.marks.add("acme", IDENTITY, before=None, after=raised, actor="worker")
    await mark_writes.write_wave(third, at=later + timedelta(hours=1))

    async def history(*sets: int) -> list[str]:
        reader[:] = sets
        reads = await document_marks.history_reads("acme", SHADOW, "doc://a.md", limit=10)
        return [r.mark.mark_id for r in reads]

    assert await history(7) == [own.mark_id]
    assert await history(9) == []
    assert await history(5) == []

    async def page(*sets: int) -> list[str]:
        reader[:] = sets
        reads = await document_marks.open_reads("acme", [(SHADOW, "doc://a.md")])
        return [r.mark.mark_id for r in reads.get((SHADOW, "doc://a.md"), [])]

    # The head's readers are served neither the pass's open mark nor the open mark the set 7
    # document left; that document's readers are served its own.
    assert await page(5) == []
    assert await page(9) == []
    assert await page(7) == [own.mark_id]
    keys = [("acme", SHADOW, "doc://a.md", "code", m.mark_id) for m in (hidden, own, raised)]
    stored = await document_marks.episode_labels(keys)
    assert stored == dict(
        zip(
            keys,
            [
                document_marks.EpisodeLabel((9, ()), withheld=True),
                document_marks.EpisodeLabel((7, ()), withheld=False),
                document_marks.EpisodeLabel((7, ()), withheld=True),
            ],
            strict=True,
        )
    )


async def test_a_versions_label_is_read_from_its_row_or_else_from_its_chunks(
    tmp_path: Path,
) -> None:
    """The label of each named version of a shadow document: from its row of
    `loom.documents` while one is stored, which a relabel's chunks do not override; once a
    merge took the row, from the chunks written with it. A version with neither is absent.
    Fails when a merged-away version reads no label, so the episode a pass raises from its
    parse carries none, or when a chunk's label wins over the version's own row."""
    local = KeptCH(tmp_path, ddl("documents"), ddl_less_vector_codec("chunks"))
    await local.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        f" label_set_id) VALUES ('acme', '{SHADOW}', 'doc://a.md', 'x', 2, '{T0}', 7)"
    )
    await local.execute(
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx,"
        " doc_version, label_set_id, reach_removed) VALUES"
        f" ('acme', '{SHADOW}', 'm', 'doc://a.md', 0, 1, 9, ['{LAPSED}']),"
        f" ('acme', '{SHADOW}', 'm', 'doc://a.md', 1, 1, 9, ['{LAPSED}']),"
        f" ('acme', '{SHADOW}', 'm', 'doc://a.md', 0, 2, 4, [])"
    )
    keys = [(SHADOW, "doc://a.md", v) for v in (1, 2, 3)]
    assert await documents_repo.labels_of_versions("acme", keys, ch=local) == {
        (SHADOW, "doc://a.md", 1): (9, (LAPSED,)),
        (SHADOW, "doc://a.md", 2): (7, ()),
    }

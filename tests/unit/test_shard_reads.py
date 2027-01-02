"""A content namespace's reads by address on its shards
(server/knowledge/{domain,store,app}/shard_reads.py, server/knowledge/store/shard_heads.py).
On clickhouse-local: get's one statement decides access from the newest head whatever
version it serves, finds the version live at a time after merges, and passes over a
withdrawn version; list's window passes heads in key order under the withholding terms;
grep's narrowing finds the documents whose readable postings hold a branch's terms, its
sizes statement sizes documents by posting key or a window, each by its whole text, and
its text statement reads the kept ones; the head functions answer their Postgres twins'
shapes. On fakes: statement counts, the merge of shards' windows, pages cut by their text,
a moved namespace's retry, a restoring one's coverage, a cursor whose namespace is left out,
statements past their time, hidden reads counted, and `include_hidden` refused before any
read. tests/integration/test_shard_reads_pg.py runs the reads on ClickHouse and
Postgres."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import astuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from server.core import ch, content_directory, naming, past_time
from server.core.content_directory import Entry, Resolution, ShardRange
from server.core.content_placement import Placed
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NamespaceRestoring,
)
from server.core.label_scope import LabelScope
from server.core.tag_sql import list_tag_filter
from server.knowledge.app import access_scope, document_rules
from server.knowledge.app import content_search as search_app
from server.knowledge.app import shard_reads as app
from server.knowledge.app.copy_freshness import StampsUnread
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import hidden_text
from server.knowledge.domain import segments as sg
from server.knowledge.domain import shard_reads as domain
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    AccessScope,
    BitmapRow,
    HeadTerms,
    MirroredCopy,
    copy_list,
    stored_form,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.content_seal import doc_address, new_document_key
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.hidden_text import HiddenSpan
from server.knowledge.domain.segments import Segment, passage_id
from server.knowledge.domain.shard_reads import Window
from server.knowledge.store import documents, shard_heads, shard_parses
from server.knowledge.store import shard_reads as store
from server.knowledge.store.content_search import HeadCheck
from server.knowledge.store.document_parses import PageParses
from server.knowledge.store.pg_documents import Head
from server.knowledge.store.shard_reads import ListFilter, Pick, ShardRows
from server.observability import metrics
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.embedder_tokens import window_spec
from tests.unit.test_content_search import (
    G_ANA,
    G_BOB,
    SearchShard,
    _head,
    _segment,
    needs_ch,
)
from tests.unit.test_vector_leg import _QUERY_LOG, ANA, BOB, NS, ORG, _bitmaps, _doc


@pytest.fixture(name="shard")
def shard_fixture(tmp_path: Path) -> SearchShard:
    return SearchShard(tmp_path)


PLACED = {"org_id": ORG, "ns_id": NS, "generation": 1, "state": "active", "cell": 0}
MEMBER = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme", "namespace": "docs"}


def _placed(answer: ShardRows) -> dict[int, tuple[int, str]]:
    return {ns: (p.generation, p.state) for ns, p in answer.placed.items()}


def _scope(*principals: bytes, terms: HeadTerms | None = None) -> AccessScope:
    return AccessScope(frozenset(principals), {NS: terms or HeadTerms()}, frozenset({NS}))


def _members(shard: SearchShard) -> None:
    shard.insert("placement", [PLACED])
    shard.insert(
        "access_members",
        [
            {**MEMBER, "access_group": G_ANA, "principal": ANA},
            {**MEMBER, "access_group": G_BOB, "principal": BOB},
        ],
    )


def _version(doc: int, cv: int, **columns: Any) -> dict[str, Any]:
    """A head row of `doc` at content version `cv`."""
    return {"revision": 0, **_head(doc, **columns), "content_version": cv}


def _seg(doc: int, version: int, chunk: int, *, count: int = 1) -> dict[str, Any]:
    return {
        **_segment(doc, chunk, chunk * 10, chunk * 10 + 10, count=count),
        "content_version": version,
    }


def _number(row: dict[str, Any]) -> int:
    return int.from_bytes(bytes.fromhex(str(row["doc_key_hex"])), "big")


async def _got(
    shard: SearchShard,
    doc: int,
    who: bytes,
    pick: Pick | None = None,
    terms: HeadTerms | None = None,
) -> list[dict[str, Any]]:
    """The rows of `doc`'s get statement for a caller of `who`."""
    scope = _scope(who, terms=terms)
    sql, params = store.get_sql(ORG, NS, _doc(doc), scope, HeadCheck(), pick or Pick())
    assert sql.startswith(store.GET)
    client: Any = shard
    answer = await store.run(client, sql, params, store.keyed("q1"))
    assert _placed(answer) == {NS: (1, "active")}
    return answer.rows


# -- knowledge.get ------------------------------------------------------------------------


@needs_ch
async def test_get_decides_by_the_newest_head_and_reads_the_served_versions_segments(
    shard: SearchShard,
) -> None:
    _members(shard)
    shard.insert(
        "heads",
        [
            # Doc 1: version 11 (revision 1) superseded, then version 12 (revision 2) live
            # under bob's group alone, showing passage 7.
            _version(1, 11, revision=1, state="superseded"),
            _version(1, 12, revision=2, group=G_BOB, hidden_visible=[7]),
            # Doc 2: live, then erased by a later head row of the same version.
            _version(2, 21),
            _version(2, 21, version=2, state="erased"),
            # Doc 3: deleted.
            _version(3, 31, state="deleted"),
            # Doc 4: live, tagged as a withheld source's.
            _version(4, 41, tags=["secret"]),
            # Doc 5: version 51 superseded by 52, which its writer took back.
            _version(5, 51, revision=1, state="superseded"),
            _version(5, 52, revision=2, version=2, state="taken_back"),
        ],
    )
    shard.insert(
        "segments",
        [
            _seg(1, 11, 0, count=2),
            _seg(1, 11, 1, count=2),
            _seg(1, 12, 0),
            _seg(2, 21, 0),
            _seg(3, 31, 0),
            _seg(4, 41, 0),
            _seg(5, 51, 0),
        ],
    )

    rows = await _got(shard, 1, BOB)
    assert [(r["content_version"], r["chunk"]) for r in rows] == [(12, 0)]
    assert rows[0]["visible"] == [7] and rows[0]["state"] == "live"
    assert rows[0]["doc_key_hex"] == _doc(1).hex().upper()
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "query_id": "q1"}
    # Ana is not in the newest head's group: neither the current version nor an earlier
    # revision is served to her, though the earlier version's own head was hers.
    assert await _got(shard, 1, ANA) == []
    assert await _got(shard, 1, ANA, Pick(revision=1)) == []
    # Bob reads revision 1 from its own head, with the newest head's shown passages and the
    # newest head's group, which a mirrored copy's check reads.
    rows = await _got(shard, 1, BOB, Pick(revision=1))
    assert sorted(r["chunk"] for r in rows) == [0, 1]
    assert {
        (r["content_version"], r["revision"], tuple(r["visible"]), r["access_group"]) for r in rows
    } == {(11, 1, (7,), G_ANA.decode())}
    assert {r["newest_group"] for r in rows} == {G_BOB.decode()}
    # An erased document is served by no read.
    assert await _got(shard, 2, ANA) == [] and await _got(shard, 2, ANA, Pick(deleted=True)) == []
    # A deleted one only to a read that keeps deleted documents.
    assert await _got(shard, 3, ANA) == []
    assert [r["state"] for r in await _got(shard, 3, ANA, Pick(deleted=True))] == ["deleted"]
    # A withheld tag leaves the head out.
    assert len(await _got(shard, 4, ANA)) == 1
    assert await _got(shard, 4, ANA, terms=HeadTerms(tags=frozenset({"secret"}))) == []
    # A taken-back document has no head: its superseded version is not served either.
    assert await _got(shard, 5, ANA) == [] and await _got(shard, 5, ANA, Pick(revision=1)) == []


def _ns(at: datetime) -> int:
    return round(at.timestamp() * 1_000_000) * 1000


@needs_ch
async def test_the_version_live_at_a_time_is_found_after_merges(shard: SearchShard) -> None:
    """A version's head rows are merged down to its newest: the time it went live is its
    content version, the writer's clock, and a deletion is its newest row's time."""
    _members(shard)
    jan, feb, mar = (datetime(2026, m, 1, tzinfo=UTC) for m in (1, 2, 3))
    stamp = _ns(jan) + 123_456_789
    shard.insert(
        "heads",
        [
            # Doc 1: version written Jan 1, superseded Feb 1 by a version written then.
            _version(1, _ns(jan), revision=1, ins_time=jan),
            _version(1, _ns(jan), revision=1, version=2, state="superseded", ins_time=feb),
            _version(1, _ns(feb), revision=2, version=2, ins_time=feb),
            # Doc 2: written Jan 1, deleted Mar 1.
            _version(2, _ns(jan), ins_time=jan),
            _version(2, _ns(jan), version=2, state="deleted", ins_time=mar),
            # Doc 3: written inside a microsecond, as a writer's clock stamps a version.
            _version(3, stamp, ins_time=jan),
        ],
    )
    shard.insert(
        "segments",
        [_seg(1, _ns(jan), 0), _seg(1, _ns(feb), 0), _seg(2, _ns(jan), 0), _seg(3, stamp, 0)],
    )

    async def live(doc: int, at: datetime) -> list[int]:
        rows = await _got(shard, doc, ANA, Pick(known_as_of=at))
        return [int(r["content_version"]) for r in rows]

    async def answers() -> list[list[int]]:
        return [
            await live(1, jan - timedelta(days=1)),
            await live(1, jan + timedelta(days=14)),
            await live(1, feb + timedelta(days=14)),
            await live(2, feb),
            await live(2, mar + timedelta(days=14)),
            # Read at its stamp's time, as main answers a stamp, the version is live; a
            # microsecond before, it was not written yet.
            await live(3, past_time.bound_time(stamp)),
            await live(3, past_time.bound_time(stamp) - timedelta(microseconds=1)),
        ]

    expected = [[], [_ns(jan)], [_ns(feb)], [_ns(jan)], [], [stamp], []]
    assert await answers() == expected
    shard.run("OPTIMIZE TABLE heads FINAL")
    assert await answers() == expected


def test_a_time_bounds_versions_by_the_last_nanosecond_of_its_microsecond_naive_as_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A naive time is UTC whatever the process's zone, as main's reads take one."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        at = datetime(2026, 1, 1, 0, 0, 0, 123456)
        _, params = store.get_sql(ORG, NS, _doc(1), _scope(ANA), HeadCheck(), Pick(known_as_of=at))
        assert params["g_at_ns"] == _ns(at.replace(tzinfo=UTC)) + 999
        assert params["g_at"] == at.replace(tzinfo=UTC)
    finally:
        monkeypatch.undo()
        time.tzset()


@needs_ch
async def test_a_withdrawn_newer_version_leaves_the_acknowledged_head_in_place(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch that did not land is closed by a `withdrawn` head at its newer version: get,
    list, grep and the head functions read the acknowledged version, as the writer does."""
    _members(shard)
    uri = "doc://1"
    key = doc_address(uri)
    shard.insert(
        "heads",
        [
            {**_version(1, 11, source_uri=uri), "doc_key": key},
            {**_version(1, 12, source_uri=uri, version=2, state="withdrawn"), "doc_key": key},
        ],
    )
    shard.insert("segments", [{**_seg(1, 11, 0), "doc_key": key}])
    client: Any = shard
    scope = _scope(ANA)

    sql, params = store.get_sql(ORG, NS, key, scope, HeadCheck(), Pick())
    got = (await store.run(client, sql, params, store.keyed())).rows
    assert [(r["content_version"], r["state"]) for r in got] == [(11, "live")]
    sql, params = store.list_sql(
        ORG, [NS], scope, HeadCheck(), ListFilter(), after=None, limit=10, window=10
    )
    listed = (await store.run(client, sql, params, store.keyed())).rows
    assert [(r["content_version"], r["passed"]) for r in listed] == [(11, 1)]
    sql, params = store.grep_sizes_sql(ORG, [NS], scope, HeadCheck(), window=10)
    sized = (await store.run(client, sql, params, store.keyed())).rows
    assert [(r["passed"], r["size"]) for r in sized] == [(1, 10)]
    sql, params = store.grep_sql(ORG, [NS], scope, HeadCheck(), [(NS, key)])
    grepped = (await store.run(client, sql, params, store.keyed())).rows
    assert [(r["content_version"], r["chunk"]) for r in grepped] == [(11, 0)]

    monkeypatch.setattr(content_directory, "resolve", _resolver([_entry("docs", NS, 1)]))
    monkeypatch.setattr(content_directory, "search_client", _client_of(shard))
    found = await shard_heads.heads("acme", "docs", [uri])
    assert (found[uri].row["version"], found[uri].row["deleted"]) == (11, 0)


@needs_ch
async def test_a_namespace_with_no_row_answers_its_placement_alone(shard: SearchShard) -> None:
    shard.insert("placement", [{**PLACED, "state": "restoring"}])
    sql, params = store.get_sql(ORG, NS, _doc(1), _scope(ANA), HeadCheck(), Pick())
    answer = await store.run(shard, sql, params, store.keyed())  # type: ignore[arg-type]
    assert _placed(answer) == {NS: (1, "restoring")} and answer.rows == []
    assert answer.placed[NS] == Placed(ORG, NS, 1, "restoring", 0, "", "")


# -- knowledge.list -----------------------------------------------------------------------


@needs_ch
async def test_list_passes_a_window_of_heads_in_key_order_under_the_withholding_terms(
    shard: SearchShard,
) -> None:
    _members(shard)
    shard.insert(
        "heads",
        [
            _head(1, source_uri="docs/a"),
            _head(2, group=G_BOB, source_uri="docs/b"),
            _head(3, source_uri="notes/c", tags=["secret"]),
            _head(4, source_uri="docs/d", state="deleted"),
            _head(5, source_uri="docs/e"),
            _head(6, source_uri="docs/f"),
        ],
    )
    client: Any = shard

    async def listed(
        keep: ListFilter | None = None,
        *,
        after: int | None = None,
        limit: int = 10,
        window: int = 10,
        terms: HeadTerms | None = None,
    ) -> tuple[list[int], int, int]:
        sql, params = store.list_sql(
            ORG,
            [NS],
            _scope(ANA, terms=terms),
            HeadCheck(),
            keep or ListFilter(),
            after=(NS, _doc(after)) if after is not None else None,
            limit=limit,
            window=window,
        )
        assert sql.startswith(store.LIST)
        answer = await store.run(client, sql, params, store.keyed("q2", in_order=True))
        [last] = [r for r in answer.rows if r["last"]]
        passed = [_number(r) for r in answer.rows if r["passed"] and r["rank"] <= limit]
        return passed, _number(last), int(last["scanned"])

    assert await listed() == ([1, 3, 5, 6], 6, 6)
    assert shard.sent[-1][1] == {
        **ch.SHARD_KEYED_READ,
        "optimize_aggregation_in_order": 1,
        "query_id": "q2",
    }
    # Deleted documents, a prefix, a tag and the withholding terms.
    assert (await listed(ListFilter(deleted=True)))[0] == [1, 3, 4, 5, 6]
    assert (await listed(ListFilter(prefixes=("docs/",))))[0] == [1, 5, 6]
    assert (await listed(ListFilter(tags=list_tag_filter(["secret"], every=False))))[0] == [3]
    assert (await listed(terms=HeadTerms(tags=frozenset({"secret"}))))[0] == [1, 5, 6]
    # A window of three past doc 1 reads docs 2 to 4 and passes doc 3 alone; a limit of one
    # keeps the first passing head and the window's last.
    assert await listed(after=1, window=3) == ([3], 4, 3)
    assert await listed(limit=1) == ([1], 6, 6)


@needs_ch
async def test_a_list_keeps_the_documents_a_shard_owns_of_a_spread_namespace(
    shard: SearchShard,
) -> None:
    """Between a split's flip and its drop the source shard still holds the moved buckets'
    rows: a list of it keeps the documents whose keys it owns, and its window counts no
    other."""
    _members(shard)

    def key(n: int) -> bytes:
        return n.to_bytes(8, "big") + bytes(8)

    shard.insert("heads", [{**_head(n), "doc_key": key(n)} for n in (1, 2, 3)])
    client: Any = shard

    async def listed(owned: dict[int, tuple[int, int]] | None) -> tuple[list[int], int]:
        sql, params = store.list_sql(
            ORG,
            [NS],
            _scope(ANA),
            HeadCheck(),
            ListFilter(),
            after=None,
            limit=10,
            window=10,
            owned=owned,
        )
        rows = (await store.run(client, sql, params, store.keyed())).rows
        found = [int(str(r["doc_key_hex"])[:16], 16) for r in rows if r["passed"]]
        return found, int(rows[-1]["scanned"])

    assert await listed(None) == ([1, 2, 3], 3)
    assert await listed({NS: (2, 3)}) == ([2, 3], 2)
    assert await listed({NS + 1: (2, 3)}) == ([1, 2, 3], 3)


@needs_ch
async def test_a_lists_window_stops_reading_heads_once_it_is_full_and_reads_them_once(
    shard: SearchShard, tmp_path: Path
) -> None:
    """The window's grouping and order are the heads' key, so it stops once the window is
    read rather than at the namespace's last head, and the statement reads the window once
    however often it refers to it."""
    _members(shard)
    heads = 64 * 256  # 64 granules
    shard.insert("heads", [_head(n) for n in range(1, heads + 1)])
    sql, params = store.list_sql(
        ORG, [NS], _scope(ANA), HeadCheck(), ListFilter(), after=None, limit=10, window=10
    )
    config = tmp_path / "query_log.xml"
    config.write_text(_QUERY_LOG)
    [row] = clickhouse_local.run(
        ["USE loom", f"{sql} FORMAT Null", "SYSTEM FLUSH LOGS"],
        "SELECT read_rows, ProfileEvents['ScalarSubqueriesCacheMiss'] AS scalars "
        "FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select'",
        params,
        path=shard.path,
        settings={**store.keyed(in_order=True), "max_block_size": 256, "log_queries": 1},
        config=config,
    )
    assert int(row["read_rows"]) < heads // 4, row
    assert int(row["scalars"]) == 1


@needs_ch
async def test_a_list_keeps_mains_filters_in_its_statement_with_each_versions_chunk_count(
    shard: SearchShard,
) -> None:
    """Tags in any case, any one or every one; none of `tags_none` as written; a date
    range on `dated_at`, both bounds kept; the heads a person protected or a protected
    prefix covers; and each version's chunk count, its first segment's, 0 with none."""
    _members(shard)

    def head(doc: int, uri: str, tags: list[str], month: int, by: str = "") -> dict[str, Any]:
        return _head(
            doc, source_uri=uri, tags=tags, dated_at=datetime(2026, month, 10), protected_by=by
        )

    shard.insert(
        "heads",
        [
            head(1, "docs/a", ["Alpha", "beta"], 1),
            head(2, "docs/b", ["alpha"], 2, by="ana"),
            head(3, "notes/c", ["beta"], 3),
            head(4, "notes/d", [], 4),
            {**head(5, "notes/e", [], 5), "state": "deleted"},
        ],
    )
    shard.insert(
        "segments",
        [_seg(1, 101, 0, count=3), _seg(1, 101, 1, count=3), _seg(2, 102, 0), _seg(5, 105, 0)],
    )
    client: Any = shard

    async def listed(keep: ListFilter) -> dict[int, int]:
        sql, params = store.list_sql(
            ORG, [NS], _scope(ANA), HeadCheck(), keep, after=None, limit=10, window=10
        )
        rows = (await store.run(client, sql, params, store.keyed())).rows
        return {_number(r): int(r["chunk_count"]) for r in rows if r["passed"]}

    assert await listed(ListFilter()) == {1: 3, 2: 1, 3: 0, 4: 0}
    # A deleted head counts no chunk, as main's delete supersedes them.
    assert await listed(ListFilter(deleted=True)) == {1: 3, 2: 1, 3: 0, 4: 0, 5: 0}
    # A blank prefix keeps no document out, as a blank tag does not.
    assert list(await listed(ListFilter(prefixes=("", "notes/")))) == [3, 4]
    assert list(await listed(ListFilter(tags=list_tag_filter(["ALPHA", ""], every=False)))) == [
        1,
        2,
    ]
    every = list_tag_filter(["alpha", "BETA"], every=True)
    assert list(await listed(ListFilter(tags=every))) == [1]
    assert list(await listed(ListFilter(tags_none=("beta",)))) == [2, 4]
    assert list(await listed(ListFilter(tags_none=("Beta",)))) == [1, 2, 3, 4]
    dated = DateRange(datetime(2026, 2, 1), datetime(2026, 3, 10))
    assert list(await listed(ListFilter(dated=dated))) == [2, 3]
    assert list(await listed(ListFilter(dated=DateRange(until=datetime(2026, 1, 10))))) == [1]
    assert list(await listed(ListFilter(protected=("notes/c",)))) == [2, 3]
    assert list(await listed(ListFilter(protected=("",)))) == [1, 2, 3, 4]
    assert list(await listed(ListFilter(protected=()))) == [2]


@needs_ch
async def test_a_list_newest_first_pages_by_its_time_then_address_and_lists_recent_deletions(
    shard: SearchShard,
) -> None:
    """By the write time or the document's date, newest first, equal times by address
    descending, a page resuming past its last (time, address); and the deleted heads whose
    deletion landed since a time, newest deletion first, no mirrored copy, with their
    sealed rows."""
    _members(shard)
    jan = datetime(2026, 1, 1)

    def head(doc: int, uri: str, written: int, dated: int, **columns: Any) -> dict[str, Any]:
        return _head(
            doc,
            source_uri=uri,
            ingested_at=jan + timedelta(days=written),
            dated_at=jan + timedelta(days=dated),
            **{"tags": [], "enc": "", "deleted_at": datetime(1970, 1, 1), **columns},
        )

    def deleted(doc: int, uri: str, at: timedelta, **columns: Any) -> dict[str, Any]:
        gone = {"state": "deleted", "deleted_at": jan + at, "enc": f"sealed {doc}"}
        return head(doc, uri, 2, 5, **gone, **columns)

    shard.insert(
        "heads",
        [
            head(1, "a", 1, 9),
            head(2, "b", 3, 2),
            head(3, "c", 3, 1),
            deleted(4, "d", timedelta(days=20, hours=1)),
            deleted(5, "e", timedelta(days=21), tags=["source-id:x"]),
            deleted(6, "f", timedelta(days=2)),
            deleted(7, "g", timedelta(days=20, minutes=1)),
        ],
    )
    shard.insert("segments", [_seg(2, 102, 0, count=2), _seg(4, 104, 0)])
    client: Any = shard

    async def window(
        order: str,
        keep: ListFilter | None = None,
        *,
        after: tuple[datetime, str] | None = None,
        limit: int = 10,
        size: int = 10,
        sealed: bool = False,
    ) -> tuple[list[dict[str, Any]], tuple[Any, str, int]]:
        sql, params = store.list_ordered_sql(
            ORG,
            [NS],
            _scope(ANA),
            HeadCheck(),
            keep or ListFilter(),
            order=order,
            after=after,
            limit=limit,
            window=size,
            sealed=sealed,
        )
        assert sql.startswith(store.LIST_ORDERED)
        rows = (await store.run(client, sql, params, store.keyed())).rows
        listed = [r for r in rows if r["listed"]]
        edge = rows[0]
        ordered = sorted(listed, key=lambda r: (r["listed_at"], r["source_uri"]), reverse=True)
        return ordered, (edge["edge_at"], str(edge["edge_uri"]), int(edge["scanned"]))

    async def listed(order: str, keep: ListFilter | None = None, **kw: Any) -> list[str]:
        return [str(r["source_uri"]) for r in (await window(order, keep, **kw))[0]]

    page, _ = await window("ingested", limit=2)
    assert [r["source_uri"] for r in page] == ["c", "b"] and int(page[1]["chunk_count"]) == 2
    assert await listed("ingested", after=(jan + timedelta(days=3), "b")) == ["a"]
    assert await listed("recent") == ["a", "b", "c"]
    everything, _ = await window("ingested", ListFilter(deleted=True))
    assert [r["source_uri"] for r in everything] == ["c", "b", "g", "f", "e", "d", "a"]
    # A deleted head counts no chunk.
    assert {r["source_uri"]: int(r["chunk_count"]) for r in everything}["d"] == 0
    # A window of three rows ends at its last row's place: the page past it reads on.
    page, edge = await window("ingested", ListFilter(deleted=True), size=3)
    assert ([r["source_uri"] for r in page], edge[1:]) == (["c", "b", "g"], ("g", 3))
    since = ListFilter(deleted_since=jan + timedelta(days=20))
    found, _ = await window("deleted", since, sealed=True)
    assert [(r["source_uri"], r["enc"], r["listed_at"]) for r in found] == [
        ("d", "sealed 4", "2026-01-21 01:00:00"),
        ("g", "sealed 7", "2026-01-21 00:01:00"),
    ]
    after = (jan + timedelta(days=20, hours=1), "d")
    assert await listed("deleted", since, after=after) == ["g"]
    # A later head change of a deleted version keeps when it was deleted.
    shard.insert("heads", [deleted(4, "d", timedelta(days=20, hours=1), head_version=2)])
    assert await listed("deleted", since) == ["d", "g"]


@needs_ch
async def test_a_list_newest_first_judges_a_document_in_the_window_of_its_newest_head(
    shard: SearchShard,
) -> None:
    """A document's older head row can sort before its newest one: it is listed at its
    newest head's place, in the window that reaches that place, and once."""
    _members(shard)
    jan = datetime(2026, 1, 1)

    def head(doc: int, dated: int, **columns: Any) -> dict[str, Any]:
        return _head(doc, source_uri=f"doc/{doc}", dated_at=jan + timedelta(days=dated), **columns)

    # Doc 1's metadata moved its date back from day 9 to day 1, in a batch of its own, so
    # both rows stay until a merge.
    shard.insert("heads", [head(1, 9), head(2, 5), head(3, 3)])
    shard.insert("heads", [head(1, 1, head_version=2)])
    client: Any = shard

    async def window(after: tuple[datetime, str] | None, size: int) -> tuple[list[str], Any]:
        sql, params = store.list_ordered_sql(
            ORG,
            [NS],
            _scope(ANA),
            HeadCheck(),
            ListFilter(),
            order="recent",
            after=after,
            limit=10,
            window=size,
        )
        rows = (await store.run(client, sql, params, store.keyed())).rows
        listed = sorted((r for r in rows if r["listed"]), key=lambda r: r["listed_at"])
        edge = (rows[0]["edge_at"], str(rows[0]["edge_uri"]))
        return [str(r["source_uri"]) for r in reversed(listed)], edge

    # The first window of two rows reads doc 1's old row and doc 2: doc 2 alone is listed.
    first, edge = await window(None, 2)
    assert (first, edge[1]) == (["doc/2"], "doc/2")
    rest, _ = await window((datetime.fromisoformat(str(edge[0])), edge[1]), 10)
    assert rest == ["doc/3", "doc/1"]
    assert (await window(None, 10))[0] == ["doc/2", "doc/3", "doc/1"]


# -- knowledge.grep -----------------------------------------------------------------------


@needs_ch
async def test_grep_narrows_to_readable_documents_holding_a_branchs_terms(
    shard: SearchShard,
) -> None:
    shard.insert("placement", [PLACED])
    _bitmaps(shard, [BitmapRow(ANA, NIL_SOURCE, (1,), 1)])
    alpha, beta, gamma = (postings.term_id(w) for w in ("alpha", "beta", "gamma"))

    def posting(term: int, doc: int, *, chunk: int = 0, group: int = 1) -> dict[str, Any]:
        row = postings.Posting(ORG, NS, term, 0, doc, 100 + doc, chunk, 1, 10, group, 0, 0)
        return row._asdict()

    shard.insert(
        "postings",
        [
            # Doc 1 holds both terms in two chunks, doc 2 alpha alone, doc 3 both under a
            # group ana cannot read, doc 4 gamma alone, doc 5 both.
            posting(alpha, 1),
            posting(beta, 1, chunk=1),
            posting(alpha, 2),
            posting(alpha, 3, group=2),
            posting(beta, 3, group=2),
            posting(gamma, 4),
            posting(alpha, 5),
            posting(beta, 5),
        ],
    )
    client: Any = shard

    async def found(
        branches: Sequence[frozenset[int]],
        *,
        start: tuple[int, int] | None = None,
        inclusive: bool = True,
        limit: int = 10,
        owned: dict[int, tuple[int, int]] | None = None,
    ) -> list[int]:
        sql, params = store.grep_terms_sql(
            ORG,
            [NS],
            _scope(ANA),
            branches,
            start=start,
            inclusive=inclusive,
            limit=limit,
            owned=owned,
        )
        assert sql.startswith(store.GREP_TERMS)
        answer = await store.run(client, sql, params, store.keyed(seconds=5))
        assert _placed(answer) == {NS: (1, "active")}
        return [int(r["doc_key8"]) for r in answer.rows]

    both = frozenset({alpha, beta})
    assert await found([both]) == [1, 5]
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "max_execution_time": 5}
    assert await found([both, frozenset({gamma})]) == [1, 4, 5]
    assert await found([both], start=(NS, 1), inclusive=False) == [5]
    assert await found([both], start=(NS, 5)) == [5]
    assert await found([both], start=(NS - 1, 9)) == [1, 5]
    assert await found([both], start=(NS + 1, 0)) == []
    assert await found([both, frozenset({gamma})], limit=2) == [1, 4]
    # Of a namespace spread over shards, the documents whose keys the shard owns.
    assert await found([both], owned={NS: (2, 9)}) == [5]


@needs_ch
async def test_grep_sizes_documents_by_posting_key_or_a_window_and_reads_the_kept_ones_text(
    shard: SearchShard,
) -> None:
    _members(shard)
    shard.insert(
        "heads",
        [_head(1), _head(2, group=G_BOB), _head(3), _head(3, version=2, state="deleted"), _head(4)],
    )
    shard.insert("segments", [_segment(1, 0, 0, 10), _segment(1, 1, 10, 20), _segment(4, 0, 0, 5)])
    client: Any = shard

    async def sized(**kw: Any) -> tuple[dict[int, int], int, int]:
        sql, params = store.grep_sizes_sql(ORG, [NS], _scope(ANA), HeadCheck(), **kw)
        assert sql.startswith(store.GREP_SIZES)
        answer = await store.run(client, sql, params, store.keyed(in_order=True))
        passed = {_number(r): int(r["size"]) for r in answer.rows if r["passed"]}
        [last] = {(_number(r), int(r["read"])) for r in answer.rows if r["last"]}
        return passed, *last

    # By posting key: doc 2 is bob's and doc 3 deleted, so docs 1 and 4 pass, each sized by
    # its last segment's end.
    keys = [(NS, postings.doc_key8(_doc(n))) for n in (1, 2, 3, 4)]
    assert await sized(docs=keys) == ({1: 20, 4: 5}, 4, 4)
    assert await sized(docs=keys, start=(NS, _doc(1)), inclusive=False) == ({4: 5}, 4, 3)
    # A window of two from doc 2 reads docs 2 and 3, and passes neither.
    assert await sized(start=(NS, _doc(2)), window=2) == ({}, 3, 2)
    assert await sized(start=(NS, _doc(3)), inclusive=False, window=2) == ({4: 5}, 4, 1)

    async def text(*docs: int) -> dict[int, list[int]]:
        asked = [(NS, _doc(n)) for n in docs]
        sql, params = store.grep_sql(ORG, [NS], _scope(ANA), HeadCheck(), asked)
        assert sql.startswith(store.GREP)
        answer = await store.run(client, sql, params, store.keyed())
        found: dict[int, list[int]] = {}
        for r in answer.rows:
            found.setdefault(_number(r), []).append(int(r["chunk"]))
        return {d: sorted(c) for d, c in found.items()}

    # The text statement reads the documents asked alone, their heads checked again.
    assert await text(1, 2, 3, 4) == {1: [0, 1], 4: [0]}
    assert await text(4) == {4: [0]}


@needs_ch
async def test_grep_sizes_a_document_by_its_whole_text_past_a_heading_tail(
    shard: SearchShard,
) -> None:
    """Heading lines no window holds sit in the last segment, past the last window's end:
    a document sealed as the writer seals it is sized by its whole text."""
    _members(shard)
    shard.insert("heads", [_head(1)])
    text = "".join(f"body line {i}\n" for i in range(20)) + "# Heading\n" * 500
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40, 0.82)))
    assert max(s.window_end for s in found) < len(text) // 10
    ids = {"org_id": ORG, "ns_id": NS, "doc_key": _doc(1), "content_version": 101}
    rows = sg.seal(found, new_document_key(), ORG, NS, _doc(1), 101)
    shard.insert("segments", [{**ids, "org": "acme", "namespace": "docs", **r} for r in rows])
    sql, params = store.grep_sizes_sql(ORG, [NS], _scope(ANA), HeadCheck(), window=10)
    client: Any = shard
    answer = await store.run(client, sql, params, store.keyed(in_order=True))
    assert [(r["passed"], int(r["size"])) for r in answer.rows] == [(1, len(text))]


# -- the domain ---------------------------------------------------------------------------


def _text(chunk: int, text: str, at: int, *, spans: Sequence[HiddenSpan] = ()) -> Segment:
    return Segment(chunk, 4, at, at + len(text), text, spans=tuple(spans))


def _span(text: str, passage: str, reason: str, place: str = "p") -> HiddenSpan:
    start = text.index(passage)
    sha = hidden_text.passage_sha256(passage)
    return HiddenSpan(sha, reason, place, start, start + len(passage))


def test_served_text_cuts_hidden_passages_by_their_spans_unless_shown_or_asked_for() -> None:
    text = "# Hidden heading\n\nBody one.\n\nA slide note.\n\nThe end.\n"
    hidden = _span(text, "# Hidden heading", "markup_comment", "heading")
    slide = _span(text, "A slide note.", "hidden_slide", "slide 2")
    # The heading line is in no chunk's window, so no chunk is marked: its span cuts it.
    found = [
        _text(0, text[:31], 0, spans=[hidden, slide]),
        _text(1, text[31:], 31),
    ]
    cut = domain.served(found, [], include_hidden=False)
    assert "Hidden heading" not in cut.text and cut.omitted == 1
    assert cut.text.startswith("Body one.")
    # The labelled slide stays, listed with its hash, label and place.
    [listed] = cut.passages
    assert (listed.passage_sha256, listed.reason, listed.place, listed.excluded) == (
        slide.passage_sha256,
        "hidden_slide",
        "slide 2",
        False,
    )
    assert cut.text[listed.start : listed.end] == "A slide note."
    # A head that shows the passage, by its id, serves it; so does a person's opt-in, which
    # lists it as excluded.
    shown = domain.served(found, [passage_id(hidden.passage_sha256)], include_hidden=False)
    assert shown.text == text and shown.omitted == 0
    asked = domain.served(found, [], include_hidden=True)
    assert asked.text == text
    assert [(p.reason, p.excluded) for p in asked.passages] == [
        ("markup_comment", True),
        ("hidden_slide", False),
    ]


def test_a_hidden_heading_no_window_holds_is_cut_by_its_span() -> None:
    text = "# Secret Title\n\nThe body the chunker windows, one sentence long.\n"
    span = _span(text, "Secret Title", "markup_comment")
    chunks = chunk_document(text, spec=window_spec(200, 0.82))
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    marks = hidden_text.chunk_marks(ranges, [span])
    assert not any(m.hidden for m in marks)  # no window holds the heading line
    cut = domain.served(sg.of_chunks(text, chunks, marks, [span]), [], include_hidden=False)
    assert "Secret Title" not in cut.text and cut.omitted == 1


def test_grep_terms_are_the_words_a_match_holds_whole() -> None:
    def ids(*words: str) -> frozenset[int]:
        return frozenset(postings.term_id(w) for w in words)

    # The literal's edge words may be parts of longer words: only bounded ones count.
    assert domain.grep_terms("foo bar", "literal", False) is None
    assert domain.grep_terms("def foo_bar(", "literal", False) == [ids("foo", "bar")]
    assert domain.grep_terms("x = compute(value)", "literal", False) == [ids("compute", "value")]
    assert domain.grep_terms(" Parser ", "literal", False) == [ids("parser")]
    # A case-blind s also matches the long s, a branch of its own.
    assert domain.grep_terms(" Parser ", "literal", True) == [ids("parser"), ids("parſer")]
    # A short word is no term; an alternation narrows only when every branch does.
    assert domain.grep_terms(" is ", "literal", False) is None
    assert domain.grep_terms(r"foo = bar\(\)", "regex", False) == [ids("bar")]
    both = r"(x = alpha\(\);|y = beta\(\);)"
    assert domain.grep_terms(both, "regex", False) == [ids("alpha"), ids("beta")]
    assert domain.grep_terms(r"(x = alpha\(\);|y = b\(\);)", "regex", False) is None
    assert domain.grep_terms(r"\w+", "regex", False) is None


def test_a_page_keeps_the_leading_documents_that_fit_and_at_least_the_first() -> None:
    assert domain.fitted([5, 5, 5], lambda n: n, 10) == [5, 5]
    assert domain.fitted([5, 5, 5], lambda n: n, 9) == [5]
    assert domain.fitted([20, 1], lambda n: n, 10) == [20]
    assert domain.fitted([], lambda n: n, 10) == []


def test_windows_merge_in_key_order_up_to_the_least_full_windows_last_key() -> None:
    windows = [Window([1, 4, 9], 9, True), Window([2, 5, 12], 12, False), Window([3], 6, True)]
    assert domain.merged(windows, lambda k: k) == ([1, 2, 3, 4, 5], 6)
    assert domain.merged([Window([2], 2, False), Window([1], 8, False)], lambda k: k) == (
        [1, 2],
        None,
    )


# -- the head functions -------------------------------------------------------------------


@needs_ch
async def test_the_head_functions_answer_their_postgres_twins_shapes(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _members(shard)
    entry = _entry("docs", NS, 1)
    monkeypatch.setattr(content_directory, "resolve", _resolver([entry]))
    monkeypatch.setattr(content_directory, "search_client", _client_of(shard))
    a, b, gone = "doc://a", "doc://b", "doc://gone"
    erased, taken = "doc://erased", "doc://taken"
    shard.insert(
        "heads",
        [
            {**_head(1, source_uri=a, revision=1, content_sha256="h1"), "doc_key": doc_address(a)},
            {
                **_head(1, source_uri=a, revision=2, content_sha256="h2", version=2),
                "doc_key": doc_address(a),
                "content_version": 102,
            },
            {
                **_head(2, source_uri=b, state="deleted", revision=0, content_sha256=""),
                "doc_key": doc_address(b),
            },
            # An erased document, and one whose writer took its only version back.
            {
                **_head(3, source_uri=erased, revision=1, content_sha256="h3"),
                "doc_key": doc_address(erased),
            },
            {
                **_head(
                    3, source_uri=erased, revision=1, content_sha256="h3", version=2, state="erased"
                ),
                "doc_key": doc_address(erased),
            },
            {
                **_head(4, source_uri=taken, revision=1, content_sha256="h4", state="taken_back"),
                "doc_key": doc_address(taken),
            },
        ],
    )
    shard.insert(
        "access_groups",
        [
            {
                "org_id": ORG,
                "ns_id": NS,
                "access_group": G_ANA,
                "access_json": stored_form(AccessList(emails=("ana@example.com",))),
                "org": "acme",
                "namespace": "docs",
            }
        ],
    )
    found = await shard_heads.heads("acme", "docs", [a, b, gone, erased, taken])
    assert sorted(found) == [a, b]
    assert (found[a].row["version"], found[a].row["revision"], found[a].row["deleted"]) == (
        102,
        2,
        0,
    )
    assert found[b].row["deleted"] == 1 and not found[a].owed
    narrow = await shard_heads.heads("acme", "docs", [a], columns=("title", "version"))
    assert narrow[a].row == {"title": "doc 1", "version": 102}
    with pytest.raises(ValueError):
        await shard_heads.heads("acme", "docs", [a], columns=("text",))
    lists = await shard_heads.head_lists("acme", "docs", [a, b, erased])
    # Head a's source read its list at no time with an offset: an unread copy.
    assert lists == {a: copy_list(stored_form(AccessList(emails=("ana@example.com",))), "")}
    assert "ana@example.com" in lists[a]
    revisions = await shard_heads.head_revisions("acme", "docs", {a: 0, b: 0, erased: 0})
    assert sorted(revisions) == [a, b]
    assert (revisions[a].version, revisions[a].revision, revisions[b].deleted) == (102, 2, True)
    hashes = await shard_heads.head_hashes("acme", "docs", {a: 102, b: 0, taken: 0})
    assert sorted(hashes) == [a, b]
    assert hashes[a].content_sha256 == "" and hashes[a].version == 102
    assert (await shard_heads.head_hashes("acme", "docs", {a: 101}))[a].content_sha256 == "h2"
    assert all(s[0].startswith(shard_heads.HEADS) for s in shard.sent)
    assert all(s[1] == ch.SHARD_KEYED_READ for s in shard.sent)
    # A restoring namespace refuses rather than answer without its heads.
    shard.insert("placement", [{**PLACED, "generation": 1, "state": "restoring"}])
    shard.run("OPTIMIZE TABLE placement FINAL")
    with pytest.raises(NamespaceRestoring):
        await shard_heads.heads("acme", "docs", [a])


async def test_the_head_functions_refuse_a_namespace_an_erasure_is_dropping_as_its_writer_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
        return Resolution({}, ("docs",), ("docs",))

    monkeypatch.setattr(content_directory, "resolve", resolve)
    with pytest.raises(ErasureRunningError):
        await shard_heads.heads("acme", "docs", ["doc://a"])


# -- the reads on fakes -------------------------------------------------------------------


def _entry(name: str, ns_id: int, *shards: int, generation: int = 1) -> Entry:
    ranges = tuple(ShardRange(i, i, s) for i, s in enumerate(shards))
    return Entry(
        "acme", name, ORG, ns_id, ranges, "active", generation, len(shards), (), ("m",)
    )  # fmt: skip


def _resolver(entries: Sequence[Entry], calls: list[int] | None = None) -> Any:
    async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
        if calls is not None:
            calls.append(1)
        return Resolution({e.namespace: e for e in entries if e.namespace in namespaces})

    return resolve


def _client_of(shard: SearchShard) -> Any:
    async def search_client(shard_id: int) -> Any:
        return shard

    return search_client


# A shard's answer to a statement: its rows, from the shard, the statement and its values.
Answer = Callable[[int, str, dict[str, Any]], list[dict[str, Any]]]


class _Reads:
    """The reads' stores as fakes: the directory, the access scope, and each shard's
    statements, answered by `answer` (default: the shard's `rows` of the namespaces asked),
    recorded with their shard and settings."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, entries: Sequence[Entry]) -> None:
        self.entries = list(entries)
        self.resolved: list[int] = []
        self.sent: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        self.placed: dict[int, tuple[int, str]] = {}
        self.on: dict[tuple[int, int], tuple[int, str]] = {}
        self.rows: dict[int, list[dict[str, Any]]] = {}
        self.answer: Answer | None = None
        self.keys = 0
        # What a list page's parse records add, and the heads each page asked them for.
        self.parsed = PageParses()
        self.parsed_for: list[dict[tuple[str, str], tuple[str, int]]] = []
        search_app.reset()

        async def page_parses(org: str, heads: Any, *, warnings: bool) -> PageParses:
            assert warnings
            self.parsed_for.append(dict(heads))
            return self.parsed

        async def shard_scope(org: str, asked: Any, principals: Any, **kw: Any) -> AccessScope:
            return AccessScope(
                principals, {ns: HeadTerms() for ns in asked.values()}, frozenset(asked.values())
            )

        async def run(client: Any, sql: str, params: Any, settings: Any) -> ShardRows:
            shard = int(client)
            self.sent.append((shard, sql, dict(params), dict(settings)))
            placed = {
                ns: Placed(ORG, ns, *self.placement(shard, ns), 0, "acme", "")
                for ns in params["ns"]
            }
            if self.answer is not None:
                rows = self.answer(shard, sql, params)
            else:
                rows = [r for r in self.rows.get(shard, []) if r["ns_id"] in params["ns"]]
            return ShardRows(placed, [dict(r) for r in rows])

        async def search_client(shard: int) -> Any:
            return shard

        async def source_keys(org: str, refs: Any) -> dict[Any, Any]:
            self.keys += 1
            return {r: b"key" for r in refs}

        def opened(entry: Entry, head: Any, rows: Any, source: Any) -> list[Segment]:
            return [_text(0, str(head["text"]), 0)]

        monkeypatch.setattr(content_directory, "resolve", _resolver(self.entries, self.resolved))
        monkeypatch.setattr(content_directory, "forget", lambda org: None)
        monkeypatch.setattr(access_scope, "shard_scope", shard_scope)
        monkeypatch.setattr(store, "run", run)
        monkeypatch.setattr(search_app, "_fresh_client", search_client)
        monkeypatch.setattr(content_directory, "search_client", search_client)
        monkeypatch.setattr(app, "_source_keys", source_keys)
        monkeypatch.setattr(app, "_document_key", lambda head, source, held: source)
        monkeypatch.setattr(app, "_opened", opened)
        monkeypatch.setattr(shard_parses, "page_parses", page_parses)

    def placement(self, shard: int, ns: int) -> tuple[int, str]:
        """A namespace's generation and state on `shard`: `on`'s for that shard, else
        `placed`'s, else generation 1, active."""
        return self.on.get((shard, ns), self.placed.get(ns, (1, "active")))

    def statements(self, marker: str) -> list[int]:
        return [shard for shard, sql, _, _ in self.sent if sql.startswith(marker)]

    def settings_of(self, marker: str) -> list[dict[str, Any]]:
        return [s for _, sql, _, s in self.sent if sql.startswith(marker)]


def _row(ns: int, doc: int, **columns: Any) -> dict[str, Any]:
    head = _head(doc, **columns)
    return {
        **{c: head.get(c, "") for c in store.HEAD_COLUMNS},
        "state": head["state"],
        "tags": head["tags"],
        "hidden_visible": head["hidden_visible"],
        "revision": 1,
        "key_no": 0,
        "source_id": NIL_SOURCE,
        "wrapped_key": "6B",
        "ins_time": datetime(2026, 1, 1, tzinfo=UTC),
        "ns_id": ns,
        "doc_key_hex": _doc(doc).hex(),
        "doc_key8": postings.doc_key8(_doc(doc)),
        "content_version": 100 + doc,
        "chunk": 0,
        "chunk_count": 1,
        "visible": [],
        "newest_group": G_ANA,
        "newest_checked_at": "",
        "passed": 1,
        "last": 0,
        "read": 0,
        "scanned": 0,
        "rank": 1,
        "text": f"line of doc {doc}\n",
        **columns,
    }


def _wide(ns: int, n: int, text: str) -> dict[str, Any]:
    """A document `n` of `ns` whose posting key is `n`, with the text `text`."""
    key = n.to_bytes(8, "big") + bytes(8)
    return _row(ns, n, doc_key_hex=key.hex(), doc_key8=n, source_uri=f"doc://{n}", text=text)


def _key(row: dict[str, Any], marker: str) -> tuple[int, Any]:
    if marker == store.GREP_TERMS:
        return (int(row["ns_id"]), int(row["doc_key8"]))
    return (int(row["ns_id"]), bytes.fromhex(str(row["doc_key_hex"])))


def _marker(sql: str) -> str:
    return next(m for m in (store.GREP_TERMS, store.GREP_SIZES, store.GREP) if sql.startswith(m))


def _grep_statements(docs: dict[int, list[dict[str, Any]]]) -> Answer:
    """The shards' grep statements as `grep_terms_sql`, `grep_sizes_sql` and `grep_sql`
    answer them over each shard's documents `docs`, each holding the pattern's terms and
    passing the head check: the narrowing's and the sizes' window from the statement's
    place, its limit or page, each document sized by its `size` (default: its text's
    length), and the sizes' last row; the text of the documents asked."""

    def answer(shard: int, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        marker = _marker(sql)
        rows = sorted(
            (r for r in docs.get(shard, []) if r["ns_id"] in params["ns"]),
            key=lambda r: _key(r, marker),
        )
        if marker == store.GREP:
            return [r for r in rows if _key(r, marker) in params["g_docs"]]
        if "p_ns" in params:
            at = (params["p_ns"], params["p_key"])
            inclusive = ">= {p_key" in sql
            rows = [
                r for r in rows if _key(r, marker) > at or (inclusive and _key(r, marker) == at)
            ]
        if marker == store.GREP_TERMS:
            return rows[: params["limit"]]
        if "d_ns0" in params:
            ranges: list[tuple[int, bytes, bytes]] = []
            while f"d_ns{len(ranges)}" in params:
                i = len(ranges)
                ranges.append((params[f"d_ns{i}"], params[f"d_lo{i}"], params[f"d_hi{i}"]))
            rows = [
                r
                for r in rows
                if any(n == r["ns_id"] and lo <= _key(r, marker)[1] <= hi for n, lo, hi in ranges)
            ]
        else:
            rows = rows[: params["window"]]
        n = len(rows)
        return [
            {"size": len(r["text"]), **r, "last": int(i == n - 1), "read": n}
            for i, r in enumerate(rows)
        ]

    return answer


async def test_a_get_sends_one_statement_to_the_documents_shard_and_one_key_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    uri = "doc://one"
    shard = fakes.entries[0].shard_of(doc_address(uri))
    fakes.rows[shard] = [_row(NS, 1, source_uri=uri, text="hello\n")]
    got = await app.get("acme", "docs", uri, frozenset({ANA}))
    assert got.document is not None and got.document.text == "hello\n"
    assert fakes.statements(store.GET) == [shard] and fakes.keys == 1
    assert got.coverage == [] and len(fakes.resolved) == 1
    # A restoring namespace is left out and named.
    fakes.placed[NS] = (1, "restoring")
    got = await app.get("acme", "docs", uri, frozenset({ANA}))
    assert got.document is None
    assert [(c.reason, c.namespaces) for c in got.coverage] == [("namespace_unavailable", ["docs"])]


async def test_a_namespace_the_directory_leaves_out_is_named_by_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [])

    async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
        return Resolution({}, ("docs",))

    monkeypatch.setattr(content_directory, "resolve", resolve)
    caller = frozenset({ANA})
    answers = [
        (await app.get("acme", "docs", "doc://one", caller)).coverage,
        (await app.list_page("acme", "docs", caller)).coverage,
        (await app.grep("acme", ["docs"], caller, "x")).coverage,
    ]
    for coverage in answers:
        assert [(c.reason, c.namespaces) for c in coverage] == [("namespace_unavailable", ["docs"])]
    assert not fakes.sent


async def test_a_moved_namespace_is_resolved_again_once_and_twice_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    fakes.placed[NS] = (2, "active")
    with pytest.raises(BackendUnavailableError) as refused:
        await app.get("acme", "docs", "doc://one", frozenset({ANA}))
    assert refused.value.extra["reason"] == "namespace_moved"
    # One resolve for the scope, which the read takes, then one after the move.
    assert len(fakes.resolved) == 2 and len(fakes.statements(store.GET)) == 2


async def test_a_strict_caller_whose_stamps_are_unread_is_refused_before_any_shard_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])

    async def unread(org: str, asked: Any, principals: Any, **kw: Any) -> AccessScope:
        assert kw["strict"]
        raise StampsUnread("unread")

    monkeypatch.setattr(access_scope, "shard_scope", unread)
    with pytest.raises(StampsUnread):
        await app.get("acme", "docs", "doc://one", frozenset({ANA}), strict=True)
    with pytest.raises(StampsUnread):
        await app.list_page("acme", "docs", frozenset({ANA}), strict=True)
    with pytest.raises(StampsUnread):
        await app.grep("acme", ["docs"], frozenset({ANA}), "x", strict=True)
    assert not fakes.sent


async def test_a_mirrored_copy_is_served_by_address_only_under_a_plan_that_admits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = "acl-" + "a" * 24
    fakes = _Reads(monkeypatch, [_entry(mirror, NS, 1)])
    # A history read: the served version's head names the old group, the newest head bob's.
    fakes.rows[1] = [_row(NS, 1, source_uri="doc://one", newest_group=G_BOB, newest_checked_at="t")]
    admitted: list[bool] = []
    judged: list[Any] = []

    async def lists(client: Any, org_id: int, ns_id: int, groups: Any) -> dict[Any, Any]:
        judged.append(list(groups))
        return {}

    async def mirror_admitted(plan: Any, name: str, copies: Any, found: Any, **kw: Any) -> Any:
        assert name == mirror and not kw["shown"]
        judged.append(copies[b""])
        return frozenset(copies) if admitted else frozenset()

    monkeypatch.setattr(access_scope, "group_lists", lists)
    monkeypatch.setattr(access_scope, "mirror_admitted", mirror_admitted)
    plan: Any = object()
    assert (await app.get("acme", mirror, "doc://one", frozenset({ANA}))).document is None
    assert (
        await app.get("acme", mirror, "doc://one", frozenset({ANA}), mirror=plan, revision=1)
    ).document is None
    assert judged == [[G_BOB], MirroredCopy(G_BOB, "t")]
    admitted.append(True)
    got = await app.get("acme", mirror, "doc://one", frozenset({ANA}), mirror=plan)
    assert got.document is not None and fakes.keys == 1


async def test_include_hidden_by_an_agent_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    with pytest.raises(AuthInsufficientError):
        await app.get("acme", "docs", "doc://one", frozenset({ANA}), include_hidden=True)
    with pytest.raises(AuthInsufficientError):
        await app.grep("acme", ["docs"], frozenset({ANA}), "x", include_hidden=True)
    assert not fakes.resolved and not fakes.sent


async def test_a_list_sends_one_statement_a_shard_and_ends_at_a_full_windows_last_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    monkeypatch.setattr(settings, "knowledge_content_list_scan_heads", 3)
    # Shard 1 read its window of three to doc 5; shard 2 reached its last head, doc 8.
    fakes.rows[1] = [_row(NS, 1), _row(NS, 3), _row(NS, 5, passed=0, last=1, scanned=3)]
    fakes.rows[2] = [_row(NS, 2), _row(NS, 8, last=1, scanned=2)]
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=10)
    assert sorted(fakes.statements(store.LIST)) == [1, 2]
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2", "doc://3"]
    assert page.after == _doc(5)
    # A full page's next key is its last document's.
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=2)
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2"]
    assert page.after == _doc(2)


async def test_a_list_row_carries_its_live_records_properties_and_warning_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As main's list reads them (`document_reads.list_parses`): asked for the page's live
    documents alone, each by its text's hash and version; a document with no current
    record has no properties, and a deleted one none of either."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    fakes.rows[1] = [_row(NS, 1), _row(NS, 2), _row(NS, 3, state="deleted")]
    fakes.parsed = PageParses(
        anchor_warnings={("docs", "doc://1"): 2, ("docs", "doc://2"): 1},
        properties={("docs", "doc://1"): {"team": "a"}},
        decision_warnings={("docs", "doc://2"): 1},
    )
    page = await app.list_page("acme", "docs", frozenset({ANA}), include_superseded=True)
    found = {
        d.source_uri: (d.properties, d.anchor_warnings, d.decision_warnings) for d in page.documents
    }
    assert found == {
        "doc://1": ({"team": "a"}, 2, 0),
        "doc://2": (None, 1, 1),
        "doc://3": (None, 0, 0),
    }
    live = {("docs", f"doc://{d}"): (str(_row(NS, d)["content_sha256"]), 100 + d) for d in (1, 2)}
    assert fakes.parsed_for == [live]


def _newest(
    docs: Sequence[tuple[int, int]], edge: tuple[int, int], scanned: int
) -> list[dict[str, Any]]:
    """A shard's answer newest first: the documents `docs` listed at (doc, day), each row
    carrying the window's last place `edge` (day, doc) and the rows it read, one row of
    them alone when none is listed."""
    jan = datetime(2026, 1, 1)
    window = {
        "edge_at": jan + timedelta(days=edge[0]),
        "edge_uri": f"doc://{edge[1]}",
        "scanned": scanned,
    }
    rows = [
        _row(NS, doc, listed=1, listed_at=jan + timedelta(days=day), source_uri=f"doc://{doc}")
        for doc, day in docs
    ]
    return [{**r, **window} for r in rows] or [_row(NS, 0, listed=0, **window)]


async def test_a_list_newest_first_merges_the_shards_windows_up_to_the_newest_full_ones_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each shard sends the first `limit` documents its window names and the window's last
    place; past the newest last place of a full window a document may be on a shard not
    read that far, so the page ends there, full or not."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    monkeypatch.setattr(settings, "knowledge_content_list_scan_heads", 3)
    jan = datetime(2026, 1, 1)
    fakes.rows[1] = _newest([(1, 9), (3, 5)], (5, 3), 2)
    fakes.rows[2] = _newest([(2, 7)], (7, 2), 1)
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=2, order="recent")
    assert sorted(fakes.statements(store.LIST_ORDERED)) == [1, 2]
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2"]
    assert page.after == app.ListPlace(jan + timedelta(days=7), "doc://2")
    # Shard 1's window of three rows ended at day 6 with one document listed: shard 2's
    # document of day 4 may follow one of shard 1's not read, so the page ends short.
    fakes.rows[1] = _newest([(1, 9)], (6, 9), 3)
    fakes.rows[2] = _newest([(2, 7), (4, 4)], (4, 4), 2)
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=10, order="recent")
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2"]
    assert page.after == app.ListPlace(jan + timedelta(days=6), "doc://9")
    # A window that listed nothing still names where it ended.
    fakes.rows[1] = _newest([], (6, 9), 3)
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=10, order="ingested")
    assert [d.source_uri for d in page.documents] == ["doc://2"]
    assert page.after == app.ListPlace(jan + timedelta(days=6), "doc://9")
    with pytest.raises(ValueError, match="serves no"):
        await app.list_page("acme", "docs", frozenset({ANA}), order="deleted")


def _stale(doc: int, day: int, *, last: int = 0, listed: int = 1, **columns: Any) -> dict[str, Any]:
    """A stale list's place: document `doc`, its oldest open mark on `day`, `last` when
    every open mark sorts last, and `listed` when the list lists its head."""
    since = datetime(2026, 1, 1) + timedelta(days=day)
    return _row(NS, doc, sorts_last=last, since=since, listed=listed, **columns)


def _bound(doc: int, day: int, last: bool = False) -> tuple[bool, datetime, str, str]:
    return (last, datetime(2026, 1, 1) + timedelta(days=day), "docs", f"doc://{doc}")


async def test_a_stale_list_pages_the_oldest_open_mark_first_as_mains_keyset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each shard sends one place past the page in main's keyset order, in whatever order
    its rows come; a marked document the list does not list keeps its place and no row,
    so the page is short while a cursor follows; and the cursor is main's keyset of the
    page's last place, sent back as the statement's bound. The last page has none."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    fakes.rows[1] = [_stale(3, 4, last=1), _stale(1, 2), _stale(5, 1, listed=0)]
    fakes.rows[2] = [_stale(2, 3), _stale(4, 1)]
    page = await app.list_page("acme", "docs", frozenset({ANA}), limit=3, order="stale_since")
    assert sorted(fakes.statements(store.LIST_STALE)) == [1, 2]
    assert {p["limit"] for _, sql, p, _ in fakes.sent} == {4}
    assert "c_since" not in fakes.sent[0][2]
    # doc://4 and doc://5 sort on day 1 by address; doc://5 is not listed.
    assert [d.source_uri for d in page.documents] == ["doc://4", "doc://1"]
    assert page.after == _bound(1, 2)
    fakes.sent.clear()
    fakes.rows[1] = [_stale(3, 4, last=1)]
    fakes.rows[2] = [_stale(2, 3)]
    page = await app.list_page(
        "acme", "docs", frozenset({ANA}), limit=3, order="stale_since", after=_bound(1, 2)
    )
    assert [d.source_uri for d in page.documents] == ["doc://2", "doc://3"]
    assert page.after is None
    params = fakes.sent[0][2]
    assert (params["c_last"], params["c_since"], params["c_ns"], params["c_uri"]) == (
        0,
        datetime(2026, 1, 3),
        "docs",
        "doc://1",
    )


async def test_a_stale_list_with_a_property_reads_on_past_the_least_last_place_of_a_full_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a filter of the documents only listed documents take a place, as main's
    documents term keeps them; a round the property thins ends at the last place of a full
    shard, its rows sorted first, past which the next round reads; `cause` narrows the
    marks."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    monkeypatch.setattr(settings, "knowledge_content_list_scan_heads", 3)

    def answer(shard: int, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        if "c_since" not in params:
            return [_stale(1, 1), _stale(3, 3)] if shard == 1 else [_stale(d, d) for d in (6, 2, 4)]
        assert params["c_uri"] == "doc://6"
        return [_stale(7, 7)] if shard == 1 else [_stale(8, 8)]

    teams = {1: "a", 2: "b", 3: "b", 4: "b", 6: "b", 7: "a", 8: "a"}

    async def records_of(org: str, namespace: str, keys: Any, columns: Any) -> dict[str, Any]:
        docs = sorted(int.from_bytes(k, "big") for k in keys)
        return {f"doc://{d}": SimpleNamespace(row={"properties": {"team": teams[d]}}) for d in docs}

    fakes.answer = answer
    monkeypatch.setattr(shard_parses, "records_of", records_of)
    page = await app.list_page(
        "acme",
        "docs",
        frozenset({ANA}),
        limit=2,
        order="stale_since",
        property_equals={"team": "a"},
        cause="code",
    )
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://7"]
    assert page.after == _bound(7, 7)
    sql, params = fakes.sent[0][1], fakes.sent[0][2]
    assert "h.state IN ('live', 'deleted')" not in sql and "h.landed = 0" not in sql
    assert params["cause"] == "code"
    # No filter of the documents: a deleted or unlisted head, or an address with no
    # document, takes its place.
    fakes.answer = None
    await app.list_page("acme", "docs", frozenset({ANA}), limit=2, order="stale_since")
    assert "h.state IN ('live', 'deleted')" in fakes.sent[-1][1]
    assert "h.landed = 0" in fakes.sent[-1][1]


async def test_a_stale_list_places_only_listed_documents_under_a_withhold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A withhold in the namespace narrows the places to listed documents, as main's
    documents term then keeps them; a label condition that is not plain keeps a deleted
    document's place but none of an address with no document; a derived shadow's open rows
    count only where the scope admits their episodes."""
    shadow = naming.shadow_of("docs")
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1), _entry(shadow, NS + 1, 1)])
    held = HeadTerms(tags=frozenset({"source:wiki"}))

    async def withheld(org: str, asked: Any, principals: Any, **kw: Any) -> AccessScope:
        return AccessScope(principals, {ns: held for ns in asked.values()}, frozenset())

    monkeypatch.setattr(access_scope, "shard_scope", withheld)
    await app.list_page("acme", "docs", frozenset({ANA}), limit=2, order="stale_since")
    sql = fakes.sent[-1][1]
    assert "h.state IN ('live', 'deleted')" not in sql and "h.landed = 0" not in sql
    monkeypatch.undo()
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1), _entry(shadow, NS + 1, 1)])
    labels = LabelScope(targets=("docs",), shadows={shadow: (5,)})
    await app.list_page(
        "acme", "docs", frozenset({ANA}), limit=2, order="stale_since", labels=labels
    )
    sql = fakes.sent[-1][1]
    assert "h.state IN ('live', 'deleted')" in sql and "h.landed = 0" not in sql
    assert "document_marks FINAL" not in sql
    await app.list_page(
        "acme", shadow, frozenset({ANA}), limit=2, order="stale_since", labels=labels
    )
    sql, params = fakes.sent[-1][1], fakes.sent[-1][2]
    assert "document_marks FINAL" in sql and "withheld = 0" in sql
    assert params["so_sh"] == [shadow]


async def test_a_shadows_stale_list_takes_the_requests_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derived shadow's open marks are judged by the request's label scope: its stale list
    without one is refused before any read."""
    shadow = naming.shadow_of("docs")
    fakes = _Reads(monkeypatch, [_entry(shadow, NS + 1, 1)])
    with pytest.raises(ValueError, match="label scope"):
        await app.list_page("acme", shadow, frozenset({ANA}), limit=2, order="stale_since")
    assert fakes.sent == [] and fakes.resolved == []


async def test_a_list_leaves_out_a_labelled_moves_tombstone_as_mains_lists_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docs 2 to 4 are deleted. The derived shadow's newest head is live at doc 2's address
    and deleted at doc 3's version, the tombstones a labelled move left there: neither takes
    a place or serves a row, and the page reads on past its round to fill. Doc 4's shadow
    head is of an earlier version, so doc 4 keeps its place, with a row under
    `include_superseded`. Where the namespace may hold no such tombstone, no shadow head is
    read."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    asked: list[tuple[str, list[str]]] = []
    moved = {"doc://2": (110, 0), "doc://3": (103, 1), "doc://4": (90, 1)}

    async def heads(org: str, namespace: str, uris: Sequence[str], **kw: Any) -> dict[str, Head]:
        asked.append((namespace, list(uris)))
        return {
            u: Head({"version": moved[u][0], "deleted": moved[u][1]}, False)
            for u in uris
            if u in moved
        }

    judges = True

    async def judges_deleted_heads(org: str, *namespaces: str) -> bool:
        return judges

    monkeypatch.setattr(shard_heads, "heads", heads)
    monkeypatch.setattr(documents, "judges_deleted_heads", judges_deleted_heads)

    async def page(listed: int, **kw: Any) -> tuple[list[str], Any]:
        def answer(shard: int, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
            if "c_since" in params:
                assert params["c_uri"] == "doc://4"
                return [_stale(5, 5), _stale(6, 6)]
            gone = [_stale(d, d, state="deleted", listed=listed) for d in (2, 3, 4)]
            return [_stale(1, 1), *gone]

        fakes.answer = answer
        found = await app.list_page(
            "acme", "docs", frozenset({ANA}), limit=3, order="stale_since", **kw
        )
        return [d.source_uri for d in found.documents], found.after

    assert await page(0) == (["doc://1", "doc://5"], _bound(5, 5))
    assert asked == [(naming.shadow_of("docs"), ["doc://2", "doc://3", "doc://4"])]
    listed = await page(1, include_superseded=True)
    assert listed == (["doc://1", "doc://4", "doc://5"], _bound(5, 5))
    asked.clear()
    judges = False
    assert await page(0) == (["doc://1"], _bound(3, 3))
    assert asked == []


class MarkShard(SearchShard):
    TABLES = (*SearchShard.TABLES, "document_open_marks", "document_marks")


def _open(doc: int, day: int, *, ns: int = NS, name: str = "docs", **columns: Any) -> Any:
    """An open mark of `doc` in section `s1`, opened on `day`."""
    at = datetime(2026, 1, 1) + timedelta(days=day)
    return {
        "org_id": ORG,
        "ns_id": ns,
        "doc_key": _doc(doc),
        "content_version": 100 + doc,
        "org": "acme",
        "namespace": name,
        "source_uri": f"doc://{doc}",
        "section_key": "s1",
        "cause": "code",
        "mark_id": UUID(int=doc),
        "worst_state": "changed",
        "opened_at": at,
        "changed_at": at,
        "version": 1,
        **columns,
    }


def _episode(doc: int, *, label: int, withheld: int = 0, ns: int = NS, name: str = "docs") -> Any:
    """The episode of `doc`'s open mark, under label set `label`."""
    row = {k: v for k, v in _open(doc, 0, ns=ns, name=name).items() if k != "opened_at"}
    return {
        **row,
        "open": 1,
        "opened_at": datetime(2026, 1, 1),
        "label_set_id": label,
        "withheld": withheld,
    }


async def _places(
    shard: MarkShard, keep: ListFilter | None = None, ns: int = NS, **kw: Any
) -> list[tuple[int, int]]:
    """Each place of a stale page of `ns` for ana, (document, listed), in the list's order."""
    sql, params = store.list_stale_sql(
        ORG,
        [ns],
        AccessScope(frozenset({ANA}), {ns: HeadTerms()}, frozenset({ns})),
        HeadCheck(),
        keep or ListFilter(),
        after=None,
        limit=10,
        **kw,
    )
    client: Any = shard
    rows = (await store.run(client, sql, params, {})).rows
    return [(_number(r), int(r["listed"])) for r in rows]


@needs_ch
async def test_a_stale_place_is_a_live_or_deleted_head_or_an_address_with_no_document(
    tmp_path: Path,
) -> None:
    """Doc 1 live, 2 deleted, 3 erased, 4 taken back, 5 with no head, 6 live in a group ana
    is not in: under UNFOUND, the live and deleted heads and the addresses with no document
    take places, the erased and the unreadable ones none; only the live head is listed.
    Under FOUND, the addresses with no document take none; under LISTED, only the listed
    head takes one."""
    shard = MarkShard(tmp_path)
    _members(shard)
    shard.insert(
        "heads",
        [
            _version(1, 101),
            _version(2, 102, state="deleted"),
            _version(3, 103, state="erased"),
            _version(4, 104, state="taken_back"),
            _version(6, 106, group=G_BOB),
        ],
    )
    shard.insert("document_open_marks", [_open(d, 7 - d) for d in range(1, 7)])
    unfound = await _places(shard, places=store.StalePlaces.UNFOUND)
    assert unfound == [(5, 0), (4, 0), (2, 0), (1, 1)]
    assert await _places(shard) == [(2, 0), (1, 1)]
    assert await _places(shard, places=store.StalePlaces.LISTED) == [(1, 1)]
    # A prefix keeps an address with no document only under it.
    narrowed = ListFilter(prefixes=("doc://5",))
    assert await _places(shard, narrowed, places=store.StalePlaces.UNFOUND) == [(5, 0)]


@needs_ch
async def test_a_shadows_open_mark_takes_a_place_only_where_the_scope_admits_its_episode(
    tmp_path: Path,
) -> None:
    """At a derived shadow's address, doc 1's episode is under the set the scope reads, doc
    2's under another and doc 3's withheld: only doc 1 takes a place, and a scope that reads
    no set of the shadow places none. Without `shadow`, every open row counts."""
    shadow = naming.shadow_of("docs")
    shard = MarkShard(tmp_path)
    _members(shard)
    shard.insert("placement", [{**PLACED, "ns_id": NS + 1}])
    shard.insert(
        "heads",
        [{**_version(d, 100 + d), "ns_id": NS + 1, "namespace": shadow} for d in (1, 2, 3)],
    )
    shard.insert(
        "access_members",
        [{**MEMBER, "ns_id": NS + 1, "access_group": G_ANA, "principal": ANA}],
    )
    shard.insert("document_open_marks", [_open(d, d, ns=NS + 1, name=shadow) for d in (1, 2, 3)])
    shard.insert(
        "document_marks",
        [
            _episode(1, label=5, ns=NS + 1, name=shadow),
            _episode(2, label=6, ns=NS + 1, name=shadow),
            _episode(3, label=5, withheld=1, ns=NS + 1, name=shadow),
        ],
    )
    reader = LabelScope(targets=("docs",), shadows={shadow: (5,)})
    assert await _places(shard, ns=NS + 1, shadow=(shadow, reader)) == [(1, 1)]
    none = LabelScope(targets=("docs",))
    assert await _places(shard, ns=NS + 1, shadow=(shadow, none)) == []
    assert await _places(shard, ns=NS + 1) == [(1, 1), (2, 1), (3, 1)]


async def test_a_list_with_a_property_reads_on_until_its_page_holds_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each shard passes up to its window; one read of the records judges each round's
    documents; and the list reads the windows past the round's end until the page holds
    `limit` documents."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    monkeypatch.setattr(settings, "knowledge_content_list_scan_heads", 3)
    jan = datetime(2026, 1, 1)

    def answer(shard: int, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        if "l_at" not in params:
            return (
                _newest([(1, 9), (3, 8)], (6, 9), 3)
                if shard == 1
                else _newest([(2, 7), (4, 4)], (4, 4), 2)
            )
        assert (params["l_at"], params["l_uri"]) == (jan + timedelta(days=6), "doc://9")
        return _newest([(5, 5)], (5, 5), 1) if shard == 1 else _newest([(4, 4)], (4, 4), 1)

    teams = {1: "a", 2: "a", 3: "b", 4: "a", 5: "a"}
    asked: list[list[int]] = []

    async def records_of(org: str, namespace: str, keys: Any, columns: Any) -> dict[str, Any]:
        docs = sorted(int.from_bytes(k, "big") for k in keys)
        asked.append(docs)
        return {f"doc://{d}": SimpleNamespace(row={"properties": {"team": teams[d]}}) for d in docs}

    fakes.answer = answer
    monkeypatch.setattr(shard_parses, "records_of", records_of)
    page = await app.list_page(
        "acme", "docs", frozenset({ANA}), limit=3, order="recent", property_equals={"team": "a"}
    )
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2", "doc://5"]
    assert page.after == app.ListPlace(jan + timedelta(days=5), "doc://5")
    # One read of the records a round, of the documents up to its end alone.
    assert asked == [[1, 2, 3], [4, 5]]
    assert {p["limit"] for _, sql, p, _ in fakes.sent if sql.startswith(store.LIST_ORDERED)} == {3}
    # Past `PROPERTY_WINDOWS` rounds the page answers short, with the place it reached.
    monkeypatch.setattr(app, "PROPERTY_WINDOWS", 1)
    page = await app.list_page(
        "acme", "docs", frozenset({ANA}), limit=3, order="recent", property_equals={"team": "a"}
    )
    assert [d.source_uri for d in page.documents] == ["doc://1", "doc://2"]
    assert page.after == app.ListPlace(jan + timedelta(days=6), "doc://9")


async def test_a_list_of_deleted_documents_reads_the_restore_window_and_their_sealed_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    gone = datetime(2026, 1, 5, 10)
    [row] = _newest([(1, 4)], (4, 1), 1)
    fakes.rows[1] = [
        {**row, "state": "deleted", "deleted_at": gone, "enc": "sealed", "source_link": "l"}
    ]
    opened = {
        "description": "what it was",
        "doc_id": "d1",
        "blob_size": 3,
        "blob_path": "blobs/1",
        "metadata": '{"source_kind": "drive", "source_created_at": 5}',
    }

    async def sealed_rows(org: str, entry: Entry, rows: Any) -> dict[str, dict[str, Any]]:
        return {str(r["doc_key_hex"]): opened for r in rows}

    monkeypatch.setattr(app, "_sealed_rows", sealed_rows)
    before = datetime.now(UTC)
    page = await app.list_page("acme", "docs", frozenset({ANA}), deleted_only=True, tags=["x"])
    [(_, sql, params, _)] = fakes.sent
    assert sql.startswith(store.LIST_ORDERED) and "enc" in sql
    # The restore window's start, and no tag filter: a deleted list takes prefixes alone.
    assert params["l_deleted_since"] >= (before - RESTORE_WINDOW).replace(
        tzinfo=None, microsecond=0
    )
    assert "tags" not in params
    [doc] = page.documents
    assert (doc.deleted, doc.deleted_at, doc.source_link) == (True, gone, "l")
    assert doc.fields == {
        "description": "what it was",
        "doc_id": "d1",
        "blob_size": 3,
        "blob_content_type": "",
        "has_blob": True,
        "original_filename": "",
        "source_modified_at": "",
        "source_item_type": "",
        "ingested_format": "",
        "source_kind": "drive",
        "source_created_at": "",
    }


async def test_a_grep_narrows_once_a_shard_then_reads_a_page_with_one_key_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    shard_of = fakes.entries[0].shard_of
    docs: dict[int, list[dict[str, Any]]] = {}
    for n in range(1, 9):
        row = _wide(NS, n << 60, f"a needle in {n}\nnone\n")
        docs.setdefault(shard_of(bytes.fromhex(row["doc_key_hex"])), []).append(row)
    assert sorted(docs) == [1, 2]
    fakes.answer = _grep_statements(docs)
    uris = [f"doc://{n << 60}" for n in range(1, 9)]
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=100)
    # The narrowing goes to every shard of the namespace, the page's sizes and text to those
    # holding a document it found, the first page's with no time limit.
    assert sorted(fakes.statements(store.GREP_TERMS)) == [1, 2]
    assert sorted(fakes.statements(store.GREP_SIZES)) == [1, 2]
    assert sorted(fakes.statements(store.GREP)) == [1, 2]
    assert all("max_execution_time" in s for s in fakes.settings_of(store.GREP_TERMS))
    for marker in (store.GREP_SIZES, store.GREP):
        assert not any("max_execution_time" in s for s in fakes.settings_of(marker))
    assert fakes.keys == 1
    assert [(f.source_uri, f.line) for f in found.lines] == [(u, 1) for u in uris]
    assert found.after is None and found.scanned == 8
    # A limit stops at the line after it, and the next page resumes there.
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=3)
    assert len(found.lines) == 3 and found.after == app.GrepPlace(
        NS, (4 << 60).to_bytes(8, "big") + bytes(8), 0
    )
    rest = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", after=found.after)
    assert [f.source_uri for f in found.lines + rest.lines] == uris and rest.after is None


async def test_a_grep_with_no_term_pages_through_the_documents_in_key_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 2)
    fakes.answer = _grep_statements({1: [_wide(NS, n, f"x{n}\n") for n in (1, 2, 3)]})
    found = await app.grep("acme", ["docs"], frozenset({ANA}), "x", limit=10)
    assert not fakes.statements(store.GREP_TERMS)
    assert fakes.statements(store.GREP_SIZES) == [1, 1] and fakes.statements(store.GREP) == [1, 1]
    assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2", "doc://3"]
    assert found.after is None
    # A page after the first stops at the time left.
    for marker in (store.GREP_SIZES, store.GREP):
        [first, later] = fakes.settings_of(marker)
        assert "max_execution_time" not in first and 0 < later["max_execution_time"] <= 2


async def test_a_grep_resumes_in_place_when_its_cursors_namespace_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("a", NS, 1), _entry("b", NS + 1, 1)])
    rows = [_wide(NS, n, f"x{n}\n") for n in (1, 2)] + [_wide(NS + 1, n, f"x{n}\n") for n in (3, 4)]
    fakes.answer = _grep_statements({1: rows})
    found = await app.grep("acme", ["a", "b"], frozenset({ANA}), "x", limit=3)
    assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2", "doc://3"]
    assert found.after == app.GrepPlace(NS + 1, (4).to_bytes(8, "big") + bytes(8), 0)
    # Namespace b is restoring now: the next page reads past b's place, not a again.
    fakes.placed[NS + 1] = (1, "restoring")
    rest = await app.grep("acme", ["a", "b"], frozenset({ANA}), "x", after=found.after)
    assert rest.lines == [] and rest.after is None
    assert [c.namespaces for c in rest.coverage] == [["b"]]


async def test_a_window_a_namespace_not_read_filled_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shard's statement counts the rows of a namespace it leaves out in its window, so
    the window ends where the statement's did, and the namespace read is read past it."""
    fakes = _Reads(monkeypatch, [_entry("a", NS, 1), _entry("b", NS + 1, 1)])
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 2)
    rows = [_wide(NS, n, f"x{n}\n") for n in (1, 2, 3)] + [_wide(NS + 1, 4, "x4\n")]
    fakes.answer = _grep_statements({1: rows})
    fakes.placed[NS] = (1, "restoring")
    found = await app.grep("acme", ["a", "b"], frozenset({ANA}), "x", limit=10)
    assert [f.source_uri for f in found.lines] == ["doc://4"] and found.after is None
    assert len(fakes.statements(store.GREP_SIZES)) == 3 and len(fakes.statements(store.GREP)) == 1


def _timed_out(fakes: _Reads, marker: str, nth: int) -> None:
    """The `nth` statement of `marker` fails at its time limit."""
    answer = fakes.answer
    assert answer is not None
    seen: list[int] = []

    def timed(shard: int, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(marker):
            seen.append(1)
            if len(seen) == nth:
                raise RuntimeError("Code: 159. DB::Exception: Timeout exceeded")
        return answer(shard, sql, params)

    fakes.answer = timed


async def test_statements_past_their_time_end_the_call_where_it_can_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 2)
    rows = [_wide(NS, n, f"a needle in {n}\n") for n in (1, 2, 3)]
    # A first narrowing past its time pages every document instead.
    fakes.answer = _grep_statements({1: rows})
    _timed_out(fakes, store.GREP_TERMS, 1)
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=10)
    assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2", "doc://3"]
    assert found.after is None and fakes.statements(store.GREP) == [1, 1]
    sizes = [p for _, sql, p, _ in fakes.sent if sql.startswith(store.GREP_SIZES)]
    assert len(sizes) == 2 and all("d_ns0" not in p for p in sizes)
    # A later page's sizes or text past its time ends the call at the page before it.
    for marker in (store.GREP_SIZES, store.GREP):
        fakes.answer = _grep_statements({1: rows})
        _timed_out(fakes, marker, 2)
        found = await app.grep("acme", ["docs"], frozenset({ANA}), "needle", limit=10)
        assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2"]
        assert found.after == app.GrepPlace(NS, (2).to_bytes(8, "big") + bytes(8), app.PAST)

    # Any other failure is raised.
    def broken(shard: int, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("Code: 241. DB::Exception: Memory limit exceeded")

    fakes.answer = broken
    with pytest.raises(RuntimeError):
        await app.grep("acme", ["docs"], frozenset({ANA}), "x", limit=10)


@pytest.mark.parametrize(
    ("marker", "later"),
    [(store.GREP_TERMS, [store.GREP_SIZES, store.GREP]), (store.GREP_SIZES, [store.GREP])],
)
async def test_a_namespace_moved_inside_a_grep_page_is_read_on_its_new_shard(
    monkeypatch: pytest.MonkeyPatch, marker: str, later: list[str]
) -> None:
    """The namespace moves from shard 1 to shard 2 once the narrowing, or the sizes
    statement, has read shard 1: each later statement of the page finds it moved on shard
    1, resolves it again and reads shard 2."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    docs = {1: [_wide(NS, n, f"a needle in {n}\n") for n in (1, 2)]}
    statements = _grep_statements(docs)

    def answer(shard: int, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = statements(shard, sql, params)
        if sql.startswith(marker) and not fakes.on:
            fakes.entries[0] = _entry("docs", NS, 2, generation=2)
            fakes.on = {(1, NS): (1, "draining"), (2, NS): (2, "active")}
            docs[2] = docs.pop(1)
        return rows

    fakes.answer = answer
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=10)
    assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2"]
    assert found.after is None and found.coverage == []
    # Each later statement goes to shard 1, finds the namespace moved, and goes to shard 2.
    sent = [(_marker(sql), shard) for shard, sql, _, _ in fakes.sent]
    assert sent[sent.index((marker, 1)) + 1 :] == [(m, s) for m in later for s in (1, 2)]
    assert len(fakes.resolved) == 1 + len(later)


async def test_a_page_keeps_the_documents_whose_text_fits_all_shards_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page's text is cut once for every shard: a page keeps documents in key order
    while their sizes fit, and at least the first, and the next page starts past the last
    one kept, so no shard's document is read twice and none is skipped."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    shard_of = fakes.entries[0].shard_of
    monkeypatch.setattr(settings, "knowledge_content_grep_page_chars", 2048)
    docs: dict[int, list[dict[str, Any]]] = {}
    for n in range(1, 9):
        row = {**_wide(NS, n << 60, f"a needle in {n}\n"), "size": 1000}
        docs.setdefault(shard_of(bytes.fromhex(row["doc_key_hex"])), []).append(row)
    assert sorted(docs) == [1, 2]
    uris = [f"doc://{n << 60}" for n in range(1, 9)]
    keys = [(NS, (n << 60).to_bytes(8, "big") + bytes(8)) for n in range(1, 9)]
    fakes.answer = _grep_statements(docs)

    def read() -> list[tuple[int, bytes]]:
        return [k for _, sql, p, _ in fakes.sent if sql.startswith(store.GREP) for k in p["g_docs"]]

    # Without a term: each page sizes every shard's window, and reads two documents.
    found = await app.grep("acme", ["docs"], frozenset({ANA}), "needle", limit=100)
    assert [f.source_uri for f in found.lines] == uris and found.after is None
    assert len(fakes.statements(store.GREP_SIZES)) == 8 and sorted(read()) == keys
    # With a term: the batch's candidates from the page's last document on are sized again.
    fakes.sent.clear()
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=100)
    assert [f.source_uri for f in found.lines] == uris and found.after is None
    assert len(fakes.statements(store.GREP_TERMS)) == 2 and sorted(read()) == keys
    # A document larger than the page is read alone.
    for rows in docs.values():
        for r in rows:
            r["size"] = 5000
    fakes.sent.clear()
    found = await app.grep("acme", ["docs"], frozenset({ANA}), "needle", limit=100)
    assert [f.source_uri for f in found.lines] == uris
    pages = [len(p["g_docs"]) for _, sql, p, _ in fakes.sent if sql.startswith(store.GREP)]
    assert pages == [1] * 8


async def test_a_served_text_is_counted_as_main_counts_hidden_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A text whose spans do not verify is served whole and counted stale; a person's read
    with hidden text that lists passages is counted too."""
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    counted: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        metrics, "record_hidden_read", lambda *, op, stale: counted.append((op, stale))
    )
    text = "hello\nsecret\n"
    good = _span(text, "secret", "markup_comment")
    spans = [HiddenSpan(hidden_text.passage_sha256("other"), *astuple(good)[1:])]

    def opened(entry: Entry, head: Any, rows: Any, source: Any) -> list[Segment]:
        return [_text(0, text, 0, spans=spans)]

    monkeypatch.setattr(app, "_opened", opened)
    uri = "doc://1"
    fakes.rows[1] = [_wide(NS, 1, text)]
    grep_answer = _grep_statements(fakes.rows)

    def answer(shard: int, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return fakes.rows[shard] if sql.startswith(store.GET) else grep_answer(shard, sql, params)

    fakes.answer = answer
    got = await app.get("acme", "docs", uri, frozenset({ANA}))
    assert got.document is not None and got.document.text == text
    found = await app.grep("acme", ["docs"], frozenset({ANA}), "secret")
    assert [f.text for f in found.lines] == ["secret"]
    assert counted == [("knowledge.get", True), ("knowledge.grep", True)]
    # Spans that verify: a default read cuts the passage and counts nothing; a person's read
    # with hidden text keeps it and is counted.
    spans[0] = good
    counted.clear()
    got = await app.get("acme", "docs", uri, frozenset({ANA}))
    assert got.document is not None and "secret" not in got.document.text and counted == []
    monkeypatch.setattr(document_rules, "require_person", lambda act, **kw: None)
    got = await app.get("acme", "docs", uri, frozenset({ANA}), include_hidden=True)
    assert got.document is not None and got.document.text == text
    await app.grep("acme", ["docs"], frozenset({ANA}), "secret", include_hidden=True)
    assert counted == [("knowledge.get", False), ("knowledge.grep", False)]

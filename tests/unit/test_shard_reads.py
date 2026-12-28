"""A content namespace's reads by address on its shards
(server/knowledge/{domain,store,app}/shard_reads.py, server/knowledge/store/shard_heads.py).
On clickhouse-local: get's one statement decides access from the newest head whatever
version it serves and reads that version's segments; list's window passes heads in key
order under the withholding terms; grep's narrowing finds the documents whose readable
postings hold a branch's terms, and its text statement reads documents by posting key or a
window; the head functions answer their Postgres twins' shapes. On fakes: statement counts,
the merge of shards' windows, a moved namespace's retry, a restoring one's coverage, and
`include_hidden` refused before any read. tests/integration/test_shard_reads_pg.py runs the
reads on ClickHouse and Postgres."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch, content_directory
from server.core.content_directory import Entry, Resolution, ShardRange
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.app import access_scope
from server.knowledge.app import content_search as search_app
from server.knowledge.app import shard_reads as app
from server.knowledge.app.copy_freshness import StampsUnread
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import shard_reads as domain
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    AccessScope,
    BitmapRow,
    HeadTerms,
    copy_list,
    stored_form,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.shard_reads import Window
from server.knowledge.store import shard_heads
from server.knowledge.store import shard_reads as store
from server.knowledge.store.content_search import HeadCheck, Placed
from server.knowledge.store.shard_reads import ListFilter, Pick, ShardRows
from server.settings import settings
from tests.unit.test_content_search import (
    G_ANA,
    G_BOB,
    SearchShard,
    _head,
    _segment,
    needs_ch,
)
from tests.unit.test_vector_leg import ANA, BOB, NS, ORG, _bitmaps, _doc


@pytest.fixture(name="shard")
def shard_fixture(tmp_path: Path) -> SearchShard:
    return SearchShard(tmp_path)


PLACED = {"org_id": ORG, "ns_id": NS, "generation": 1, "state": "active", "cell": 0}
MEMBER = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme", "namespace": "docs"}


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
        ],
    )
    client: Any = shard

    async def got(
        doc: int, who: bytes, pick: Pick | None = None, terms: HeadTerms | None = None
    ) -> list[dict[str, Any]]:
        scope = _scope(who, terms=terms)
        sql, params = store.get_sql(ORG, NS, _doc(doc), scope, HeadCheck(), pick or Pick())
        assert sql.startswith(store.GET)
        answer = await store.run(client, sql, params, store.get_settings("q1"))
        assert answer.placed == {NS: Placed(1, "active")}
        return answer.rows

    rows = await got(1, BOB)
    assert [(r["content_version"], r["chunk"]) for r in rows] == [(12, 0)]
    assert rows[0]["visible"] == [7] and rows[0]["state"] == "live"
    assert rows[0]["doc_key_hex"] == _doc(1).hex().upper()
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "query_id": "q1"}
    # Ana is not in the newest head's group: neither the current version nor an earlier
    # revision is served to her, though the earlier version's own head was hers.
    assert await got(1, ANA) == []
    assert await got(1, ANA, Pick(revision=1)) == []
    # Bob reads revision 1 from its own head, with the newest head's shown passages.
    rows = await got(1, BOB, Pick(revision=1))
    assert sorted(r["chunk"] for r in rows) == [0, 1]
    assert {(r["content_version"], r["revision"], tuple(r["visible"])) for r in rows} == {
        (11, 1, (7,))
    }
    # As of a time before any head was written, nothing was live; as of a later time, the
    # version live then.
    assert await got(1, BOB, Pick(known_as_of=datetime.now(UTC) - timedelta(days=1))) == []
    later = await got(1, BOB, Pick(known_as_of=datetime.now(UTC) + timedelta(days=1)))
    assert [r["content_version"] for r in later] == [12]
    # An erased document is served by no read.
    assert await got(2, ANA) == [] and await got(2, ANA, Pick(deleted=True)) == []
    # A deleted one only to a read that keeps deleted documents.
    assert await got(3, ANA) == []
    assert [r["state"] for r in await got(3, ANA, Pick(deleted=True))] == ["deleted"]
    # A withheld tag leaves the head out.
    assert len(await got(4, ANA)) == 1
    assert await got(4, ANA, terms=HeadTerms(tags=frozenset({"secret"}))) == []


@needs_ch
async def test_a_namespace_with_no_row_answers_its_placement_alone(shard: SearchShard) -> None:
    shard.insert("placement", [{**PLACED, "state": "restoring"}])
    sql, params = store.get_sql(ORG, NS, _doc(1), _scope(ANA), HeadCheck(), Pick())
    answer = await store.run(shard, sql, params, store.get_settings())  # type: ignore[arg-type]
    assert answer.placed == {NS: Placed(1, "restoring")} and answer.rows == []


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
        answer = await store.run(client, sql, params, store.list_settings("q2"))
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
    assert (await listed(ListFilter(tags=("secret",))))[0] == [3]
    assert (await listed(terms=HeadTerms(tags=frozenset({"secret"}))))[0] == [1, 5, 6]
    # A window of three past doc 1 reads docs 2 to 4 and passes doc 3 alone; a limit of one
    # keeps the first passing head and the window's last.
    assert await listed(after=1, window=3) == ([3], 4, 3)
    assert await listed(limit=1) == ([1], 6, 6)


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
    ) -> list[int]:
        sql, params = store.grep_terms_sql(
            ORG, [NS], _scope(ANA), branches, start=start, inclusive=inclusive, limit=limit
        )
        assert sql.startswith(store.GREP_TERMS)
        answer = await store.run(client, sql, params, store.grep_settings())
        assert answer.placed == {NS: Placed(1, "active")}
        return [int(r["doc_key8"]) for r in answer.rows]

    both = frozenset({alpha, beta})
    assert await found([both]) == [1, 5]
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "optimize_aggregation_in_order": 1}
    assert await found([both, frozenset({gamma})]) == [1, 4, 5]
    assert await found([both], start=(NS, 1), inclusive=False) == [5]
    assert await found([both], start=(NS, 5)) == [5]
    assert await found([both, frozenset({gamma})], limit=2) == [1, 4]


@needs_ch
async def test_grep_text_reads_documents_by_posting_key_or_a_window_with_their_segments(
    shard: SearchShard,
) -> None:
    _members(shard)
    shard.insert(
        "heads",
        [_head(1), _head(2, group=G_BOB), _head(3), _head(3, version=2, state="deleted"), _head(4)],
    )
    shard.insert("segments", [_segment(1, 0, 0, 10), _segment(1, 1, 10, 20), _segment(4, 0, 0, 5)])
    client: Any = shard

    async def read(**kw: Any) -> tuple[dict[int, list[int]], int, int]:
        sql, params = store.grep_sql(ORG, [NS], _scope(ANA), HeadCheck(), **kw)
        assert sql.startswith(store.GREP)
        answer = await store.run(client, sql, params, store.grep_settings())
        docs: dict[int, list[int]] = {}
        for r in answer.rows:
            if r["passed"]:
                docs.setdefault(_number(r), []).append(int(r["chunk"]))
        [last] = {(_number(r), int(r["scanned"])) for r in answer.rows if r["last"]}
        return {d: sorted(c) for d, c in docs.items()}, *last

    # By posting key: doc 2 is bob's and doc 3 deleted, so docs 1 and 4 pass.
    keys = [(NS, postings.doc_key8(_doc(n))) for n in (1, 2, 3, 4)]
    assert await read(docs=keys) == ({1: [0, 1], 4: [0]}, 4, 4)
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "optimize_aggregation_in_order": 1}
    # A window of two from doc 2 reads docs 2 and 3, and passes neither.
    assert await read(start=(NS, _doc(2)), window=2) == ({}, 3, 2)
    assert await read(start=(NS, _doc(3)), inclusive=False, window=2) == ({4: [0]}, 4, 1)


# -- the domain ---------------------------------------------------------------------------


def _text(chunk: int, text: str, at: int, *, passage: int = 0, reason: str = "") -> Segment:
    return Segment(
        chunk, 4, at, at + len(text), text, hidden=int(bool(passage)), hidden_reason=reason,
        hidden_passage=passage,
    )  # fmt: skip


def test_served_text_cuts_hidden_chunks_unless_shown_or_asked_for() -> None:
    found = [
        _text(0, "one\n", 0),
        _text(1, "two\n", 4, passage=7, reason="low_contrast"),
        _text(2, "three\n", 8, passage=7, reason="low_contrast"),
        _text(3, "four\n", 14),
    ]
    # The two chunks of passage 7 are one span, cut whole.
    cut = domain.served(found, [], include_hidden=False)
    assert (cut.text, cut.omitted, cut.cuts) == ("one\nfour\n", 1, ((4, 14),))
    shown = domain.served(found, [7], include_hidden=False)
    assert shown.text == "one\ntwo\nthree\nfour\n" and shown.omitted == 0
    asked = domain.served(found, [], include_hidden=True)
    assert asked.text == shown.text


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
    found = await shard_heads.heads("acme", "docs", [a, b, gone])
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
    lists = await shard_heads.head_lists("acme", "docs", [a, b])
    # Head a's source read its list at no time with an offset: an unread copy.
    assert lists == {a: copy_list(stored_form(AccessList(emails=("ana@example.com",))), "")}
    assert "ana@example.com" in lists[a]
    revisions = await shard_heads.head_revisions("acme", "docs", {a: 0, b: 0})
    assert (revisions[a].version, revisions[a].revision, revisions[b].deleted) == (102, 2, True)
    hashes = await shard_heads.head_hashes("acme", "docs", {a: 102, b: 0})
    assert hashes[a].content_sha256 == "" and hashes[a].version == 102
    assert (await shard_heads.head_hashes("acme", "docs", {a: 101}))[a].content_sha256 == "h2"
    assert all(s[0].startswith(shard_heads.HEADS) for s in shard.sent)
    assert all(s[1] == ch.SHARD_KEYED_READ for s in shard.sent)
    # A restoring namespace refuses rather than answer without its heads.
    shard.insert("placement", [{**PLACED, "generation": 1, "state": "restoring"}])
    shard.run("OPTIMIZE TABLE placement FINAL")
    with pytest.raises(BackendUnavailableError):
        await shard_heads.heads("acme", "docs", [a])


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


class _Reads:
    """The reads' stores as fakes: the directory, the access scope, and each shard's
    statements, answered by `answer(shard, sql, params)`, recorded with their shard."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, entries: Sequence[Entry]) -> None:
        self.entries = list(entries)
        self.resolved: list[int] = []
        self.sent: list[tuple[int, str, dict[str, Any]]] = []
        self.placed: dict[int, Placed] = {}
        self.rows: dict[int, list[dict[str, Any]]] = {}
        self.keys = 0
        search_app.reset()

        async def shard_scope(org: str, asked: Any, principals: Any, **kw: Any) -> AccessScope:
            return AccessScope(
                principals, {ns: HeadTerms() for ns in asked.values()}, frozenset(asked.values())
            )

        async def run(client: Any, sql: str, params: Any, settings: Any) -> ShardRows:
            shard = int(client)
            self.sent.append((shard, sql, dict(params)))
            placed = {
                ns: self.placed.get(ns, Placed(1, "active")) for ns in params["ns"]
            }  # fmt: skip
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
        monkeypatch.setattr(app, "_opened", opened)

    def statements(self, marker: str) -> list[int]:
        return [shard for shard, sql, _ in self.sent if sql.startswith(marker)]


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
        "passed": 1,
        "last": 0,
        "scanned": 0,
        "rank": 1,
        "text": f"line of doc {doc}\n",
        **columns,
    }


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
    assert got.coverage == []
    # A restoring namespace is left out and named.
    fakes.placed[NS] = Placed(1, "restoring")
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
    fakes.placed[NS] = Placed(2, "active")
    with pytest.raises(BackendUnavailableError) as refused:
        await app.get("acme", "docs", "doc://one", frozenset({ANA}))
    assert refused.value.extra["reason"] == "namespace_moved"
    # One resolve for the scope, then the read's own two.
    assert len(fakes.resolved) == 3 and len(fakes.statements(store.GET)) == 2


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
    fakes.rows[1] = [_row(NS, 1, source_uri="doc://one")]
    admitted: list[bool] = []

    async def lists(client: Any, org_id: int, ns_id: int, groups: Any) -> dict[Any, Any]:
        return {}

    async def mirror_admitted(plan: Any, name: str, copies: Any, found: Any, **kw: Any) -> Any:
        assert name == mirror and not kw["shown"]
        return frozenset(copies) if admitted else frozenset()

    monkeypatch.setattr(access_scope, "group_lists", lists)
    monkeypatch.setattr(access_scope, "mirror_admitted", mirror_admitted)
    plan: Any = object()
    assert (await app.get("acme", mirror, "doc://one", frozenset({ANA}))).document is None
    assert (
        await app.get("acme", mirror, "doc://one", frozenset({ANA}), mirror=plan)
    ).document is None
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


async def test_a_grep_narrows_once_a_shard_then_reads_a_page_with_one_key_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1, 2)])
    shard_of = fakes.entries[0].shard_of
    docs = {n: shard_of(_doc(n)) for n in range(1, 9)}
    for n, s in docs.items():
        fakes.rows.setdefault(s, []).append(_row(NS, n, text=f"a needle in {n}\nnone\n"))
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=100)
    # The narrowing goes to every shard of the namespace, the page to those holding a
    # document it found.
    assert sorted(fakes.statements(store.GREP_TERMS)) == [1, 2]
    assert sorted(fakes.statements(store.GREP)) == sorted(set(docs.values()))
    assert fakes.keys == 1
    assert [(f.source_uri, f.line) for f in found.lines] == [(f"doc://{n}", 1) for n in range(1, 9)]
    assert found.after is None and found.scanned == 8
    # A limit stops at the line after it, and the next page resumes there.
    found = await app.grep("acme", ["docs"], frozenset({ANA}), " needle ", limit=3)
    assert len(found.lines) == 3 and found.after == app.GrepPlace("docs", _doc(4), 0)


async def test_a_grep_with_no_term_pages_through_the_documents_in_key_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Reads(monkeypatch, [_entry("docs", NS, 1)])
    fakes.rows[1] = [_row(NS, n, text=f"x{n}\n", last=int(n == 3), scanned=3) for n in (1, 2, 3)]
    found = await app.grep("acme", ["docs"], frozenset({ANA}), "x", limit=10)
    assert not fakes.statements(store.GREP_TERMS) and fakes.statements(store.GREP) == [1]
    assert [f.source_uri for f in found.lines] == ["doc://1", "doc://2", "doc://3"]
    assert found.after is None

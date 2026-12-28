"""A content namespace's reads by address on its shards
(docs/architecture/content-shards.md#get-list-and-grep): `get`, `list_page` and `grep`.
Postgres mode only: ClickHouse-only and Loom Lite keep main's reads and never call this
module, and no namespace is served from it until the content tier's cutover routes
`knowledge.get`, `knowledge.list` and `knowledge.grep` here.

Each resolves its namespaces through the directory and the caller's access scope
(`access_scope.shard_scope`), refusing a strict caller whose withhold state was not read,
and sends its statements on the shards' search services (`store.shard_reads`), each read
hedged as a search's are (`content_search.hedged`). A get is one statement on the
document's shard and one Postgres statement for its source key; a list is one statement a
shard holding the namespace; a grep is one narrowing statement a shard, then a page at a
time one text statement a shard and one Postgres statement, matching in process. A
restoring namespace is left out and named in coverage; a moved one reads the directory
again once.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from server.core import content_directory, pg
from server.core.content_directory import Entry
from server.core.label_scope import LabelScope
from server.core.naming import is_mirror_name
from server.core.read_envelope import LegCoverage
from server.knowledge.app import access_scope, document_rules
from server.knowledge.app.content_search import hedged
from server.knowledge.app.grep import GREP_DEADLINE_S, passage_lines
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import content_postings, content_seal, grep_match, segments
from server.knowledge.domain import shard_reads as domain
from server.knowledge.domain.access_groups import AccessScope, MirroredCopy
from server.knowledge.domain.content_seal import SourceKey, doc_address
from server.knowledge.domain.grep_match import DocText, Found, Mode
from server.knowledge.domain.hidden_text import ServedPassage
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.shard_reads import Window
from server.knowledge.store import shard_reads as store
from server.knowledge.store import source_keys
from server.knowledge.store.content_search import HeadCheck
from server.knowledge.store.shard_reads import ListFilter, Pick, ShardRows
from server.memory.domain.provenance import fenced_class
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

# The hedging kinds of these reads' statements (`content_search.answer_times`).
GET: Final = "get"
LIST: Final = "list"
GREP_TERMS: Final = "grep_terms"
GREP: Final = "grep"
# `knowledge.get`'s budget shape for a content namespace (`OP_SHAPE_BUDGETS_P99_MS`).
GET_SHAPE: Final = "content"


@dataclass(frozen=True)
class ContentDocument:
    """A document as a get serves it: its head's plain columns and its served text, the
    hidden passages it lists and how many it left out."""

    namespace: str
    source_uri: str
    title: str
    tags: tuple[str, ...]
    revision: int
    content_version: int
    content_sha256: str
    state: str  # live, or superseded or deleted for a history read
    source_link: str
    source_class: str
    author_kind: str
    actor: str
    user_id: str
    agent: str
    session_id: str
    ins_time: datetime
    text: str
    passages: tuple[ServedPassage, ...]
    omitted: int


@dataclass(frozen=True)
class ContentGet:
    document: ContentDocument | None
    coverage: list[LegCoverage]


@dataclass(frozen=True)
class ListedDocument:
    """A document as a list serves it: its newest head's plain columns."""

    source_uri: str
    title: str
    tags: tuple[str, ...]
    revision: int
    content_version: int
    deleted: bool
    user_id: str
    agent: str
    source_class: str
    ins_time: datetime


@dataclass(frozen=True)
class ContentListing:
    """A list's page, in key order, and the document key it reads past next (None: the
    namespace's last head was read). A page the caller's access thinned is short with a
    next key."""

    documents: list[ListedDocument]
    after: bytes | None
    coverage: list[LegCoverage]


async def _scope(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    *,
    audience: Collection[str],
    strict: bool,
    fetched: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, Entry], AccessScope, tuple[str, ...]]:
    """The readable namespaces' rows by name, the request's access scope, and the
    namespaces the directory leaves out (restoring or dropping)."""
    resolution = await content_directory.resolve(org, namespaces)
    asked = {name: e.ns_id for name, e in resolution.placed.items()}
    scope = await access_scope.shard_scope(
        org, asked, principals, audience=audience, strict=strict, fetched=fetched
    )
    entries = {n: e for n, e in resolution.placed.items() if e.ns_id in scope.terms}
    return entries, scope, resolution.left_out


def _coverage(left_out: Collection[str]) -> list[LegCoverage]:
    left = content_directory.left_out_coverage(sorted(left_out))
    return [left] if left is not None else []


def _segment_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "chunk": row["chunk"],
        "chunk_count": row["chunk_count"],
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "enc": base64.b64decode(str(row["enc"])),
        "hidden": row["hidden"],
        "hidden_reason": row["hidden_reason"],
        "hidden_passage": row["hidden_passage"],
    }


def _key_ref(namespace: str, head: Mapping[str, Any]) -> source_keys.SourceKeyRef:
    return (namespace, head["source_id"], int(head["key_no"]))


async def _source_keys(
    org: str, refs: Collection[source_keys.SourceKeyRef]
) -> dict[source_keys.SourceKeyRef, SourceKey]:
    """The source keys `refs` name, in one Postgres statement."""
    if not refs:
        return {}
    async with pg.connection() as conn:
        return await source_keys.read_keys(conn, org, refs)


def _opened(
    entry: Entry,
    head: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    source: SourceKey | None,
) -> list[Segment] | None:
    """A version's segments, opened under its document key: None when its head holds no
    key or its source key was deleted (both erased), or its rows are not each of its chunks
    once from 0, so the version reads as missing."""
    found = [r for r in rows if r["chunk_count"]]
    if not head["wrapped_key"] or source is None or not found:
        return None
    wrap_key, _ = content_seal.subkeys(source)
    document_key = content_seal.unwrap(wrap_key, bytes.fromhex(str(head["wrapped_key"])))
    doc_key = bytes.fromhex(str(head["doc_key_hex"]))
    opened = segments.opened(
        [_segment_row(r) for r in found],
        document_key,
        entry.org_id,
        entry.ns_id,
        doc_key,
        int(head["content_version"]),
    )
    return opened if segments.whole(opened, len(opened)) else None


async def _mirror_kept(
    entry: Entry, shard: int, head: Mapping[str, Any], plan: ReadPlan | None
) -> bool:
    """Whether a mirrored copy's stored list admits the plan's reader now
    (`access_scope.mirror_admitted`, as a read by address); none without a plan."""
    if plan is None:
        return False
    client = await content_directory.search_client(shard)
    group = bytes(head["access_group"])
    lists = await access_scope.group_lists(client, entry.org_id, entry.ns_id, [group])
    copy = {b"": MirroredCopy(group, str(head["access_checked_at"]))}
    admitted = await access_scope.mirror_admitted(plan, entry.namespace, copy, lists, shown=False)
    return b"" in admitted


# -- knowledge.get ------------------------------------------------------------------------


async def get(
    org: str,
    namespace: str,
    source_uri: str,
    principals: frozenset[bytes],
    *,
    revision: int | None = None,
    known_as_of: datetime | None = None,
    include_superseded: bool = False,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
    mirror: ReadPlan | None = None,
) -> ContentGet:
    """The document at `source_uri` of `namespace` of `org`, the token's org, as a caller
    of `principals` reads it: the current version (a deleted one too,
    `include_superseded`), the newest of `revision`, or the one live at `known_as_of`. The
    document's newest head decides access whatever version is served, its `hidden_visible`
    the passages shown. `include_hidden` is refused before any read unless a person asks
    over HTTP. `strict`: refuse a caller whose withhold state of the address was not read.
    `mirror`: the mirror leg's plan, without which a mirrored copy is not served. One
    statement on the document's shard and one Postgres statement for its source key."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    note_budget_shape(GET_SHAPE)
    doc_key = doc_address(source_uri)
    entries, scope, left_out = await _scope(
        org,
        [namespace],
        principals,
        audience=audience,
        strict=strict,
        fetched={namespace: [source_uri]},
    )
    if namespace not in entries:
        return ContentGet(None, _coverage(left_out))
    check = HeadCheck(labels, include_hidden, shared_only)
    pick = Pick(revision, known_as_of, include_superseded)

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.get_sql(entry.org_id, entry.ns_id, doc_key, scope, check, pick)
        return await hedged(
            shard, GET, lambda client, qid: store.run(client, sql, params, store.get_settings(qid))
        )

    read = await store.read_shards(
        org, [namespace], statement, shards=lambda e: {e.shard_of(doc_key)}
    )
    coverage = _coverage(read.left_out)
    rows = read.all_rows()
    entry = read.entries.get(namespace)
    if entry is None or not rows:
        return ContentGet(None, coverage)
    head = rows[0]
    if is_mirror_name(namespace) and not await _mirror_kept(
        entry, entry.shard_of(doc_key), head, mirror
    ):
        return ContentGet(None, coverage)
    ref = _key_ref(namespace, head)
    keys = await _source_keys(org, {ref} if head["wrapped_key"] else set())
    opened = _opened(entry, head, rows, keys.get(ref))
    if opened is None:
        return ContentGet(None, coverage)
    text = domain.served(opened, head["visible"], include_hidden=include_hidden)
    document = ContentDocument(
        namespace=namespace,
        source_uri=str(head["source_uri"]),
        title=str(head["title"]),
        tags=tuple(head["tags"] or ()),
        revision=int(head["revision"]),
        content_version=int(head["content_version"]),
        content_sha256=str(head["content_sha256"]),
        state=str(head["state"]),
        source_link=str(head["source_link"]),
        source_class=fenced_class(str(head["source_class"])),
        author_kind=str(head["author_kind"]),
        actor=str(head["actor"]),
        user_id=str(head["user_id"]),
        agent=str(head["agent"]),
        session_id=str(head["session_id"]),
        ins_time=head["ins_time"],
        text=text.text,
        passages=text.passages,
        omitted=text.omitted,
    )
    return ContentGet(document, coverage)


# -- knowledge.list -----------------------------------------------------------------------


def _listed(row: Mapping[str, Any]) -> ListedDocument:
    return ListedDocument(
        source_uri=str(row["source_uri"]),
        title=str(row["title"]),
        tags=tuple(row["tags"] or ()),
        revision=int(row["revision"]),
        content_version=int(row["content_version"]),
        deleted=row["state"] != "live",
        user_id=str(row["user_id"]),
        agent=str(row["agent"]),
        source_class=fenced_class(str(row["source_class"])),
        ins_time=row["ins_time"],
    )


def _window(rows: Sequence[Mapping[str, Any]], window: int, *, limit: int) -> Window[bytes]:
    """A shard's list window: its passing rows within `limit`, its last key read, and
    whether it read all `window` heads it could."""
    last = next((r for r in rows if r["last"]), None)
    return Window(
        [r for r in rows if r["passed"] and int(r["rank"]) <= limit],
        bytes.fromhex(str(last["doc_key_hex"])) if last is not None else None,
        last is not None and int(last["scanned"]) >= window,
    )


async def list_page(
    org: str,
    namespace: str,
    principals: frozenset[bytes],
    *,
    limit: int = 50,
    after: bytes | None = None,
    prefixes: Sequence[str] = (),
    tags: Sequence[str] = (),
    include_superseded: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
) -> ContentListing:
    """A page of `namespace`'s documents past the document key `after`, in key order, as a
    caller of `principals` reads them: live ones (deleted ones too, `include_superseded`)
    whose newest head passes the head check, under one of `prefixes` and carrying one of
    `tags` when given. One statement a shard holding the namespace, each reading
    `knowledge_content_list_scan_heads` heads from `after`; the page ends at the least last
    key of a shard whose window was full."""
    entries, scope, left_out = await _scope(
        org, [namespace], principals, audience=audience, strict=strict
    )
    if namespace not in entries:
        return ContentListing([], None, _coverage(left_out))
    check = HeadCheck(labels, False, shared_only)
    keep = ListFilter(include_superseded, tuple(prefixes), tuple(tags))
    window = settings.knowledge_content_list_scan_heads

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.list_sql(
            entry.org_id,
            [entry.ns_id],
            scope,
            check,
            keep,
            after=(entry.ns_id, after) if after is not None else None,
            limit=limit,
            window=window,
        )
        return await hedged(
            shard,
            LIST,
            lambda client, qid: store.run(client, sql, params, store.list_settings(qid)),
        )

    read = await store.read_shards(org, [namespace], statement)
    windows = [_window(rows, window, limit=limit) for rows in read.rows.values()]
    rows, cut = domain.merged(windows, lambda r: bytes.fromhex(str(r["doc_key_hex"])))
    page = rows[:limit]
    if len(page) == limit:
        cut = bytes.fromhex(str(page[-1]["doc_key_hex"]))
    return ContentListing([_listed(r) for r in page], cut, _coverage(read.left_out))


# -- knowledge.grep -----------------------------------------------------------------------

# A place's line past every line of its document: the next page starts after it.
PAST: Final = -1


@dataclass(frozen=True)
class GrepPlace:
    """Where a grep resumes: the document of `namespace` at `doc_key`, after its line
    `line` (0: from its first line; `PAST`: from the document after it)."""

    namespace: str
    doc_key: bytes
    line: int


@dataclass(frozen=True)
class ContentGrep:
    """A grep's matching lines in key order, at most its limit, where the next page starts
    (None: no document is left), and how many documents it scanned."""

    lines: list[Found]
    after: GrepPlace | None
    scanned: int
    coverage: list[LegCoverage]


@dataclass
class _Grep:
    """A grep's request, and the namespaces its reads left out so far."""

    org: str
    entries: dict[str, Entry]
    scope: AccessScope
    check: HeadCheck
    left_out: set[str]


# A document a grep page read: its namespace's row, its key and its rows, the first holding
# its head.
_Doc = tuple[Entry, bytes, list[dict[str, Any]]]
# A document grep's narrowing found: its (ns_id, posting key) and the shard holding it.
_Candidate = tuple[tuple[int, int], int]


async def _narrow(
    g: _Grep, branches: Sequence[frozenset[int]], start: tuple[int, int] | None, inclusive: bool
) -> tuple[list[_Candidate], tuple[int, int] | None]:
    """One narrowing statement a shard, all at once: the documents from `start` whose
    postings hold a branch's terms, in key order up to the least last key of a shard that
    found `knowledge_content_grep_candidates` of them, and that cut (None: none did)."""
    limit = settings.knowledge_content_grep_candidates

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        sql, params = store.grep_terms_sql(
            held[0].org_id,
            [e.ns_id for e in held],
            g.scope,
            branches,
            start=start,
            inclusive=inclusive,
            limit=limit,
        )
        return await hedged(
            shard,
            GREP_TERMS,
            lambda client, qid: store.run(client, sql, params, store.grep_settings(qid)),
        )

    read = await store.read_shards(g.org, list(g.entries), statement)
    g.left_out |= set(read.left_out)
    windows = []
    for shard, rows in read.rows.items():
        keys = sorted({(int(r["ns_id"]), int(r["doc_key8"])) for r in rows})
        windows.append(
            Window([(k, shard) for k in keys], keys[-1] if keys else None, len(rows) >= limit)
        )
    return domain.merged(windows, lambda c: c[0])


async def _texts(
    g: _Grep,
    start: tuple[int, bytes] | None,
    inclusive: bool,
    candidates: Sequence[_Candidate] = (),
) -> tuple[list[_Doc], tuple[int, bytes] | None]:
    """One text statement a shard, all at once: of the shards holding `candidates`, their
    documents; with none, the next `knowledge_content_grep_page_documents` documents from
    `start` on every shard. The passing documents in key order up to the least last key of
    a shard whose window was full, and that cut (None: each shard's documents were read)."""
    window = settings.knowledge_content_grep_page_documents
    wanted: dict[int, list[tuple[int, int]]] = {}
    for found, shard in candidates:
        wanted.setdefault(shard, []).append(found)

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        ns_ids = [e.ns_id for e in held]
        sql, params = store.grep_sql(
            held[0].org_id,
            ns_ids,
            g.scope,
            g.check,
            docs=[k for k in wanted.get(shard, ()) if k[0] in ns_ids],
            start=start,
            inclusive=inclusive,
            window=window,
        )
        return await hedged(
            shard,
            GREP,
            lambda client, qid: store.run(client, sql, params, store.grep_settings(qid)),
        )

    def shards(e: Entry) -> set[int]:
        return {s for s, keys in wanted.items() if any(k[0] == e.ns_id for k in keys)}

    read = await store.read_shards(
        g.org, list(g.entries), statement, shards=shards if candidates else None
    )
    g.left_out |= set(read.left_out)
    by_id = {e.ns_id: e for e in g.entries.values()}
    windows: list[Window[tuple[int, bytes]]] = []
    docs: dict[tuple[int, bytes], _Doc] = {}
    for rows in read.rows.values():
        last = next((r for r in rows if r["last"]), None)
        end = (int(last["ns_id"]), bytes.fromhex(str(last["doc_key_hex"]))) if last else None
        full = not candidates and last is not None and int(last["scanned"]) >= window
        windows.append(Window([], end, full))
        for r in rows:
            key = (int(r["ns_id"]), bytes.fromhex(str(r["doc_key_hex"])))
            # A posting key's range may hold documents before the place a page resumes at.
            if r["passed"] and (start is None or key > start or (inclusive and key == start)):
                docs.setdefault(key, (by_id[key[0]], key[1], []))[2].append(r)
    keys, cut = domain.merged([*windows, Window(sorted(docs), None, False)], lambda k: k)
    return [docs[k] for k in keys], cut


async def _doc_texts(g: _Grep, docs: Sequence[_Doc]) -> list[DocText]:
    """The page's documents' served text: one Postgres statement reads their source keys,
    and each is opened and cut as a get cuts it. A document whose key is gone or whose
    rows are not all there is passed over and not counted."""
    refs = {_key_ref(e.namespace, rows[0]) for e, _, rows in docs if rows[0]["wrapped_key"]}
    keys = await _source_keys(g.org, refs)
    out = []
    for entry, _, rows in docs:
        head = rows[0]
        uri = str(head["source_uri"])
        opened = _opened(entry, head, rows, keys.get(_key_ref(entry.namespace, head)))
        if opened is None:
            out.append(DocText(entry.namespace, uri, b"", hit=False, counted=False))
            continue
        s = domain.served(opened, head["hidden_visible"], include_hidden=g.check.include_hidden)
        out.append(
            DocText(
                entry.namespace,
                uri,
                s.text.encode(),
                hit=True,
                hidden=passage_lines(s.text, s.passages),
                source_class=fenced_class(str(head["source_class"])),
            )
        )
    return out


@dataclass
class _Pages:
    """A grep's pages from `start` (past it unless `inclusive`): the narrowed documents
    `branches` find, a page of them at a time, narrowing again past the last once they run
    out while a shard had more; or, with no branch, every document in key order."""

    g: _Grep
    branches: list[frozenset[int]] | None
    start: tuple[int, bytes] | None = None
    inclusive: bool = True
    candidates: list[_Candidate] = field(default_factory=list)
    narrowed: tuple[int, int] | None = None
    read: bool = False

    async def next(self) -> tuple[list[_Doc], tuple[int, bytes] | None] | None:
        """The next page's passing documents and the key the page after it starts past
        (None: no page after it); None when no document is left."""
        if self.branches is None:
            self.read = True
            return await _texts(self.g, self.start, self.inclusive)
        if not self.candidates:
            if self.read and self.narrowed is None:
                return None
            at = None
            if self.start is not None:
                at = (self.start[0], content_postings.doc_key8(self.start[1]))
            self.candidates, self.narrowed = await _narrow(
                self.g, self.branches, at, self.inclusive
            )
            if not self.candidates:
                return None
        self.read = True
        size = settings.knowledge_content_grep_page_documents
        batch, self.candidates = self.candidates[:size], self.candidates[size:]
        docs, _ = await _texts(self.g, self.start, self.inclusive, batch)
        if not self.candidates and self.narrowed is None:
            return docs, None
        # The next page starts past every key the last posting key names.
        (ns_id, key8), _ = batch[-1]
        return docs, (ns_id, content_postings.full_keys(key8)[1])


async def grep(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    pattern: str,
    *,
    mode: Mode = "literal",
    ignore_case: bool = False,
    limit: int = 100,
    context: int = 0,
    after: GrepPlace | None = None,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
) -> ContentGrep:
    """The lines of `namespaces`' live documents matching `pattern`, in key order from
    `after`, at most `limit`, each with `context` lines either side, as a caller of
    `principals` reads them, numbered in each document's served text. When the pattern
    requires whole words, one narrowing statement a shard finds the documents whose
    postings hold them (`shard_reads.grep_terms`) and the pages read those; otherwise the
    pages read every document in key order. A page is one text statement a shard and one
    Postgres statement; no page starts after `GREP_DEADLINE_S`. `include_hidden` is refused
    before any read unless a person asks over HTTP."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    matcher = grep_match.build(pattern, mode, ignore_case)
    branches = domain.grep_terms(pattern, mode, ignore_case)
    deadline = time.monotonic() + GREP_DEADLINE_S
    entries, scope, left_out = await _scope(
        org, namespaces, principals, audience=audience, strict=strict
    )
    g = _Grep(org, entries, scope, HeadCheck(labels, include_hidden, shared_only), set(left_out))
    if not entries:
        return ContentGrep([], None, 0, _coverage(left_out))
    pages = _Pages(g, branches)
    if after is not None and after.namespace in entries:
        pages.start = (entries[after.namespace].ns_id, after.doc_key)
        pages.inclusive = after.line != PAST
    resume = after.line if after is not None and pages.inclusive else 0
    found: list[Found] = []
    scanned = 0

    def answer(place: GrepPlace | None) -> ContentGrep:
        return ContentGrep(found[:limit], place, scanned, _coverage(g.left_out))

    def place_at(key: tuple[int, bytes], line: int) -> GrepPlace:
        return GrepPlace(next(n for n, e in entries.items() if e.ns_id == key[0]), key[1], line)

    while True:
        start, inclusive = pages.start, pages.inclusive
        if pages.read and time.monotonic() >= deadline and start is not None:
            return answer(place_at(start, 0 if inclusive else PAST))
        page = await pages.next()
        if page is None:
            return answer(None)
        docs, cut = page
        held = next((d for d in docs if inclusive and (d[0].ns_id, d[1]) == start), None)
        resumed = None
        if held is not None and resume:
            resumed = (held[0].namespace, str(held[2][0]["source_uri"]), resume)
        result = grep_match.scan_rows(
            await _doc_texts(g, docs),
            matcher,
            context=context,
            resume=resumed,
            room=limit + 1 - len(found),
            deadline=deadline,
        )
        found += result.found
        scanned += result.counted
        if result.stopped_by == "room":
            line = found[limit]
            keys = {(e.namespace, str(rows[0]["source_uri"])): k for e, k, rows in docs}
            key = (entries[line.namespace].ns_id, keys[(line.namespace, line.source_uri)])
            return answer(place_at(key, line.line - 1))
        if result.stopped_by == "deadline":
            entry, doc_key, _ = docs[result.documents]
            key = (entry.ns_id, doc_key)
            return answer(place_at(key, resume if held is not None and key == start else 0))
        if cut is None:
            return answer(None)
        pages.start, pages.inclusive, resume = cut, False, 0


__all__ = [
    "GET_SHAPE",
    "PAST",
    "ContentDocument",
    "ContentGet",
    "ContentGrep",
    "ContentListing",
    "GrepPlace",
    "ListedDocument",
    "get",
    "grep",
    "list_page",
]

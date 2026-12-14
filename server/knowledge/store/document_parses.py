"""`loom.document_parses`: what Loom derived from one revision of a document's text.

One row per document: its sections with their keys and hashes, its repository scope, its
frontmatter properties and the warnings its anchors drew. A reader trusts a record only
while it is current for the live document: `is_current` on a record read, and
`current_semi_join` as a term of a statement over the documents. Rows are written by the
holder of the document's claim, after the publish (`knowledge.app.anchoring.write_plans`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple, TypedDict, cast

from server.core.key_range import after_key_params, after_key_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.anchor_rows import version_after
from server.knowledge.domain.sections import SectionCol

TABLE = "loom.document_parses"
# not a setting: a record per document; one write or outline reads a handful
_RECORDS_MAX = 1_000
# The elements of an `md_links` tuple, in column order.
_LINK_FIELDS = ("section_key", "line", "raw", "target_namespace", "target_uri", "alt_uri")


class ParseRow(TypedDict):
    org: str
    namespace: str
    source_uri: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    doc_version: int
    revision: int
    content_sha256: str
    parse_version: int
    rules_digest: str
    inputs_sha256: str
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    auto_anchors: int
    sections: list[SectionCol]
    properties: dict[str, str]
    properties_skipped: list[str]
    fm_links: list[tuple[str, str]]
    # The links the document check follows (`md_links.DocLink.as_column`), in text order.
    md_links: list[tuple[str, int, str, str, str, str]]
    md_links_cut: int  # 1 when the text holds more links than `md_links` keeps
    fm_auto_anchors: int
    fm_check: int
    anchor_warnings: str
    link_warnings: str
    explicit_anchors: int
    parsed_at: datetime
    tombstoned_at: datetime | None
    version: int


class TextStamp(TypedDict):
    """The columns of a record that say which text it was parsed from (`is_current`)."""

    content_sha256: str
    doc_version: int
    tombstoned_at: datetime | None


def is_current(rec: TextStamp | None, *, content_sha256: str, version: int) -> bool:
    """Whether `rec` was parsed from the live document's text: not tombstoned, and the
    same `content_sha256` (or, for a record stored without one, the same version). Text
    identity only: a caller that needs a parse-version gate adds it."""
    if rec is None or rec["tombstoned_at"] is not None:
        return False
    if rec["content_sha256"]:
        return rec["content_sha256"] == content_sha256
    return rec["doc_version"] == version


def current_semi_join(
    params: dict[str, Any], *, org: str, namespaces: Sequence[str], where: str
) -> str:
    """`is_current` as a term of a statement over the documents: those of `org`'s
    `namespaces` whose current record also holds `where` (a predicate over the record's
    columns, its values already in `params`). It binds the org and namespaces it reads, so
    it needs no parameter of the statement it is nested in. Matching the text's hash keeps
    a document after a metadata-only write, which moves its version but leaves its hash; a
    document stored without a hash matches by version."""
    params["parsed_org"], params["parsed_ns"] = org, list(namespaces)
    records = (
        f"FROM {TABLE} FINAL WHERE org = {{parsed_org:String}}"
        " AND namespace IN {parsed_ns:Array(String)} AND tombstoned_at IS NULL"
        f" AND {where}"
    )
    return (
        "((namespace, source_uri, content_sha256) IN ("
        f"SELECT namespace, source_uri, content_sha256 {records} AND content_sha256 != '')"
        " OR (content_sha256 = '' AND (namespace, source_uri, version) IN ("
        f"SELECT namespace, source_uri, doc_version {records} AND content_sha256 = '')))"
    )


def property_terms(pairs: Mapping[str, str], params: dict[str, Any]) -> str:
    """A record predicate: its properties hold every pair of `pairs` exactly, a key it
    lacks never matching (not even an empty value); the pairs go into `params`."""
    terms = []
    for i, (key, value) in enumerate(sorted(pairs.items())):
        params[f"pk{i}"], params[f"pv{i}"] = key, value
        terms.append(
            f"mapContains(properties, {{pk{i}:String}})"
            f" AND properties[{{pk{i}:String}}] = {{pv{i}:String}}"
        )
    return " AND ".join(terms)


class Bounds(NamedTuple):
    """The `limit_exceeded` warnings of a record, each as stored (JSON), and the
    repository ids of its scope: some are served only to the scope's readers."""

    warnings: list[str]
    repo_ids: list[str]


@dataclass(frozen=True)
class PageParses:
    """What the parse records of a list page's live documents add to their rows, by
    (namespace, source_uri)."""

    # The anchor warning count of each document's live record, when counted.
    anchor_warnings: Mapping[tuple[str, str], int] = field(default_factory=dict)
    # The frontmatter properties of each document whose record is current for its text;
    # a document whose text is not parsed yet is absent.
    properties: Mapping[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    # The bounds each counted record met, when it met any.
    bounds: Mapping[tuple[str, str], Bounds] = field(default_factory=dict)


async def page_parses(
    org: str,
    heads: Mapping[tuple[str, str], tuple[str, int]],
    *,
    warnings: bool,
    ch: _CHClient | None = None,
) -> PageParses:
    """What the live records of the documents of `heads`, each mapped to its
    `(content_sha256, version)`, add to their list rows, in one point read: the
    properties of a record current for the document (`is_current`), and the anchor
    warnings of any live one when `warnings`, counted, with the bounds among them (else
    none, and their column is not read)."""
    if not heads:
        return PageParses()
    ch = ch or _default_client()
    counted = (
        "length(JSONExtractArrayRaw(anchor_warnings)) AS warnings, repo_ids,"
        " arrayFilter(w -> JSONExtractString(w, 'code') = 'limit_exceeded',"
        " JSONExtractArrayRaw(anchor_warnings)) AS bounds"
        if warnings
        else "0 AS warnings"
    )
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, tombstoned_at, properties,
               {counted}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": sorted(heads), "n": len(heads)},
    )
    counts: dict[tuple[str, str], int] = {}
    current: dict[tuple[str, str], dict[str, str]] = {}
    bounds: dict[tuple[str, str], Bounds] = {}
    for r in rows:
        key = (str(r["namespace"]), str(r["source_uri"]))
        if warnings:
            counts[key] = int(r["warnings"])
            if r["bounds"]:
                bounds[key] = Bounds(list(r["bounds"]), list(r["repo_ids"]))
        sha, version = heads[key]
        if is_current(cast(TextStamp, r), content_sha256=sha, version=version):
            current[key] = dict(r["properties"])
    return PageParses(counts, current, bounds)


async def records(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, ParseRow]:
    """source_uri -> the record of each of `uris` that has one, tombstones included (the
    write path carries section keys from it)."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT * FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND source_uri IN {{uris:Array(String)}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "ns": namespace, "uris": wanted, "n": min(len(wanted), _RECORDS_MAX)},
    )
    return {str(r["source_uri"]): _record(r) for r in rows}


def _record(row: dict[str, Any]) -> ParseRow:
    """A row read back, its named tuples (which the driver reads as dicts) as tuples."""
    row["sections"] = [SectionCol(**s) for s in row["sections"]]
    row["fm_links"] = [(str(link["kind"]), str(link["address"])) for link in row["fm_links"]]
    row["md_links"] = [tuple(link[k] for k in _LINK_FIELDS) for link in row["md_links"]]
    return cast(ParseRow, row)


async def sections_of_many(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[SectionCol]]:
    """(namespace, source_uri) -> the sections of each live record of `keys`, over
    documents of any namespaces, the keys bound a slice at a time."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, sections FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): [SectionCol(**c) for c in r["sections"]]
        for r in rows
    }


class SectionIndexRow(TypedDict):
    """What a read of marks needs of one live record: what decides its currency, its
    repository scope and how the document names it, and its sections."""

    content_sha256: str
    doc_version: int
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    sections: list[SectionCol]


async def section_index(
    org: str, docs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], SectionIndexRow]:
    """(namespace, source_uri) -> the live record of each of `docs` that has one, in point
    reads of a form field's worth of documents a statement; no properties, warnings or
    links are read."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, repo_ids, scope_via,
               scope_ref, sections
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": wanted, "n": len(wanted)},
        "docs",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): SectionIndexRow(
            content_sha256=str(r["content_sha256"]),
            doc_version=int(r["doc_version"]),
            repo_ids=list(r["repo_ids"]),
            scope_via=str(r["scope_via"]),
            scope_ref=str(r["scope_ref"]),
            sections=[SectionCol(**c) for c in r["sections"]],
        )
        for r in rows
    }


class Currency(TypedDict):
    """What decides whether a record is behind its document, read narrowly."""

    namespace: str
    source_uri: str
    content_sha256: str
    doc_version: int
    revision: int
    parse_version: int
    rules_digest: str
    inputs_sha256: str
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    tombstoned_at: datetime | None


async def currency(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], Currency]:
    """(namespace, source_uri) -> the currency of each record of `keys` that has one,
    tombstones included: no sections, properties or warnings. The keys are bound a slice
    at a time: a reconcile page of them is wider than one form field."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, revision, parse_version,
               rules_digest, inputs_sha256, repo_ids, scope_via, scope_ref, tombstoned_at
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {(str(r["namespace"]), str(r["source_uri"])): cast(Currency, r) for r in rows}


async def scoped_page(
    org: str,
    repo_id: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """Up to `batch` (namespace, source_uri) keys after `after` whose live record has
    `repo_id` in its scope, in key order."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri FROM {TABLE} FINAL WHERE org = {{org:String}}{since}"
        " AND has(repo_ids, {rid:String}) AND tombstoned_at IS NULL"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {"org": org, "rid": repo_id, "batch": int(batch), **after_key_params(after or ())},
    )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


REPOS_OF_NAMESPACES_MAX = 200  # not a setting: the repositories an inspect or list names


async def repos_of_namespaces(
    org: str,
    namespaces: Sequence[str],
    *,
    limit: int = REPOS_OF_NAMESPACES_MAX,
    ch: _CHClient | None = None,
) -> list[str]:
    """The repositories (ids) the live records of `namespaces` are scoped to, readable or
    not: the first `limit` by id, so a cut list is the same at every read."""
    if not namespaces:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT arrayJoin(repo_ids) AS repo_id FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)}"
        " AND tombstoned_at IS NULL ORDER BY repo_id LIMIT {limit:UInt32}",
        {"org": org, "ns": list(namespaces), "limit": int(limit)},
    )
    return [str(r["repo_id"]) for r in rows if r["repo_id"]]


def tombstone(row: ParseRow, at: datetime, *, actor: str) -> ParseRow:
    """A tombstone version of `row` written by `actor`: the document is gone; its next
    write parses again."""
    version = version_after(row["version"], at)
    return cast(ParseRow, {**row, "actor": actor, "tombstoned_at": at, "version": version})


async def insert(rows: Sequence[ParseRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` in one insert, visible to the next FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})


# A record is current for the live document when it holds the same text: the same
# content_sha256, or for a record stored without one the same version (`is_current`).
# `p` is the record, `d` the document row.
CURRENT_SQL = (
    "if(p.content_sha256 != '', p.content_sha256 = d.content_sha256, p.doc_version = d.version)"
)
_LIVE_DOCUMENTS = (
    "SELECT source_uri, {cols} FROM loom.documents FINAL WHERE org = {{org:String}}"
    " AND namespace = {{ns:String}}{one} AND superseded_at IS NULL"
)


def _one(column: str, source_uri: str) -> str:
    """The predicate that narrows a read to the one document a report names; '' for all."""
    return f" AND {column} = {{uri:String}}" if source_uri else ""


def _current_of_live(source_uri: str) -> str:
    """CURRENT_SQL as a semi-join on `p`, the records current for the namespace's live
    documents or for the one at `source_uri`: two key-prefix reads of light columns, never
    `content`, point reads for one document."""
    one = _one("source_uri", source_uri)
    return (
        "((p.content_sha256 != '' AND (p.source_uri, p.content_sha256) IN ("
        + _LIVE_DOCUMENTS.format(cols="content_sha256", one=one)
        + ")) OR (p.content_sha256 = '' AND (p.source_uri, p.doc_version) IN ("
        + _LIVE_DOCUMENTS.format(cols="version", one=one)
        + f"))){_one('p.source_uri', source_uri)}"
    )


class ParseCoverage(TypedDict):
    live: int  # live documents
    unparsed: int  # with no record current for their text
    before_links: int  # current, at a parse version before the links were stored
    links_cut: int  # current, at the links' parse version, holding more links than it keeps


async def parse_coverage(
    org: str,
    namespace: str,
    *,
    links_since: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> ParseCoverage:
    """The namespace's live documents (or the one at `source_uri`), how many have no
    record current for their text, how many have one older than `links_since`, and how
    many have one at `links_since` or later that holds fewer links than their text."""
    current = f"p.source_uri != '' AND {CURRENT_SQL}"
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS live,
               countIf(p.source_uri = '' OR NOT {CURRENT_SQL}) AS unparsed,
               countIf({current} AND p.parse_version < {{since:UInt16}}) AS before_links,
               countIf({current} AND p.parse_version >= {{since:UInt16}}
                       AND p.md_links_cut = 1) AS links_cut
        FROM (SELECT source_uri, version, content_sha256 FROM loom.documents FINAL
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND superseded_at IS NULL{_one("source_uri", source_uri)}) AS d
        LEFT JOIN (SELECT source_uri, doc_version, content_sha256, parse_version, md_links_cut
                   FROM {TABLE} FINAL
                   WHERE org = {{org:String}} AND namespace = {{ns:String}}
                     AND tombstoned_at IS NULL{_one("source_uri", source_uri)}) AS p
        ON p.source_uri = d.source_uri
        """,
        {"org": org, "ns": namespace, "uri": source_uri, "since": int(links_since)},
    )
    return ParseCoverage(
        live=int(row["live"]) if row else 0,
        unparsed=int(row["unparsed"]) if row else 0,
        before_links=int(row["before_links"]) if row else 0,
        links_cut=int(row["links_cut"]) if row else 0,
    )


async def warned(
    org: str,
    namespace: str,
    *,
    after_uri: str,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """(source_uri, anchor_warnings) of each document whose current record holds a
    warning, from `after_uri` on, in order, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT p.source_uri AS uri, p.anchor_warnings AS warnings
        FROM {TABLE} AS p FINAL
        WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}} AND p.tombstoned_at IS NULL
          AND p.anchor_warnings != '[]' AND {_current_of_live(source_uri)}
          AND p.source_uri >= {{after:String}}
        ORDER BY p.source_uri
        LIMIT {{limit:UInt32}}
        """,
        {"org": org, "ns": namespace, "uri": source_uri, "after": after_uri, "limit": int(limit)},
    )
    return [(str(r["uri"]), str(r["warnings"])) for r in rows]


class MdLinkRow(TypedDict):
    source_uri: str
    ordinal: int  # 1-based in the record's `md_links`, which are in text order
    section_key: str
    line: int
    raw: str
    target_namespace: str  # '' the namespace the document is in
    target_uri: str


def _link_rows(rows: Sequence[dict[str, Any]]) -> list[MdLinkRow]:
    return [
        MdLinkRow(
            source_uri=str(r["uri"]),
            ordinal=int(r["ordinal"]),
            section_key=str(r["section_key"]),
            line=int(r["line"]),
            raw=str(r["raw"]),
            target_namespace=str(r["target_namespace"]),
            target_uri=str(r["target_uri"]),
        )
        for r in rows
    ]


# A link into the namespace the document is in: a relative one, or one naming it.
_OWN_NAMESPACE = "l.target_namespace IN ('', {ns:String})"


def _links_of_live(source_uri: str, where: str) -> str:
    """The links holding `where` of the records current for live documents (or the one at
    `source_uri`) at `since` or later. The records are chosen in a subquery: a filter beside
    the ARRAY JOIN moves to PREWHERE, where ClickHouse refuses the statement whose sets of
    live documents are empty (a report of a deleted document)."""
    return f"""
        SELECT p.source_uri AS uri, i AS ordinal, l.section_key AS section_key, l.line AS line,
               l.raw AS raw, l.target_namespace AS target_namespace, l.target_uri AS target_uri
        FROM (SELECT source_uri, md_links FROM {TABLE} AS p FINAL
              WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}}
                AND p.tombstoned_at IS NULL AND p.parse_version >= {{since:UInt16}}
                AND {_current_of_live(source_uri)}) AS p
        ARRAY JOIN p.md_links AS l, arrayEnumerate(p.md_links) AS i
        WHERE {where}"""


async def unresolved_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    after: tuple[str, int] | None,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[MdLinkRow]:
    """The links of current records (at `links_since` or later) into their own namespace
    whose address and second address are both no live document, after `after` (source_uri,
    ordinal) in that order, at most `limit`. The anti-join runs in ClickHouse; a one-user
    document exists for every reader of the namespace, as knowledge.get serves it."""
    since = f" AND {after_key_sql(('p.source_uri', 'i'), ('String', 'UInt32'))}" if after else ""
    live = (
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND superseded_at IS NULL"
    )
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, _OWN_NAMESPACE)} AND l.target_uri NOT IN ({live})
          AND (l.alt_uri = '' OR l.alt_uri NOT IN ({live})){since}
        ORDER BY uri, ordinal
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": int(links_since),
            "limit": int(limit),
            **after_key_params(after or ()),
        },
    )
    return _link_rows(rows)


async def cross_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[MdLinkRow]:
    """The links of current records (at `links_since` or later) into other namespaces, in
    (source_uri, ordinal) order, at most `limit`: whether each target exists for the caller
    is decided by its reader."""
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, f"NOT ({_OWN_NAMESPACE})")}
        ORDER BY uri, ordinal
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": int(links_since),
            "limit": int(limit),
        },
    )
    return _link_rows(rows)

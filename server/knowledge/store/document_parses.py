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
    not, at most `limit`."""
    if not namespaces:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT arrayJoin(repo_ids) AS repo_id FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)}"
        " AND tombstoned_at IS NULL LIMIT {limit:UInt32}",
        {"org": org, "ns": list(namespaces), "limit": int(limit)},
    )
    return sorted(str(r["repo_id"]) for r in rows if r["repo_id"])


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

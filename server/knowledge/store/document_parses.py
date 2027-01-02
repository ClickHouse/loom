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
from typing import Any, Final, NamedTuple, NotRequired, TypedDict, cast

from server.core import label_scope, request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.key_range import after_key_params, after_key_sql
from server.core.repo_base import _CHClient, _default_client, _Reads, query_all_sliced
from server.knowledge.domain.anchor_rows import version_after
from server.knowledge.domain.sections import SectionCol

TABLE = "loom.document_parses"
# The `doc_version` of a tombstone no parse carries on from (`left_behind`): the version of
# no document, as a document's version is a clock.
LEFT_BEHIND: Final = 0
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
    # The UTF-8 bytes of the parsed text, and of each section's body, parallel to `sections`.
    content_bytes: int
    section_bytes: list[int]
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
    columns, its values already in `params`). `namespaces` is every name the statement
    reads documents under, a readable shadow included (`label_scope.read_names`): a
    labelled document's record is stored under the shadow. It binds the org and namespaces
    it reads, so it needs no parameter of the statement it is nested in. Matching the
    text's hash keeps a document after a metadata-only write, which moves its version but
    leaves its hash; a document stored without a hash matches by version."""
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
    # The `decisions:` entries each counted record could not link.
    decision_warnings: Mapping[tuple[str, str], int] = field(default_factory=dict)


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
    warnings of any live one when `warnings`, counted, with the bounds among them and its
    `decisions` link warnings counted (else none, and their columns are not read)."""
    if not heads:
        return PageParses()
    ch = ch or _default_client()
    counted = (
        "length(JSONExtractArrayRaw(anchor_warnings)) AS warnings, repo_ids,"
        " arrayFilter(w -> JSONExtractString(w, 'code') = 'limit_exceeded',"
        " JSONExtractArrayRaw(anchor_warnings)) AS bounds,"
        " length(arrayFilter(w -> JSONExtractString(w, 'key') = 'decisions',"
        " JSONExtractArrayRaw(link_warnings))) AS decision_warnings"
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
    decision_counts: dict[tuple[str, str], int] = {}
    current: dict[tuple[str, str], dict[str, str]] = {}
    bounds: dict[tuple[str, str], Bounds] = {}
    for r in rows:
        key = (str(r["namespace"]), str(r["source_uri"]))
        if warnings:
            counts[key] = int(r["warnings"])
            decision_counts[key] = int(r["decision_warnings"])
            if r["bounds"]:
                bounds[key] = Bounds(list(r["bounds"]), list(r["repo_ids"]))
        sha, version = heads[key]
        if is_current(cast(TextStamp, r), content_sha256=sha, version=version):
            current[key] = dict(r["properties"])
    return PageParses(counts, current, bounds, decision_counts)


async def link_targets(
    org: str,
    heads: Mapping[tuple[str, str], tuple[str, int]],
    *,
    links_since: int,
    ch: _Reads | None = None,
) -> dict[tuple[str, str], list[tuple[str, str, str]]]:
    """Local targets and their alternate addresses for the current text of a search page."""
    if not heads:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, tombstoned_at,
               arrayMap(l -> [l.target_namespace, l.target_uri, l.alt_uri], md_links) AS targets
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL AND parse_version >= {{since:UInt16}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": sorted(heads), "since": links_since, "n": len(heads)},
    )
    found: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for row in rows:
        key = (row["namespace"], row["source_uri"])
        sha, version = heads[key]
        if is_current(cast(TextStamp, row), content_sha256=sha, version=version):
            found[key] = [(ns, uri, alt) for ns, uri, alt in row["targets"]]
    return found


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
    repository scope and how the document names it, and its sections; with `links`, its
    frontmatter links and link warnings too (a get's Rests on list)."""

    content_sha256: str
    doc_version: int
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    sections: list[SectionCol]
    fm_links: NotRequired[list[tuple[str, str]]]  # (frontmatter key, address)
    link_warnings: NotRequired[str]  # JSON (`document_links.decode_link_warnings`)


async def section_index(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    links: bool = False,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], SectionIndexRow]:
    """(namespace, source_uri) -> the live record of each of `docs` that has one, in point
    reads of a form field's worth of documents a statement; no properties or anchor
    warnings are read, and the frontmatter links and link warnings only with `links`."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    linked = ", fm_links, link_warnings" if links else ""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, repo_ids, scope_via,
               scope_ref, sections{linked}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": wanted, "n": len(wanted)},
        "docs",
    )
    return {(str(r["namespace"]), str(r["source_uri"])): _section_index(r) for r in rows}


def _section_index(r: dict[str, Any]) -> SectionIndexRow:
    out = SectionIndexRow(
        content_sha256=str(r["content_sha256"]),
        doc_version=int(r["doc_version"]),
        repo_ids=list(r["repo_ids"]),
        scope_via=str(r["scope_via"]),
        scope_ref=str(r["scope_ref"]),
        sections=[SectionCol(**c) for c in r["sections"]],
    )
    if "fm_links" in r:
        out["fm_links"] = [(str(link["kind"]), str(link["address"])) for link in r["fm_links"]]
        out["link_warnings"] = str(r["link_warnings"])
    return out


# Whether a record's frontmatter names decisions, as `anchor_grammar.names_decisions`
# reads a whole record: a `decisions` property or skipped one, or a `decisions` link
# warning.
_NAMES_DECISIONS = (
    "(mapContains(properties, 'decisions')"
    " OR arrayExists(s -> startsWith(s, 'decisions:'), properties_skipped)"
    " OR arrayExists(w -> JSONExtractString(w, 'key') = 'decisions',"
    " JSONExtractArrayRaw(link_warnings)))"
)


async def text_stamps(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], TextStamp]:
    """(namespace, source_uri) -> which text the record of each of `keys` that has one was
    parsed from, tombstones included, the keys bound a slice at a time. A decision
    statement read sequentially consistent: it decides whether a new mark episode of a
    document stored in a derived shadow takes its head's label (`mark_writes.write_wave`),
    and a replica behind reads the record of the document the head replaced."""
    wanted = sorted(set(keys))
    with decision_reads(), sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""
            SELECT namespace, source_uri, content_sha256, doc_version, tombstoned_at
            FROM {TABLE} FINAL
            WHERE org = {{org:String}}
              AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
            LIMIT {{n:UInt32}}
            """,
            {"org": org, "keys": wanted, "n": len(wanted)},
            "keys",
        )
    return {
        (str(r["namespace"]), str(r["source_uri"])): TextStamp(
            content_sha256=str(r["content_sha256"]),
            doc_version=int(r["doc_version"]),
            tombstoned_at=r["tombstoned_at"],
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
    names_decisions: bool  # `_NAMES_DECISIONS`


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
               rules_digest, inputs_sha256, repo_ids, scope_via, scope_ref, tombstoned_at,
               {_NAMES_DECISIONS} AS names_decisions
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): cast(
            Currency, {**r, "names_decisions": bool(r["names_decisions"])}
        )
        for r in rows
    }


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


async def decisions_behind_page(
    org: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    version: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """Up to `batch` (namespace, source_uri) keys after `after`, in key order, whose live
    record has `parse_version = version` and names decisions (`_NAMES_DECISIONS`): the
    records the opening of the decision links gate re-parses. The PREWHERE is explicit so
    that `org` and `parse_version` are read first and the other columns only for the rows at
    `version`: under FINAL the planner moves only sort-key conditions there, and only where
    `optimize_move_to_prewhere_if_final` is on (not the default on every supported release);
    `parse_version` is not in the sort key. As `parse_version` is checked ahead of FINAL, a
    key whose newest version is later but an older one matches may come back; the caller
    re-reads it."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri FROM {TABLE} FINAL"
        " PREWHERE org = {org:String} AND parse_version = {v:UInt16}"
        f" WHERE tombstoned_at IS NULL{since} AND {_NAMES_DECISIONS}"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {"org": org, "v": int(version), "batch": int(batch), **after_key_params(after or ())},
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
    """The repositories (ids) the live records of `namespaces` are scoped to, whether or
    not the caller reads the repository: the first `limit` by id, so a cut list is the
    same at every read. A record holds no label column and is stored under the name its
    document is, a labelled one's under the target's shadow, so the records are read
    under every name the request's label scope reads (`label_scope.key_sql`), and only
    those of a live document its condition admits at their namespace and address, under a
    scope that keeps every row too: the record a document left where it was deleted or
    moved into the shadow, which stays live until that tombstone's effects tombstone it,
    names no repository, so no repository, nor the cut, depends on a document the caller
    cannot read. That read of the documents is bounded by the addresses of the records
    scoped to a repository. Both reads take the rows of a hidden document in the granules
    they read, so the request's store figures are decided by the scope and the org before
    the statement (`request_work.decided_scope`), whatever it finds."""
    if not namespaces:
        return []
    scope = await request_work.decided_scope(org, namespaces)
    params: dict[str, Any] = {"org": org, "limit": int(limit)}
    scoped = (
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND {label_scope.key_sql(scope, params)}"
        " AND tombstoned_at IS NULL AND notEmpty(repo_ids)"
    )
    admits = label_scope.namespaces_sql(scope, params, prefix="rd")
    live = (
        " AND (namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents"
        f" FINAL WHERE org = {{org:String}} AND {admits} AND superseded_at IS NULL"
        f" AND (namespace, source_uri) IN (SELECT namespace, source_uri {scoped}))"
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT arrayJoin(repo_ids) AS repo_id {scoped}{live}"
        " ORDER BY repo_id LIMIT {limit:UInt32}",
        params,
    )
    return [str(r["repo_id"]) for r in rows if r["repo_id"]]


def tombstone(row: ParseRow, at: datetime, *, actor: str) -> ParseRow:
    """A tombstone version of `row` written by `actor`: the document is gone; its next
    write parses again."""
    version = version_after(row["version"], at)
    return cast(ParseRow, {**row, "actor": actor, "tombstoned_at": at, "version": version})


def left_behind(row: ParseRow, at: datetime, *, actor: str) -> ParseRow:
    """A tombstone version of `row`, written by `actor`, that no later parse at its
    address carries on from (`carried_on`): the record of a deleted document a writer
    who is not served it writes over. Its `doc_version` is `LEFT_BEHIND`; a write whose
    row is known not to have landed puts the version back (`carried_again`). A
    tombstone keeps its instant, by which a restore of that document within the revive
    window finds what its delete tombstoned and sets the version again
    (`anchoring.revive`). Past that window, or when the revive fails, the record stays
    as it is: the restored document's next parse and its owner's next write over the
    deleted document both read it as none and key every section anew."""
    return cast(
        ParseRow,
        {
            **row,
            "actor": actor,
            "tombstoned_at": row["tombstoned_at"] or at,
            "doc_version": LEFT_BEHIND,
            "version": version_after(row["version"], at),
        },
    )


def carried_again(left: ParseRow, doc_version: int, *, at: datetime) -> ParseRow:
    """`left`, a record `left_behind` wrote, as one a parse at its address carries on from
    again: `doc_version`, the version of its document it held, back, a version above
    `left`'s. It stays the tombstone `left` is, at its instant: the end of a deleted
    document stores `left` only once the delete's effects it writes are in
    (`document_effects.end_left_behind`), so the record agrees with them."""
    return cast(
        ParseRow,
        {**left, "doc_version": doc_version, "version": version_after(left["version"], at)},
    )


def carried_on(rec: ParseRow) -> bool:
    """Whether a parse at `rec`'s address reads `rec` as its previous record: every
    record but a tombstone `left_behind` wrote."""
    return rec["tombstoned_at"] is None or rec["doc_version"] != LEFT_BEHIND


async def insert(rows: Sequence[ParseRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` in one insert, visible to the next FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})


# A record is current for the live document when it holds the same text: the same
# content_sha256, or for a record stored without one the same version (`is_current`).
# `p` is the record, `d` the document row, matched by namespace and address: a target and
# its derived shadow may each hold a document at one address, and the request may read
# only one of them.
CURRENT_SQL = (
    "if(p.content_sha256 != '', p.content_sha256 = d.content_sha256, p.doc_version = d.version)"
)
_LIVE_DOCUMENTS = (
    "SELECT namespace, source_uri, {cols} FROM loom.documents FINAL WHERE org = {{org:String}}"
    " AND {names}{one} AND superseded_at IS NULL{checked}"
)


def _one(column: str, source_uri: str) -> str:
    """The predicate that narrows a read to the one document a report names; '' for all."""
    return f" AND {column} = {{uri:String}}" if source_uri else ""


async def _scoped(
    params: dict[str, Any], org: str, namespace: str, *, alias: str = "p"
) -> tuple[str, str]:
    """The namespace's documents the request reads (`label_scope.namespaces_sql`), and the
    same namespaces by name for the parse records beside them, under `alias`
    (`label_scope.key_sql`), each bound in `params`. The reads that take them scan the
    namespace by its names, so the request's store figures are held back by its scope
    (`request_work.decided_scope`) before either is built."""
    scope = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(scope, params)
    return names, label_scope.key_sql(scope, params, alias=alias)


def current_of_live(source_uri: str, names: str, *, checked: bool = False) -> str:
    """CURRENT_SQL as a semi-join on `p`, the records current for the live documents
    `names` (the label scope's condition) keeps, or for the one at `source_uri` (with
    `checked`, only those the content checks measure: `check_off` unset): two key-prefix
    reads of light columns, never `content`, point reads for one document."""
    kw = {
        "names": names,
        "one": _one("source_uri", source_uri),
        "checked": " AND check_off = 0" if checked else "",
    }
    return (
        "((p.content_sha256 != '' AND (p.namespace, p.source_uri, p.content_sha256) IN ("
        + _LIVE_DOCUMENTS.format(cols="content_sha256", **kw)
        + ")) OR (p.content_sha256 = '' AND (p.namespace, p.source_uri, p.doc_version) IN ("
        + _LIVE_DOCUMENTS.format(cols="version", **kw)
        + f"))){_one('p.source_uri', source_uri)}"
    )


class ParseCoverage(TypedDict):
    live: int  # live documents
    unparsed: int  # with no record current for their text
    before_links: int  # current, at a parse version before the links were stored
    links_cut: int  # current, at the links' parse version, holding more links than it keeps
    before_bytes: int  # current, at a parse version before the sizes were stored


async def parse_coverage(
    org: str,
    namespace: str,
    *,
    links_since: int,
    bytes_since: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> ParseCoverage:
    """The namespace's live documents (or the one at `source_uri`), how many have no
    record current for their text, how many have one older than `links_since`, how many
    have one at `links_since` or later that holds fewer links than their text, and how
    many have one older than `bytes_since`."""
    current = f"p.source_uri != '' AND {CURRENT_SQL}"
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "since": int(links_since),
        "bytes_since": int(bytes_since),
    }
    names, keys = await _scoped(params, org, namespace, alias="")
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS live,
               countIf(p.source_uri = '' OR NOT {CURRENT_SQL}) AS unparsed,
               countIf({current} AND p.parse_version < {{since:UInt16}}) AS before_links,
               countIf({current} AND p.parse_version >= {{since:UInt16}}
                       AND p.md_links_cut = 1) AS links_cut,
               countIf({current} AND p.parse_version < {{bytes_since:UInt16}}) AS before_bytes
        FROM (SELECT namespace, source_uri, version, content_sha256 FROM loom.documents FINAL
              WHERE org = {{org:String}} AND {names}
                AND superseded_at IS NULL{_one("source_uri", source_uri)}) AS d
        LEFT JOIN (SELECT namespace, source_uri, doc_version, content_sha256, parse_version,
                          md_links_cut
                   FROM {TABLE} FINAL
                   WHERE org = {{org:String}} AND {keys}
                     AND tombstoned_at IS NULL{_one("source_uri", source_uri)}) AS p
        ON p.namespace = d.namespace AND p.source_uri = d.source_uri
        """,
        params,
    )
    return ParseCoverage(
        live=int(row["live"]) if row else 0,
        unparsed=int(row["unparsed"]) if row else 0,
        before_links=int(row["before_links"]) if row else 0,
        links_cut=int(row["links_cut"]) if row else 0,
        before_bytes=int(row["before_bytes"]) if row else 0,
    )


async def warned(
    org: str,
    namespace: str,
    *,
    after_uri: str,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str]]:
    """(namespace, source_uri, anchor_warnings) of each document whose current record holds
    a warning, from `after_uri` on, in order, at most `limit`: the name that stores the
    record (the report's namespace, or its derived shadow) tells a kept pair's two records
    at one address apart."""
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "after": after_uri,
        "limit": int(limit),
    }
    names, keys = await _scoped(params, org, namespace)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT p.namespace AS namespace, p.source_uri AS uri, p.anchor_warnings AS warnings
        FROM {TABLE} AS p FINAL
        WHERE p.org = {{org:String}} AND {keys} AND p.tombstoned_at IS NULL
          AND p.anchor_warnings != '[]' AND {current_of_live(source_uri, names)}
          AND p.source_uri >= {{after:String}}
        ORDER BY p.source_uri, p.namespace
        LIMIT {{limit:UInt32}}
        """,
        params,
    )
    return [(str(r["namespace"]), str(r["uri"]), str(r["warnings"])) for r in rows]


class MdLinkRow(TypedDict):
    namespace: str  # the name that stores the record: the report's namespace, or its derived shadow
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
            namespace=str(r["namespace"]),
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


def _links_of_live(source_uri: str, where: str, scoped: tuple[str, str]) -> str:
    """The links holding `where` of the records current for live documents (or the one at
    `source_uri`) at `since` or later, under the label scope's terms `scoped` (`_scoped`).
    The records are chosen in a subquery: a filter beside the ARRAY JOIN moves to PREWHERE,
    where ClickHouse refuses the statement whose sets of live documents are empty (a report
    of a deleted document)."""
    names, keys = scoped
    return f"""
        SELECT p.namespace AS namespace, p.source_uri AS uri, i AS ordinal,
               l.section_key AS section_key, l.line AS line, l.raw AS raw,
               l.target_namespace AS target_namespace, l.target_uri AS target_uri
        FROM (SELECT namespace, source_uri, md_links FROM {TABLE} AS p FINAL
              WHERE p.org = {{org:String}} AND {keys}
                AND p.tombstoned_at IS NULL AND p.parse_version >= {{since:UInt16}}
                AND {current_of_live(source_uri, names)}) AS p
        ARRAY JOIN p.md_links AS l, arrayEnumerate(p.md_links) AS i
        WHERE {where}"""


async def unresolved_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    after: tuple[str, str, int] | None,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[MdLinkRow]:
    """The links of current records (at `links_since` or later) into their own namespace
    whose address and second address are both no live document, after `after` (source_uri,
    the name that stores the record, ordinal) in that order, at most `limit`. The anti-join
    runs in ClickHouse; a one-user document exists for every reader of the namespace, as
    knowledge.get serves it."""
    by, types = ("p.source_uri", "p.namespace", "i"), ("String", "String", "UInt32")
    since = f" AND {after_key_sql(by, types)}" if after else ""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "since": int(links_since),
        "limit": int(limit),
        **after_key_params(after or ()),
    }
    scoped = await _scoped(params, org, namespace)
    live = (
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String}"
        f" AND {scoped[0]} AND superseded_at IS NULL"
    )
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, _OWN_NAMESPACE, scoped)} AND l.target_uri NOT IN ({live})
          AND (l.alt_uri = '' OR l.alt_uri NOT IN ({live})){since}
        ORDER BY uri, namespace, ordinal
        LIMIT {{limit:UInt32}}
        """,
        params,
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
    (source_uri, the name that stores the record, ordinal) order, at most `limit`: whether
    each target exists for the caller is decided by its reader."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "since": int(links_since),
        "limit": int(limit),
    }
    scoped = await _scoped(params, org, namespace)
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, f"NOT ({_OWN_NAMESPACE})", scoped)}
        ORDER BY uri, namespace, ordinal
        LIMIT {{limit:UInt32}}
        """,
        params,
    )
    return _link_rows(rows)


class OverBudgetRow(TypedDict):
    """A document whose current record is over a budget: its size, its sections over the
    section budget (their keys, heading paths, sizes and 0-based indexes), and what says
    where its text is owned."""

    namespace: str  # the name that stores the record: the report's namespace, or its derived shadow
    source_uri: str
    content_bytes: int
    big_keys: list[str]
    big_paths: list[list[str]]
    big_bytes: list[int]
    big_index: list[int]
    tags: list[str]
    metadata: str
    actor: str
    format: str
    ingestion_id: str


async def over_budget(
    org: str,
    namespace: str,
    *,
    bytes_since: int,
    document_bytes: int,
    section_bytes: int,
    after_uri: str,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[OverBudgetRow]:
    """The live documents, from `after_uri` on in order and at most `limit`, whose current
    record (at `bytes_since` or later) holds more than `document_bytes`, or a section of
    more than `section_bytes`. A document with `check_off` or `loom-check: false` is left
    out, and so is one ingested from a file or converted by a sync (`format`): neither is
    written as text, and a repository's document is neither (the caller decides the owner
    of the rest)."""
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "bytes_since": int(bytes_since),
        "doc": int(document_bytes),
        "sec": int(section_bytes),
        "after": after_uri,
        "limit": int(limit),
    }
    names, keys = await _scoped(params, org, namespace)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT p.namespace AS namespace, p.source_uri AS source_uri,
               p.content_bytes AS content_bytes,
               arrayFilter((k, b) -> b > {{sec:UInt32}}, p.sections.key, p.section_bytes)
                   AS big_keys,
               arrayFilter((s, b) -> b > {{sec:UInt32}}, p.sections.path, p.section_bytes)
                   AS big_paths,
               arrayFilter(b -> b > {{sec:UInt32}}, p.section_bytes) AS big_bytes,
               arrayFilter((i, b) -> b > {{sec:UInt32}}, arrayEnumerate(p.section_bytes),
                           p.section_bytes) AS big_index,
               d.tags AS tags, d.metadata AS metadata, d.actor AS actor,
               toString(d.format) AS format, d.ingestion_id AS ingestion_id
        FROM {TABLE} AS p FINAL
        INNER JOIN (
            SELECT namespace, source_uri, version, content_sha256, tags, metadata, actor,
                   format, ingestion_id
            FROM loom.documents FINAL
            WHERE org = {{org:String}} AND {names}{_one("source_uri", source_uri)}
              AND superseded_at IS NULL AND check_off = 0 AND ingestion_id = '' AND format = ''
        ) AS d ON d.namespace = p.namespace AND d.source_uri = p.source_uri
        WHERE p.org = {{org:String}} AND {keys} AND p.tombstoned_at IS NULL
          AND {CURRENT_SQL} AND p.parse_version >= {{bytes_since:UInt16}} AND p.fm_check != 0
          AND (p.content_bytes > {{doc:UInt32}} OR arrayExists(b -> b > {{sec:UInt32}},
                                                               p.section_bytes))
          AND p.source_uri >= {{after:String}}{_one("p.source_uri", source_uri)}
        ORDER BY p.source_uri, p.namespace
        LIMIT {{limit:UInt32}}
        """,
        params,
    )
    return [
        OverBudgetRow(
            namespace=str(r["namespace"]),
            source_uri=str(r["source_uri"]),
            content_bytes=int(r["content_bytes"]),
            big_keys=[str(k) for k in r["big_keys"]],
            big_paths=[list(p) for p in r["big_paths"]],
            big_bytes=[int(b) for b in r["big_bytes"]],
            big_index=[int(i) - 1 for i in r["big_index"]],
            tags=list(r["tags"]),
            metadata=str(r["metadata"]),
            actor=str(r["actor"]),
            format=str(r["format"]),
            ingestion_id=str(r["ingestion_id"]),
        )
        for r in rows
    ]


IDENTICAL_PLACES = 50  # not a setting: the places one shared text lists, in order
IDENTICAL_BODIES_MAX = 10_000  # not a setting: the shared texts one report reads


class IdenticalBody(TypedDict):
    """A section text held by two or more documents: how many, and its first places."""

    body_sha256: str
    documents: int
    # (source_uri, section key, the namespace whose record holds it), in order
    places: list[tuple[str, str, str]]


async def identical_bodies(
    org: str,
    namespace: str,
    *,
    min_chars: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> tuple[list[IdenticalBody], bool]:
    """The section texts of at least `min_chars` characters that the current records of
    two or more of the namespace's live documents hold, by text hash, each with its first
    IDENTICAL_PLACES places: documents with `check_off` or `loom-check: false` left out.
    Documents count by address and a place is one address and section key, named with
    the namespace whose record holds it: the target's when the documents of both names
    there hold it. With `source_uri`, only the texts that document holds, its own places
    first. True when texts past the first IDENTICAL_BODIES_MAX were left."""
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "min_chars": int(min_chars),
        "places": IDENTICAL_PLACES,
        "limit": IDENTICAL_BODIES_MAX + 1,
    }
    names, keys = await _scoped(params, org, namespace)
    # one document's report: the texts of its record alone, kept where its current record
    # holds them (its places sort first)
    own, held = (
        (
            f"""
          AND tupleElement(s, 'body_sha256') IN (
              SELECT arrayJoin(sections.body_sha256) FROM {TABLE} AS p FINAL
              WHERE p.org = {{org:String}} AND {keys}
                AND p.source_uri = {{uri:String}} AND p.tombstoned_at IS NULL)""",
            " AND tupleElement(places[1], 1) = {uri:String}",
        )
        if source_uri
        else ("", "")
    )
    # One row a place: a target's name sorts before its shadow's, so `min` names a place
    # both hold by the target's record.
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT body, uniqExact(address) AS documents,
               arraySlice(arraySort(x -> (tupleElement(x, 1) != {{uri:String}}, x),
                                    groupArray((address, section_key, stored_in))),
                          1, {{places:UInt32}}) AS places
        FROM (
            SELECT tupleElement(s, 'body_sha256') AS body, p.source_uri AS address,
                   tupleElement(s, 'key') AS section_key, min(p.namespace) AS stored_in
            FROM {TABLE} AS p FINAL
            ARRAY JOIN p.sections AS s
            WHERE p.org = {{org:String}} AND {keys} AND p.tombstoned_at IS NULL
              AND p.fm_check != 0 AND tupleElement(s, 'body_sha256') != ''
              AND tupleElement(s, 'end') - tupleElement(s, 'start') >= {{min_chars:UInt32}}
              AND {current_of_live("", names, checked=True)}{own}
            GROUP BY body, address, section_key
        )
        GROUP BY body
        HAVING documents >= 2{held}
        ORDER BY body
        LIMIT {{limit:UInt32}}
        """,
        params,
    )
    bodies = [
        IdenticalBody(
            body_sha256=str(r["body"]),
            documents=int(r["documents"]),
            places=[(str(u), str(k), str(n)) for u, k, n in r["places"]],
        )
        for r in rows[:IDENTICAL_BODIES_MAX]
    ]
    return bodies, len(rows) > IDENTICAL_BODIES_MAX

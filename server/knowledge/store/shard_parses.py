"""The joined reads of `document_parses` (`server/knowledge/store/document_parses.py`) on
content namespaces' shards, each answering as main's does under the Postgres authority: the
parse records current for the live documents the request's label scope reads, each read
beside its document's newest landed head (`shard_tables`). No op, worker, boot step or CLI
command calls them until the content tier's switch routes those reads here.

A record is current for its document as main decides it (`document_parses.CURRENT_SQL`): its
text's hash is the head's, or, stored without one, its document version is the head's
version. The records of a labelled document's derived shadow are in the shadow's own
namespace, read where the scope reads the shadow (`label_scope.read_names`), and each head
is judged by the scope's condition as a search judges it. A record's sections, links and
warnings are sealed on a shard, so the reads that look into them open each record they read
and finish in the process, after every plain column's filter, currency included, ran on the
shard. A read of one document reads it by key.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.core import label_scope, request_work
from server.knowledge.domain.sections import SectionCol
from server.knowledge.store import shard_tables
from server.knowledge.store.document_parses import (
    IDENTICAL_BODIES_MAX,
    IDENTICAL_PLACES,
    LINK_FIELDS,
    REPOS_OF_NAMESPACES_MAX,
    IdenticalBody,
    MdLinkRow,
    OverBudgetRow,
    ParseCoverage,
)
from server.knowledge.store.shard_tables import Joined, LiveHead

_TABLE = "document_parses"
_LIVE_RECORD = " AND tombstoned_at IS NULL"
# A record current for its document's head `h` (`document_parses.CURRENT_SQL`).
_CURRENT = (
    " AND if(t.content_sha256 != '', t.content_sha256 = h.content_sha256, "
    "t.doc_version = h.content_version)"
)


@dataclass(frozen=True)
class _Scope:
    """A report's label scope: the namespaces it reads records and heads in, and the term
    over each head `h` that admits it, with its values."""

    names: list[str]
    admits: str
    params: dict[str, Any]


async def _scope(org: str, namespaces: Sequence[str]) -> _Scope:
    """The scope of a report over `namespaces`, decided first, so the request's store
    figures are held back by it as main's reads hold them back
    (`request_work.decided_scope`)."""
    scope = await request_work.decided_scope(org, list(namespaces))
    params: dict[str, Any] = {}
    admits = " AND " + label_scope.namespaces_sql(scope, params, alias="h")
    return _Scope(label_scope.read_names(scope), admits, params)


def _one(source_uri: str, params: dict[str, Any]) -> str:
    """The head term that narrows a report to the document at `source_uri`; '' for all."""
    if not source_uri:
        return ""
    params["uri"] = source_uri
    return " AND h.source_uri = {uri:String}"


async def _records(
    org: str,
    scope: _Scope,
    columns: Sequence[str],
    *,
    where: str = "",
    source_uri: str = "",
    params: Mapping[str, Any] | None = None,
    head_sealed: bool = False,
) -> list[Joined]:
    """The records current for the live documents the scope admits (or the one at
    `source_uri`), that `where` keeps, with `columns` beside the address."""
    bound = {**scope.params, **(params or {})}
    head = _one(source_uri, bound)
    keys = shard_tables.addressed(bound, [source_uri]) if source_uri else ""
    return await shard_tables.joined(
        org,
        scope.names,
        _TABLE,
        ("source_uri", *columns),
        where=_LIVE_RECORD + where + keys,
        head_where=scope.admits + head,
        matched=_CURRENT,
        params=bound,
        head_sealed=head_sealed,
    )


async def _heads(org: str, scope: _Scope, *, source_uri: str = "") -> list[LiveHead]:
    """The live documents the scope admits (or the one at `source_uri`)."""
    params = dict(scope.params)
    head = _one(source_uri, params)
    return await shard_tables.live_heads(
        org,
        scope.names,
        where=scope.admits + head,
        addresses=[source_uri] if source_uri else None,
        params=params,
    )


def _named(value: Any, names: Sequence[str]) -> dict[str, Any]:
    """A sealed named tuple as a dict: the driver reads one as a dict, which the seal keeps;
    a list holds its fields in order."""
    return dict(value) if isinstance(value, Mapping) else dict(zip(names, value, strict=True))


def _checked(sealed: Mapping[str, Any]) -> bool:
    """Whether the content checks measure the document whose head seals `sealed`:
    `check_off` unset."""
    return not int(sealed.get("check_off") or 0)


async def records_of(
    org: str, namespace: str, doc_keys: Sequence[bytes], columns: Sequence[str]
) -> dict[str, Joined]:
    """The record current for each live document of `namespace` among `doc_keys`, with
    `columns` opened under their plain names, by address: a read of some documents, judged
    for no label scope beyond the caller's own read of them (a list's `property_equals`)."""
    if not doc_keys:
        return {}
    found = await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        ("source_uri", "doc_version", "content_sha256", *columns),
        where=_LIVE_RECORD + " AND doc_key IN {r_docs:Array(FixedString(16))}",
        params={"r_docs": sorted(set(doc_keys))},
    )
    return {str(r.row["source_uri"]): r for r in found if _current(r)}


async def repos_of_namespaces(
    org: str, namespaces: Sequence[str], *, limit: int = REPOS_OF_NAMESPACES_MAX
) -> list[str]:
    """`document_parses.repos_of_namespaces`: the repositories (ids) the live records of
    `namespaces` are scoped to, those of a live document the request's label scope admits,
    the first `limit` by id."""
    if not namespaces:
        return []
    scope = await _scope(org, namespaces)
    found = await shard_tables.joined(
        org,
        scope.names,
        _TABLE,
        ("repo_ids",),
        where=_LIVE_RECORD + " AND notEmpty(repo_ids)",
        head_where=scope.admits,
        params=scope.params,
    )
    repos = {str(r) for j in found for r in j.row["repo_ids"] if r}
    return sorted(repos)[:limit]


async def parse_coverage(
    org: str, namespace: str, *, links_since: int, bytes_since: int, source_uri: str = ""
) -> ParseCoverage:
    """`document_parses.parse_coverage`: the namespace's live documents (or the one at
    `source_uri`), how many have no record current for their text, how many one older than
    `links_since`, how many one at `links_since` or later that holds fewer links than their
    text, and how many one older than `bytes_since`."""
    scope = await _scope(org, [namespace])
    heads = await _heads(org, scope, source_uri=source_uri)
    records = await _records(org, scope, ("parse_version", "md_links_cut"), source_uri=source_uri)
    current = {(r.entry.namespace, str(r.row["source_uri"])): r.row for r in records}
    out = ParseCoverage(live=0, unparsed=0, before_links=0, links_cut=0, before_bytes=0)
    for h in heads:
        out["live"] += 1
        record = current.get((h.entry.namespace, str(h.head["source_uri"])))
        if record is None:
            out["unparsed"] += 1
            continue
        version = int(record["parse_version"])
        out["before_links"] += version < links_since
        out["links_cut"] += version >= links_since and int(record["md_links_cut"]) == 1
        out["before_bytes"] += version < bytes_since
    return out


async def warned(
    org: str, namespace: str, *, after_uri: str, limit: int, source_uri: str = ""
) -> list[tuple[str, str, str]]:
    """`document_parses.warned`: (namespace, source_uri, anchor_warnings) of each document
    whose current record holds a warning, from `after_uri` on, in (address, name) order,
    at most `limit`."""
    scope = await _scope(org, [namespace])
    records = await _records(
        org,
        scope,
        ("anchor_warnings_enc",),
        where=" AND source_uri >= {after:String}",
        source_uri=source_uri,
        params={"after": after_uri},
    )
    found = sorted(
        (str(r.row["source_uri"]), r.entry.namespace, str(r.row["anchor_warnings"]))
        for r in records
        if r.row["anchor_warnings"] != "[]"
    )
    return [(ns, uri, warnings) for uri, ns, warnings in found[:limit]]


async def _links(
    org: str, scope: _Scope, *, links_since: int, source_uri: str, after_uri: str = ""
) -> list[tuple[MdLinkRow, str]]:
    """The links of the current records at `links_since` or later, from `after_uri` on by
    address, each with its second address, in (address, name, ordinal) order."""
    records = await _records(
        org,
        scope,
        ("md_links_enc",),
        where=" AND parse_version >= {since:UInt16} AND source_uri >= {after:String}",
        source_uri=source_uri,
        params={"since": int(links_since), "after": after_uri},
    )
    out = []
    for r in records:
        for ordinal, value in enumerate(r.row["md_links"], 1):
            link = _named(value, LINK_FIELDS)
            row = MdLinkRow(
                namespace=r.entry.namespace,
                source_uri=str(r.row["source_uri"]),
                ordinal=ordinal,
                section_key=str(link["section_key"]),
                line=int(link["line"]),
                raw=str(link["raw"]),
                target_namespace=str(link["target_namespace"]),
                target_uri=str(link["target_uri"]),
            )
            out.append((row, str(link["alt_uri"])))
    out.sort(key=lambda found: (found[0]["source_uri"], found[0]["namespace"], found[0]["ordinal"]))
    return out


async def unresolved_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    after: tuple[str, str, int] | None,
    limit: int,
    source_uri: str = "",
) -> list[MdLinkRow]:
    """`document_parses.unresolved_links`: the links of current records (at `links_since`
    or later) into their own namespace whose address and second address are both no live
    document the scope admits, after `after` (source_uri, the name that stores the record,
    ordinal), at most `limit`."""
    scope = await _scope(org, [namespace])
    links = await _links(
        org,
        scope,
        links_since=links_since,
        source_uri=source_uri,
        after_uri=after[0] if after else "",
    )
    live = {str(h.head["source_uri"]) for h in await _heads(org, scope)}
    out = []
    for link, alt in links:
        if link["target_namespace"] not in ("", namespace) or link["target_uri"] in live:
            continue
        if alt and alt in live:
            continue
        if after and (link["source_uri"], link["namespace"], link["ordinal"]) <= after:
            continue
        out.append(link)
    return out[:limit]


async def cross_links(
    org: str, namespace: str, *, links_since: int, limit: int, source_uri: str = ""
) -> list[MdLinkRow]:
    """`document_parses.cross_links`: the links of current records (at `links_since` or
    later) into other namespaces, in (source_uri, the name that stores the record, ordinal)
    order, at most `limit`."""
    scope = await _scope(org, [namespace])
    links = await _links(org, scope, links_since=links_since, source_uri=source_uri)
    return [link for link, _ in links if link["target_namespace"] not in ("", namespace)][:limit]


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
) -> list[OverBudgetRow]:
    """`document_parses.over_budget`: the live documents, from `after_uri` on in order and
    at most `limit`, whose current record (at `bytes_since` or later) holds more than
    `document_bytes`, or a section of more than `section_bytes`; a document with
    `check_off` or `loom-check: false`, or ingested from a file or converted by a sync
    (`format`), left out."""
    scope = await _scope(org, [namespace])
    params = {
        "bytes_since": int(bytes_since),
        "doc": int(document_bytes),
        "sec": int(section_bytes),
        "after": after_uri,
    }
    records = await _records(
        org,
        scope,
        ("sections_enc", "content_bytes", "section_bytes"),
        where=" AND parse_version >= {bytes_since:UInt16} AND fm_check != 0"
        " AND (content_bytes > {doc:UInt32} OR arrayExists(b -> b > {sec:UInt32}, section_bytes))"
        " AND source_uri >= {after:String}",
        source_uri=source_uri,
        params=params,
        head_sealed=True,
    )
    out = []
    for r in records:
        if not _checked(r.sealed) or r.sealed.get("ingestion_id") or r.sealed.get("format"):
            continue
        sections = [_named(s, SectionCol._fields) for s in r.row["sections"]]
        sizes = [int(b) for b in r.row["section_bytes"]]
        big = [i for i, b in enumerate(sizes) if b > section_bytes]
        out.append(
            OverBudgetRow(
                namespace=r.entry.namespace,
                source_uri=str(r.row["source_uri"]),
                content_bytes=int(r.row["content_bytes"]),
                big_keys=[str(sections[i]["key"]) for i in big if i < len(sections)],
                big_paths=[list(sections[i]["path"]) for i in big if i < len(sections)],
                big_bytes=[sizes[i] for i in big],
                big_index=big,
                tags=list(r.head["tags"]),
                metadata=str(r.sealed.get("metadata") or ""),
                actor=str(r.head["actor"]),
                format=str(r.sealed.get("format") or ""),
                ingestion_id=str(r.sealed.get("ingestion_id") or ""),
            )
        )
    out.sort(key=lambda row: (row["source_uri"], row["namespace"]))
    return out[:limit]


async def identical_bodies(
    org: str, namespace: str, *, min_chars: int, source_uri: str = ""
) -> tuple[list[IdenticalBody], bool]:
    """`document_parses.identical_bodies`: the section texts of at least `min_chars`
    characters that the current records of two or more of the namespace's live documents
    hold, by text hash, each with its first IDENTICAL_PLACES places, documents with
    `check_off` or `loom-check: false` left out; a place named with the first name, in
    order, whose record holds it. With `source_uri`, only the texts that document holds,
    its own places first. True when texts past the first IDENTICAL_BODIES_MAX were
    left."""
    scope = await _scope(org, [namespace])
    records = await _records(
        org, scope, ("sections_enc",), where=" AND fm_check != 0", head_sealed=True
    )
    # (body, address, section key) -> the names whose records hold it
    held: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for r in records:
        address = str(r.row["source_uri"])
        if not _checked(r.sealed):
            continue
        for value in r.row["sections"]:
            s = _named(value, SectionCol._fields)
            body = str(s["body_sha256"])
            if body and int(s["end"]) - int(s["start"]) >= min_chars:
                held[body, address, str(s["key"])].add(r.entry.namespace)
    places: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for (body, address, key), names in held.items():
        places[body].append((address, key, min(names)))
    own = {body for (body, address, _) in held if address == source_uri} if source_uri else None
    bodies = []
    for body in sorted(places):
        found = places[body]
        documents = len({address for address, _, _ in found})
        if documents < 2 or (own is not None and body not in own):
            continue
        listed = sorted(found, key=lambda p: (p[0] != source_uri, p))[:IDENTICAL_PLACES]
        bodies.append(IdenticalBody(body_sha256=body, documents=documents, places=listed))
    return bodies[:IDENTICAL_BODIES_MAX], len(bodies) > IDENTICAL_BODIES_MAX


__all__ = [
    "cross_links",
    "identical_bodies",
    "over_budget",
    "parse_coverage",
    "records_of",
    "repos_of_namespaces",
    "unresolved_links",
    "warned",
]

"""The rows a person erasure finds through recorded provenance from the person's items
(docs/architecture/speaker-erasure.md, "Derived rows"): a document whose `derived_from`
edge names an item (`loom.document_link_targets`), and a memory whose `derived_from` edge
in `loom.operator_edges` points at an item's address, stored in the edge's namespace or
in its derived shadow (a shadow row). Never a row's text and never a run's reads: a row
that records only its run is not found.

Every statement binds the org; a derived row may sit in any namespace of it, and the
caller decides which it may list. The extractor's decisions are left out: the decision
step finds and purges them through their own lineage. Reads only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core.ch import sequential_reads
from server.core.naming import shadow_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.document_links import target_key
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey

FOUND_MAX: Final = 5_000  # not a setting: derived rows one read of a page's items finds
VERSIONS_MAX: Final = 1_000  # not a setting: versions of one derived row judged


@dataclass(frozen=True, slots=True)
class DocumentLink:
    """A document built from one of the person's items: its own address and the item's."""

    namespace: str
    source_uri: str
    item_namespace: str
    item_uri: str


@dataclass(frozen=True, slots=True)
class MemoryEdge:
    """A `derived_from` edge from a memory key to one of the person's item addresses."""

    namespace: str
    memory_key: str
    item_uri: str


@dataclass(frozen=True, slots=True)
class MemoryHead:
    """The newest version of one memory row a derived edge reaches, as stored: a shadow
    row's namespace is the shadow."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str
    version: int
    value: str
    label_set_id: int
    gone: bool  # a tombstone or a redacted head: nothing left to judge in its text
    sensitivity: str = ""

    @property
    def key(self) -> MemoryKey:
        return (self.namespace, self.agent, self.user_id, self.session_id, self.memory_key)


@dataclass(frozen=True, slots=True)
class Version:
    """One stored version of a derived row below its head: a document's revision with its
    title and text, or a memory's (memory_id, version) with its value."""

    revision: int
    memory_id: str
    texts: tuple[str, ...]


def document_key(namespace: str, source_uri: str) -> str:
    """A derived document's key in the saga's items and the preview record."""
    return json.dumps(["document", namespace, source_uri])


def memory_key_text(kind: str, key: MemoryKey) -> str:
    """A derived memory's (or shadow row's) key in the saga's items and the preview
    record, its kind first so no decision's key (`speaker_items.key_text`) reads alike."""
    return json.dumps([kind, *key])


def parse_key(text: str) -> tuple[str, tuple[str, ...]]:
    """(kind, parts) of a key `document_key` or `memory_key_text` wrote."""
    parts = json.loads(text)
    return str(parts[0]), tuple(str(p) for p in parts[1:])


_DOCUMENTS_FROM = """
    SELECT target_namespace, target_key, namespace, source_uri
    FROM loom.document_link_targets FINAL
    WHERE org = {org:String} AND kind = 'derived_from' AND tombstoned_at IS NULL
      AND (target_namespace, target_key) IN {keys:Array(Tuple(String, UInt64))}
    LIMIT {lim:UInt32}
"""


async def documents_from(
    org: str,
    items: Sequence[tuple[str, str]],
    *,
    limit: int = FOUND_MAX,
    ch: _CHClient | None = None,
) -> list[DocumentLink]:
    """The live `derived_from` edges naming one of `items` ((namespace, address) of the
    person's items), at most `limit` per slice of them: each document built from an item,
    in any namespace of the org. An edge whose key matches no item (a collision) names
    nothing."""
    keyed = {(ns, target_key(org, ns, uri)): (ns, uri) for ns, uri in items}
    if not keyed:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        _DOCUMENTS_FROM,
        {"org": org, "keys": sorted(keyed), "lim": limit},
        "keys",
    )
    out: list[DocumentLink] = []
    for r in rows:
        item = keyed.get((str(r["target_namespace"]), int(r["target_key"])))
        if item is not None:
            out.append(DocumentLink(str(r["namespace"]), str(r["source_uri"]), *item))
    return sorted(set(out), key=lambda d: (d.namespace, d.source_uri, d.item_uri))


# `to_key` has a bloom index; a run reflection's edge is not a derivation of the row.
_MEMORY_EDGES = """
    SELECT DISTINCT namespace, from_key, to_key
    FROM loom.operator_edges FINAL
    WHERE org = {org:String} AND relation = 'derived_from' AND tombstoned_at IS NULL
      AND to_key IN {uris:Array(String)}
      AND from_key != concat('reflection:', run_id)
    LIMIT {lim:UInt32}
"""


async def memory_edges(
    org: str, uris: Sequence[str], *, limit: int = FOUND_MAX, ch: _CHClient | None = None
) -> list[MemoryEdge]:
    """The live `derived_from` edges into one of `uris` (the person's item addresses),
    from a memory key of any namespace of the org, at most `limit` per slice of them."""
    if not uris:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        _MEMORY_EDGES,
        {"org": org, "uris": sorted(set(uris)), "lim": limit},
        "uris",
    )
    return sorted(
        {MemoryEdge(str(r["namespace"]), str(r["from_key"]), str(r["to_key"])) for r in rows},
        key=lambda e: (e.namespace, e.memory_key, e.item_uri),
    )


_MEMORY_HEADS = """
    SELECT namespace, agent, user_id, session_id, memory_key,
           toString(argMax(memory_id, version)) AS memory_id, max(version) AS top,
           argMax(value, version) AS value, argMax(label_set_id, version) AS label_set_id,
           argMax(tombstoned_at IS NOT NULL OR status = 'tombstoned'
                  OR redacted_at IS NOT NULL, version) AS gone,
           argMax(sensitivity, version) AS sensitivity
    FROM loom.memory
    WHERE org = {org:String} AND (namespace, memory_key) IN {pairs:Array(Tuple(String, String))}
    GROUP BY namespace, agent, user_id, session_id, memory_key
"""


async def memory_heads(
    org: str, edges: Sequence[MemoryEdge], *, ch: _CHClient | None = None
) -> list[MemoryHead]:
    """The newest version of every row at each edge's memory key, under any identity, in
    the edge's namespace and its derived shadow; the extractor's decisions left out."""
    pairs = {(ns, e.memory_key) for e in edges for ns in (e.namespace, shadow_of(e.namespace))}
    out = await _heads(org, pairs, ch)
    return [h for h in out if (h.agent, h.user_id, h.session_id) != (EXTRACTOR_AGENT, "-", "-")]


async def memory_heads_at(
    org: str, keys: Sequence[MemoryKey], *, ch: _CHClient | None = None
) -> dict[MemoryKey, MemoryHead]:
    """key -> the newest version of the memory at each of `keys`; a key with no row is
    absent."""
    wanted = set(keys)
    found = await _heads(org, {(k[0], k[4]) for k in wanted}, ch)
    return {h.key: h for h in found if h.key in wanted}


async def _heads(org: str, pairs: set[tuple[str, str]], ch: _CHClient | None) -> list[MemoryHead]:
    if not pairs:
        return []
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(), _MEMORY_HEADS, {"org": org, "pairs": sorted(pairs)}, "pairs"
        )
    return sorted((_head(r) for r in rows), key=lambda h: h.key)


def _head(r: Mapping[str, Any]) -> MemoryHead:
    return MemoryHead(
        namespace=str(r["namespace"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        version=int(r["top"]),
        value=str(r["value"] or ""),
        label_set_id=int(r["label_set_id"] or 0),
        gone=bool(r["gone"]),
        sensitivity=str(r["sensitivity"] or ""),
    )


_MEMORY_VERSIONS = """
    SELECT memory_id, version, value, redacted, tombstoned FROM (
        SELECT toString(memory_id) AS memory_id, version, value,
               redacted_at IS NOT NULL AS redacted,
               tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
        FROM loom.memory_versions WHERE {at}
        UNION ALL
        SELECT toString(memory_id) AS memory_id, version, value,
               redacted_at IS NOT NULL AS redacted,
               tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
        FROM loom.memory WHERE {at}
    )
    ORDER BY version, redacted DESC
    LIMIT 1 BY memory_id, version
    LIMIT {{lim:UInt32}}
"""
_AT_KEY = (
    "org = {org:String} AND namespace = {ns:String} AND agent = {a:String}"
    " AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String}"
)


@dataclass(frozen=True, slots=True)
class MemoryVersion:
    memory_id: str
    version: int
    value: str
    redacted: bool
    tombstoned: bool


async def memory_versions(
    org: str, key: MemoryKey, *, limit: int = VERSIONS_MAX, ch: _CHClient | None = None
) -> list[MemoryVersion]:
    """Every stored version of the memory at `key`, oldest first, a redacted one as
    redacted: what an erasure scrubs or redacts. Read with sequential consistency."""
    ns, agent, user_id, session_id, memory_key = key
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            _MEMORY_VERSIONS.format(at=_AT_KEY),
            {
                "org": org,
                "ns": ns,
                "a": agent,
                "u": user_id,
                "s": session_id,
                "k": memory_key,
                "lim": limit,
            },
        )
    return [
        MemoryVersion(
            memory_id=str(r["memory_id"]),
            version=int(r["version"]),
            value=str(r["value"] or ""),
            redacted=bool(r["redacted"]),
            tombstoned=bool(r["tombstoned"]),
        )
        for r in rows
    ]


# The same read for many keys at once: each key's versions (VERSIONS_MAX at most),
# oldest first, a version held redacted by any copy as redacted.
_KEY_COLUMNS = "namespace, agent, user_id, session_id, memory_key"
_AT_KEYS = (
    "org = {org:String} AND (namespace, agent, user_id, session_id, memory_key)"
    " IN {keys:Array(Tuple(String, String, String, String, String))}"
)
_MEMORY_VERSIONS_BY_KEYS = """
    SELECT * FROM (
        SELECT @KEYS, memory_id, version, value, redacted, tombstoned FROM (
            SELECT @KEYS, toString(memory_id) AS memory_id, version, value,
                   redacted_at IS NOT NULL AS redacted,
                   tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
            FROM loom.memory_versions WHERE @AT
            UNION ALL
            SELECT @KEYS, toString(memory_id) AS memory_id, version, value,
                   redacted_at IS NOT NULL AS redacted,
                   tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
            FROM loom.memory WHERE @AT
        )
        ORDER BY @KEYS, version, redacted DESC
        LIMIT 1 BY @KEYS, memory_id, version
    )
    ORDER BY @KEYS, version
    LIMIT {lim:UInt32} BY @KEYS
""".replace("@KEYS", _KEY_COLUMNS).replace("@AT", _AT_KEYS)


async def memory_versions_by_keys(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    limit: int = VERSIONS_MAX,
    ch: _CHClient | None = None,
) -> dict[MemoryKey, list[MemoryVersion]]:
    """`memory_versions` of each of `keys`, read together: key -> its versions, oldest
    first; a key with none is absent."""
    if not keys:
        return {}
    params = {"org": org, "keys": sorted(set(keys)), "lim": limit}
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(), _MEMORY_VERSIONS_BY_KEYS, params, "keys"
        )
    out: dict[MemoryKey, list[MemoryVersion]] = {}
    for r in rows:
        key = (str(r["namespace"]), str(r["agent"]), str(r["user_id"]), str(r["session_id"]))
        out.setdefault((*key, str(r["memory_key"])), []).append(
            MemoryVersion(
                memory_id=str(r["memory_id"]),
                version=int(r["version"]),
                value=str(r["value"] or ""),
                redacted=bool(r["redacted"]),
                tombstoned=bool(r["tombstoned"]),
            )
        )
    return out


_DOCUMENT_REVISIONS = """
    SELECT revision, argMax(title, version) AS title, argMax(content, version) AS content
    FROM loom.documents
    WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}
      AND revision < {head:UInt64}
    GROUP BY revision ORDER BY revision LIMIT {lim:UInt32}
"""


async def document_revisions(
    org: str,
    namespace: str,
    source_uri: str,
    head_revision: int,
    *,
    limit: int = VERSIONS_MAX,
    ch: _CHClient | None = None,
) -> list[Version]:
    """Each stored revision of the document below `head_revision`, oldest first, with
    its title and text: what a kept derived document's scrub judges. Every version read
    (no FINAL), with sequential consistency."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            _DOCUMENT_REVISIONS,
            {
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "head": int(head_revision),
                "lim": limit,
            },
        )
    return [
        Version(
            revision=int(r["revision"]),
            memory_id="",
            texts=(str(r["title"] or ""), str(r["content"] or "")),
        )
        for r in rows
    ]


_MEMORY_LEFT = """
    SELECT count() AS n FROM (
        SELECT memory_id, version FROM (
            SELECT memory_id, version, redacted_at, value FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT memory_id, version, redacted_at, value FROM loom.memory WHERE {at}
        )
        WHERE true{only}
        GROUP BY memory_id, version
        HAVING max(redacted_at IS NULL AND value != '') = 1
    )
"""


async def memory_left(
    org: str,
    key: MemoryKey,
    versions: Sequence[tuple[str, int]] | None = None,
    *,
    ch: _CHClient | None = None,
) -> int:
    """How many versions of the memory at `key` still hold their text unredacted: every
    one (an erased row), or only `versions` ((memory_id, version) a scrub named). Read
    with sequential consistency."""
    ns, agent, user_id, session_id, memory_key = key
    only = ""
    params: dict[str, Any] = {
        "org": org,
        "ns": ns,
        "a": agent,
        "u": user_id,
        "s": session_id,
        "k": memory_key,
    }
    if versions is not None:
        if not versions:
            return 0
        only = " AND (toString(memory_id), version) IN {vs:Array(Tuple(String, UInt64))}"
        params["vs"] = sorted({(m, int(v)) for m, v in versions})
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            _MEMORY_LEFT.format(at=_AT_KEY, only=only), params
        )
    return int((row or {}).get("n") or 0)


# `memory_left` for many keys at once, with whether each key's newest version is still no
# tombstone: the census of the memories an erasure erased, one statement for every key.
_MEMORY_LEFT_BY_KEYS = """
    SELECT @KEYS, countIf(held) AS n, NOT argMax(tombstoned, version) AS live FROM (
        SELECT @KEYS, memory_id, version,
               max(redacted_at IS NULL AND value != '') AS held,
               max(tombstoned_at IS NOT NULL OR status = 'tombstoned') AS tombstoned
        FROM (
            SELECT @KEYS, memory_id, version, redacted_at, value, tombstoned_at, status
            FROM loom.memory_versions WHERE @AT
            UNION ALL
            SELECT @KEYS, memory_id, version, redacted_at, value, tombstoned_at, status
            FROM loom.memory WHERE @AT
        )
        GROUP BY @KEYS, memory_id, version
    )
    GROUP BY @KEYS
""".replace("@KEYS", _KEY_COLUMNS).replace("@AT", _AT_KEYS)


@dataclass(frozen=True, slots=True)
class MemoryLeft:
    versions: int  # versions still holding their text unredacted
    live_head: bool  # the newest version is no tombstone


async def memory_left_by_keys(
    org: str, keys: Sequence[MemoryKey], *, ch: _CHClient | None = None
) -> dict[MemoryKey, MemoryLeft]:
    """What each erased memory at `keys` still holds, read together with sequential
    consistency: key -> its versions holding text and whether its head is live; a key
    with no version is absent."""
    if not keys:
        return {}
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            _MEMORY_LEFT_BY_KEYS,
            {"org": org, "keys": sorted(set(keys))},
            "keys",
        )
    return {
        (
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        ): MemoryLeft(versions=int(r["n"]), live_head=bool(r["live"]))
        for r in rows
    }


__all__ = [
    "FOUND_MAX",
    "VERSIONS_MAX",
    "DocumentLink",
    "MemoryEdge",
    "MemoryHead",
    "MemoryLeft",
    "MemoryVersion",
    "Version",
    "document_key",
    "document_revisions",
    "documents_from",
    "memory_edges",
    "memory_heads",
    "memory_heads_at",
    "memory_key_text",
    "memory_left",
    "memory_left_by_keys",
    "memory_versions",
    "memory_versions_by_keys",
    "parse_key",
]

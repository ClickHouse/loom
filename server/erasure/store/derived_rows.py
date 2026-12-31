"""The rows a person erasure finds through recorded provenance from the person's items
(docs/architecture/speaker-erasure.md, "Derived rows"): a document whose `derived_from`
edge names an item (`loom.document_link_targets`), and a memory whose `derived_from` edge
in `loom.operator_edges` points at an item's address, stored in the edge's namespace or
in its derived shadow (a shadow row), and a shadow row whose label set carries one of the
person's copies behind a mirror line (`labelled_keys`: a per-item label entry is recorded
provenance, as an edge is). Never a row's text and never a run's reads: a row that records
only its run is not found. Beside them, the links a found document declares into a mirror
whose copies the preview read only up to its bound (`links_into`).

Every statement binds the org; a derived row may sit in any namespace of it, and the
caller decides which it may list. The extractor's decisions are left out: the decision
step finds and purges them through their own lineage. Reads only.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core.ch import decision_reads, decision_settings, sequential_reads
from server.core.ch_params import chunks, chunks_multi, pair_widths
from server.core.key_range import after_key_params, after_key_sql
from server.core.naming import shadow_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.document_links import REVERSE_IN_ORDER, target_key
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey

FOUND_PAGE: Final = 5_000  # not a setting: edges one read answers, paged until the last
VERSIONS_PAGE: Final = 1_000  # not a setting: memory versions one read answers
# not a setting: document revisions one read answers, each with its title and text: as
# many bodies as the saga holds documents in memory at once (`speaker_saga.PAGE`)
REVISIONS_PAGE: Final = 20


@dataclass(frozen=True, slots=True)
class DocumentLink:
    """A document's `derived_from` link: its own address and its target's, one of the
    person's items (`documents_from`) or a document of a mirror (`links_into`)."""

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
    value: str  # as stored: the JSON `memory.set` wrote
    label_set_id: int
    gone: bool  # a tombstone or a redacted head: nothing left to judge in its text
    tombstoned: bool = False  # deleted: what an erased row's head must be
    sensitivity: str = ""  # its label: a `high` one's text is never listed

    @property
    def key(self) -> MemoryKey:
        return (self.namespace, self.agent, self.user_id, self.session_id, self.memory_key)


@dataclass(frozen=True, slots=True)
class Version:
    """One stored revision of a derived document below a bound, with its title and text."""

    revision: int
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


# A page at a time past the cursor, compared column by column so the primary index reads
# only the range past it. With the kind fixed, the order is the reverse table's own
# across every key asked, so under `REVERSE_IN_ORDER` a read stops near its LIMIT,
# whether it binds one key or several. The keys asked bound even a first read's range, so
# every read takes the settings.
_DOCUMENTS_AFTER = after_key_sql(
    ("target_namespace", "target_key", "namespace", "source_uri"),
    ("String", "UInt64", "String", "String"),
)
_DOCUMENTS_FROM = f"""
    SELECT target_namespace, target_key, namespace, source_uri
    FROM loom.document_link_targets FINAL
    WHERE org = {{org:String}} AND kind = 'derived_from' AND tombstoned_at IS NULL
      AND (target_namespace, target_key) IN {{keys:Array(Tuple(String, UInt64))}}
      AND {_DOCUMENTS_AFTER}
    ORDER BY target_namespace, target_key, namespace, source_uri
    LIMIT {{lim:UInt32}}{REVERSE_IN_ORDER}
"""


async def _paged(
    ch: _CHClient,
    sql: str,
    params: dict[str, Any],
    key: str,
    after: tuple[Any, ...],
    last: Any,
    limit: int,
    *,
    later: str | None = None,
) -> list[dict[str, Any]]:
    """Every row of a keyset read, `params[key]` bound a slice at a time and each slice
    read `limit` rows a page from `after`, the next page from `last(row)` of the page's
    last row, bound column by column (`after_key_params`): no row is left past a cap.
    From a slice's second read on, the statement is `later` when given, `sql` otherwise."""
    out: list[dict[str, Any]] = []
    for part in chunks(params[key]):
        at, statement = after, sql
        while True:
            rows = await ch.query_all(
                statement, params | {key: part, "lim": limit} | after_key_params(at)
            )
            out += rows
            if len(rows) < limit:
                break
            at, statement = last(rows[-1]), later or sql
    return out


async def documents_from(
    org: str,
    items: Sequence[tuple[str, str]],
    *,
    limit: int = FOUND_PAGE,
    ch: _CHClient | None = None,
) -> list[DocumentLink]:
    """Every live `derived_from` edge naming one of `items` ((namespace, address) of the
    person's items), read `limit` a page: each document built from an item, in any
    namespace of the org. An edge whose key matches no item (a collision) names
    nothing. Each read reads the granules holding the edges it takes, plus up to four of
    each part around each item's edges (`_DOCUMENTS_FROM`), so the reads of an item's
    edges read them once, plus those granules per read."""
    keyed = {(ns, target_key(org, ns, uri)): (ns, uri) for ns, uri in items}
    if not keyed:
        return []
    rows = await _paged(
        ch or _default_client(),
        _DOCUMENTS_FROM,
        {"org": org, "keys": sorted(keyed)},
        "keys",
        ("", 0, "", ""),
        lambda r: (
            str(r["target_namespace"]),
            int(r["target_key"]),
            str(r["namespace"]),
            str(r["source_uri"]),
        ),
        limit,
    )
    out: list[DocumentLink] = []
    for r in rows:
        item = keyed.get((str(r["target_namespace"]), int(r["target_key"])))
        if item is not None:
            out.append(DocumentLink(str(r["namespace"]), str(r["source_uri"]), *item))
    return sorted(set(out), key=lambda d: (d.namespace, d.source_uri, d.item_uri))


# Point ranges of the sort key's prefix, a page at a time past the cursor, compared column
# by column so the primary index reads only the range past it. Its order runs past the
# sort key's prefix (`kind`, `edge_id` come before the target there) and DISTINCT sorts
# it, so a read sorts what it reads and keeps its threads.
_LINKS_AFTER = after_key_sql(
    ("namespace", "source_uri", "target_namespace", "target_uri"), ("String",) * 4
)
_LINKS_INTO = f"""
    SELECT DISTINCT namespace, source_uri, target_namespace, target_uri
    FROM loom.document_links FINAL
    WHERE org = {{org:String}} AND kind = 'derived_from' AND tombstoned_at IS NULL
      AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
      AND target_namespace IN {{mirrors:Array(String)}}
      AND {_LINKS_AFTER}
    ORDER BY namespace, source_uri, target_namespace, target_uri
    LIMIT {{lim:UInt32}}
"""


async def links_into(
    org: str,
    documents: Sequence[tuple[str, str]],
    mirrors: Sequence[str],
    *,
    limit: int = FOUND_PAGE,
    ch: _CHClient | None = None,
) -> list[DocumentLink]:
    """Every live `derived_from` link one of `documents` ((namespace, address)) declares
    to a document of one of `mirrors`, read `limit` a page from `loom.document_links`,
    where the documents asked bound the read, not the mirrors' targets. Sequential reads
    with the decision settings: a link they miss lists a document built from a copy past
    a search's bound instead of hiding it."""
    if not documents or not mirrors:
        return []

    def link(r: Mapping[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(r["namespace"]),
            str(r["source_uri"]),
            str(r["target_namespace"]),
            str(r["target_uri"]),
        )

    with sequential_reads(), decision_reads():
        rows = await _paged(
            ch or _default_client(),
            _LINKS_INTO,
            {"org": org, "docs": sorted(set(documents)), "mirrors": sorted(set(mirrors))},
            "docs",
            ("", "", "", ""),
            link,
            limit,
        )
    return [DocumentLink(*link(r)) for r in rows]


# One thread in blocks smaller than a granule of `loom.operator_edges` (index_granularity
# 8192): a FINAL read in that table's key order then stops past its LIMIT within the
# granules each part's PREWHERE reads ahead. On its threads it would read every granule
# past the cursor that the `to_key` index keeps, and in blocks of a whole granule, several
# more granules of each part, as its `to_key` filter keeps few rows of each.
_EDGES_IN_ORDER: Final = " SETTINGS max_threads = 1, max_block_size = 1024"
# `to_key` has a bloom index; a run reflection's edge is not a derivation of the row. A
# page at a time past the cursor, compared column by column so the primary index reads only
# the range past it, in the order of the sort key's prefix past the org.
_EDGES_AFTER = after_key_sql(("namespace", "from_key", "to_key"), ("String",) * 3)
_MEMORY_EDGES = f"""
    SELECT DISTINCT namespace, from_key, to_key
    FROM loom.operator_edges FINAL
    WHERE org = {{org:String}} AND relation = 'derived_from' AND tombstoned_at IS NULL
      AND to_key IN {{uris:Array(String)}}
      AND from_key != concat('reflection:', run_id)
      AND {_EDGES_AFTER}
    ORDER BY namespace, from_key, to_key
    LIMIT {{lim:UInt32}}
"""
# A slice's first read keeps its threads: its cursor bounds nothing, and one thread reading
# every granule of the org that the `to_key` index keeps, as a read finding fewer edges
# than its LIMIT does, takes two to five times as long in an org of tens of millions of
# edges. From the second read on, the cursor bounds the key range, and a read runs under
# `_EDGES_IN_ORDER`.
_MEMORY_EDGES_IN_ORDER = _MEMORY_EDGES + _EDGES_IN_ORDER


async def memory_edges(
    org: str, uris: Sequence[str], *, limit: int = FOUND_PAGE, ch: _CHClient | None = None
) -> list[MemoryEdge]:
    """Every live `derived_from` edge into one of `uris` (the person's item addresses),
    from a memory key of any namespace of the org, read `limit` a page. A slice's first
    read reads every granule the `to_key` index keeps, on its threads; each later read
    reads on from its cursor until it holds `limit` edges, through those granules, plus
    the granules each part's PREWHERE reads ahead (`_MEMORY_EDGES_IN_ORDER`). So the reads
    of a slice read those granules at most twice, plus those read ahead."""
    if not uris:
        return []
    rows = await _paged(
        ch or _default_client(),
        _MEMORY_EDGES,
        {"org": org, "uris": sorted(set(uris))},
        "uris",
        ("", "", ""),
        lambda r: (str(r["namespace"]), str(r["from_key"]), str(r["to_key"])),
        limit,
        later=_MEMORY_EDGES_IN_ORDER,
    )
    return sorted(
        {MemoryEdge(str(r["namespace"]), str(r["from_key"]), str(r["to_key"])) for r in rows},
        key=lambda e: (e.namespace, e.memory_key, e.item_uri),
    )


# The rows of the shadows asked any stored version of which carries one of the label sets
# asked, by key and label set, in the sort key's order a page at a time past the cursor,
# compared column by column so each table's primary index reads only the range past its
# key: the versions history keeps, which no merge drops, and the heads beside them.
# Neither sort key holds `label_set_id`: each table's `label_set_bloom` index keeps the
# read to the granules holding the sets asked. The two tables' rows are merged and sorted
# under DISTINCT, so a read keeps its threads.
_LABELLED_AFTER = after_key_sql(
    ("namespace", "agent", "user_id", "session_id", "memory_key", "label_set_id"),
    ("String",) * 5 + ("UInt64",),
)
_LABELLED_AT = (
    "org = {org:String} AND namespace IN {shadows:Array(String)} AND (namespace, label_set_id)"
    f" IN {{sets:Array(Tuple(String, UInt64))}} AND {_LABELLED_AFTER}"
)
_LABELLED_KEYS = f"""
    SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, label_set_id
    FROM (
        SELECT namespace, agent, user_id, session_id, memory_key, label_set_id
        FROM loom.memory_versions WHERE {_LABELLED_AT}
        UNION ALL
        SELECT namespace, agent, user_id, session_id, memory_key, label_set_id
        FROM loom.memory WHERE {_LABELLED_AT}
    )
    ORDER BY namespace, agent, user_id, session_id, memory_key, label_set_id
    LIMIT {{lim:UInt32}}
"""


async def labelled_keys(
    org: str,
    sets: Sequence[tuple[str, int]],
    *,
    limit: int = FOUND_PAGE,
    ch: _CHClient | None = None,
) -> list[tuple[MemoryKey, int]]:
    """(key, label set id) of every row of a shadow of `sets` ((shadow, label set id))
    with a stored version that carries that set, in `loom.memory_versions` or as its head,
    read `limit` a page with sequential consistency: the rows whose label carries an item,
    found as a `derived_from` edge finds a memory, the same before and after a merge drops
    a head's older versions. The extractor's decisions are left out."""
    client = ch or _default_client()
    out: list[tuple[MemoryKey, int]] = []
    # Not `_paged`: each part binds its own shadows, and every page is a sequential read
    # with the decision settings.
    for part in chunks(sorted(set(sets))):
        params = {"org": org, "shadows": sorted({s for s, _id in part}), "sets": part}
        after: tuple[Any, ...] = ("", "", "", "", "", 0)
        while True:
            with sequential_reads():
                rows = await client.query_all(
                    _LABELLED_KEYS,
                    params | after_key_params(after) | {"lim": limit},
                    settings=decision_settings(),
                )
            found = [(_key_of(r), int(r["label_set_id"])) for r in rows]
            out += [(k, i) for k, i in found if k[1:4] != (EXTRACTOR_AGENT, "-", "-")]
            if len(rows) < limit:
                break
            after = (*found[-1][0], found[-1][1])
    return out


_MEMORY_HEADS = """
    SELECT namespace, agent, user_id, session_id, memory_key,
           toString(argMax(memory_id, version)) AS memory_id, max(version) AS top,
           argMax(value, version) AS value, argMax(label_set_id, version) AS label_set_id,
           argMax(tombstoned_at IS NOT NULL OR status = 'tombstoned'
                  OR redacted_at IS NOT NULL, version) AS gone,
           argMax(tombstoned_at IS NOT NULL OR status = 'tombstoned', version) AS tombstoned,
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
        tombstoned=bool(r["tombstoned"]),
        sensitivity=str(r["sensitivity"] or ""),
    )


# A page in (version, memory_id) order from `after`.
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
    WHERE (version, memory_id) > {{after:Tuple(UInt64, String)}}
    ORDER BY version, memory_id, redacted DESC
    LIMIT 1 BY memory_id, version
    LIMIT {{lim:UInt32}}
"""
_AT_KEY = (
    "org = {org:String} AND namespace = {ns:String} AND agent = {a:String}"
    " AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String}"
)
_AT_KEYS = (
    "org = {org:String} AND (namespace, agent, user_id, session_id, memory_key)"
    " IN {keys:Array(Tuple(String, String, String, String, String))}"
)


@dataclass(frozen=True, slots=True)
class MemoryVersion:
    memory_id: str
    version: int
    value: str  # as stored: the JSON `memory.set` wrote
    redacted: bool
    tombstoned: bool


def _key_params(org: str, key: MemoryKey) -> dict[str, Any]:
    ns, agent, user_id, session_id, memory_key = key
    return {"org": org, "ns": ns, "a": agent, "u": user_id, "s": session_id, "k": memory_key}


def _version(r: Mapping[str, Any]) -> MemoryVersion:
    return MemoryVersion(
        memory_id=str(r["memory_id"]),
        version=int(r["version"]),
        value=str(r["value"] or ""),
        redacted=bool(r["redacted"]),
        tombstoned=bool(r["tombstoned"]),
    )


async def _versions_page(
    client: _CHClient, org: str, key: MemoryKey, after: tuple[int, str], limit: int
) -> list[MemoryVersion]:
    with sequential_reads():
        rows = await client.query_all(
            _MEMORY_VERSIONS.format(at=_AT_KEY),
            _key_params(org, key) | {"after": after, "lim": limit},
        )
    return [_version(r) for r in rows]


async def memory_versions(
    org: str,
    key: MemoryKey,
    *,
    limit: int = VERSIONS_PAGE,
    ch: _CHClient | None = None,
) -> AsyncIterator[list[MemoryVersion]]:
    """Every stored version of the memory at `key`, oldest first, `limit` a page, a
    redacted one as redacted: what an erasure redacts. Read with sequential
    consistency."""
    client = ch or _default_client()
    after: tuple[int, str] = (0, "")
    while True:
        page = await _versions_page(client, org, key, after, limit)
        if page:
            yield page
        if len(page) < limit:
            return
        after = (page[-1].version, page[-1].memory_id)


async def version_above(
    org: str, key: MemoryKey, version: int, *, ch: _CHClient | None = None
) -> MemoryVersion | None:
    """The oldest stored version of the memory at `key` above `version`, or None: what
    superseded a judged head. Read with sequential consistency."""
    # A memory_id is never empty, so every version above `version` sorts past this.
    page = await _versions_page(ch or _default_client(), org, key, (version + 1, ""), 1)
    return page[0] if page else None


# The same read for many memories at once, each by its key and its id: each one's
# versions no copy holds redacted, from `since`, oldest first, `lim` at most. Only what a
# redaction names leaves the server, never a version's text. The key leads the tuple, so
# the sort key bounds the read, and another memory written at a key since is never read.
_KEY_COLUMNS = "namespace, agent, user_id, session_id, memory_key"
_AT_MEMORIES = (
    "org = {org:String} AND (namespace, agent, user_id, session_id, memory_key, memory_id)"
    " IN {memories:Array(Tuple(String, String, String, String, String, UUID))}"
)
_UNREDACTED_BY_IDS = """
    SELECT @KEYS, toString(memory_id) AS id, version FROM (
        SELECT @KEYS, memory_id, version, redacted_at IS NOT NULL AS redacted
        FROM loom.memory_versions WHERE @AT AND version >= {since:UInt64}
        UNION ALL
        SELECT @KEYS, memory_id, version, redacted_at IS NOT NULL AS redacted
        FROM loom.memory WHERE @AT AND version >= {since:UInt64}
    )
    GROUP BY @KEYS, memory_id, version
    HAVING NOT max(redacted)
    ORDER BY @KEYS, memory_id, version
    LIMIT {lim:UInt32} BY @KEYS, memory_id
""".replace("@KEYS", _KEY_COLUMNS).replace("@AT", _AT_MEMORIES)

MemoryAt = tuple[MemoryKey, str]  # a memory: its key and its id


def _key_of(r: Mapping[str, Any]) -> MemoryKey:
    return (
        str(r["namespace"]),
        str(r["agent"]),
        str(r["user_id"]),
        str(r["session_id"]),
        str(r["memory_key"]),
    )


def _bound(memories: Sequence[MemoryAt]) -> list[tuple[str, ...]]:
    """`memories` as `_AT_MEMORIES` binds them: each key's fields, then the id."""
    return sorted({(*key, memory_id) for key, memory_id in memories})


async def _unredacted_page(
    client: _CHClient, org: str, memories: Sequence[MemoryAt], since: int, limit: int
) -> dict[MemoryAt, list[int]]:
    params = {"org": org, "memories": _bound(memories), "since": since, "lim": limit}
    with sequential_reads():
        rows = await query_all_sliced(client, _UNREDACTED_BY_IDS, params, "memories")
    out: dict[MemoryAt, list[int]] = {}
    for r in rows:
        out.setdefault((_key_of(r), str(r["id"])), []).append(int(r["version"]))
    return out


async def unredacted_versions_by_ids(
    org: str,
    memories: Sequence[MemoryAt],
    *,
    limit: int = VERSIONS_PAGE,
    ch: _CHClient | None = None,
) -> AsyncIterator[dict[MemoryAt, list[int]]]:
    """Every version of each of `memories` that no copy holds redacted, read with
    sequential consistency, a page at a time: (key, memory id) -> up to `limit` of its
    versions, oldest first; one with none is absent. The first page reads every memory
    together; each memory that filled its page is read on alone from its next version
    until a page comes back short. A key deleted and written again holds another memory
    under another id, which is not read."""
    if not memories:
        return
    client = ch or _default_client()
    first = await _unredacted_page(client, org, memories, 0, limit)
    if first:
        yield first
    for at, versions in first.items():
        page = versions
        while len(page) == limit:
            page = (await _unredacted_page(client, org, [at], page[-1] + 1, limit)).get(at, [])
            if page:
                yield {at: page}


# The unredacted versions of the memories `{at}` names, by key and then oldest first, a
# page at a time from `after`.
_STORED_VERSIONS = """
    SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version,
           any(value) AS value, false AS redacted, max(tombstoned) AS tombstoned
    FROM (
        SELECT namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS memory_id, version, value, redacted_at,
               tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
        FROM loom.memory_versions WHERE {at}
        UNION ALL
        SELECT namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS memory_id, version, value, redacted_at,
               tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
        FROM loom.memory WHERE {at}
    )
    WHERE (namespace, agent, user_id, session_id, memory_key, version, memory_id)
          > {{after:Tuple(String, String, String, String, String, UInt64, String)}}
    GROUP BY namespace, agent, user_id, session_id, memory_key, memory_id, version
    HAVING max(redacted_at IS NOT NULL) = 0
    ORDER BY namespace, agent, user_id, session_id, memory_key, version, memory_id
    LIMIT {{lim:UInt32}}
"""


async def stored_versions(
    org: str,
    keys: set[MemoryKey],
    *,
    limit: int = VERSIONS_PAGE,
    ch: _CHClient | None = None,
) -> AsyncIterator[list[tuple[MemoryKey, MemoryVersion]]]:
    """The unredacted versions of the memories at `keys`, by key and then oldest first,
    `limit` a page, one statement a page for as many keys as a parameter carries: what a
    row its writer deleted, or a kept row's earlier versions, is judged by. A key the
    caller drops from `keys` between pages is read no further. Read with sequential
    consistency."""
    client = ch or _default_client()
    for part in chunks(sorted(keys)):
        after: tuple[Any, ...] = ("", "", "", "", "", 0, "")
        while wanted := [k for k in part if k in keys]:
            with sequential_reads():
                rows = await client.query_all(
                    _STORED_VERSIONS.format(at=_AT_KEYS),
                    {"org": org, "keys": wanted, "after": after, "lim": limit},
                )
            page = [(_key_of(r), _version(r)) for r in rows]
            if page:
                yield page
            if len(page) < limit:
                break
            last_key, last = page[-1]
            after = (*last_key, last.version, last.memory_id)


# The stored rows of each named document below its bound.
_BELOW = """
    FROM loom.documents
    WHERE org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}
      AND revision < transform(source_uri, {uris:Array(String)}, {below:Array(UInt64)},
                               toUInt64(0))
"""
# The same revisions' numbers alone.
_REVISION_NUMBERS_BELOW = "SELECT DISTINCT source_uri, revision" + _BELOW
# Each named document's revisions below its bound, by address and then oldest first, a
# page at a time from `after`. The page's revisions are picked from their numbers first,
# so a statement aggregates the titles and texts of its own page alone, not of every
# revision left past `after`.
_REVISIONS_BELOW = (
    "SELECT source_uri, revision, argMax(title, version) AS title,"
    " argMax(content, version) AS content"
    + _BELOW
    + " AND (source_uri, revision) IN ("
    + _REVISION_NUMBERS_BELOW
    + " AND (source_uri, revision) > {after:Tuple(String, UInt64)}"
    " ORDER BY source_uri, revision LIMIT {lim:UInt32})"
    " GROUP BY source_uri, revision ORDER BY source_uri, revision"
)


async def revisions_below(
    org: str,
    namespace: str,
    below: dict[str, int],
    *,
    limit: int = REVISIONS_PAGE,
    ch: _CHClient | None = None,
) -> AsyncIterator[list[tuple[str, Version]]]:
    """Each stored revision of the documents of `below` (address -> the revision it is
    read below), by address and then oldest first, `limit` a page, one statement a page
    for as many addresses as a parameter carries, with its title and text: what a
    derived document its writer deleted, or a kept one's scrub, is judged by. An address
    the caller drops from `below` between pages is read no further. Every version read
    (no FINAL), with sequential consistency."""
    client = ch or _default_client()
    for part in chunks_multi(sorted(below.items()), widths=pair_widths):
        after: tuple[str, int] = ("", 0)
        while wanted := [u for u, _b in part if u in below]:
            with sequential_reads():
                rows = await client.query_all(
                    _REVISIONS_BELOW,
                    {
                        "org": org,
                        "ns": namespace,
                        "uris": wanted,
                        "below": [int(below[u]) for u in wanted],
                        "after": after,
                        "lim": limit,
                    },
                )
            page = [
                (
                    str(r["source_uri"]),
                    Version(int(r["revision"]), (str(r["title"] or ""), str(r["content"] or ""))),
                )
                for r in rows
            ]
            if page:
                yield page
            if len(page) < limit:
                break
            after = (page[-1][0], page[-1][1].revision)


async def revision_numbers_below(
    org: str, namespace: str, below: Mapping[str, int], *, ch: _CHClient | None = None
) -> dict[str, list[int]]:
    """address -> the stored revisions of the documents of `below` (address -> the
    revision it is read below), oldest first, without their text: one statement for as
    many addresses as a parameter carries. What a release purges of a document a writer
    revised during its hold. Every version read (no FINAL), with sequential consistency."""
    client = ch or _default_client()
    out: dict[str, list[int]] = defaultdict(list)
    for part in chunks_multi(sorted(below.items()), widths=pair_widths):
        with sequential_reads():
            rows = await client.query_all(
                _REVISION_NUMBERS_BELOW,
                {
                    "org": org,
                    "ns": namespace,
                    "uris": [u for u, _b in part],
                    "below": [int(b) for _u, b in part],
                },
            )
        for r in rows:
            out[str(r["source_uri"])].append(int(r["revision"]))
    return {u: sorted(rs) for u, rs in out.items()}


# The versions of the memories `{at}` names that still hold their text unredacted.
_TEXT_LEFT = """
    SELECT count() AS n FROM (
        SELECT memory_id, version FROM (
            SELECT memory_id, version, redacted_at, value FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT memory_id, version, redacted_at, value FROM loom.memory WHERE {at}
        )
        GROUP BY memory_id, version
        HAVING max(redacted_at IS NULL AND value != '') = 1
    )
"""
_AT_VERSIONS = (
    "org = {org:String} AND (namespace, agent, user_id, session_id, memory_key,"
    " toString(memory_id), version)"
    " IN {keys:Array(Tuple(String, String, String, String, String, String, UInt64))}"
)
# Of each key `{at}` names, bound to the version that ended its judged head (`ends`, in
# the order of `keys`): its versions at or below that version still holding their text,
# and one more while the version there is no tombstone.
_ERASED_LEFT = """
    SELECT sum(texts) + countIf(NOT ended) AS n FROM (
        SELECT countIf(text AND version <= bound) AS texts,
               maxIf(tomb, version = bound) AS ended
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, version,
                   max(redacted_at IS NULL AND value != '') AS text,
                   max(tombstoned) AS tomb,
                   arrayElement({{ends:Array(UInt64)}}, indexOf(
                       {{keys:Array(Tuple(String, String, String, String, String))}},
                       (namespace, agent, user_id, session_id, memory_key))) AS bound
            FROM (
                SELECT namespace, agent, user_id, session_id, memory_key, memory_id,
                       version, redacted_at, value,
                       tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
                FROM loom.memory_versions WHERE {at}
                UNION ALL
                SELECT namespace, agent, user_id, session_id, memory_key, memory_id,
                       version, redacted_at, value,
                       tombstoned_at IS NOT NULL OR status = 'tombstoned' AS tombstoned
                FROM loom.memory WHERE {at}
            )
            GROUP BY namespace, agent, user_id, session_id, memory_key, memory_id, version
        )
        GROUP BY namespace, agent, user_id, session_id, memory_key
    )
"""


async def erased_left(
    org: str, ends: Sequence[tuple[MemoryKey, int]], *, ch: _CHClient | None = None
) -> int:
    """What the erase of each key of `ends` left, each with the version that ended its
    judged head: its versions at or below that one still holding their text, and the
    key itself while that version is no tombstone. A version above it is a later write,
    which the erase never judged. One statement for as many keys as a parameter carries;
    read with sequential consistency."""
    client = ch or _default_client()
    total = 0
    for part in chunks_multi(sorted(set(ends)), widths=pair_widths):
        with sequential_reads():
            rows = await client.query_all(
                _ERASED_LEFT.format(at=_AT_KEYS),
                {"org": org, "keys": [k for k, _e in part], "ends": [int(e) for _k, e in part]},
            )
        total += sum(int(r.get("n") or 0) for r in rows)
    return total


async def versions_left(
    org: str, versions: Sequence[tuple[MemoryKey, str, int]], *, ch: _CHClient | None = None
) -> int:
    """How many of `versions` ((key, memory_id, version) a scrub named) still hold their
    text unredacted: one statement for as many as a parameter carries. Read with
    sequential consistency."""
    rows = sorted({(*k, m, int(v)) for k, m, v in versions})
    if not rows:
        return 0
    with sequential_reads():
        found = await query_all_sliced(
            ch or _default_client(),
            _TEXT_LEFT.format(at=_AT_VERSIONS),
            {"org": org, "keys": rows},
            "keys",
        )
    return sum(int(r.get("n") or 0) for r in found)


# What each memory an erasure erased still holds, many at once, each by its key and its
# id: its versions holding their text unredacted, and whether its newest version is still
# no tombstone. The census of those memories, one statement for every memory.
_MEMORY_LEFT_BY_IDS = """
    SELECT @KEYS, toString(memory_id) AS id, countIf(held) AS n,
           NOT argMax(tombstoned, version) AS live
    FROM (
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
    GROUP BY @KEYS, memory_id
""".replace("@KEYS", _KEY_COLUMNS).replace("@AT", _AT_MEMORIES)


@dataclass(frozen=True, slots=True)
class MemoryLeft:
    versions: int  # versions still holding their text unredacted
    live_head: bool  # the newest version is no tombstone


async def memory_left_by_ids(
    org: str, memories: Sequence[MemoryAt], *, ch: _CHClient | None = None
) -> dict[MemoryAt, MemoryLeft]:
    """What each erased memory of `memories` still holds, read together with sequential
    consistency: (key, memory id) -> its versions holding text and whether its newest
    version is live; one with no version is absent. Another memory written at its key
    since is not read."""
    if not memories:
        return {}
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            _MEMORY_LEFT_BY_IDS,
            {"org": org, "memories": _bound(memories)},
            "memories",
        )
    return {
        (_key_of(r), str(r["id"])): MemoryLeft(versions=int(r["n"]), live_head=bool(r["live"]))
        for r in rows
    }


__all__ = [
    "FOUND_PAGE",
    "REVISIONS_PAGE",
    "VERSIONS_PAGE",
    "DocumentLink",
    "MemoryAt",
    "MemoryEdge",
    "MemoryHead",
    "MemoryLeft",
    "MemoryVersion",
    "Version",
    "document_key",
    "documents_from",
    "erased_left",
    "labelled_keys",
    "links_into",
    "memory_edges",
    "memory_heads",
    "memory_heads_at",
    "memory_key_text",
    "memory_left_by_ids",
    "memory_versions",
    "parse_key",
    "revision_numbers_below",
    "revisions_below",
    "stored_versions",
    "unredacted_versions_by_ids",
    "version_above",
    "versions_left",
]

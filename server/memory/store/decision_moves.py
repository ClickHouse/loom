"""The ClickHouse statements of a mined decision moved from one store of its collection to
the other (`server/memory/app/decision_moves.py`): the read of the decisions a source's
documents hold edges to, the read of the keys whose copy already landed, the reads of what a
move copies through a writer's own path (versions, embeddings, chunks, proposals), and the
copies no other writer owns, each an `INSERT ... SELECT` of the source namespace's rows with
the namespace and the key replaced (the key a move writes the decision at, its own but for a
narrowing's, under its list origin) and every other column kept, the memory id among them;
and, for a narrowing's copy of some versions into a new decision of the mirror, its review
records under the copy's id and key, the reason and note kept only on a record about the
copy's own versions, the read of the key's versions that, with its records, tells a
writer's own edit apart, and the read of what each version's row cites, which tells a
mining's records from a copy's.

Each copy reads its rows in an inner query, so the replaced namespace never stands in for
the stored one in its filter, and is counted first: a copy whose insert wrote fewer rows
than the count is named, and the move stops before the source is purged. Each copy is keyed:
the `ReplacingMergeTree` tables keep one row a key and version, so a repeat lands on the
rows it wrote, and the review records, a plain `MergeTree`, are copied only where the target
holds no review of that id. Where a redaction of an earlier copy in the target blanked code
links' suggestions, as it blanks every one not made from the live head's value, in place at
the link's version, a link is copied with its suggestion only where made from a value whose
links the target holds with one, so the source's row at that version does not bring the
text back. The edges are copied after every other keyed row, in one statement, and before
the records, which a move copies last: a target that holds the decision's edges holds every
copied row but the records, and one that holds its records too holds the whole copy. A
`deleted` edge is not copied: it records what left the source at the key, a decision purged
for good there or one that moved away, and counts, if at all, only there."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, NamedTuple

from server.core import naming, request_work
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_rederive import PENDING as REDERIVE_PENDING
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_ROWS_SQL, SUPPORTING_STATES
from server.memory.domain.redaction_lineage import REDACTED_VALUE, Version
from server.memory.domain.set_chunk_session import set_chunk_session_id

# not a setting: the decisions one source's documents hold edges to in one store; a store
# past it is a defect, not a page
SOURCE_KEYS_MAX: Final = 100_000
# not a setting: the versions one decision key holds; a key past it is a defect
KEY_VERSIONS_MAX: Final = 10_000
# not a setting: the keys of one store that hold a decision's ids; a move writes at one or
# two, so a store past it is a defect
ID_KEYS_MAX: Final = 1_000
# not a setting: the values one decision's code links were made from and hold a suggestion
# from, one or two in practice; past it a copy blanks the suggestions made from the rest
SUGGESTED_MAX: Final = 1_000

_FROM: Final = "org = {org:String} AND namespace = {ns:String}"
# The extractor's rows of the key in the source namespace.
_OWN_KEY: Final = f"{_FROM} AND {EXTRACTOR_ROWS_SQL} AND memory_key = {{key:String}}"
_OF_IDS: Final = f"{_FROM} AND memory_id IN {{ids:Array(UUID)}}"

_SOURCE_KEYS: Final = f"""
SELECT DISTINCT memory_key
FROM loom.decision_sources FINAL
WHERE {_FROM} AND {EXTRACTOR_ROWS_SQL}
  AND doc_namespace = {{ns:String}}
  AND source_name = {{name:String}}
  AND endsWith(source_uri, {{suffix:String}})
  AND state IN {{states:Array(String)}}
ORDER BY memory_key
LIMIT {{lim:UInt32}}"""
_VERSIONS: Final = f"""
SELECT version
FROM loom.memory_versions FINAL
WHERE {_OWN_KEY}
ORDER BY version
LIMIT {{lim:UInt32}}"""
# Each of them with its content hash, whether a redaction replaced its text and the memory
# id it is held under.
_HISTORY: Final = f"""
SELECT version, toStringCutToZero(content_sha256) AS sha, value = {{mark:String}} AS redacted,
  toString(memory_id) AS mid
FROM loom.memory_versions FINAL
WHERE {_OWN_KEY}
ORDER BY version
LIMIT {{lim:UInt32}}"""
# Each of them with its content hash, the memory id it is held under and what its row
# cites.
_CITATIONS: Final = f"""
SELECT version, toStringCutToZero(content_sha256) AS sha, toString(memory_id) AS mid,
  source_resource_id AS cites
FROM loom.memory_versions FINAL
WHERE {_OWN_KEY}
ORDER BY version
LIMIT {{lim:UInt32}}"""
# The extractor's keys of `keys` that hold, under either of the namespace's names
# ({names}), a version a redaction stamped, read without FINAL: any row a mutation stamped
# shows the redaction ran. A version an `anonymize` expiry wrote carries its marker reason
# and deletes no change request, so it counts only once a redaction scrubbed its value,
# which keeps that reason (`expire_reasons.redacted_reason`).
_REDACTED: Final = f"""
SELECT DISTINCT memory_key
FROM loom.memory_versions
WHERE org = {{org:String}} AND namespace IN {{names:Array(String)}} AND {EXTRACTOR_ROWS_SQL}
  AND memory_key IN {{keys:Array(String)}} AND redacted_at IS NOT NULL
  AND NOT (startsWith(redaction_reason, {{anonymized:String}}) AND value != {{scrubbed:String}})
LIMIT {{lim:UInt32}}"""
# The keys of `keys` whose target namespace ({to}) holds, at the key of `to_keys` in the
# same place, a live or kept edge under a memory id the source namespace's edges of the key
# name: a copy that landed.
_COPIED: Final = f"""
SELECT transform(memory_key, {{to_keys:Array(String)}}, {{keys:Array(String)}}, '')
  AS source_key, groupUniqArray(toString(memory_id)) AS ids
FROM loom.decision_sources FINAL
WHERE org = {{org:String}} AND namespace = {{to:String}} AND {EXTRACTOR_ROWS_SQL}
  AND memory_key IN {{to_keys:Array(String)}}
  AND state IN {{states:Array(String)}}
  AND (memory_key, memory_id) IN (
    SELECT transform(memory_key, {{keys:Array(String)}}, {{to_keys:Array(String)}}, ''), memory_id
    FROM loom.decision_sources FINAL
    WHERE {_FROM} AND {EXTRACTOR_ROWS_SQL} AND memory_key IN {{keys:Array(String)}})
GROUP BY source_key
LIMIT {{lim:UInt32}}"""
# The extractor's keys of a store that hold one of a decision's memory ids in any version,
# one of its record ids, or a live or kept edge under one of those memory ids: every key a
# move of the decision whole wrote at, as a move keeps them and every other write draws its
# own.
_KEYS_OF_IDS: Final = f"""
SELECT DISTINCT memory_key FROM (
  SELECT memory_key FROM loom.memory_versions
  WHERE {_FROM} AND {EXTRACTOR_ROWS_SQL} AND memory_id IN {{ids:Array(UUID)}}
  UNION ALL
  SELECT memory_key FROM loom.memory_record_versions
  WHERE {_FROM} AND schema_name = 'decision' AND identity_agent = '{EXTRACTOR_AGENT}'
    AND user_id = '-' AND session_id = '-' AND record_id IN {{records:Array(UUID)}}
  UNION ALL
  SELECT memory_key FROM loom.decision_sources FINAL
  WHERE {_FROM} AND {EXTRACTOR_ROWS_SQL} AND memory_id IN {{ids:Array(UUID)}}
    AND state IN {{states:Array(String)}})
ORDER BY memory_key
LIMIT {{lim:UInt32}}"""
_EMBEDDINGS: Final = f"SELECT * FROM loom.memory_embeddings FINAL WHERE {_OWN_KEY}"
# A long value's chunks carry the session of their memory.set and its key as their parent.
_CHUNKS: Final = f"""
SELECT * FROM loom.memory_chunks FINAL
WHERE {_FROM} AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-'
  AND session_id = {{session:String}} AND parent_memory_key = {{key:String}}"""
_PROPOSALS: Final = f"SELECT * FROM loom.decision_proposals FINAL WHERE {_OWN_KEY}"


@dataclass(frozen=True, slots=True)
class _Copy:
    """The rows of `table` that `where` names in the source namespace, again in the target
    ({to}) with `replace` (the namespace and the key, {to_key}, and the scope for the
    edges), every other column kept: `count` counts them, `insert` copies them, filtering
    in an inner query. `source`: the rows `where` filters, read in place of the table's
    own (with FINAL unless `final` is False)."""

    table: str
    where: str
    replace: str = "{to:String} AS namespace, {to_key:String} AS memory_key"
    final: bool = True
    source: str = ""

    @property
    def _rows(self) -> str:
        source = self.source or f"{self.table}{' FINAL' if self.final else ''}"
        return f"FROM {source} WHERE {self.where}"

    @property
    def count(self) -> str:
        return f"SELECT count() AS n {self._rows}"

    @property
    def insert(self) -> str:
        return (
            f"INSERT INTO {self.table} SELECT * REPLACE ({self.replace}) "
            f"FROM (SELECT * {self._rows})"
        )


# The rows copied by the decision's key: its lexical statistics and its pending
# re-derivations (an ended one stays with its removal's counts at the source), and its
# folded rows, one per memory id the key held, which name no session.
_BY_KEY: Final = (
    _Copy("loom.memory_doc_stats", _OWN_KEY),
    _Copy(
        "loom.memory_folds",
        f"{_FROM} AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-'"
        " AND memory_key = {key:String}",
    ),
    _Copy("loom.decision_rederivations", f"{_OWN_KEY} AND state = '{REDERIVE_PENDING}'"),
)
# The reference rows copied by every memory id the key held.
_CODE_LINKS: Final = _Copy("loom.memory_code_links", _OF_IDS)
_REFS: Final = tuple(
    _Copy(table, _OF_IDS)
    for table in (
        "loom.memory_event_refs",
        "loom.memory_instruction_refs",
        "loom.memory_belief_sources",
    )
)
_BY_IDS: Final = (_CODE_LINKS, *_REFS)
# The code links copied where a redaction of the target's copy blanked suggestions, as it
# blanks each not made from the live head's value, in place at the link's version: each
# with its suggestion and the hash it was judged at only where its `inputs_hash`, the
# value it was made from, is one the target's links with a suggestion hold ({inputs}).
_KEPT_IF_HELD: Final = "if(has({inputs:Array(String)}, inputs_hash), {col}, '') AS {col}"
_CODE_LINKS_BLANKED: Final = _Copy(
    "loom.memory_code_links",
    _OF_IDS,
    replace="{to:String} AS namespace, {to_key:String} AS memory_key, "
    + ", ".join(_KEPT_IF_HELD.replace("{col}", c) for c in ("suggestion", "judged_hash")),
)
# The values the code links of the ids hold a suggestion from in a namespace: as their
# `inputs_hash` names them.
_SUGGESTED: Final = f"""
SELECT DISTINCT inputs_hash
FROM loom.memory_code_links FINAL
WHERE {_FROM} AND memory_id IN {{ids:Array(UUID)}} AND suggestion != ''
LIMIT {{lim:UInt32}}"""
# Each change request of the ids as it stood at a stamp ({until}): the newest row at or
# below it of each memory id, change and requester, as the table keeps them. Read without
# FINAL, under which a filter on the version runs after the newest row is picked, so a
# request asked again or decided above the stamp between a copy's count and its insert
# leaves the same rows to both. A background merge in that interval can still fold such a
# row into the newer one: that copy then writes short, and the move's next call copies again.
_ASKS_AT: Final = f"""(
  SELECT * FROM loom.memory_change_requests
  WHERE {_OF_IDS} AND version <= {{until:UInt64}}
  ORDER BY version DESC
  LIMIT 1 BY memory_id, fingerprint, requester)"""
# The move's copy: every one of them, each of which landed before `request_stamp` returned.
_ASKS: Final = _Copy("loom.memory_change_requests", "1", source=_ASKS_AT)
# Those written since a key's stamp, which a move's purge found the other store lacks, or
# which a repeat over a landed copy brings, but a `closed` decision: one store's verdict on
# a change against its own head, which the other store reaches from its own
# (`change_requests.not_held_in`).
_ASKS_SINCE: Final = _Copy(
    "loom.memory_change_requests",
    "version > {since:UInt64} AND state != 'closed'",
    source=_ASKS_AT,
)
# Review records, a plain MergeTree: only those the target holds no copy of.
_REVIEWS: Final = _Copy(
    "loom.decision_reviews",
    f"{_OF_IDS} AND review_id NOT IN (SELECT review_id FROM loom.decision_reviews"
    " WHERE org = {org:String} AND namespace = {to:String} AND memory_id IN {ids:Array(UUID)})",
    final=False,
)
# The reviewed content a review record's free text may speak of is the copy's own.
_ABOUT_COPY: Final = (
    "has({hashes:Array(String)}, sha256_before) AND has({hashes:Array(String)}, sha256_after)"
)
# Review records copied onto another decision of the target, one a narrowing wrote with a
# copy of some of the reviewed versions: only those the copy holds no record of, each
# whole, so withdraws and clears fold on the copy as on the decision, but with its reason
# and note kept only on a record whose content before and after is the copy's, so text a
# person wrote about another version never reaches the copy's readers.
_REVIEWS_ONTO: Final = _Copy(
    "loom.decision_reviews",
    "org = {org:String} AND namespace = {ns:String} AND memory_id = toUUID({id:String})"
    " AND review_id NOT IN (SELECT review_id FROM loom.decision_reviews"
    " WHERE org = {org:String} AND namespace = {to:String}"
    " AND memory_id = toUUID({to_id:String}))",
    replace="{to:String} AS namespace, toUUID({to_id:String}) AS memory_id,"
    f" {{to_key:String}} AS memory_key, if({_ABOUT_COPY}, reason, '') AS reason,"
    f" if({_ABOUT_COPY}, note, '') AS note",
    final=False,
)
# The edges, last, with the scope the moved records name: every edge of the key but a
# `deleted` one, which records what left the source at the key, a decision purged for good
# there or one that moved away, and counts, if at all, only there.
_EDGES: Final = _Copy(
    "loom.decision_sources",
    f"{_OWN_KEY} AND state != 'deleted'",
    replace="{to:String} AS namespace, {to_key:String} AS memory_key, {scope:String} AS scope",
)


async def _whole(client: _CHClient, copy: _Copy, params: Mapping[str, Any]) -> bool:
    """Run `copy`; whether its insert wrote at least the rows its count read (its
    materialized views' rows count too), True with none to copy."""
    row = await client.query_one(copy.count, dict(params))
    n = int(row["n"]) if row else 0
    if not n:
        return True
    # No deduplication token: a retry after a cut attempt selects again what that one left.
    written = await client.execute(copy.insert, dict(params), dedup=False)
    return int(written or 0) >= n


def _params(org: str, namespace: str, memory_key: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "key": memory_key}


async def source_keys(
    org: str,
    namespace: str,
    source_name: str,
    states: Collection[str],
    *,
    uri_suffix: str = "",
    limit: int = SOURCE_KEYS_MAX,
    ch: _CHClient | None = None,
) -> list[str]:
    """The keys of the extractor's decisions of `namespace` with an edge in one of `states`
    from a document of `source_name` in that namespace whose address ends in `uri_suffix`
    (a mirrored source's id, by which a mirror's documents are its own), the first `limit`
    by key. The edges are read whatever their decisions' rows the caller is served, and the
    heads read next are those of the keys found, so in an org that may hold a labelled row
    the request holds its store figures back before the read
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    rows = await (ch or _default_client()).query_all(
        _SOURCE_KEYS,
        {
            "org": org,
            "ns": namespace,
            "name": source_name,
            "suffix": uri_suffix,
            "states": sorted(states),
            "lim": limit,
        },
    )
    return [str(r["memory_key"]) for r in rows]


async def memory_versions(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[int]:
    """Every version of the extractor's key in `namespace`, oldest first."""
    rows = await (ch or _default_client()).query_all(
        _VERSIONS, _params(org, namespace, memory_key) | {"lim": KEY_VERSIONS_MAX}
    )
    return [int(r["version"]) for r in rows]


async def redacted_keys(
    org: str, namespace: str, keys: Collection[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The extractor's keys of `keys` in `namespace` that hold, under either of the
    namespace's names, a version a redaction stamped, at any time; a version an
    `anonymize` expiry stamped counts only once a redaction scrubbed it. A version's
    `redacted_at` is when its redaction began: `memory.redact` stamps the versions it
    scrubs, then runs its other deletes, and deletes the key's change requests last
    (`curation.redact_version`), so no time it stores bounds when a request went."""
    if not keys:
        return set()
    wanted = sorted(set(keys))
    params = {
        "org": org,
        "names": naming.key_names(namespace),
        "keys": wanted,
        "anonymized": ANONYMIZED_REASON,
        "scrubbed": REDACTED_VALUE,
        "lim": len(wanted),
    }
    rows = await (ch or _default_client()).query_all(_REDACTED, params)
    return {str(r["memory_key"]) for r in rows}


class KeyHistory(NamedTuple):
    """Every version of a decision key ClickHouse holds, with its content hash, oldest
    first; the versions whose text a redaction replaced; the memory ids they are held
    under."""

    versions: list[Version]
    redacted: frozenset[int]
    memory_ids: frozenset[str]


async def key_history(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> KeyHistory:
    """Every version of the extractor's key in `namespace` (`KeyHistory`). A key holding
    more than `KEY_VERSIONS_MAX` versions raises: a version left out would go unjudged."""
    params = _params(org, namespace, memory_key) | {
        "mark": REDACTED_VALUE,
        "lim": KEY_VERSIONS_MAX + 1,
    }
    rows = await (ch or _default_client()).query_all(_HISTORY, params)
    if len(rows) > KEY_VERSIONS_MAX:
        raise RuntimeError(f"decision {memory_key!r} holds more than {KEY_VERSIONS_MAX} versions")
    return KeyHistory(
        [Version(int(r["version"]), str(r["sha"])) for r in rows],
        frozenset(int(r["version"]) for r in rows if r["redacted"]),
        frozenset(str(r["mid"]) for r in rows),
    )


class CitedVersion(NamedTuple):
    """One version of a decision key ClickHouse holds: its number, content hash and memory
    id, and the document its row cites (`source_resource_id`)."""

    version: int
    content_sha256: str
    memory_id: str
    cites: str


async def key_citations(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[CitedVersion]:
    """Every version of the extractor's key in `namespace` with what its row cites, oldest
    first. A key holding more than `KEY_VERSIONS_MAX` versions raises: a version left out
    would go unjudged."""
    params = _params(org, namespace, memory_key) | {"lim": KEY_VERSIONS_MAX + 1}
    rows = await (ch or _default_client()).query_all(_CITATIONS, params)
    if len(rows) > KEY_VERSIONS_MAX:
        raise RuntimeError(f"decision {memory_key!r} holds more than {KEY_VERSIONS_MAX} versions")
    return [
        CitedVersion(int(r["version"]), str(r["sha"]), str(r["mid"]), str(r["cites"])) for r in rows
    ]


async def copied_keys(
    org: str,
    memory_keys: Mapping[str, str],
    *,
    from_namespace: str,
    to_namespace: str,
    ch: _CHClient | None = None,
) -> dict[str, set[str]]:
    """The extractor's keys of `memory_keys` (key -> the key a move writes it at in
    `to_namespace`) whose copy into `to_namespace` landed: the target holds a live or kept
    edge at the key it is written at, under a memory id the edges of the key in
    `from_namespace` name. Each with those memory ids."""
    keys = sorted(memory_keys)
    if not keys:
        return {}
    rows = await (ch or _default_client()).query_all(
        _COPIED,
        {
            "org": org,
            "ns": from_namespace,
            "to": to_namespace,
            "keys": keys,
            "to_keys": [memory_keys[k] for k in keys],
            "states": list(SUPPORTING_STATES),
            "lim": len(keys),
        },
    )
    return {str(r["source_key"]): {str(i) for i in r["ids"]} for r in rows}


async def keys_of_ids(
    org: str,
    namespace: str,
    memory_ids: Collection[str],
    record_ids: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> set[str]:
    """The extractor's keys of `namespace` that hold one of `memory_ids` in any version,
    one of `record_ids`, or a live or kept edge under one of `memory_ids`
    (`_KEYS_OF_IDS`): every key a move of the decision whose ids they are wrote at, at
    most ID_KEYS_MAX."""
    if not memory_ids and not record_ids:
        return set()
    rows = await (ch or _default_client()).query_all(
        _KEYS_OF_IDS,
        {
            "org": org,
            "ns": namespace,
            "ids": sorted(memory_ids),
            "records": sorted(record_ids),
            "states": list(SUPPORTING_STATES),
            "lim": ID_KEYS_MAX,
        },
    )
    return {str(r["memory_key"]) for r in rows}


async def embedding_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The extractor's search documents of the key in `namespace`, every column."""
    return list(
        await (ch or _default_client()).query_all(_EMBEDDINGS, _params(org, namespace, memory_key))
    )


async def chunk_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The chunks of the extractor's long value at the key in `namespace`, every column."""
    params = _params(org, namespace, memory_key) | {"session": set_chunk_session_id(memory_key)}
    return list(await (ch or _default_client()).query_all(_CHUNKS, params))


async def proposal_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every proposal of the extractor's key in `namespace`, in any state, every column."""
    return list(
        await (ch or _default_client()).query_all(_PROPOSALS, _params(org, namespace, memory_key))
    )


async def insert_proposals(
    rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Proposal rows written as given."""
    if rows:
        await (ch or _default_client()).insert("loom.decision_proposals", [dict(r) for r in rows])


async def copy_rows(
    org: str,
    memory_key: str,
    memory_ids: Collection[str],
    *,
    from_namespace: str,
    to_namespace: str,
    to_key: str,
    suggested: Collection[str] | None = None,
    ch: _CHClient | None = None,
) -> list[str]:
    """The rows of the key no writer's own path copies, again in `to_namespace` at
    `to_key`: its review records, lexical statistics, folded rows, pending re-derivations
    and the reference rows of every id in `memory_ids` but their change requests, which
    `copy_change_requests` copies; with `suggested`, where a redaction of the target's copy
    blanked code links' suggestions, each link with its suggestion only where made from a
    value `suggested` names (`_CODE_LINKS_BLANKED`, `suggested_inputs`). The tables whose
    copy wrote fewer rows than the source holds."""
    client = ch or _default_client()
    params = _params(org, from_namespace, memory_key) | {"to": to_namespace, "to_key": to_key}
    ids = sorted(set(memory_ids))
    copies = [(c, params) for c in _BY_KEY]
    if ids:
        of_ids = params | {"ids": ids}
        links = (
            (_CODE_LINKS, of_ids)
            if suggested is None
            else (_CODE_LINKS_BLANKED, of_ids | {"inputs": sorted(set(suggested))})
        )
        copies += [links, *((c, of_ids) for c in (*_REFS, _REVIEWS))]
    return [c.table for c, p in copies if not await _whole(client, c, p)]


async def suggested_inputs(
    org: str, namespace: str, memory_ids: Collection[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The values the code links of `memory_ids` in `namespace` hold a suggestion from, as
    their `inputs_hash` names them: after a redaction of the key there, those made from the
    live head's value and those written since. At most `SUGGESTED_MAX`; a copy that reads
    them blanks a suggestion made from any other."""
    if not memory_ids:
        return set()
    params = {"org": org, "ns": namespace, "ids": sorted(set(memory_ids)), "lim": SUGGESTED_MAX}
    rows = await (ch or _default_client()).query_all(_SUGGESTED, params)
    return {str(r["inputs_hash"]) for r in rows}


async def copy_change_requests(
    org: str,
    memory_ids: Collection[str],
    *,
    from_namespace: str,
    to_namespace: str,
    to_key: str,
    since: int | None,
    until: int,
    ch: _CHClient | None = None,
) -> bool:
    """The change requests of `memory_ids` as they stood at `until`, a stamp at or below
    which every one landed (`decision_purge.request_stamp`), each the newest row at or
    below it (`_ASKS_AT`), again in `to_namespace` at `to_key`: with `since` None every
    such one, a move's copy, else those at a version newer than `since` but a `closed`
    decision, what a decision move carries once its purge found the other store lacks one
    written since the key's stamp (`decision_purge.AsksLeft`), or copies again over a copy
    an earlier move of the key landed. Whether the insert wrote at least the rows its
    count read, True with none to copy."""
    params: dict[str, Any] = {
        "org": org,
        "ns": from_namespace,
        "to": to_namespace,
        "to_key": to_key,
        "ids": sorted(set(memory_ids)),
        "until": until,
    }
    if since is None:
        return await _whole(ch or _default_client(), _ASKS, params)
    return await _whole(ch or _default_client(), _ASKS_SINCE, params | {"since": since})


async def copy_edges(
    org: str,
    memory_key: str,
    *,
    from_namespace: str,
    to_namespace: str,
    to_key: str,
    scope: str,
    ch: _CHClient | None = None,
) -> bool:
    """Every edge of the extractor's key but a `deleted` one, again in `to_namespace` at
    `to_key` with `scope`: one statement, the move's last copy. Whether it wrote every
    edge."""
    params = _params(org, from_namespace, memory_key) | {
        "to": to_namespace,
        "to_key": to_key,
        "scope": scope,
    }
    return await _whole(ch or _default_client(), _EDGES, params)


async def copy_reviews(
    org: str,
    memory_id: str,
    *,
    from_namespace: str,
    to_namespace: str,
    to_memory_id: str,
    to_key: str,
    hashes: Collection[str],
    ch: _CHClient | None = None,
) -> bool:
    """The review records of the decision `memory_id` of `from_namespace`, again on the
    decision `to_memory_id` at `to_key` of `to_namespace`, each review id once: a copy of
    reviewed versions reads as the reviews left it. A record keeps its reason and note
    only when the content it was made on and the content it left are both of `hashes`,
    the copy's versions. Whether the insert wrote at least the records its count read,
    True with none to copy."""
    params = {
        "org": org,
        "ns": from_namespace,
        "id": memory_id,
        "to": to_namespace,
        "to_id": to_memory_id,
        "to_key": to_key,
        "hashes": sorted(hashes),
    }
    return await _whole(ch or _default_client(), _REVIEWS_ONTO, params)


__all__ = [
    "KEY_VERSIONS_MAX",
    "SOURCE_KEYS_MAX",
    "SUGGESTED_MAX",
    "KeyHistory",
    "chunk_rows",
    "copied_keys",
    "copy_change_requests",
    "copy_edges",
    "copy_reviews",
    "copy_rows",
    "embedding_rows",
    "insert_proposals",
    "key_history",
    "memory_versions",
    "proposal_rows",
    "source_keys",
    "suggested_inputs",
]

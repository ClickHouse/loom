"""The statements of a search of memory at a past record time or about a world time.

The set searched is the as-of set: one row a key of the scope, holding the head the
history had at the record bound, reduced as a list at that time reduces its keys
(`server.memory.store.past_time`) and narrowed by the search's own tests. Both legs
read it as a subquery, so the versions that counted at the bound are chosen, scoped and
fenced inside ClickHouse and no key of the scope reaches this process but a candidate.

The vector leg ranks the stored vectors of `loom.memory_embeddings` whose content hash
is the head's: a vector is used only for text unchanged since the bound. The words leg
scores the first 2,048 characters of each head (`value_preview`) in
`loom.memory_versions`, so it reaches text that changed since. Each returns the key and
the content hash of the version it matched; every field of a hit is read afterwards
from the version row.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.patch_parts import fact_codes_first
from server.core.vectors.search_settings import vector_search_settings
from server.identity.domain.read_scope import ReadFilters
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store.past_time import (
    _COUNTED,
    _KEY_COLS,
    _UNFENCED,
    KeyId,
    ScopeQuery,
    _key_filters,
    _key_id,
    _reduction_params,
    _state,
)

# A whole-second column's time had not come by the record bound: the rule's test of an
# expiry and of a validity end (`domain.past_time._passed`), on a head column that holds
# the time as seconds, 0 for none.
_NOT_PASSED = "({column} = 0 OR toUInt64({column}) * 1000000000 > {{k:UInt64}})"

# A row's place among the rows of its key: its version, then its state
# (`store.past_time._state`). The head is the counted row that is highest in it, so
# every column of a head is read from one row. One number, not a pair: an aggregate
# function compares a number in less time than a pair.
_HEAD_ORDER = "bitOr(bitShiftLeft(toUInt128(version), 64), toUInt128({state}))"
# What the highest row in `_HEAD_ORDER` and the highest in it with the state inverted
# differ in when every row of the head version has one state: the 64 bits of the state.
_ONE_STATE = "toUInt128(18446744073709551615)"


@dataclass(frozen=True, slots=True)
class SearchSet:
    """The keys a search at a record bound may match."""

    # The identity searched; its `head` is unused, the tests below are the search's.
    query: ScopeQuery
    # The statuses the search serves; None about a world time, where the rule judges
    # each candidate's status, expiry and validity end over its versions.
    served: tuple[str, ...] | None
    # The one type asked for, or the types an unfiltered search leaves out.
    memory_type: str | None = None
    excluded_types: tuple[str, ...] = ()
    # Any of these tags, exactly.
    tags: tuple[str, ...] = ()
    run_id: str | None = None
    session_ids: tuple[str, ...] = ()
    exclude_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AsOfSet:
    """The as-of set as a statement: one row a key, with `head_version` and `head_sha`."""

    sql: str
    params: dict[str, Any]

    def by_hash(self) -> str:
        """The key and content hash of each head: what a stored vector must match."""
        return f"SELECT {_KEY_COLS}, head_sha FROM ({self.sql})"

    def by_version(self) -> str:
        """The key and version of each head: the rows the words leg scores."""
        return f"SELECT {_KEY_COLS}, head_version FROM ({self.sql})"


def as_of_set(
    search: SearchSet, record_ns: int, *, scope: ReadFilters, since_s: int, margin_s: int
) -> AsOfSet:
    """The keys of `search` held at `record_ns` that a search may return by meaning,
    each with its head version then and that version's content hash.

    The head test is the rule about the record alone with the search's served set and
    with expiry and validity ends applied (`domain.past_time.decide`), written in SQL:
    the head is not a delete, is in a served status, and neither its `expires_at` nor
    its `valid_to` had come. About a world time (`search.served` is None) those three
    are left to the rule, which judges each candidate over its versions. The test is
    computed on every row and read from the head (`head_passes`), so a key carries one
    value for it, not one for each column it reads.

    Left out whatever the head passes, before any leg ranks a row: a key with a delete
    at or above that head, a head that is redacted or at or below the key's newest
    anonymizing expiry, a key that is `high` in any version, and a key that carried
    the tag `consolidated` in any version (a summary may quote rows removed since).
    The keys of a user under an unfinished erasure are left out as a list leaves them
    out. As in the list's reduction, a key whose head version holds rows that differ
    passes the head test untested, and the caller judges it over the versions it reads
    with `FINAL`."""
    params = _reduction_params(search.query, record_ns, since_s, margin_s)
    params["anonymized"] = ANONYMIZED_REASON
    where = _key_filters(search.query, scope, params)
    if search.session_ids:
        where += " AND session_id IN {session_ids:Array(String)}"
        params["session_ids"] = list(search.session_ids)
    if search.exclude_keys:
        where += " AND memory_key NOT IN {exclude_keys:Array(String)}"
        params["exclude_keys"] = list(search.exclude_keys)
    where += _UNFENCED
    tested = ["isNotNull(redacted_at)", "toString(memory_type)"]
    passes = ["tombstoned_at IS NULL", "redacted_at IS NULL"]
    if search.served is not None:
        expires, valid_to = (
            f"ifNull(toUnixTimestamp({column}), 0)" for column in ("expires_at", "valid_to")
        )
        tested += [expires, valid_to]
        passes += [
            "toString(status) IN {served:Array(String)}",
            _NOT_PASSED.format(column=expires),
            _NOT_PASSED.format(column=valid_to),
        ]
        params["served"] = list(search.served)
    if search.memory_type is not None:
        passes.append("toString(memory_type) = {mt:String}")
        params["mt"] = search.memory_type
    else:
        passes.append("toString(memory_type) NOT IN {excluded_types:Array(String)}")
        params["excluded_types"] = list(search.excluded_types)
    if search.tags:
        tested.append("tags")
        passes.append("hasAny(tags, {tags:Array(String)})")
        params["tags"] = list(search.tags)
    if search.run_id is not None:
        tested.append("run_id")
        passes.append("run_id = {run:String}")
        params["run"] = search.run_id
    state = _state(tested)
    head, lowest = _HEAD_ORDER.format(state=state), _HEAD_ORDER.format(state=f"bitNot({state})")
    sql = f"""
        SELECT {_KEY_COLS}, head_version, head_sha
        FROM (
            SELECT {_KEY_COLS},
               maxIf(version, {_COUNTED}) AS head_version,
               argMaxIf(toStringCutToZero(content_sha256), {head}, {_COUNTED}) AS head_sha,
               argMaxIf({" AND ".join(passes)}, {head}, {_COUNTED}) AS head_passes,
               bitXor(maxIf({head}, {_COUNTED}), maxIf({lowest}, {_COUNTED})) != {_ONE_STATE}
                   AS head_differs,
               countIf({_COUNTED}) AS counted_rows,
               maxIf(version, tombstoned_at IS NOT NULL) AS newest_delete,
               max(sensitivity = 'high') AS ever_high,
               max(has(tags, 'consolidated')) AS ever_consolidated,
               maxIf(version, startsWith(redaction_reason, {{anonymized:String}}))
                   AS anonymized_through
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{ns:String}}{where}
              AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
            GROUP BY {_KEY_COLS}
            HAVING counted_rows > 0
               AND newest_delete < head_version AND anonymized_through < head_version
               AND NOT ever_high AND NOT ever_consolidated
               AND (head_differs OR head_passes)
        )
        """
    return AsOfSet(sql, params)


def vector_leg(
    as_of: AsOfSet, org: str, namespace: str, model: str, vector: list[float], limit: int
) -> tuple[str, dict[str, Any]]:
    """The vector leg's statement and its parameters: the fact leg of a search with no
    time field over `loom.memory_embeddings AS e FINAL`, its live-state tests and its
    filters replaced by the semi-join on the as-of set (`_build_where`). The semi-join
    is in `WHERE`, after `FINAL`; `PREWHERE` holds the identity alone, which is stable
    across versions. `ORDER BY` is the bare value distance, the form the codes-first
    read needs. The codes-first setting is the caller's (`codes_settings`)."""
    query = SearchQuery(
        org=org,
        namespace=namespace,
        agent="*",
        query_vec=vector,
        embedding_model=model,
        top_k=limit,
        scope="private",
        as_of_set=(as_of.by_hash(), as_of.params),
    )
    where, params = _build_where(query)
    identity = {"e.org = {org:String}", "e.namespace = {ns:String}", "e.scope = {scope:String}"}
    prewhere = " AND ".join(w for w in where if w in identity)
    rest = " AND ".join(w for w in where if w not in identity)
    params["leg_limit"] = int(limit)
    sql = f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, e.content_sha256 AS sha,
               cosineDistance(e.embedding, {{q:Array(Float32)}}) AS value_distance
        FROM loom.memory_embeddings AS e FINAL
        PREWHERE {prewhere}
        WHERE {rest}
        ORDER BY value_distance ASC
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


async def codes_settings(ch: _CHClient | None = None) -> str:
    """The `SETTINGS` fragment of the vector leg, as the fact leg of a search with no
    time field carries it: the codes-first read when it applies, else none."""
    from server.settings import settings

    ch = ch or _default_client()
    return vector_search_settings(
        fetch_multiplier=float(settings.memory_search_fact_codes_fetch_multiplier),
        quantized=await fact_codes_first(ch, settings_obj=settings),
    )


def words_leg(as_of: AsOfSet, score: str, limit: int) -> tuple[str, dict[str, Any]]:
    """The words leg's statement and its parameters: `score`, the lexical score of a
    search with no time field over a row `e` with `content_excerpt` and `memory_key`,
    on the head version of each key of the as-of set, its text the first 2,048
    characters of the value. The best `limit` rows above 0, ties by key. The caller
    adds the parameters `score` names.

    The score is computed one level below the filter on it, so `score` in that filter
    names a column of the block it reads and no alias of its own level."""
    params = dict(as_of.params)
    params["leg_limit"] = int(limit)
    sql = f"""
        SELECT agent, user_id, session_id, memory_key, sha, score
        FROM (
            SELECT agent, user_id, session_id, memory_key, sha, ({score}) AS score
            FROM (
                SELECT {_KEY_COLS}, toStringCutToZero(content_sha256) AS sha,
                       value_preview AS content_excerpt
                FROM loom.memory_versions
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND ({_KEY_COLS}, version) IN ({as_of.by_version()})
            ) AS e
        )
        WHERE score > 0
        ORDER BY score DESC, {_KEY_COLS}
        LIMIT 1 BY {_KEY_COLS}
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


@dataclass(frozen=True, slots=True)
class Candidate:
    """One row a leg returned."""

    key: KeyId
    # The content hash of the version the leg matched.
    sha: str
    # The vector leg's cosine distance, or the words leg's lexical score.
    measure: float


async def candidates(
    sql: str, params: dict[str, Any], measure: str, *, ch: _CHClient | None = None
) -> list[Candidate]:
    """The rows of one leg, in its order."""
    ch = ch or _default_client()
    return [
        Candidate(_key_id(r), str(r["sha"]), float(r[measure]))
        for r in await ch.query_all(sql, params)
    ]

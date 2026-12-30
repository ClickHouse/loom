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
the content hash of the version it matched; every field of a hit that describes the
version is read afterwards from the version row.

The shared copies at the bound are ranked by two legs of their own
(`shared_vector_leg`, `shared_words_leg`) over the pairs (key, version) the caller
kept: the stored vector of a copy unchanged since, and the words of each copy's text
in `loom.shared_versions`.

A served hit only the words leg returned is given the distance of its text's stored
vector, when the text has one, by one more read of each kind, of the served hits alone
(`stored_vectors`, `shared_stored_vectors`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.core import label_scope
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client
from server.core.tag_sql import TagFilter, tag_where
from server.core.vectors.patch_parts import fact_codes_first
from server.core.vectors.search_settings import vector_search_settings
from server.identity.domain.read_scope import ReadFilters
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.search_sql import _build_where, names_key_sql
from server.memory.domain.search_types import SHARED_AGENT, SearchQuery
from server.memory.store.past_time import (
    _COUNTED,
    _IN_NAMESPACE,
    _IN_SHADOW,
    _KEY_COLS,
    _ONE_STATE,
    _ORDER,
    _STANDS_BITS,
    _UNFENCED,
    KeyId,
    ScopeQuery,
    _ended,
    _key_filters,
    _key_id,
    _reduction_params,
    _state,
    _two_names,
)

# A whole-second column's time had not come by the record bound: the rule's test of an
# expiry and of a validity end (`domain.past_time._passed`), on a head column that holds
# the time as seconds, 0 for none.
_NOT_PASSED = "({column} = 0 OR toUInt64({column}) * 1000000000 > {{k:UInt64}})"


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
    # The request's hard tag filter (`hard_tag_filter`); None = none.
    tag_filter: TagFilter | None = None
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


# A row's place in a head order (`past_time._ORDER`, 128 bits) and 8 bits of what is read
# of it, as one number: the highest over a name's versions is the head row's place and
# those bits at once, held in one numeric state.
_PLACED = "bitOr(bitShiftLeft(toUInt256({order}), 8), toUInt256({bits}))"
# The 64 bits of a state in a `_PLACED` number.
_STATE_BITS = "toUInt256(18446744073709551615)"


def _line_head_columns(state: str, passed: str) -> str:
    """The head columns of the as-of set for a key whose versions lie under the namespace
    and its shadow: `head_version`, `head_sha`, `head_passes` (`passed` of the head) and
    `head_differs`, of the line that stands at the bound (`past_time._shadow_stands`).

    Each name's head is one `_PLACED` number by the row's place (`past_time._ORDER` of
    `state`), whose low bits carry the head's `_STANDS_BITS` and `passed`, and one by its
    place with the state inverted: the line that stands, the head's version and whether
    it passes are read from those, and only the content hash takes a state of its own. A
    key is `head_differs` when the rows of its head version differ in state, or when which
    line stands turns on the row they resolve to. Each row-level term and each of the four
    numbers is written once and named, as the statement reads it more than once."""
    head = f"({_ORDER.format(state=f'({state} AS row_state)')} AS row_head)"
    lowest = f"({_ORDER.format(state='bitNot(row_state)')} AS row_lowest)"
    bits = f"(({_STANDS_BITS} * 2 + ({passed})) AS row_bits)"

    def placed(order: str, line: str, name: str, bits: str = "row_bits") -> str:
        number = _PLACED.format(order=order, bits=bits)
        return f"(maxIf({number}, {_COUNTED} AND {line}) AS placed_{name})"

    def rank(top: str, again: str) -> str:
        # Of a name's head, its `_STANDS_BITS`, then its version.
        return f"(bitAnd(bitShiftRight({top}, 1), 7), bitShiftRight({again}, 72))"

    def sha(line: str) -> str:
        return f"argMaxIf(toStringCutToZero(content_sha256), row_head, {_COUNTED} AND {line})"

    stands = (
        f"{rank(placed(head, _IN_SHADOW, 'head_shadow', bits), 'placed_head_shadow')}"
        f" > {rank(placed('row_head', _IN_NAMESPACE, 'head_ns'), 'placed_head_ns')}"
    )
    lowest_stands = (
        f"{rank(placed(lowest, _IN_SHADOW, 'lowest_shadow'), 'placed_lowest_shadow')}"
        f" > {rank(placed('row_lowest', _IN_NAMESPACE, 'lowest_ns'), 'placed_lowest_ns')}"
    )
    of_state = f"bitAnd(bitShiftRight({{0}}, 8), {_STATE_BITS})"
    return f"""{stands} AS line_shadow,
               if(line_shadow, placed_head_shadow, placed_head_ns) AS line_head,
               if(line_shadow, placed_lowest_shadow, placed_lowest_ns) AS line_lowest,
               toUInt64(bitShiftRight(line_head, 72)) AS head_version,
               if(line_shadow, {sha(_IN_SHADOW)}, {sha(_IN_NAMESPACE)}) AS head_sha,
               bitAnd(line_head, 1) = 1 AS head_passes,
               bitXor({of_state.format("line_head")}, {of_state.format("line_lowest")})
                   != {_STATE_BITS} OR line_shadow != ({lowest_stands}) AS head_differs"""


def as_of_set(
    search: SearchSet,
    record_ns: int,
    *,
    scope: ReadFilters,
    label: LabelScope,
    since_s: int,
    margin_s: int,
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
    with `FINAL`. The namespace is read by the names of `label` alone, less the kept sets
    it does not read (`label_scope.unkept_and`), so another person's kept version is no
    as-of head, delete or `high` version of a key: each leg reads the head version it
    ranks under the whole condition. A key whose newest row-key version is such a kept
    version is still dropped after ranking: `app.past_time.read_ranked` checks each ranked
    key against its row-key head, read under the whole condition (`bounds_and_heads`),
    and `head_verdict` drops a key whose head the reader may not read. Where those names
    are the namespace and its shadow, the head is that of the name whose line stands at
    the bound (`past_time._shadow_stands`), and the delete tested is one that ended the
    key (`past_time._ended`), which a read by key reads as `since: deleted`: a delete
    under one name stamped while the other held a version the request may read ends its
    own line alone. Only a delete above the bound can end a key whose head passes, so
    that test gathers the key's versions above the bound alone, of every life, as a read
    by key reads them, and reads each name's version at the bound from its head. That
    statement reads the partitions of the lives begun by the bound, as the one-name
    statement does, and those of later lives only for a key held then with a delete above
    the bound, found over the delete column of every partition; its other tests read the
    lives begun by the bound alone. A key whose standing line turns on which of a
    version's rows the mirror keeps is `head_differs`."""
    params = _reduction_params(search.query, record_ns, since_s, margin_s)
    params["anonymized"] = ANONYMIZED_REASON
    two = _two_names(label, search.query.namespace, params)
    where = _key_filters(search.query, scope, params)
    if search.session_ids:
        where += " AND session_id IN {session_ids:Array(String)}"
        params["session_ids"] = list(search.session_ids)
    if search.exclude_keys:
        where += " AND memory_key NOT IN {exclude_keys:Array(String)}"
        params["exclude_keys"] = list(search.exclude_keys)
    where += label_scope.unkept_and(label, search.query.namespace, params) + _UNFENCED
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
    if search.tag_filter is not None:
        tested.append("tags")
        passes.append(tag_where(search.tag_filter, params))
    if search.run_id is not None:
        tested.append("run_id")
        passes.append("run_id = {run:String}")
        params["run"] = search.run_id
    state = _state(tested)
    head, lowest = _ORDER.format(state=state), _ORDER.format(state=f"bitNot({state})")
    passed = " AND ".join(passes)
    begun = "created_at <= toDateTime({k_settle:UInt32}, 'UTC')"
    if not two:
        head_columns = f"""maxIf(version, {_COUNTED}) AS head_version,
               argMaxIf(toStringCutToZero(content_sha256), {head}, {_COUNTED})
                   AS head_sha,
               argMaxIf({passed}, {head}, {_COUNTED}) AS head_passes,
               bitXor(maxIf({head}, {_COUNTED}), maxIf({lowest}, {_COUNTED})) != {_ONE_STATE}
                   AS head_differs"""
        newest_delete = "maxIf(version, tombstoned_at IS NOT NULL)"
        source = f"""loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/{where}
              AND {begun}"""
        of_begun = ""
    else:
        head_columns = _line_head_columns(state, passed)
        # A key deleted since is left out, as a read by key says `since: deleted`: under two
        # names, by the newest delete above the bound that ended the key
        # (`past_time._ended`), read over every life, as a read by key reads it: a later
        # life's version decides a delete stamped beside it. Only a key with a delete above
        # the bound has such a delete (`deleted`, read over the narrow delete column of
        # every partition), so only its rows above the bound are gathered, and the
        # partitions of the lives begun after the bound are read for those keys alone, of
        # those held at the bound (`held`, a key with a row begun by then). Each name's
        # newest row at the bound is its head (`placed_head_*`), whose bit of 4 says
        # whether the request may read it and it is no delete.
        deleted = f"""(
                SELECT {_KEY_COLS} FROM loom.memory_versions
                WHERE org = {{org:String}} AND /*key*/{where}
                  AND tombstoned_at IS NOT NULL AND NOT ({_COUNTED}))"""
        held = f"""(
                SELECT {_KEY_COLS} FROM loom.memory_versions
                WHERE org = {{org:String}} AND /*key*/{where} AND {begun}
                  AND ({_KEY_COLS}) IN {deleted})"""
        source = f"""(
            SELECT *, ({_KEY_COLS}) IN {deleted} AS deleted_above
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/{where} AND {begun}
            UNION ALL
            SELECT *, 1 AS deleted_above
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/{where} AND NOT {begun}
              AND ({_KEY_COLS}) IN {held})"""
        seeds = ("bitAnd(placed_head_ns, 4) != 0", "bitAnd(placed_head_shadow, 4) != 0")
        newest_delete = _ended("", f"NOT ({_COUNTED}) AND deleted_above", seeds)
        # The other facts are of the lives begun by the bound alone, which the one-name
        # statement reads.
        of_begun = f" AND {begun}"

    def ever(test: str) -> str:
        return f"maxIf({test}, {begun})" if two else f"max({test})"

    sql = f"""
        SELECT {_KEY_COLS}, head_version, head_sha
        FROM (
            SELECT {_KEY_COLS},
               {head_columns},
               countIf({_COUNTED}) AS counted_rows,
               {newest_delete} AS newest_delete,
               {ever("sensitivity = 'high'")} AS ever_high,
               {ever("has(tags, 'consolidated')")} AS ever_consolidated,
               maxIf(version, startsWith(redaction_reason, {{anonymized:String}}){of_begun})
                   AS anonymized_through
            FROM {source}
            GROUP BY {_KEY_COLS}
            HAVING counted_rows > 0
               AND newest_delete < head_version AND anonymized_through < head_version
               AND NOT ever_high AND NOT ever_consolidated
               AND (head_differs OR head_passes)
        )
        """
    return AsOfSet(label_scope.fill(sql, label, params), params)


def vector_leg(
    as_of: AsOfSet,
    org: str,
    namespace: str,
    model: str,
    vector: list[float],
    limit: int,
    *,
    label: LabelScope,
) -> tuple[str, dict[str, Any]]:
    """The vector leg's statement and its parameters. It is the fact leg's read of a
    search with no time field, under `FINAL` in place of that leg's head test
    (`fact_sql.head_test_sql`), with its live-state tests and filters replaced by the
    semi-join on the as-of set (`_build_where`). `label` is what the request may read of
    the namespace. The semi-join and the namespace condition are in `WHERE`, after
    `FINAL`; `PREWHERE` holds the identity alone, the namespace by its names, which is
    stable across versions. `ORDER BY` is the bare value distance, the form the
    codes-first read needs. The vector settings are the caller's (`codes_settings`)."""
    query = SearchQuery(
        org=org,
        namespace=namespace,
        agent="*",
        query_vec=vector,
        embedding_model=model,
        top_k=limit,
        scope="private",
        as_of_set=(as_of.by_hash(), as_of.params),
        label=label,
    )
    where, params = _build_where(query)
    identity = {"e.org = {org:String}", "e.scope = {scope:String}"}
    prewhere = " AND ".join([names_key_sql(query, params), *(w for w in where if w in identity)])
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


def stored_vectors(
    org: str,
    model: str,
    vector: list[float],
    held: Sequence[tuple[KeyId, str]],
    *,
    label: LabelScope,
) -> tuple[str, dict[str, Any]]:
    """The vector leg's statement for the versions `held` alone, each a key with its
    content hash: the distance of each whose text still has its stored vector, under
    `label` as the leg reads (`vector_leg`). The namespace names, a key's identity and
    the model are columns of the table's order, stable across versions, so they narrow
    the read in `PREWHERE`; the namespace condition and the hash are tested after
    `FINAL`, as the leg tests them. A version in the namespace and in a readable shadow of
    it answers once: both rows hold its text, so either distance is its own."""
    params: dict[str, Any] = {
        "org": org,
        "scope": "private",
        "model": model,
        "q": vector,
        "keys": [key for key, _sha in held],
        "held": [(*key, sha) for key, sha in held],
        "leg_limit": len(held),
    }
    names_key = label_scope.key_sql(label, params, alias="e")
    names = label_scope.namespaces_sql(label, params, alias="e")
    sql = f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, e.content_sha256 AS sha,
               cosineDistance(e.embedding, {{q:Array(Float32)}}) AS value_distance
        FROM loom.memory_embeddings AS e FINAL
        PREWHERE e.org = {{org:String}} AND {names_key}
             AND e.scope = {{scope:String}} AND e.embedding_model = {{model:String}}
             AND (e.agent, e.user_id, e.session_id, e.memory_key)
                 IN {{keys:Array(Tuple(String, String, String, String))}}
        WHERE {names} AND e.embedding_dim > 0 AND e.content_sha256 != ''
          AND (e.agent, e.user_id, e.session_id, e.memory_key, e.content_sha256)
              IN {{held:Array(Tuple(String, String, String, String, String))}}
        LIMIT 1 BY e.agent, e.user_id, e.session_id, e.memory_key
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


async def stored_distances(
    org: str,
    model: str,
    vector: list[float],
    held: Sequence[tuple[KeyId, str]],
    *,
    label: LabelScope,
    ch: _CHClient | None = None,
) -> list[Candidate]:
    """The distance of each of the versions `held` whose text still has its stored
    vector (`stored_vectors`). A search serves up to `SEARCH_TOP_K_MAX` hits and a key
    with its hash renders to a few hundred bytes, so the versions are bound a form
    field's worth at a time; a version travels with its key, so both lists fit."""
    ch = ch or _default_client()
    out: list[Candidate] = []
    for part in chunks_multi(
        list(held),
        widths=lambda version: (
            rendered_width(version[0]),
            rendered_width((*version[0], version[1])),
        ),
    ):
        sql, params = stored_vectors(org, model, vector, part, label=label)
        out += await candidates(sql, params, "value_distance", ch=ch)
    return out


def shared_stored_vectors(
    org: str,
    model: str,
    vector: list[float],
    pairs: Sequence[tuple[str, int]],
    *,
    label: LabelScope,
) -> tuple[str, dict[str, Any]]:
    """The shared vector leg's statement for the served copies `pairs` alone, each a shared
    key with its version at the bound: the distance of each whose stored vector is still
    at that version, under `label` as the leg reads (`shared_vector_leg`). The namespace
    names, the copies' identity, model and keys narrow the read in `PREWHERE`, a prefix of
    the table's order; the namespace condition and the version are tested after `FINAL`,
    as the leg tests them. A served copy passed the search's type filter already. A copy
    answers once: the read matches it by key and version, whose vector one promotion
    writes once, so it needs no `LIMIT 1 BY` (`stored_vectors` matches a text's hash,
    which a namespace and its shadow can share)."""
    agent, user_id, session_id = SHARED_IDENTITY
    params: dict[str, Any] = {
        "org": org,
        "agent": agent,
        "user": user_id,
        "session": session_id,
        "scope": "shared",
        "model": model,
        "q": vector,
        "keys": [key for key, _version in pairs],
        "pairs": [(key, int(version)) for key, version in pairs],
        "leg_limit": len(pairs),
    }
    names_key = label_scope.key_sql(label, params, alias="e")
    names = label_scope.namespaces_sql(label, params, alias="e")
    sql = f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, '' AS sha,
               cosineDistance(e.embedding, {{q:Array(Float32)}}) AS value_distance
        FROM loom.memory_embeddings AS e FINAL
        PREWHERE e.org = {{org:String}} AND {names_key}
             AND e.agent = {{agent:String}} AND e.user_id = {{user:String}}
             AND e.session_id = {{session:String}} AND e.scope = {{scope:String}}
             AND e.embedding_model = {{model:String}} AND e.memory_key IN {{keys:Array(String)}}
        WHERE {names} AND e.embedding_dim > 0 AND e.tombstoned_at IS NULL
          AND (e.memory_key, e.version) IN {{pairs:Array(Tuple(String, UInt64))}}
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


async def shared_stored_distances(
    org: str,
    model: str,
    vector: list[float],
    pairs: Sequence[tuple[str, int]],
    *,
    label: LabelScope,
    ch: _CHClient | None = None,
) -> list[Candidate]:
    """`shared_stored_vectors` of the copies `pairs`, bound a form field's worth at a time,
    a copy's version with its key."""
    ch = ch or _default_client()
    out: list[Candidate] = []
    for part in chunks_multi(
        list(pairs), widths=lambda pair: (rendered_width(pair[0]), rendered_width(pair))
    ):
        sql, params = shared_stored_vectors(org, model, vector, part, label=label)
        out += await candidates(sql, params, "value_distance", ch=ch)
    return out


async def codes_settings(limit: int, ch: _CHClient | None = None) -> str:
    """The `SETTINGS` fragment of a vector leg of `limit` rows, as the fact leg of a
    search with no time field carries it: the concurrent-read threshold, and the
    codes-first read when it applies (`vector_search_settings`)."""
    from server.settings import settings

    ch = ch or _default_client()
    return vector_search_settings(
        limit=limit,
        quantized=await fact_codes_first(ch, settings_obj=settings),
        table="loom.memory_embeddings",
    )


def words_leg(
    as_of: AsOfSet, score: str, limit: int, *, label: LabelScope
) -> tuple[str, dict[str, Any]]:
    """The words leg's statement and its parameters: `score`, the lexical score of a
    search with no time field over a row `e` with `content_excerpt` and `memory_key`,
    on the head version of each key of the as-of set that `label` admits, its text the
    first 2,048 characters of the stored JSON, which `score` reads with each non-ASCII
    character as its escape (`stored_json`). The best `limit` rows above 0, ties by key.
    The caller adds the parameters `score` names.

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
                WHERE org = {{org:String}} AND /*label*/
                  AND ({_KEY_COLS}, version) IN ({as_of.by_version()})
            ) AS e
        )
        WHERE score > 0
        ORDER BY score DESC, {_KEY_COLS}
        LIMIT 1 BY {_KEY_COLS}
        LIMIT {{leg_limit:UInt32}}
        """
    return label_scope.fill(sql, label, params), params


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


# The identity a shared copy is ranked and served under.
SHARED_IDENTITY = (SHARED_AGENT, "-", "-")


def _shared_type_test(
    column: str, memory_type: str | None, excluded_types: Sequence[str], params: dict[str, Any]
) -> str:
    """The search's type filter on a shared copy: the one type asked for, or none of
    the types an unfiltered search leaves out."""
    if memory_type is not None:
        params["mt"] = memory_type
        return f"toString({column}) = {{mt:String}}"
    params["excluded_types"] = list(excluded_types)
    return f"toString({column}) NOT IN {{excluded_types:Array(String)}}"


def shared_vector_leg(
    org: str,
    namespace: str,
    model: str,
    vector: list[float],
    limit: int,
    memory_type: str | None = None,
    excluded_types: Sequence[str] = (),
    *,
    label: LabelScope,
) -> tuple[str, dict[str, Any]]:
    """The vector leg over the shared copies at a record bound: the fact leg of a search
    with no time field over `e.scope = 'shared'` under `label`, what the request may read
    of the namespace, its live-state tests replaced by the
    semi-join on `{pairs}`, each a shared key with its version at the bound. A promote
    writes the copy and its search row with one version, and a demote or a later
    promote writes a row above it, so a stored vector ranks only a copy unchanged
    since. The search's type filter applies. The caller binds `pairs` and adds the
    vector settings (`codes_settings`)."""
    params: dict[str, Any] = {
        "org": org,
        "scope": "shared",
        "model": model,
        "q": vector,
        "leg_limit": int(limit),
    }
    of_type = _shared_type_test("e.memory_type", memory_type, excluded_types, params)
    key = label_scope.key_sql(label, params, alias="e")
    names = label_scope.namespaces_sql(label, params, alias="e")
    sql = f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, '' AS sha,
               cosineDistance(e.embedding, {{q:Array(Float32)}}) AS value_distance
        FROM loom.memory_embeddings AS e FINAL
        PREWHERE e.org = {{org:String}} AND {key} AND e.scope = {{scope:String}}
        WHERE {names} AND e.embedding_model = {{model:String}} AND e.embedding_dim > 0
          AND e.tombstoned_at IS NULL AND {of_type}
          AND (e.memory_key, e.version) IN {{pairs:Array(Tuple(String, UInt64))}}
        ORDER BY value_distance ASC
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


def shared_words_leg(
    org: str,
    namespace: str,
    score: str,
    limit: int,
    memory_type: str | None = None,
    excluded_types: Sequence[str] = (),
) -> tuple[str, dict[str, Any]]:
    """The words leg over the shared copies at a record bound: `score`, the lexical
    score of a search with no time field over a row `e` with `content_excerpt` and
    `memory_key`, on the version `{pairs}` names for each shared key, its text the
    first 2,048 characters of the stored JSON, read as `words_leg` reads it. A scrubbed
    value is never scored, and
    the search's type filter applies. The best `limit` rows above 0, ties by key. The
    caller binds `pairs` and adds the parameters `score` names."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "shared_agent": SHARED_AGENT,
        "redacted": REDACTED_VALUE,
        "leg_limit": int(limit),
    }
    of_type = _shared_type_test("memory_type", memory_type, excluded_types, params)
    sql = f"""
        SELECT {{shared_agent:String}} AS agent, '-' AS user_id, '-' AS session_id,
               memory_key, '' AS sha, score
        FROM (
            SELECT memory_key, ({score}) AS score
            FROM (
                SELECT memory_key, substring(value, 1, 2048) AS content_excerpt
                FROM loom.shared_versions FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
                  AND value != {{redacted:String}} AND {of_type}
            ) AS e
        )
        WHERE score > 0
        ORDER BY score DESC, memory_key
        LIMIT {{leg_limit:UInt32}}
        """
    return sql, params


async def shared_candidates(
    sql: str,
    params: dict[str, Any],
    pairs: Sequence[tuple[str, int]],
    measure: str,
    *,
    ch: _CHClient | None = None,
) -> list[Candidate]:
    """The rows of one leg over the shared copies `pairs`, in its order. The pairs are
    bound a slice at a time; when they fill more than one slice, each slice's rows are
    put in the leg's order here, since no one statement ranked them all."""
    ch = ch or _default_client()
    slices = list(chunks([(key, int(version)) for key, version in pairs]))
    out: list[Candidate] = []
    for part in slices:
        out += await candidates(sql, params | {"pairs": part}, measure, ch=ch)
    if len(slices) > 1:
        ascending = measure == "value_distance"
        out.sort(key=lambda c: (c.measure if ascending else -c.measure, c.key))
        out = out[: int(params["leg_limit"])]
    return out

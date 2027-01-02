"""Statement fragments and the read-your-writes switch shared by the reads
and writes of the package: the served-value expression, the full-row projection
over loom.memory FINAL, the reads of heads in one step or by sort key, the
sequential-consistency suffix, the shared-version term, the terms that leave out the users
and the decision extractor an erasure fences, and the identity-key tuple type.
"""

from __future__ import annotations

import sys
import unicodedata
from typing import Any, Final

from server.core import label_scope
from server.core.ch_params import spelled
from server.core.label_scope import LabelScope, kept_entry
from server.core.naming import shadow_of, target_of
from server.core.per_item_scope import OwnKept
from server.memory.domain.lineage import EXTRACTOR_WRITER

# The value memory.get serves. An object is the stored text parsed as the JSON column parses
# it, with every string kept as written (`ch.JSON_STRINGS_AS_WRITTEN`): the column of a row
# stored with date inference on holds a string that reads as a date as a Date, and renders
# it in another spelling. The column serves a row whose text is no object (an import keeps
# one beside a string), and a text the JSON type cannot parse; any other value is the stored
# text.
SERVED_VALUE = (
    "if(length(toString(value_json)) > 2, "
    "ifNull(toString(accurateCastOrNull(value, 'JSON')), toString(value_json)), value)"
)


# Preserve short scalar values for the classifier without transferring arbitrary JSON.
# not a setting: the classifier reads scalars only, a wider field is substituted
PROCEDURE_FIELD_MAX_BYTES = 128
# not a setting: mirrors Python's own int() digit limit
PROCEDURE_TOTAL_MAX_DIGITS = sys.get_int_max_str_digits()

# Normalize the characters Python accepts in integer strings before checking the
# ASCII grammar. ASCII control characters accepted by str.isspace() can fail int().
_DECIMAL_DIGITS = tuple(ch for ch in map(chr, range(128, sys.maxunicode + 1)) if ch.isdecimal())
_INTEGER_WHITESPACE = "\t\n\v\f\r" + "".join(
    ch for ch in map(chr, range(128, 0x3001)) if ch.isspace()
)
PROCEDURE_INTEGER_SOURCE_HEX = ("".join(_DECIMAL_DIGITS) + _INTEGER_WHITESPACE).encode().hex()
PROCEDURE_INTEGER_TARGET = "".join(
    str(unicodedata.decimal(ch)) for ch in _DECIMAL_DIGITS
) + " " * len(_INTEGER_WHITESPACE)


def _procedure_field(path: str, oversized: str) -> str:
    raw = f"JSONExtractRaw({SERVED_VALUE}, {path})"
    integer = (
        f"trimBoth(translateUTF8(JSONExtractString({raw}), "
        f"unhex('{PROCEDURE_INTEGER_SOURCE_HEX}'), '{PROCEDURE_INTEGER_TARGET}'))"
    )
    substitute = oversized.format(raw=raw, string=integer)
    return (
        f"if(length({raw}) > {PROCEDURE_FIELD_MAX_BYTES}, {substitute}, "
        f"ifNull(nullIf({raw}, ''), 'null'))"
    )


_PROCEDURE_TEMPLATE = _procedure_field(
    "'template'", "if(toFloat64OrNull({raw}) = 0, 'false', 'true')"
)


_PROCEDURE_TOTAL = _procedure_field(
    "'run_stats', 'total'",
    f"""if(isNotNull(toFloat64OrNull({{raw}})),
        if(toFloat64OrNull({{raw}}) >= 1, '1', '0'),
        arrayMap(digits -> if(
            match(digits, '^[+-]?[0-9]+(_[0-9]+)*$')
                AND ({PROCEDURE_TOTAL_MAX_DIGITS} = 0 OR
                    length(replaceRegexpAll(digits, '[+_-]', '')) <= {PROCEDURE_TOTAL_MAX_DIGITS}),
            if(NOT startsWith(digits, '-') AND match(digits, '[1-9]'), '1', '0'),
            '"invalid"'), [{{string}}])[1])""",
)
# Any valid bounded 64-bit count fits well within PROCEDURE_FIELD_MAX_BYTES;
# wider values (strings, bigints, objects) are never counted by `_run_counts`.
_PROCEDURE_OK = _procedure_field("'run_stats', 'ok'", "'null'")
_PROCEDURE_TAGS = _procedure_field("'tags'", "'true'")

PROCEDURE_GUIDANCE_FIELDS = f"""
    if(memory_type = 'procedural' AND JSONType({SERVED_VALUE}) = 'Object',
        concat(
            '{{"quarantined":',
                if(JSONType({SERVED_VALUE}, 'quarantined') = 'Object', '{{}}', 'null'),
            ',"template":', {_PROCEDURE_TEMPLATE},
            ',"run_stats":',
                if(JSONType({SERVED_VALUE}, 'run_stats') = 'Object',
                   concat('{{"total":', {_PROCEDURE_TOTAL}, ',"ok":', {_PROCEDURE_OK}, '}}'),
                   {_procedure_field("'run_stats'", "'true'")}),
            ',"tags":',
                if(JSONType({SERVED_VALUE}, 'tags') IN ('Array', 'Object', 'String'),
                    if(arrayExists(tag -> JSONExtractString(tag) = 'mined',
                                   JSONExtractArrayRaw({SERVED_VALUE}, 'tags'))
                       OR JSONHas({SERVED_VALUE}, 'tags', 'mined')
                       OR position(JSONExtractString({SERVED_VALUE}, 'tags'), 'mined') > 0,
                       '["mined"]', '[]'),
                    {_PROCEDURE_TAGS}),
            '}}'
        ), '') AS procedure_fields
"""


# A high row is reachable by key, never pushed into a code or edit prompt.
FILE_LISTING_VISIBLE = """
    tombstoned_at IS NULL
    AND (expires_at IS NULL OR expires_at > now())
    AND (valid_to IS NULL OR valid_to > now())
    AND sensitivity != 'high'
"""

# Full-row projection over loom.memory FINAL, shared by get_by_key/get_by_id.
# Mirrors every column build_memory_version_row carries forward (single read
# source of truth — keep in sync with the builder in `rows`).
_MEMORY_FINAL_PROJECTION = f"""
        SELECT
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type,
            {SERVED_VALUE} AS value,
            -- The stored bytes, for version rows: the form above is a rendering,
            -- not what the writer wrote. Named by its table: a bare `value` here
            -- reads the alias above.
            memory.value AS value_text,
            toString(value_json) AS value_json,
            confidence, version, pinned, pinned_by,
            created_at, updated_at, expires_at, valid_at, valid_to, invalid_at,
            status, requires_review, run_id, source_trace,
            tags, entities, recall_count, last_recalled_at, char_limit,
            tombstoned_at,
            redacted_at, redaction_reason,
            conflict_with, duplicate_of, evidence_count,
            cross_promoted_from_memory_id, cross_promoted_from_namespace,
            superseded_by, rejection_reason,
            temporal_anchor, temporal_confidence,
            reinforcement_count, last_reinforced_at, mentioned_at,
            source_resource_id, content_sha256,
            files, concepts, applies_when,
            verified_by, verified_at, verified_sha256, verified_via, confirmed_at,
            sensitivity, actor, source_class, evidence_class,
            grounding, evidence,
            lock_mode, lock_reason, lock_until, locked_by, locked_at,
            on_expire, expire_reason, capture_demote_days, seq,
            capture_origin, capture_sha256, client_op_id,
            input_namespaces, label_set_id, reach_removed, derived_from_run,
            readers
        FROM loom.memory FINAL"""


# `loom.memory`'s sort key after (org, namespace).
ROW_KEY = "agent, user_id, session_id, memory_key"


def own_kept_read(own_kept: OwnKept | None, label: LabelScope, namespace: str) -> OwnKept | None:
    """`own_kept` for a read of `namespace` under `label` that may serve one of those rows:
    the namespace's derived shadow, where a kept row is stored, is readable on `loom.memory`
    (its sets read on the reader's own rows alone included), and one of its label sets the
    read reads holds the person's kept entry (`LabelScope.kept_person_entries`), or the
    loader could not read its sets whole. None for any other read, which keeps its user's
    statement and what it costs: the term reads every row the agent holds in the shadow, of
    every user, since it matches a row by its label rather than by a sort key column."""
    target = target_of(namespace)
    if own_kept is None or not label_scope.reads_shadows(label, [target], table="loom.memory"):
        return None
    shadow = shadow_of(target)
    entry = kept_entry(own_kept.person)
    held = entry in label.kept_person_entries.get(shadow, ()) or shadow in label.capped
    return own_kept if held else None


# A row of a shared version: its label holds no kept entry (`label_scope.holds_kept`). A
# person's kept version keeps the memory's id beside the shared version and is its person's
# own, so a read that judges the version every reader is served leaves it out. The term
# reads a label column outside the sort key: a read under FINAL applies it after the merge.
SHARED_ROW_SQL: Final = (
    f"NOT arrayExists(e -> startsWith(e, '{label_scope.PERSON_ENTRY_PREFIX}')"
    f" AND endsWith(e, '{label_scope.KEPT_SUFFIX}'), input_namespaces)"
)


def unfenced_user_sql(param: str) -> str:
    """The term that leaves out a row whose `user_id` is one of the names bound as `param`,
    an `Array(String)` of the users an erasure's fence holds, which the fence lowercases in
    Python (`app.past_time.Fence`). The term folds both the names and the stored id with
    `lowerUTF8`, so they fold alike even for a capital Python keeps and `lowerUTF8` lowers
    (U+A7DC); a character Python lowers and `lowerUTF8` keeps stays apart (`ch_params.spelled`)."""
    return f"NOT {spelled('user_id', param)}"


def unfenced_extractor_sql(agent_column: str, params: dict[str, Any]) -> str:
    """The term that leaves out a row the decision extractor wrote, under its agent with no
    user and no session (`lineage.EXTRACTOR_WRITER`), which a speaker erasure's fence
    drops (`app.past_time.Fence.drops_writer`): `agent_column` names the writer's agent,
    `agent` on memory rows and `identity_agent` on records. The agent is bound in
    `params`."""
    params["fenced_agent"] = EXTRACTOR_WRITER[0]
    return (
        f"NOT ({agent_column} = {{fenced_agent:String}}"
        f" AND user_id = '{EXTRACTOR_WRITER[1]}' AND session_id = '{EXTRACTOR_WRITER[2]}')"
    )


def own_kept_sql(namespace: str, own_kept: OwnKept, params: dict[str, Any]) -> str:
    """The caller's own kept rows of a read of `namespace`, whatever user they are filed
    under (`per_item_scope.OwnKept`): rows of the namespace's derived shadow its writer
    actor wrote whose label holds its person's kept entry. The term reads columns outside
    the sort key: a read under FINAL applies it after the merge, never in PREWHERE."""
    params["kept_shadow"] = shadow_of(target_of(namespace))
    params["kept_entry"], params["kept_actor"] = kept_entry(own_kept.person), own_kept.actor
    return (
        "(namespace = {kept_shadow:String}"
        " AND has(input_namespaces, {kept_entry:String}) AND actor = {kept_actor:String})"
    )


def user_sql(user_id: str, namespace: str, own_kept: OwnKept | None, params: dict[str, Any]) -> str:
    """The user predicate of a read of `namespace` under `user_id`, and with `own_kept` the
    caller's own kept rows beside it (`own_kept_sql`)."""
    params["uid"] = user_id
    if own_kept is None:
        return "user_id = {uid:String}"
    return f"(user_id = {{uid:String}} OR {own_kept_sql(namespace, own_kept, params)})"


def heads_sql(columns: str, found: str, kept: str) -> str:
    """A read of `columns` of heads in two steps. The first reads, without FINAL, the
    sort keys of the stored versions that match `found`. The second reads the heads of
    those keys under FINAL, which merges only their granules, and keeps those that
    match `kept` (every one when it is empty). Read by an id or a key name alone, FINAL
    merges every head of the namespace. A key's head can carry another id than an
    older version of that key, so a condition on ids in `found` is repeated in
    `kept`. One on the sort key is not: every key the second step reads passed it."""
    where = f"\n            WHERE {kept}" if kept else ""
    return f"""
            SELECT {columns}
            FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND ({ROW_KEY}) IN (
                  SELECT {ROW_KEY} FROM loom.memory
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND {found}){where}"""


def final_sql(columns: str, where: str) -> str:
    """A read of `columns` of the heads that match `where` in one step, FINAL over the
    namespace. A write reads its own few rows this way: `heads_sql` measured slower for them
    in a small namespace, the chain read included."""
    return f"""
            SELECT {columns}
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND {where}"""


def attested_sql(alias: str = "") -> str:
    """ClickHouse form of `memory.domain.trust.attests`: the row's attestation binds
    its current content (an actor, an attested hash that is set, and equal to
    the row's content hash). `alias` prefixes the columns (`"m."`)."""
    a = alias
    return (
        f"({a}verified_by != '' AND {a}verified_sha256 NOT IN ('', '0')"
        f" AND {a}verified_sha256 = {a}content_sha256)"
    )


def probationary_sql(alias: str = "") -> str:
    """ClickHouse form of `memory.domain.probation.row_is_probationary`: an `external`
    row whose attestation binds no content of it (`attested_sql`)."""
    return f"({alias}source_class = 'external' AND NOT {attested_sql(alias)})"


# On ClickHouse Cloud (Shared*MergeTree, several replicas) a SELECT that lands
# on a different replica than the INSERT can miss a row written moments ago,
# even with synchronous inserts. `select_sequential_consistency = 1` forces a fresh
# metadata snapshot so the row is visible; it costs latency, so a read path
# pays it only on a MISS, only once, and only where the caller says the row may
# be fresh, or where a write acts on what it reads. A no-op on single-node
# MergeTree.
_SEQUENTIAL = "SETTINGS select_sequential_consistency = 1"

# The keys a subquery may hand the primary index. ClickHouse prepares such a set
# for the index at a cost that grows faster than the set (9.3 s and 859 MiB for
# 200,000 keys); past this many it filters by the set unpruned.
# not a setting: follows the cost of ClickHouse's index set, not a deployment's load
_INDEX_SET_MAX_KEYS = 10_000
# Ends a statement whose key-tuple pass hands the primary index its keys (those holding a
# pinned version, those a change window touches, those of the rows that name a file): past
# the cap the keys filter it unpruned.
INDEX_SET_CAP = f"SETTINGS use_index_for_in_with_subqueries_max_values = {_INDEX_SET_MAX_KEYS}"
# The keys a subquery may hand the primary index where each key's rows are read under
# FINAL, as `_INDEX_SET_MAX_KEYS` caps a key set, but lower. Each key's rows in `loom.memory`
# (granularity 128) are then a range of their own: over 10,000,000 rows of a namespace, 1,000
# keys pruned read faster than all the rows, 2,000 took more CPU and 5,000 five times the
# CPU; over 200,000, 10,000 keys pruned took 150 ms and 47 MB where every row took 41 ms and
# 11 MB. A set past the cap still filters, over the rows unpruned.
# not a setting: follows the cost of ClickHouse's ranges under FINAL, not a deployment's load
FINAL_INDEX_MAX_KEYS = 1_000


def read_your_writes_enabled() -> bool:
    from server.settings import settings

    return bool(settings.ch_read_your_writes)


def _is_full_row(row: dict[str, Any] | None) -> bool:
    """Whether a located head holds the whole row: a head the Postgres authority serves
    carries every column, so `whole_rows` does not read it again."""
    return row is not None and "value" in row


_IDENTITY_KEY_TUPLE = "Array(Tuple(String, String, String, String, String, String))"

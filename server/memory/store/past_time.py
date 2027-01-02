"""The statements of a read of memory at a past record time or about a world time.

Content comes from `loom.memory_versions` alone: the versions of a key at or below a
record bound (`versions_at`) and one aggregate row over the key's whole range under each
name it is held under (`ByName`). The head of the key under each name is read only to
decide whether its history there may be served, in the statement that reads the
aggregate (`bounds_and_heads`), which also reads the namespace's directory row for the
retention window. One more statement reads the erasure ledger and the sizes of the
refusal probe (`ledger_and_sizes`). Every statement is bounded to the caller's read
scope and binds every value, and takes its namespace condition from `label_scope` where
the version it serves is decided. A key's versions are read by the namespace's names
alone, with their label columns, and the version that decides at the bound is judged by
them (`app.past_time.judge`): one the request may not read hides the key under its name,
and the version below it does not answer in its place. A head, a holder's version at the
bound and the two versions a change compares are judged where the statement resolves
them, and a version read whole after the caller decided it on its own row. A statement
that only names keys or versions, or reads a fact of a key's whole history (whether any
version is `high`, the newest version an expiry anonymized), reads the names alone. The
ladder of the keys a run was served (`ladder`) names versions by the names alone too,
and tests the whole condition on each to count only the readable ones toward the
versions each list names. The bounds a key is judged by under each name beside those
(its newest version, newest delete, next version above the bound, newest content and
status, and first write) are those of the versions the request may read, under the whole
condition on each version in the same statement (`bounds_and_heads`). Where the
namespace's history starts, which a read reports, is read under the whole condition on
each version (`oldest_version`, `before_retained_history`). The statements that read a
key's versions or heads at the keys or id a read asks for, a list's statements that name
its keys and read the heads its history lacks (`keys_at`, `heads_behind`), and the
change read's, which scan the namespace's version range (`changed_keys`,
`change_counts`), read the ones the condition leaves out too, so a request holds its
store figures back by its scope (`request_work.withhold_store_parts_under`), in
`Server-Timing` and its ledger row alike.

A person's kept version of a key lies in the shadow beside the shared version, under the
same identity. The statements that read the names alone and group a key's versions
(`versions_at`, `versions_naming`, `bounds_and_heads`, the search's as-of set, the list's
naming statement `scope_reduction` and its grouping of the keys it leaves out for a hidden
version in `heads_behind`, the change aggregate of `changed_keys` and `change_counts`,
`ladder`, `holders_at`) and the keys an erasure's fence drops for a consolidated version
(`fenced_and`) leave out the rows of the kept sets the request does not read
(`label_scope.unkept_and`) before they group, so among the versions they group another
person's kept version decides nothing a reader is answered: no delete, `high` label, named
key, bound, change, holder, ladder rung or fenced key. The statements that test the whole
condition on each row (the history `heads_behind` checks, the change read's narrow pass
and span end, `oldest_version`, `before_retained_history`) leave such a version out
already, and take the term only inside the fence. Nor is it a head: a row key keeps one
stored row, so a kept version stored over a readable version under the same name and
identity is that name's stored head. The heads leg, the change statement's heads and the
heads of the keys a list reads for a hidden version (`heads_behind`) take the head of a
row key whose stored head the term leaves out from its history instead, its newest version
the term keeps, judged under the whole condition once taken (`_heads_taken`), and read the
history only for such row keys. A row key whose history holds no version at or above its
stored head gives no head, so the head check drops the key under that name
(`app.past_time.head_verdict`), as for a version the history does not hold yet that may be
a delete. The change statement's heads and the list's are ClickHouse's under either
authority. Under the Postgres authority the authority's heads (`_authority_heads`) are
read under the whole condition, and one more Postgres statement first reads the shadow's
heads of the asked keys under a kept set the term leaves out, with the revisions of their
row keys the history lacks, owed or parked (`_authority_kept`): such a row key's head
under the shadow is the one the history gives it (`_authority_heads_taken`, a leg of the
bounds statement), checked against the authority head's version, or the newest of those
revisions the term keeps where it is newer, judged under the whole condition, so an
undelivered delete drops the key and an undelivered write answers that the history is
behind. A last Postgres statement reads the shadow's head versions after the authority's
heads (`_shadow_versions`), and a kept head it finds at another version, written over
between the reads, gives its row key no head. Under that authority a read of the asked
keys first reads, in one Postgres statement, what its journal holds of their row keys under
both names (`journal_held`), and the statements that read those keys' versions leave out,
where they leave out such a kept version, each version the authority lost (`held_and`): a
commit a failover lost decides no version, bound or head check there. The naming statement,
the change counts and the heads the history lacks read the namespace before its keys are
known, and judge no version lost. The term is sent whenever the request reads
a set of the shadow, with an empty list when the shadow holds no kept set it does not
read, so whether the shadow holds one changes no statement and no column it reads, only
the values it binds and, past one form field of sets, how many parameters bind them. Every
other hidden version stays, and still hides the key under its name where it decides and
labels it `high`, but moves none of the bounds above. The other statements read rows under
the whole label condition, which leaves such a version out, or read the names alone for a
fact no kept version changes: `version_rows`, `rows_today` and the change details read
under the condition; `key_of_id` names a key, which a kept version shares with the shared
one; `namespaces_of_id` names no shadow; the shared copies carry no label.

A list names its keys with one more statement (`scope_reduction`): one row a key of the
scope, in key order after a cursor, named where the head the history had at the record
bound under some name passes, each name reduced apart. It tests the whole condition on
each version it reads, those of the kept sets the request does not read left out, and
names a key only where, under some name, a version that may decide at the bound is one
the request may read. It reads without `FINAL` (measured at an eighth more time with it
over 2,500,000 version rows and half again over 50,000:
`tests/integration/test_past_time_list_scale.py`), so it flags a key whose head version
holds rows that differ and leaves that key to the statements above, which do read with
`FINAL`.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import accumulate
from typing import Any, NamedTuple

from server.core import label_scope, naming, pg, request_work
from server.core.ch import (
    decision_reads,
    decision_settings,
    sequential_reads,
    uncounted_in_request,
)
from server.core.ch_params import bound_array, bound_rows, chunks, chunks_multi, rendered_width
from server.core.datetimes import UNIX_EPOCH, as_aware_utc, fits_datetime_column
from server.core.label_scope import LabelScope
from server.core.past_time import settle_seconds
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.tag_sql import TagFilter, tag_where
from server.erasure.domain.ledger_sql import (
    FENCE_SCOPE_VALUE,
    UNFINISHED_REACHING,
    UNFINISHED_SINCE,
    unfinished_reaching_params,
)
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope, scope_and
from server.memory.domain.decision_filters import keeps_high
from server.memory.domain.delete_marks import TRACE_BODY_SQL
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_THROUGH_SQL
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.past_time import CHANGE_LIVE_STATUSES, LadderVersion, Turn
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.search_types import RowKey
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import pg_memory
from server.memory.store import refusals as refusal_store
from server.memory.store.reads import SERVED_ROWS
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import (
    _MEMORY_FINAL_PROJECTION,
    INDEX_SET_CAP,
    SERVED_VALUE,
    unfenced_extractor_sql,
    unfenced_user_sql,
)

# not a setting: the most versions of one key under one name the request may read that the
# rule walks, so twice that for a key the target and its shadow both hold; under a label
# scope the walk also reads the hidden versions among them, up to `LIST_ROWS_MAX` rows a
# name. A key with more under a name is reported as cut when the walk runs off them
VERSIONS_PER_KEY = 256
# not a setting: the most rows of one key under one name a read returns under a label
# scope, hidden ones included: twice `VERSIONS_PER_KEY`, so each list holds the newest
# `VERSIONS_PER_KEY` rows, the ones a read of them whatever their labels holds. A list
# that reaches it with fewer readable versions is cut (`app.past_time.judge`)
LIST_ROWS_MAX = 2 * VERSIONS_PER_KEY

# not a setting: the most namespaces one id's history is looked up in. The caller's reach
# is checked on each after the statement, so an id held by this many or more answers as
# one held by none: a cut list could leave out the namespace the caller reaches, or a
# second one it reaches
NAMESPACES_PER_ID = 16

# (agent, user_id, session_id, memory_key): one key of a namespace.
KeyId = tuple[str, str, str, str]
# One version of a key: the key, and the version stamp.
VersionId = tuple[KeyId, int]
_KEY_COLS = "agent, user_id, session_id, memory_key"
# Where a statement takes the caller's read scope.
_SCOPE = "/*scope*/"
# Where a statement leaves out the kept sets the request does not read
# (`label_scope.unkept_and`): as an `AND` term of its `WHERE`, or as the `WHERE` of a read
# with `FINAL` that has none.
_UNKEPT = "/*unkept*/"
_UNKEPT_WHERE = "/*unkept_where*/"

# The projection names the stored text by its table (`memory.value`), so the history's
# names it by its own.
_STORED_TEXT = "memory_versions.value"
_VERSION_PROJECTION = _MEMORY_FINAL_PROJECTION.replace(
    "FROM loom.memory FINAL", "FROM loom.memory_versions FINAL"
).replace("memory.value AS value_text", f"{_STORED_TEXT} AS value_text")

# The projection's columns before and after its three value columns, which each read of
# the versions under a label scope takes in a form of its own (`_value_columns`).
_PROJECTED = _MEMORY_FINAL_PROJECTION[: _MEMORY_FINAL_PROJECTION.index("FROM loom.memory FINAL")]
_LEAD_COLUMNS = _PROJECTED[
    _PROJECTED.index("SELECT") + len("SELECT") : _PROJECTED.index(SERVED_VALUE)
]
_REST_COLUMNS = _PROJECTED[_PROJECTED.index("confidence,") :].rstrip()


def _value_columns(value: str, text: str, json: str) -> str:
    """The three value columns of a read of the versions."""
    return f"""{value} AS value,
            {text} AS value_text,
            {json} AS value_json,
            """


# The served value, the stored text and the JSON column's text of a version.
_TEXT = (SERVED_VALUE, _STORED_TEXT, "toString(value_json)")
# No value: the rule, the fence and the item fields read no text, so a walk of many keys
# leaves every version's text unread.
_NO_TEXT = _value_columns("''", "''", "''")
# For a caller that names the versions it serves: a row of `named` keeps its text and
# every other row's three value columns are empty.
_NAMED = (
    "(agent, user_id, session_id, memory_key, version)"
    " IN {named:Array(Tuple(String, String, String, String, UInt64))}"
)
_NAMED_TEXT = _value_columns(*(f"if({_NAMED}, {column}, '')" for column in _TEXT))
# Under a label scope, a version the request may not read is held for the columns the
# rule, the erasure fence and the label check read: its three value columns are empty.
_READABLE_TEXT = _value_columns(*(f"if(readable, {column}, '')" for column in _TEXT))
_READABLE_NAMED_TEXT = _value_columns(
    *(f"if(readable AND {_NAMED}, {column}, '')" for column in _TEXT)
)
# The other columns that come of a version's content, none of which the rule, the fence
# or the label check reads: a hidden version carries each at its type's default.
_CONTENT_COLUMNS = frozenset(
    {
        "entities",
        "concepts",
        "files",
        "evidence",
        "grounding",
        "rejection_reason",
        "lock_reason",
        "expire_reason",
        "content_sha256",
        "verified_sha256",
        "capture_sha256",
    }
)
_REST = tuple(name.strip() for name in _REST_COLUMNS.split(","))
if not _CONTENT_COLUMNS <= set(_REST):
    raise RuntimeError(f"not in the projection: {sorted(_CONTENT_COLUMNS - set(_REST))}")
_READABLE_REST = ",\n            ".join(
    f"if(readable, {name}, defaultValueOfArgumentType({name})) AS {name}"
    if name in _CONTENT_COLUMNS
    else name
    for name in _REST
)

# The read of each key's range at the bound.
_RANGE = """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
          AND version <= {k:UInt64}/*unkept_where*/
        """
# Each name's page of a key's versions, newest first.
_PAGE = f"""ORDER BY version DESC
        LIMIT {{per_key:UInt32}} BY namespace, {_KEY_COLS}
        """
# The versions at or below the record bound, newest first: a primary-key range per key.
# Every predicate is on the sort key, so PREWHERE reads the value columns of the
# matching rows only. The namespace is read by its names alone, so a version the
# request may not read is held too, with its label columns: the caller judges the
# version that decides at the bound (`app.past_time.judge`), and a hidden one hides the
# key rather than give its place to the version below it. Each name's versions are
# limited apart, as the caller judges each name apart, so another name's versions never
# crowd a name's out. Another person's kept version is no version of the key for the
# request: left out after `FINAL`, since the label set is no column of the sort key, and
# before the `LIMIT`.
_VERSIONS_SQL = _VERSION_PROJECTION + _RANGE + _PAGE

# The same versions with the three value columns empty: the rule, the fence and the
# item fields read no text, so a walk of many keys leaves every version's text unread.
_TEXT_COLUMNS = _VERSION_PROJECTION[
    _VERSION_PROJECTION.index(SERVED_VALUE) : _VERSION_PROJECTION.index("confidence,")
]
_VERSIONS_NO_TEXT_SQL = _VERSIONS_SQL.replace(
    _TEXT_COLUMNS, "'' AS value, '' AS value_text, '' AS value_json,\n            "
)

# For a read of named versions: the lowest version asked of the row's key at or above
# the row, 0 above every one. `asked` holds each key's versions asked, lowest first, in
# the order of `ids`. `transform` finds the key's place in `ids` by a hash lookup, where
# `indexOf` scans the array for each row.
_ASKED_ABOVE = """arrayFirst(above -> above >= version, {asked:Array(Array(UInt64))}[transform(
                (agent, user_id, session_id, memory_key),
                {ids:Array(Tuple(String, String, String, String))},
                range(1, length({ids:Array(Tuple(String, String, String, String))}) + 1),
                0)])"""
_VERSIONS_FROM = "\n        FROM loom.memory_versions FINAL" + _RANGE


def _newest_per_asked(text: str) -> str:
    """Under a scope with nothing to leave out, the newest `per_key` versions of each key
    under each name at or below each version asked of it, read once: a version is grouped
    under the lowest version asked at or above it (`asked_above`), and each group keeps its
    newest `per_key`. A version in the page of a version asked is in its own group's, so
    the groups hold every page and each version once, however the pages overlap."""
    return f"""
        SELECT * EXCEPT (asked_above)
        FROM (
        SELECT{_LEAD_COLUMNS}{text}{_REST_COLUMNS},
            {_ASKED_ABOVE} AS asked_above{_VERSIONS_FROM}
        ORDER BY version DESC
        LIMIT {{per_key:UInt32}} BY namespace, {_KEY_COLS}, asked_above
        )
        WHERE asked_above > 0
        ORDER BY version DESC
        """


def _readable_per_key(text: str, *, per_asked: bool = False) -> str:
    """Each key's versions under each name, newest first, until `per_key` of them the
    request may read or `list_rows` rows are taken, with `text` as their value columns: a
    name with fewer readable versions returns every hidden one too, up to `list_rows`.
    `readable_above` counts the rows of the key under the name above each row that the
    label condition admits, newest first, as the rule walks them: a hidden version neither
    takes the place of one the request may read nor fills a name's page, and the rows a
    name returns stop at `list_rows` whatever is hidden. With `per_asked`, under each
    version asked of each key, read once, as `_newest_per_asked` groups them, with whether
    the request may read each row (`readable`)."""
    # The name comes after the key in the partition: a partition that starts as the sort
    # key does makes ClickHouse read the range in the window's order, which read more rows
    # and several times the memory on clickhouse-local.
    group, kept = "", "readable_above < {per_key:UInt32}"
    dropped, column = "readable, readable_above", ""
    if per_asked:
        group, kept = ", asked_above", f"asked_above > 0 AND {kept}"
        dropped = "readable_above, asked_above"
        column = f"\n            {_ASKED_ABOVE} AS asked_above,"
    return f"""
        SELECT * EXCEPT ({dropped})
        FROM (
        SELECT{_LEAD_COLUMNS}{text}{_READABLE_REST},
            /*label*/ AS readable,{column}
            countIf(readable) OVER (
                PARTITION BY {_KEY_COLS}, namespace{group}
                ORDER BY version DESC
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS readable_above{_VERSIONS_FROM}
        )
        WHERE {kept}
        ORDER BY version DESC
        LIMIT {{list_rows:UInt32}} BY namespace, {_KEY_COLS}{group}
        """


_VERSIONS_NAMED_TEXT_SQL = _newest_per_asked(_NAMED_TEXT)
_READABLE_VERSIONS_SQL = _readable_per_key(_READABLE_TEXT)
_READABLE_VERSIONS_NO_TEXT_SQL = _readable_per_key(_NO_TEXT)
_READABLE_VERSIONS_NAMED_TEXT_SQL = _readable_per_key(_READABLE_NAMED_TEXT, per_asked=True)

# Whole versions by key and version: the text of the versions a page serves, which the
# caller decided and judged by their label columns, so the condition on each keeps them.
_VERSION_ROWS_SQL = (
    _VERSION_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key, version)
              IN {ids:Array(Tuple(String, String, String, String, UInt64))}/*scope*/
        WHERE /*label*/
        """
)

# When a version begins to count at a record bound (`domain.past_time.counts_from`): its
# stamp, or the second a judged retirement took effect where that is later.
_COUNTS_FROM = (
    "greatest(version, if(invalid_at IS NULL, toUInt64(0),"
    " toUInt64(toUnixTimestamp(assumeNotNull(invalid_at))) * 1000000000))"
)
# Whether the request may read a version, tested on its own label columns inside the
# aggregate (`label_scope.fill`), so each bound's version is judged once it is resolved.
_READ = "/*label*/"
# What a turn (`_turns`) says of the version it reaches, as one number: the request may
# read it and it is no delete (1), it is a delete (2), the request may read it and a read
# by key serves it before another name's version (4, `reads.SERVED_ROWS`), and the request
# may read it (8). The label condition is tested on the version's own row
# (`label_scope.fill`), and written once. A turn holds only versions the request may read,
# and so does the head at the bound the search ranks each name by with these bits
# (`past_time_search._by_name`).
_TURN_FLAGS = (
    "toUInt8((((/*label*/) AS turn_readable) AND tombstoned_at IS NULL)"
    " + 2 * (tombstoned_at IS NOT NULL) + 4 * (turn_readable AND "
    + SERVED_ROWS
    + ") + 8 * turn_readable)"
)
# The `_TURN_FLAGS` of any delete.
_DELETE = 2
# The type of a turns column, and the column of a leg or a statement that reads none.
_TURNS_TYPE = "Array(Tuple(UInt64, UInt64, UInt8))"
_NO_TURNS = f"CAST([], '{_TURNS_TYPE}')"
# Where the bounds leg reads each name's turns, and the first places above the bound that
# a version of the name could take over another name's (`_first_above`), for a request
# that reads a shadow of the namespace (`scope_filled`).
_TURNS, _NEXT_FOUND, _NEXT_SERVED = "/*turns*/", "/*next_found*/", "/*next_served*/"
# Whether a version of a statement that reads the namespace and its shadow is the shadow's.
_IN_SHADOW = naming.shadow_name_sql()


def _turns(test: str, floor: str = "0") -> str:
    """The places where a key's version under one name changes, over its versions that
    pass `test`: an array of (the time the version counts from, the version,
    `_TURN_FLAGS`), in that order. A past-time read's `test` holds the label condition
    (`_READ`), so a version the request may not read is no place and overtakes none, as in
    a namespace without it, and where it sits moves no delete that ended the key and no
    place of the name, in a read by key, a list, `memory.changes` and a search alike. A
    name's version at a time is its newest that counts then, so a judged retirement, which
    counts from after its stamp, reaches no place where a version of its name stamped
    above it counted first, or where `floor`, an aggregate of the name's version where the
    versions that pass `test` begin to count, is above it: a write that raced the
    resolver, or one from a replica whose clock lags. A key holds few judged retirements,
    so each is matched against every version; most keys hold none, and the array is then
    read once. The aliases are the statement's: one name's turns are read once in a
    statement."""
    every = (
        f"(arraySort(groupArrayIf(({_COUNTS_FROM}, version, {_TURN_FLAGS}), {test}))"
        " AS turns_every)"
    )
    overtaken = (
        f"(arrayFilter(late -> {floor} > late.2"
        " OR arrayExists(turn -> turn.2 > late.2 AND turn.1 <= late.1, turns_every),"
        f" arrayFilter(turn -> turn.1 > turn.2, {every})) AS turns_overtaken)"
    )
    return (
        f"if(empty({overtaken}), turns_every,"
        " arrayFilter(turn -> NOT has(turns_overtaken, turn), turns_every))"
    )


def _flips(turns: str) -> str:
    """Of `turns` (`_turns`, over the versions the request may read), each delete and each
    version that is no delete where the one before it is a delete or there is none: what
    tells which deletes ended the key (`domain.past_time.key_delete`), in few rows however
    many versions the name holds. A name with no version the request may read has no
    turns, so each turn is paired with the one before it by slicing, which leaves an empty
    array empty."""
    first = "(toUInt64(0), toUInt64(0), toUInt8(0))"
    before = f"arraySlice(arrayPushFront(turns_kept, {first}), 1, length(turns_kept))"
    return (
        f"arrayFilter((turn, before) -> bitTest(turn.3, 1)"
        " OR bitTest(turn.3, 0) != bitTest(before.3, 0),"
        f" ({turns}) AS turns_kept, {before})"
    )


def _first_above(flag: int) -> str:
    """The first time a version stamped above the bound counts at which the name's version
    carries the `_TURN_FLAGS` bit `flag`, 0 for none: read from the name's whole turns
    (`_flips`, `turns_kept`), which leave out every version the request may not read, and
    a judged retirement that a newer version of its name the request may read overtook
    before it counts, so neither is a place there."""
    return f"arrayFirst(turn -> turn.2 > {{k:UInt64}} AND bitTest(turn.3, {flag}), turns_kept).1"


# One row per key under each name over its whole range, with no value column, read by the
# namespace's names; each name decides apart (`ByName`). The newest version, the newest
# delete, the next version above the bound, the newest version's content and status, and
# the turns are those of the versions the label condition admits: the head check judges
# the history behind a head the reader reads by them, `since` and `superseded_at` say what
# became of a served version, and the first write says whether a key with no version at
# the bound had one the window removed, so a version the reader may not read changes none
# of them, under its own name or the other. Whether any version is `high` and the newest
# version an expiry anonymized are facts of the key's whole history under that name, so a
# hidden version there still counts for them and withholds what it reaches. Another
# person's kept version is no version of the key and counts for nothing
# (`label_scope.unkept_and`). Above the bound each version is placed at the time it counts
# from (`_COUNTS_FROM`): `next_above` is the first such time of a version the label
# condition admits, where the name's version moves off the one at the bound. Where a read
# by key would first take over another name's version (`app.past_time._dated`) is read
# from the name's turns, for a request that reads a shadow (`_first_above`): the first
# place above the bound of a version the request may read that is no delete, and of one of
# those of a served status; for any other request a key is held under one name, and both
# are 0. `first_write` is the first write of the earliest retained life of the versions
# the reader may read: a key deleted and written again carries a later `created_at` on its
# later versions. A name with no version the reader may read has `newest` 0 and
# `first_write` in 1970, and the head check answers for it before the rule reads either.
# The two NULL columns are the head leg's, under names of their own: a select alias
# shadows the column of its name, and `tombstoned_at` here would make `last_delete` count
# nothing. For a request that reads a shadow of the namespace, `turns` holds the name's
# turns over its whole history where they tell which deletes ended the key (`_flips`),
# which a read by key dates `since` by; for any other request a key is held under one
# name, whose every delete it may read ends it, and `turns` is empty.
_BOUNDS_SQL = (
    """
        SELECT 0 AS head, namespace, agent, user_id, session_id, memory_key,
               maxIf(version, /*label*/) AS newest,
               maxIf(version, tombstoned_at IS NOT NULL AND /*label*/) AS last_delete,
               minIf("""
    + _COUNTS_FROM
    + """, version > {k:UInt64} AND /*label*/) AS next_above,
               /*next_found*/ AS next_found_above, /*next_served*/ AS next_served_above,
               max(sensitivity = 'high') AS high,
               """
    + ANONYMIZED_THROUGH_SQL
    + """
                   AS anonymized_through,
               argMaxIf(redacted_at, version,
                        startsWith(redaction_reason, {anonymized:String})) AS anonymized_at,
               minIf(created_at, /*label*/) AS first_write,
               argMaxIf((toStringCutToZero(content_sha256), status), version, /*label*/)
                   AS newest_state,
               NULL AS head_tombstoned_at, NULL AS head_expires_at, /*turns*/ AS turns
        FROM loom.memory_versions
        WHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*//*unkept*/
        GROUP BY namespace, agent, user_id, session_id, memory_key
        """
)

# The head of each key under each name, which decides whether its history there may be
# served, in the columns of the bounds leg: `newest` is the head's version,
# `first_write` its `created_at` and `newest_state` its status, which a pick across the
# names orders by (`Head.served`). A head the request may not read is absent, so the
# key is dropped under that name, as the live read leaves out a head it may not read
# before it picks one of the rest. A request that reads a set of the shadow reads the
# heads of `_HEADS_TAKEN_LEG_SQL` instead.
_HEADS_LEG_SELECT = (
    """
        UNION ALL
        SELECT 1 AS head, namespace, agent, user_id, session_id, memory_key,
               version AS newest, 0 AS last_delete, 0 AS next_above,
               0 AS next_found_above, 0 AS next_served_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', toString(status)) AS newest_state, tombstoned_at, expires_at,
               """
    + _NO_TURNS
    + " AS turns"
)
# The stored heads of the asked keys, by the names alone.
_ASKED_HEADS = """org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/"""
_HEADS_LEG_SQL = (
    _HEADS_LEG_SELECT
    + f"""
        FROM loom.memory FINAL
        PREWHERE {_ASKED_HEADS}
        WHERE /*label*/
        """
)

# The days a namespace's directory row sets the retention window to: its
# `retention_days`, else its org's default; 0 for neither.
_REGISTERED_DAYS = """if(retention_days > 0, retention_days,
                  (SELECT any(retention_days) FROM loom.org_retention FINAL
                   WHERE org = {org:String}))"""

# The columns of a head that the head check and a pick across the names read.
_HEAD_COLS = ("version", "created_at", "tombstoned_at", "expires_at", "status")


def _heads_taken(
    keyed: str, history_keys: str, unkept: str, columns: Sequence[str] = _HEAD_COLS
) -> str:
    """The head of each row key (a name and a key) of `loom.memory` that `keyed` names,
    one row a row key in the name's and the key's columns and `columns`. `keyed` and
    `history_keys` test the sort key's columns alone, so each holds for every version of a
    row key alike, and `history_keys` names at least the row keys `keyed` does.

    A row key keeps one stored row, so a person's kept version stored over a readable
    version under the same name and identity is the row key's stored head. A row key's head
    is its stored row, unless the request leaves that row out as another person's kept
    version (`unkept`, the request's `label_scope.unkept_and`). Such a row key's head is its
    newest version in the history the request does not leave out: the head it would hold
    had the kept version never been written. Either head is judged under the whole label
    condition after it is taken: one the request may not read leaves its row key out, so a
    hidden version that is not kept still hides its key under that name when it is the
    newest the request does not leave out. The kept version's holder reads the kept set,
    so its head is the kept version.

    A row key whose history holds no version at or above its stored row is behind it and
    is left out too: a version the history lacks may delete what it holds. A write cut off
    between its row and its history row below a kept head the history holds is not seen:
    the history's newest version the request does not leave out stands in for it. The
    history is read only for the shadow's row keys that `history_keys` names whose stored
    row the request leaves out, which a subquery over those rows names: `history_keys` is a
    cheaper test than `keyed` where `keyed` holds a subquery of its own, which would
    otherwise run twice. The term is tested over both reads at once and in that subquery,
    each a `has` over the bound sets (`ch_params.one_of_unfolded`), which builds no set."""
    taken = ", ".join(f"picked.{i} AS {column}" for i, column in enumerate(columns, 1))
    read = ", ".join(dict.fromkeys((*columns, "label_set_id")))
    return f"""
            SELECT namespace, {_KEY_COLS}, {taken}
            FROM (
                SELECT namespace, {_KEY_COLS},
                       argMaxIf(({", ".join(columns)}, readable), version, NOT left_out)
                           AS picked,
                       max(stored) AS has_stored,
                       maxIf(version, stored AND left_out) AS stored_left_out,
                       maxIf(version, NOT stored) AS history_newest
                FROM (
                    SELECT *, NOT (1{unkept}) AS left_out
                    FROM (
                        SELECT 1 AS stored, namespace, {_KEY_COLS}, {read},
                               /*label*/ AS readable
                        FROM loom.memory FINAL
                        PREWHERE {keyed}
                        UNION ALL
                        SELECT 0 AS stored, namespace, {_KEY_COLS}, {read},
                               /*label*/ AS readable
                        FROM loom.memory_versions FINAL
                        PREWHERE org = {{org:String}} AND namespace = {{uk_shadow:String}}
                          AND (namespace, {_KEY_COLS}) IN (
                              SELECT namespace, {_KEY_COLS}
                              FROM loom.memory FINAL
                              PREWHERE {history_keys} AND namespace = {{uk_shadow:String}}
                              WHERE NOT (1{unkept}))
                    )
                )
                GROUP BY namespace, {_KEY_COLS}
                HAVING has_stored AND picked.{len(columns) + 1}
                   AND stored_left_out <= history_newest
            )"""


# The heads leg of a request that reads a set of the shadow, where a row key's stored head
# can be another person's kept version: its heads are `_heads_taken`'s.
_HEADS_TAKEN_LEG_SQL = (
    _HEADS_LEG_SELECT
    + f"""
        FROM ({_heads_taken(_ASKED_HEADS, _ASKED_HEADS, _UNKEPT)}
        )
        """
)

# The namespace's directory row, which sets the retention window, in the columns of the
# bounds leg: `newest` is `_REGISTERED_DAYS` and `first_write` its `created_at`. The row
# is read by its whole sort key. The LIMIT is this leg's alone.
_DIRECTORY_LEG_SQL = f"""
        SELECT 2 AS head, namespace, '' AS agent, '' AS user_id, '' AS session_id,
               '' AS memory_key,
               {_REGISTERED_DAYS} AS newest,
               0 AS last_delete, 0 AS next_above, 0 AS next_found_above,
               0 AS next_served_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, NULL AS head_tombstoned_at, NULL AS head_expires_at,
               {_NO_TURNS} AS turns
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        LIMIT 1
        """

# The erasures that may reach the namespace, in the four columns of the refusal store's
# sizes leg (`refusal_store.read_sizes_leg`): an empty `kind` marks a row of this leg.
_LEDGER_LEG_SQL = f"""
        SELECT toInt64(-1) AS units, scope_type, {FENCE_SCOPE_VALUE} AS scope_value, '' AS kind
        FROM loom.erasure_requests FINAL
        WHERE {UNFINISHED_REACHING}
        """


@dataclass(frozen=True, slots=True)
class Registration:
    """The namespace's directory row, as the retention window reads it."""

    retention_days: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class KeyBounds:
    """What the history holds for one key over its whole range."""

    # The newest version the request may read; 0 when it may read none.
    newest: int
    # The newest delete of the key of the versions the request may read, the newest
    # version an expiry anonymized, and when the first version above the record bound the
    # request may read counts from (`domain.past_time.counts_from`): where the name's
    # version moves off the one at the bound; None when there is none.
    last_delete: int | None
    next_above: int | None
    anonymized_through: int | None
    # Any version of the key is labelled `high`.
    high: bool
    # The first write of the earliest retained life of the versions the request may read.
    first_write: datetime
    # The content hash and status of the newest version the request may read.
    newest_sha256: str
    newest_status: str
    # The `redacted_at` of `anonymized_through`: when the expiry anonymized it, or when a
    # redaction scrubbed it since; None when there is none.
    anonymized_at: datetime | None = None
    # When the first version above the record bound the request may read that is not a
    # delete counts from, and the first such of a served status: where a read by key takes
    # this name's version over another name's (`app.past_time._dated`); None when none is,
    # and for a request that reads no shadow, whose key is held under one name. A judged
    # retirement a newer version of its name the request may read overtook before it counts
    # is none of them.
    next_found_above: int | None = None
    next_served_above: int | None = None
    # The name's turns over the versions the request may read in its whole history, which
    # tell which deletes ended the key (`domain.past_time.key_delete`), for a request that
    # reads a shadow of the namespace; empty for any other.
    turns: tuple[Turn, ...] = ()


@dataclass(frozen=True, slots=True)
class Head:
    """The head of one key, as the head check reads it, with its status."""

    version: int
    tombstoned_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    status: str
    # A consolidation wrote a version of the key under any name, hidden or not, but for
    # another person's kept version (`label_scope.unkept_and`), of every version at or
    # below the bound, where a read by key judges its 256 newest under each name and,
    # below them, the readable ones it reads. Only `heads_behind`'s list form sets it, on
    # the heads of a key it reads for a hidden deciding version (`HiddenKey`), whose
    # versions its caller does not read, so the erasure fence judges it in their place
    # (`app.past_time.Fence.drops`) and fails closed on a hidden one, as a read by key
    # does, where a namespace without the hidden versions drops the key only for a
    # readable one. False on every other head: a head the history holds no readable row
    # of under its name keeps that namespace's judgement, by its identity alone, and
    # elsewhere the caller reads the versions.
    consolidated: bool = False

    @property
    def served(self) -> bool:
        """Whether a read by key serves the head before another name's
        (`reads.SERVED_ROWS`): not deleted, and of a served status."""
        return self.tombstoned_at is None and self.status in SERVED_STATUSES


@dataclass(frozen=True, slots=True)
class HiddenKey:
    """A key `heads_behind`'s list form reads because the naming statement leaves it out
    for a hidden version that decides at the bound, where a namespace without the hidden
    versions names it: what the head check reads of it under each name, as a read by key
    judges the key (`app.past_time.judge_names`)."""

    # Every head of the key the request may read, a deleted one too, under each name.
    heads: ByName[Head]
    # Under each name that holds a version of the key the request may read, the newest
    # of those versions and their newest delete, as `bounds_and_heads` reads them, and
    # `high` when a version of the key is under a name whose head the request may read,
    # another person's kept version left out, as a read by key takes it, which the check
    # reads to drop a head past its own expiry. The head check reads nothing else of a
    # key, so the other fields are empty.
    bounds: ByName[KeyBounds]
    # Under each name, the newest version at or below the bound the request may read
    # there, 0 for none: what the list's rule ranks the name's answer by where it serves
    # no version and none it may read decides (`app.past_time._picked`).
    at_bound: ByName[int]
    # The names where the version that decides at the bound, of the versions a read by key
    # reads (another person's kept version left out), is one the request may read that
    # the list's rule finds, and those where it is one the request may not read, for
    # which the rule answers the name as one that never existed. A name in neither has a
    # delete or no version deciding there, or one the rule answers without finding
    # (`_decides`).
    readable_decides: frozenset[str]
    hidden_decides: frozenset[str]
    # Under each name, the version that decides at the bound where the request may read
    # it, 0 where it may not or none decides: what the rule ranks the name's answer by
    # under a head it serves (`_decides`).
    decided: ByName[int]


# One key's bounds, or heads, under each name the request reads it under (the target and
# each readable shadow), by name. Each name decides apart, as the live read resolves a
# head under each name, leaves out one the request may not read and picks one of the
# rest (`reads.WILDCARD_KEY_ORDER`): a row under one name changes no answer under another.
type ByName[T] = dict[str, T]


def _key_id(row: Any) -> KeyId:
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


def _base(org: str, ids: Sequence[KeyId]) -> dict[str, Any]:
    return {"org": org, "ids": [tuple(i) for i in ids]}


# What the Postgres authority's journal holds of each row key a read names
# (`pg_memory.held_revisions`); None under ClickHouse, whose history loses no version.
type Holdings = Mapping[RowKey, pg_memory.Held]

# The row key a version of the history lies under, as the journal names it.
_ROW_KEY = f"namespace, {_KEY_COLS}"
_ROW_KEY_TYPES = ("String", "String", "String", "String", "String")


async def journal_held(org: str, namespace: str, ids: Iterable[KeyId]) -> Holdings | None:
    """Under the Postgres authority, what its journal holds of each of `ids` under each name
    of `namespace`, the target and its derived shadow (`pg_memory.held_revisions`): one
    statement, which the statements that read those keys' versions are given
    (`held_and`). None under ClickHouse."""
    if not pg.enabled():
        return None
    keys = {RowKey(name, *key) for key in ids for name in naming.key_names(namespace)}
    return await pg_memory.held_revisions(org, keys) if keys else {}


def held_and(held: Holdings | None, params: dict[str, Any]) -> str:
    """The `AND` term that leaves out each version of a row key of `held` that the Postgres
    authority lost (`pg_memory.Held.lost`): one above the newest version its journal may
    lack through a drop, and not among the versions it holds above that. Its parameters
    are set in `params`: each row key with that version (`bound_array`, which a `transform`
    looks a version's row key up in), and the versions held (`bound_rows`, one set). A
    version of a row key `held` does not name is kept. '' for no row key, which binds
    nothing: a read on ClickHouse sends the statement it always sent. Applied where the
    statements leave out another person's kept version (`scope_filled`), before they
    group a key's versions, so a lost version decides nothing, as where it was never
    written: no version at a bound, newest, delete, next version, `high` label or turn."""
    if not held:
        return ""
    keys = sorted(held)
    through = bound_array(
        params,
        "held_through",
        (*_ROW_KEY_TYPES, "UInt64"),
        [(*key, held[key].through) for key in keys],
    )
    versions = bound_rows(
        params,
        "held_versions",
        ("namespace", "agent", "user_id", "session_id", "memory_key", "version"),
        (*_ROW_KEY_TYPES, "UInt64"),
        [(*key, version) for key in keys for version in sorted(held[key].versions)],
    )
    return (
        f" AND (version <= transform(({_ROW_KEY}),"
        f" arrayMap(h -> (h.1, h.2, h.3, h.4, h.5), {through}),"
        f" arrayMap(h -> h.6, {through}), toUInt64(18446744073709551615))"
        f" OR ({_ROW_KEY}, version) IN ({versions}))"
    )


async def scope_filled(
    sql: str,
    scope: ReadFilters,
    params: dict[str, Any],
    *,
    org: str,
    namespace: str,
    label: LabelScope | None = None,
    held: Holdings | None = None,
) -> str:
    """`sql` with the caller's read scope at `/*scope*/` and the request's label condition
    of `namespace` at its places (`label_scope.fill`), for a read of the history: every
    version names its writer, so the reader's own rows of a set read on those rows alone
    are read. A statement that reads the heads beside the history renders them alike. The
    kept sets the request does not read are left out at `/*unkept*/`, or as a `WHERE` at
    `/*unkept_where*/` (`label_scope.unkept_and`), and each name's turns at `/*turns*/`, with
    the first places read from them at `/*next_found*/` and `/*next_served*/`, for a
    request that reads a shadow of the namespace, else none (`_BOUNDS_SQL`). With `held`, the
    versions the Postgres authority lost are left out at the same places (`held_and`). Its
    statements read a key's versions by the names alone and judge them after, so the read
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`). `label` is the request's label scope of
    `namespace`, where the caller has taken it."""
    if label is None:
        label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = sql.replace(_SCOPE, scope_and(scope, params))
    if _TURNS in sql:
        two = label_scope.reads_shadows(label, [namespace], table="loom.memory_versions")
        sql = (
            sql.replace(_TURNS, _flips(_turns(_READ)) if two else _NO_TURNS)
            .replace(_NEXT_FOUND, _first_above(0) if two else "toUInt64(0)")
            .replace(_NEXT_SERVED, _first_above(2) if two else "toUInt64(0)")
        )
    if _UNKEPT in sql or _UNKEPT_WHERE in sql:
        unkept = label_scope.unkept_and(label, namespace, params, table="loom.memory_versions")
        unkept += held_and(held, params)
        where = "\n        WHERE " + unkept.removeprefix(" AND ") if unkept else ""
        sql = sql.replace(_UNKEPT, unkept).replace(_UNKEPT_WHERE, where)
    return label_scope.fill(sql, label, params, table="loom.memory_versions")


async def heads_filled(
    sql: str, scope: ReadFilters, params: dict[str, Any], *, org: str, namespace: str
) -> str:
    """`scope_filled` for a read of the heads alone, by key: with no version an open
    publication request lets in, as the history's reads render none. Its statements read
    the heads at the keys by the names alone and judge them after, so the read holds the
    request's store figures back by its scope (`request_work.withhold_store_parts_under`)."""
    sql = sql.replace(_SCOPE, scope_and(scope, params))
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    return label_scope.fill(sql, label_scope.without_requested(label), params, table="loom.memory")


async def _versions_filled(
    plain: str,
    labelled: str,
    scope: ReadFilters,
    params: dict[str, Any],
    org: str,
    namespace: str,
    list_rows: int | None = None,
    held: Holdings | None = None,
) -> str:
    """`plain` under a label scope of `namespace` with nothing to leave out, else
    `labelled` with the rows a list returns at most (`list_rows`, else `LIST_ROWS_MAX`),
    filled as `scope_filled` fills a read of the history, less the versions `held` says
    the Postgres authority lost."""
    label = await label_scope.scope(org, [namespace])
    if label.reads_labels:
        params["list_rows"] = LIST_ROWS_MAX if list_rows is None else list_rows
    sql = labelled if label.reads_labels else plain
    return await scope_filled(
        sql, scope, params, org=org, namespace=namespace, label=label, held=held
    )


async def versions_at(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    text: bool = True,
    held: Holdings | None = None,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """Each key's versions at or below `record_ns`, newest first: under each name, until
    `VERSIONS_PER_KEY` the request may read or `LIST_ROWS_MAX` rows are taken, the hidden
    ones among them with their text and content columns empty (`_readable_per_key`); a
    key with none is absent. With `text` off every row has an empty value: the caller
    reads the text of the versions it serves with `version_rows`. A version `held` says
    the Postgres authority lost is none of them (`held_and`)."""
    if not ids:
        return {}
    ch = ch or _default_client()
    params = {**_base(org, ids), "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    statements = (
        (_VERSIONS_SQL, _READABLE_VERSIONS_SQL)
        if text
        else (_VERSIONS_NO_TEXT_SQL, _READABLE_VERSIONS_NO_TEXT_SQL)
    )
    sql = await _versions_filled(*statements, scope, params, org, namespace, held=held)
    out: dict[KeyId, list[MemoryRow]] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        out.setdefault(_key_id(r), []).append(_hydrate(r))
    return out


class _PageRow(NamedTuple):
    """A row of a key under one name for `_pages`: its version, the row, the row with its
    value columns empty, and whether the request may read it."""

    version: int
    row: MemoryRow
    bare: MemoryRow
    readable: bool


def _pages(
    key: KeyId, rows: Sequence[dict[str, Any]], asked: Iterable[int]
) -> dict[VersionId, list[MemoryRow]]:
    """Each version asked of `key` with its page out of `rows`, the key's versions under
    every version asked, newest first: under each name, its rows at or below the version
    down to its `VERSIONS_PER_KEY`-th one the request may read (`readable`, every row under
    a scope with nothing to leave out) and at most `LIST_ROWS_MAX` of them, as
    `versions_at` at that version alone reads them. A row keeps its text in the page of
    its own version alone."""
    names: dict[str, list[_PageRow]] = {}
    for r in rows:
        row = _hydrate(r)
        text = r.get("value") or r.get("value_text") or r.get("value_json")
        bare = _hydrate({**r, "value": "", "value_text": "", "value_json": ""}) if text else row
        readable = bool(r.get("readable", True))
        names.setdefault(row.namespace, []).append(_PageRow(row.version, row, bare, readable))
    # Under each name, newest first: the rows, their versions negated for `bisect`, and
    # how many readable rows lie above each place, so a page is a slice.
    lists: list[tuple[list[_PageRow], list[int], list[int]]] = []
    for of_name in names.values():
        of_name.sort(key=lambda page_row: page_row.version, reverse=True)
        negated = [-page_row.version for page_row in of_name]
        above = list(accumulate((page_row.readable for page_row in of_name), initial=0))
        lists.append((of_name, negated, above))
    out: dict[VersionId, list[MemoryRow]] = {}
    for version in asked:
        page: list[MemoryRow] = []
        for of_name, negated, above in lists:
            start = bisect_left(negated, -version)
            end = min(
                bisect_left(above, above[start] + VERSIONS_PER_KEY),
                start + LIST_ROWS_MAX,
                len(of_name),
            )
            part = [page_row.bare for page_row in of_name[start:end]]
            if part and of_name[start].version == version:
                part[0] = of_name[start].row
            page += part
        if page:
            out[(key, version)] = sorted(page, key=lambda r: r.version, reverse=True)
    return out


async def versions_naming(
    org: str,
    namespace: str,
    asked: Sequence[VersionId],
    *,
    whole: Collection[VersionId],
    scope: ReadFilters,
    held: Holdings | None = None,
    ch: _CHClient | None = None,
) -> dict[VersionId, list[MemoryRow]]:
    """For each version asked, its key's versions at or below it, newest first, as
    `versions_at` at that version reads them: under each name, until `VERSIONS_PER_KEY`
    the request may read or `LIST_ROWS_MAX` rows are taken. One statement for each slice
    of the versions asked that fits one form field reads each key's versions under all its
    versions asked, each version once (`_newest_per_asked`, `_readable_per_key`), and each
    version asked takes its page from them (`_pages`): it holds what a read at it alone
    holds, whatever else is asked, and no version is read or returned twice. A version of
    `whole` has its text in its own list, and every other row an empty value. A version
    whose key holds none at or below it is absent, and one `held` says the Postgres
    authority lost is in no list (`held_and`)."""
    of_key: dict[KeyId, set[int]] = {}
    for key, version in asked:
        of_key.setdefault(key, set()).add(int(version))
    named: dict[KeyId, list[int]] = {}
    for key, version in whole:
        named.setdefault(key, []).append(int(version))
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "per_key": VERSIONS_PER_KEY}
    sql = await _versions_filled(
        _VERSIONS_NAMED_TEXT_SQL,
        _READABLE_VERSIONS_NAMED_TEXT_SQL,
        scope,
        params,
        org,
        namespace,
        held=held,
    )
    out: dict[VersionId, list[MemoryRow]] = {}
    # A key travels with its versions asked and named, so no slice names a key twice.
    for keys in chunks_multi(
        list(of_key),
        widths=lambda key: (
            rendered_width(key),
            rendered_width(sorted(of_key[key])),
            sum(rendered_width((*key, v)) for v in named.get(key, ())),
        ),
    ):
        bound = params | {
            "ids": keys,
            "asked": [sorted(of_key[key]) for key in keys],
            "named": [(*key, v) for key in keys for v in named.get(key, ())],
            "k": max(max(of_key[key]) for key in keys),
        }
        rows: dict[KeyId, list[dict[str, Any]]] = {}
        for r in await ch.query_all(sql, bound):
            rows.setdefault(_key_id(r), []).append(r)
        for key, of_rows in rows.items():
            out |= _pages(key, of_rows, of_key[key])
    return out


async def version_rows(
    org: str,
    namespace: str,
    versions: Sequence[tuple[KeyId, int]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[KeyId, int], MemoryRow]:
    """Each of `versions`, a key and a version of it, whole and with its text; one the
    history no longer holds, or the request may not read, is absent."""
    named = await named_version_rows(org, namespace, versions, scope=scope, ch=ch)
    return {(key, version): row for (_, key, version), row in named.items()}


async def named_version_rows(
    org: str,
    namespace: str,
    versions: Sequence[tuple[KeyId, int]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[str, KeyId, int], MemoryRow]:
    """Each of `versions`, a key and a version of it, under each name of `namespace` that
    holds it, the name first, whole and with its text; one the history no longer holds
    there, or the request may not read, is absent."""
    if not versions:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ids": [(*key, int(version)) for key, version in versions],
    }
    sql = await scope_filled(_VERSION_ROWS_SQL, scope, params, org=org, namespace=namespace)
    return {
        (str(r["namespace"]), _key_id(r), int(r["version"])): _hydrate(r)
        for r in await query_all_sliced(ch, sql, params, "ids")
    }


# not a setting: the most versions of one key under one identity and name a ladder names
# that the request may read; a list with more is reported as cut
LADDER_VERSIONS = 512
# not a setting: the most rows of one key under one identity and name a ladder returns
# under a label scope, hidden ones included: twice the rows a list returns with nothing
# to leave out, so each list holds the newest rows a ladder of them whatever their labels
# holds. A list that reaches it is cut at its lowest row (`ladder`)
LADDER_ROWS_MAX = 2 * (LADDER_VERSIONS + 1)

# Every version of each key, under every identity that holds it and each name apart,
# with no value column. A receipt names a key and no identity, so the inner read names
# the identities that hold each key from the table's `by_key` projection, which is
# sorted by the key: it reads each key's range. It runs without FINAL, which no
# projection serves, and only names identities: every version comes from the outer
# read, a primary-key range an identity and key, as every other read of the history
# reads it. Both read the namespace by its names alone: the ladder only names versions,
# and each one a receipt matches is read again and judged by its own label columns
# (`app.past_time.read_versions`), so a hidden version is never stood in for by the one
# below it. Each version is judged under the whole condition with its writer
# (`/*label*/`), in SQL, which reads a set judged by its entries from `loom.label_sets`:
# only a list whose newest version the request may read counts its cut (`ladder`), and
# only a version it may read dates a version under another name as superseded, from
# the time it counts from (`_COUNTS_FROM`). Another
# person's kept version is no version of the key (`label_scope.unkept_and`): the outer
# read leaves it out after `FINAL`, before the `LIMIT`, so it is not listed above the
# version a run was served, nor takes a place in a cut list.
_LADDER_FROM = """
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND /*key*/
                AND memory_key IN {keys:Array(String)}/*scope*/
          )/*scope*//*unkept_where*/"""
_LADDER_COLUMNS = (
    """
               (/*label*/) AS readable,
               isNotNull(tombstoned_at) AS deleted, toString(status) AS status,
               """
    + _COUNTS_FROM
    + " AS counts_from"
)

# Under a scope with nothing to leave out, every version is one the request may read:
# each list's newest `per` versions.
_LADDER_SQL = f"""
        SELECT namespace, agent, user_id, session_id, memory_key, version,
               toStringCutToZero(content_sha256) AS sha256,{_LADDER_COLUMNS}{_LADDER_FROM}
        ORDER BY memory_key, version DESC
        LIMIT {{per:UInt32}} BY namespace, agent, user_id, session_id, memory_key
        """

# Under a label scope, each list's versions down to its `per`-th one the label condition
# admits, and the hidden ones above the one before it, or every hidden one of a list with
# fewer readable versions, up to `list_rows` rows: `readable_above` counts the admitted
# rows of the list above each row, newest first. A hidden version thus neither takes the
# place of a readable one nor fills a list, and the `per`-th readable one, which says the
# list is cut, comes without the hidden ones above it. A hidden version comes with no
# content hash, so no receipt's hash names it. The name comes after the key in the
# partition, as `_readable_per_key` partitions.
_READABLE_LADDER_SQL = f"""
        SELECT * EXCEPT (readable_above)
        FROM (
        SELECT namespace, agent, user_id, session_id, memory_key, version,
               if(readable, toStringCutToZero(content_sha256), '') AS sha256,{_LADDER_COLUMNS},
               countIf(readable) OVER (
                   PARTITION BY agent, user_id, session_id, memory_key, namespace
                   ORDER BY version DESC
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ) AS readable_above{_LADDER_FROM}
        )
        WHERE readable_above < {{per:UInt32}}
          AND (readable OR readable_above + 1 < {{per:UInt32}})
        ORDER BY memory_key, version DESC
        LIMIT {{list_rows:UInt32}} BY namespace, agent, user_id, session_id, memory_key
        """

# Today's row of each key under each name, a live one, whole: a primary-key range a key.
_TODAY_SQL = (
    _MEMORY_FINAL_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
        WHERE tombstoned_at IS NULL AND /*label*/
        """
)


async def ladder(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[str, list[LadderVersion]], dict[str, int]]:
    """The versions the history holds of each of `memory_keys`, newest first, with no
    text; and, for each key an identity holds more than `LADDER_VERSIONS` versions the
    request may read of under one name whose newest version the request may read, the
    lowest version that name's list names (the highest such, when several lists of the
    key are cut): a version below it may be held and not listed. Each name's list is
    limited apart, so another name's versions never crowd a name's out. A list whose
    newest version the request may not read cuts nothing: a read by key leaves that
    name's head out, so the versions below it serve under no name the caller reads. A
    key the history holds no version of is absent. A version the request may not read is
    listed too, marked so and with an empty hash, while fewer than `LADDER_VERSIONS`
    readable versions of its list lie above it: below the lowest readable one listed of a
    list with fewer, and every one of a list with none. A list stops at `LADDER_ROWS_MAX`
    rows, and one that reaches them with fewer readable versions is cut at its lowest
    row. The caller reads the versions it serves under the label condition, and the read
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`). Another person's kept version is not
    listed (`label_scope.unkept_and`)."""
    if not memory_keys:
        return {}, {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": list(memory_keys),
        "per": LADDER_VERSIONS + 1,
    }
    sql = await _versions_filled(
        _LADDER_SQL, _READABLE_LADDER_SQL, scope, params, org, namespace, LADDER_ROWS_MAX
    )
    out: dict[str, list[LadderVersion]] = {}
    listed: dict[tuple[str, KeyId], list[int]] = {}
    # The readable versions each list names, and the rows the statement returned of it.
    counted: dict[tuple[str, KeyId], int] = {}
    returned: dict[tuple[str, KeyId], int] = {}
    # The lists whose newest version the request may read, the first row of each read.
    readable: set[tuple[str, KeyId]] = set()
    cut: dict[str, int] = {}

    def cut_at(held: tuple[str, KeyId]) -> None:
        if held in readable:
            key = held[1][3]
            cut[key] = max(cut.get(key, 0), listed[held][-1])

    for r in await query_all_sliced(ch, sql, params, "keys"):
        key_id = _key_id(r)
        held = (str(r["namespace"]), key_id)
        versions = listed.setdefault(held, [])
        returned[held] = returned.get(held, 0) + 1
        if not versions and r["readable"]:
            readable.add(held)
        if r["readable"]:
            if counted.get(held, 0) >= LADDER_VERSIONS:
                cut_at(held)
                continue
            counted[held] = counted.get(held, 0) + 1
        versions.append(int(r["version"]))
        out.setdefault(key_id[3], []).append(
            LadderVersion(
                key_id,
                versions[-1],
                str(r["sha256"]),
                held[0],
                bool(r["readable"]),
                bool(r["deleted"]),
                str(r["status"]),
                int(r["counts_from"]),
            )
        )
    # A list the row bound stopped may leave readable versions below its last row.
    for held, rows in returned.items():
        if rows >= LADDER_ROWS_MAX:
            cut_at(held)
    return out, cut


async def rows_today(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, ByName[MemoryRow]]:
    """Today's row of each of `ids` under each name inside `scope` that the request may
    read, the namespace's and each readable shadow's, whole and with its text: an
    identity can hold a row under both, and a caller picks the one a read by key serves
    (`app.past_time.rows_today`). A key that is deleted or holds no row is absent. Under
    the Postgres authority the rows are the authority's heads, judged after they are read,
    with no version an open publication request lets in, as on ClickHouse
    (`heads_filled`)."""
    if not ids:
        return {}
    out: dict[KeyId, ByName[MemoryRow]] = {}
    if pg.enabled():
        label = await label_scope.scope(org, [namespace])
        await request_work.withhold_store_parts_under(org, label)
        label = label_scope.without_requested(label)
        names = [namespace, *label_scope.reads_shadows(label, [namespace], table="loom.memory")]
        found = await pg_memory.heads_by_keys([(org, name, *i) for name in names for i in ids])
        rows = [_hydrate(raw) for raw in found.values()]
        rows = [
            r
            for r in rows
            if row_in_read_scope(scope, r.user_id, r.session_id)
            and label_scope.admits(r, label, table="loom.memory")
        ]
    else:
        ch = ch or _default_client()
        params = _base(org, ids)
        sql = await heads_filled(_TODAY_SQL, scope, params, org=org, namespace=namespace)
        rows = [_hydrate(r) for r in await query_all_sliced(ch, sql, params, "ids")]
    for row in rows:
        out.setdefault((row.agent, row.user_id, row.session_id, row.memory_key), {})[
            row.namespace
        ] = row
    return out


def _key_bounds(r: Any) -> KeyBounds:
    sha, status = r["newest_state"]
    return KeyBounds(
        newest=int(r["newest"]),
        # maxIf and minIf answer 0 when no row matched
        last_delete=int(r["last_delete"]) or None,
        next_above=int(r["next_above"]) or None,
        anonymized_through=int(r["anonymized_through"]) or None,
        next_found_above=int(r["next_found_above"]) or None,
        next_served_above=int(r["next_served_above"]) or None,
        high=bool(r["high"]),
        first_write=r["first_write"],
        newest_sha256=str(sha),
        newest_status=str(status),
        anonymized_at=r["anonymized_at"],
        turns=tuple(
            Turn(int(at), int(version), bool(int(flags) & _DELETE))
            for at, version, flags in r["turns"]
        ),
    )


def _head(r: Any) -> Head:
    return Head(
        version=int(r["newest"]),
        tombstoned_at=r["head_tombstoned_at"],
        expires_at=r["head_expires_at"],
        created_at=r["first_write"],
        status=str(r["newest_state"][1]),
        consolidated=bool(r.get("consolidated")),
    )


# The `head` of a row of `_authority_heads_taken` whose pick the request may not read, or
# that holds no version the request does not leave out (`newest` 0).
_UNREAD_PICK = 3


def _authority_heads_taken(params: dict[str, Any], kept: Sequence[tuple[KeyId, int]]) -> str:
    """A leg of the bounds statement under the Postgres authority, in the columns of the
    heads leg: for each key of `kept`, whose head in the shadow under the authority is
    another person's kept version, the newest version of its row key in the history that
    the request does not leave out, as `_heads_taken` picks it. `head` is 1 where the
    request may read the pick and `_UNREAD_PICK` where it may not or where the history
    holds no such version (`newest` 0), so a revision the history lacks above it can still
    stand for the row key (`_authority_bounds_and_heads`). The version beside each key is
    the least version its history must hold: a key whose history holds no version at or
    above it gives no row, as there, and so does one whose history holds no version. The
    keys are bound as a table in `params` (`bound_rows`, one empty chunk for none), so the
    leg is the same whether any key is kept or not, but for how many parameters bind the
    keys past one form field of them, which the `arrayConcat` of their chunks names."""
    rows = bound_rows(
        params,
        "authority_kept",
        ("agent", "user_id", "session_id", "memory_key", "version"),
        ("String", "String", "String", "String", "UInt64"),
        [(*key, int(version)) for key, version in kept],
    )
    return f"""
        UNION ALL
        SELECT toUInt8(if(picked.6, 1, {_UNREAD_PICK})) AS head, namespace, {_KEY_COLS},
               picked.1 AS newest, 0 AS last_delete, 0 AS next_above,
               0 AS next_found_above, 0 AS next_served_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, picked.2 AS first_write,
               ('', toString(picked.5)) AS newest_state,
               picked.3 AS head_tombstoned_at, picked.4 AS head_expires_at,
               {_NO_TURNS} AS turns
        FROM (
            SELECT namespace, {_KEY_COLS},
                   argMaxIf(({", ".join(_HEAD_COLS)}, /*label*/), version, 1{_UNKEPT})
                       AS picked,
                   max(version) AS held
            FROM loom.memory_versions FINAL
            PREWHERE org = {{org:String}} AND namespace = {{uk_shadow:String}}
              AND ({_KEY_COLS})
                  IN {{ids:Array(Tuple(String, String, String, String))}}/*scope*/
              AND ({_KEY_COLS}) IN (SELECT {_KEY_COLS} FROM ({rows}))
            GROUP BY namespace, {_KEY_COLS}
        ) AS history
        INNER JOIN ({rows}) AS stored USING ({_KEY_COLS})
        WHERE stored.version <= held
        """


async def _bounds(
    ch: _CHClient,
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    scope: ReadFilters,
    *,
    label: LabelScope,
    kept: Sequence[tuple[KeyId, int]] | None,
    held: Holdings | None,
) -> tuple[dict[KeyId, ByName[KeyBounds]], dict[KeyId, _KeptLine]]:
    """`KeyBounds` of each key under each name, and with `kept` (`_authority_kept`) the
    head the history gives each key of it in the shadow (`_authority_heads_taken`), each
    less the versions `held` says the authority lost (`held_and`)."""
    params = {**_base(org, ids), "k": int(record_ns), "anonymized": ANONYMIZED_REASON}
    sql = _BOUNDS_SQL if kept is None else _BOUNDS_SQL + _authority_heads_taken(params, kept)
    sql = await scope_filled(
        sql, scope, params, org=org, namespace=namespace, label=label, held=held
    )
    bounds: dict[KeyId, ByName[KeyBounds]] = {}
    taken: dict[KeyId, _KeptLine] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        if leg := int(r["head"]):
            taken[_key_id(r)] = _KeptLine(int(r["newest"]), _head(r) if leg == 1 else None)
        else:
            bounds.setdefault(_key_id(r), {})[str(r["namespace"])] = _key_bounds(r)
    return bounds, taken


class _KeptLine(NamedTuple):
    """The newest version of a kept row key that the request does not leave out, in the
    history or among the revisions it lacks: its version, 0 for none, and it as a head,
    None for none or where the request may not read it."""

    version: int
    head: Head | None


class _AuthorityKept(NamedTuple):
    """`_authority_kept`'s answer: each key whose head in the shadow is another person's
    kept version, with the least version its history must hold, and of those whose history
    lacks a revision the request does not leave out, the newest such revision; and each
    such kept head's own version, which the shadow's versions read after the heads must
    still find (`_shadow_versions`)."""

    heads: list[tuple[KeyId, int]]
    undelivered: dict[KeyId, _KeptLine]
    versions: dict[KeyId, int]


def _undelivered_head(revision: Mapping[str, Any], shadow: str, label: LabelScope) -> _KeptLine:
    """A revision the history lacks (`pg_memory.heads_with_undelivered`), its times a stored
    row's text (`pg_memory.DATETIME_COLS`: ISO, naive UTC), judged under `label` as the
    authority's heads of `shadow` are (`_authority_heads`)."""
    version = int(revision["version"])
    judged = label_scope.without_requested(label)
    if not label_scope.admits({**revision, "namespace": shadow}, judged, table="loom.memory"):
        return _KeptLine(version, None)

    def at(field: str) -> datetime | None:
        text = revision[field]
        return None if text is None else datetime.fromisoformat(text)

    created_at = datetime.fromisoformat(revision["created_at"])
    status = str(revision["status"])
    return _KeptLine(
        version, Head(version, at("tombstoned_at"), at("expires_at"), created_at, status)
    )


async def _authority_kept(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters, label: LabelScope
) -> _AuthorityKept | None:
    """Each key of `ids` inside `scope` whose head in the shadow under the Postgres
    authority is another person's kept version: its label set is one of the shadow's kept
    sets the history's term leaves out (`label_scope.kept_unread`). None when the request
    reads no set of the shadow, and so none of its rows. One statement for each
    `pg_memory.KEPT_KEYS_MAX` of the keys reads the shadow's heads of those keys inside
    `scope` under those sets, sent whether any is kept, and reads the journal rows of the
    keys and the delivery of each whenever there is such a set, whatever the keys hold, so
    neither the statements nor what they read depend on a kept head. A kept set the loader
    did not reach (a shadow read short, a set stored since the request's copy was loaded)
    is not among them: such a head stays one the request may not read, and its key has no
    head there, which fails closed.

    The same statement reads each revision of those row keys whose memory row the history
    lacks, owed or parked (`pg_memory.heads_with_undelivered`). Beside each key is the
    least version its history must hold: the kept head's, or 0 where the kept head's own
    revision is among those, since every revision the history lacks is then listed. Of
    them, the newest the request does not leave out is `undelivered`: where it is above the
    history's head, it is the row key's head, as it is in a namespace that never held the
    kept version, so an undelivered delete drops the key and an undelivered write answers
    that the history is behind (`app.past_time.head_verdict`), and one the request may not
    read leaves the row key no head, as a head it may not read does there. One under a kept
    set the history's term leaves out is one that namespace lacks too, and changes nothing."""
    unread = label_scope.kept_unread(label, namespace, table="loom.memory_versions")
    if unread is None:
        return None
    shadow = naming.shadow_of(namespace)
    heads: list[tuple[KeyId, int]] = []
    undelivered: dict[KeyId, _KeptLine] = {}
    versions: dict[KeyId, int] = {}
    for head in await pg_memory.heads_with_undelivered(
        org, shadow, ids, sorted(unread), scope=scope
    ):
        version, revisions = int(head["version"]), head["undelivered"]
        owed = any(int(r["version"]) == version for r in revisions)
        heads.append((_key_id(head), 0 if owed else version))
        versions[_key_id(head)] = version
        lacking = [r for r in revisions if int(r["label_set_id"] or 0) not in unread]
        if lacking:
            newest = max(lacking, key=lambda r: int(r["version"]))
            undelivered[_key_id(head)] = _undelivered_head(newest, shadow, label)
    return _AuthorityKept(sorted(heads), undelivered, versions)


async def _shadow_versions(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters, label: LabelScope
) -> dict[KeyId, int]:
    """The version of each shadow head at `ids` inside `scope`, whatever its label, read
    by the names alone with no content (`pg_memory.head_versions_at_keys`), after the
    authority's heads: a kept head `_authority_kept` saw that this read finds at another
    version, or not at all, was written over between the reads. One statement, sent for
    every request that reads a set of the shadow, whatever the shadow holds."""
    shadow = naming.shadow_of(namespace)
    rows = await pg_memory.head_versions_at_keys(
        org, namespace, [i[3] for i in ids], scope=scope, label=label
    )
    return {_key_id(r): int(r["version"]) for r in rows if r["namespace"] == shadow}


async def _authority_heads(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters
) -> dict[KeyId, ByName[Head]]:
    """The Postgres authority's heads: each key's head under the namespace and each shadow
    the request reads, inside `scope`, under the whole condition, as `_HEADS_LEG_SQL` reads
    them, so another person's kept version stored as a key's head under the shadow is a head
    the request may not read, in whose place `_authority_bounds_and_heads` puts the one the
    history gives; with no version a publication request lets in, as the heads leg reads
    none. The read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    label = label_scope.without_requested(label)
    found = await pg_memory.key_heads_by_name(org, ids, label=label, scope=scope)
    out: dict[KeyId, ByName[Head]] = {}
    for (name, key), raw in found.items():
        row = _hydrate(raw)
        head = Head(int(row.version), row.tombstoned_at, row.expires_at, row.created_at, row.status)
        out.setdefault(key, {})[name] = head
    return out


async def _authority_bounds_and_heads(
    ch: _CHClient,
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    scope: ReadFilters,
    held: Holdings | None,
) -> tuple[dict[KeyId, ByName[KeyBounds]], dict[KeyId, ByName[Head]]]:
    """`bounds_and_heads` under the Postgres authority: the shadow's kept heads
    (`_authority_kept`) and the bounds statement first, then the authority's heads, as the
    bounds were read before the heads. A kept row key's head under the shadow is the head
    the history gives it (`_authority_heads_taken`), unless a newer revision of it that the
    history lacks (`_AuthorityKept.undelivered`) stands in its place, whether the request
    may read the history's head or not; a kept row key whose history holds no version the
    request does not leave out has the newest such revision as its head, or none. A kept
    row key whose history is behind its head with no delivery owing the versions between
    has no head, whatever revision it lacks: what the history lacks there is not known. A
    head the authority gives the shadow, one written over the kept version between the
    reads, stands. A kept head that the shadow's versions, read last (`_shadow_versions`),
    find at another version, or not at all, was written over between the reads by a version
    the request may not read, above a revision the history may lack: its row key takes no
    head from the history, as the ladder cuts such an identity
    (`upstream_reads.heads_beside`)."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    found = await _authority_kept(org, namespace, ids, scope, label)
    kept = None if found is None else found.heads
    bounds, taken = await _bounds(
        ch, org, namespace, ids, record_ns, scope, label=label, kept=kept, held=held
    )
    heads = await _authority_heads(org, namespace, ids, scope)
    if found is None:
        return bounds, heads
    seen = await _shadow_versions(org, namespace, ids, scope, label)
    shadow = naming.shadow_of(namespace)
    for key, least in found.heads:
        if seen.get(key) != found.versions[key]:
            continue
        line = taken.get(key)
        if line is None:
            if least:
                continue
            line = _KeptLine(0, None)
        newer = found.undelivered.get(key)
        head = newer.head if newer is not None and newer.version >= line.version else line.head
        if head is not None:
            heads.setdefault(key, {}).setdefault(shadow, head)
    return bounds, heads


async def bounds_and_heads(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    held: Holdings | None = None,
    ch: _CHClient | None = None,
) -> tuple[dict[KeyId, ByName[KeyBounds]], dict[KeyId, ByName[Head]], Registration | None]:
    """`KeyBounds` of each key under each name the history holds a version of it under, the
    head of each key under each name, a deleted one too, and the namespace's directory row
    (`ByName`); a key with no head row under a name has no head there, and a namespace that
    was never registered no row. One statement reads the three, each leg by its own key;
    with no key asked it is the directory leg alone. For a request that reads a set of the
    shadow, a row key whose stored head is another person's kept version takes its head from
    the history (`_heads_taken`) in the same statement. Under the Postgres authority the
    heads are the authority's, read apart under the whole condition (`_authority_heads`),
    and the directory is not read: no memory window applies there. For a request that reads
    a set of the shadow one more statement for each `pg_memory.KEPT_KEYS_MAX` of the keys
    reads the shadow's heads of those keys first (`_authority_kept`), with the revisions the
    history lacks; the bounds statement then takes the history's head of each kept one
    (`_authority_heads_taken`), which the newest revision of the row key the history lacks,
    owed or parked, replaces where it is newer. One more statement after the heads reads
    the shadow's head versions (`_shadow_versions`): a kept head found at another version
    there was written over between the reads, and its row key takes no head. The bounds
    leave out each version `held` says the authority lost (`held_and`, `journal_held`),
    so such a version is none the head check or the rule judges a key by."""
    ch = ch or _default_client()
    if pg.enabled():
        if not ids:
            return {}, {}, None
        read = await _authority_bounds_and_heads(ch, org, namespace, ids, record_ns, scope, held)
        return (*read, None)
    if not ids:
        rows = await ch.query_all(_DIRECTORY_LEG_SQL, {"org": org, "ns": namespace})
    else:
        params = {
            **_base(org, ids),
            "ns": namespace,
            "k": int(record_ns),
            "anonymized": ANONYMIZED_REASON,
        }
        label = await label_scope.scope(org, [namespace])
        taken = label_scope.reads_shadows(label, [namespace], table="loom.memory_versions")
        sql = await scope_filled(
            _BOUNDS_SQL
            + (_HEADS_TAKEN_LEG_SQL if taken else _HEADS_LEG_SQL)
            + "UNION ALL"
            + _DIRECTORY_LEG_SQL,
            scope,
            params,
            org=org,
            namespace=namespace,
            label=label,
        )
        rows = await query_all_sliced(ch, sql, params, "ids")
    bounds: dict[KeyId, ByName[KeyBounds]] = {}
    heads: dict[KeyId, ByName[Head]] = {}
    registration: Registration | None = None
    for r in rows:
        leg = int(r["head"])
        if leg == 2:
            registration = Registration(int(r["newest"]), r["first_write"])
        elif leg:
            heads.setdefault(_key_id(r), {})[str(r["namespace"])] = _head(r)
        else:
            bounds.setdefault(_key_id(r), {})[str(r["namespace"])] = _key_bounds(r)
    return bounds, heads, registration


@dataclass(frozen=True, slots=True)
class HeadFilters:
    """What a list about the record alone tests on each key's head at the record bound,
    as the list with no time field tests it on the head of now."""

    # The statuses the list serves (`domain.past_time.list_served_statuses`).
    served: tuple[str, ...]
    memory_type: str | None = None
    tag_filter: TagFilter | None = None
    source_trace: str | None = None
    pinned_only: bool = False
    conflicted_only: bool = False


@dataclass(frozen=True, slots=True)
class ScopeQuery:
    """The keys of a namespace a list at a record bound reduces."""

    org: str
    namespace: str
    # `*` on an axis drops it, as in the list with no time field.
    agent: str
    user_id: str
    session_id: str
    prefix: str | None = None
    # None for a list about a world time: a key whose head at the bound is not a delete,
    # with a version the request may read that may decide then (`scope_reduction`), is a
    # candidate, and the rule judges each over its versions.
    head: HeadFilters | None = None


# The rule's test of a version at the record bound (`domain.past_time._counts`): stamped
# at or below it, and a judged retirement only once its `invalid_at` second had come.
_COUNTED = (
    "version <= {k:UInt64} AND (invalid_at IS NULL"
    " OR toUInt64(toUnixTimestamp(assumeNotNull(invalid_at))) * 1000000000 <= {k:UInt64})"
)

# Whether a key is `high` in any version a reduction reads, and the term that keeps no
# such key: the one text of the list's reduction and of the search's one-name set.
_EVER_HIGH = "max(sensitivity = 'high') AS ever_high"
_NEVER_HIGH = "NOT ever_high"

# The keys after a position, in the mirror's sort order. Written out column by column:
# a tuple comparison does not narrow the primary-key range, and this form does.
_AFTER = """
          AND (agent > {c_agent:String} OR (agent = {c_agent:String}
           AND (user_id > {c_user:String} OR (user_id = {c_user:String}
            AND (session_id > {c_session:String} OR (session_id = {c_session:String}
             AND memory_key > {c_key:String}))))))"""


# The keys of a user whose erasure the read's fence holds, left out before they are
# reduced: the fence drops every key of such a user (`app.past_time.Fence.drops`), and a
# key it drops takes no place on a page. The ledger predicate is the fence's own. The
# match is on the id as the erasure names it; another spelling of it is the fence's to
# drop, after the reduction.
_UNFENCED = f"""
          AND user_id NOT IN (
              SELECT scope_value FROM loom.erasure_requests FINAL
              WHERE org = {{org:String}} AND scope_type = 'user_id' AND {UNFINISHED_SINCE})"""


# The keys up to a position, the position's own key among them: `_AFTER` turned round.
_UP_TO = """
          AND (agent < {e_agent:String} OR (agent = {e_agent:String}
           AND (user_id < {e_user:String} OR (user_id = {e_user:String}
            AND (session_id < {e_session:String} OR (session_id = {e_session:String}
             AND memory_key <= {e_key:String}))))))"""


def fenced_and(
    users: Sequence[str], params: dict[str, Any], *, label: LabelScope, namespace: str
) -> str:
    """The predicate that leaves out what the fence of a user erasure drops
    (`app.past_time.Fence.drops`): the versions of `users`, which the fence lowercases,
    through the term `sql.unfenced_user_sql`; and every key of the namespace that holds a
    version a consolidation wrote, which may hold any user's text, whatever version a
    reader may see. Its parameters are set in `params`, which name the org; the namespace
    is the caller's `/*key*/`, the names alone of its label condition
    (`label_scope.fill`), less the kept sets of `label`, the request's label scope of
    `namespace`, that the request does not read (`label_scope.unkept_and`): the read by
    key judges the versions it read, which leave out another person's kept versions, so a
    consolidated one of those drops no key here either. Empty for no user, which binds
    none of those parameters."""
    if not users:
        return ""
    params["fenced"] = list(users)
    unkept = label_scope.unkept_and(label, namespace, params, table="loom.memory_versions")
    return f"""
          AND {unfenced_user_sql("fenced")}
          AND ({_KEY_COLS}) NOT IN (
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE org = {{org:String}} AND /*key*/
                AND has(tags, 'consolidated'){unkept})"""


def extractor_fenced_and(fenced: bool, params: dict[str, Any]) -> str:
    """The predicate that leaves out what the fence of a speaker erasure drops
    (`app.past_time.Fence.drops`): the keys the decision extractor writes
    (`sql.unfenced_extractor_sql`). Its parameter is set in `params`. Empty when `fenced`
    is false."""
    if not fenced:
        return ""
    return f"""
          AND {unfenced_extractor_sql("agent", params)}"""


def _state(tested: Iterable[str]) -> str:
    """A row's state, as one number: rows that share a key and a version and differ in
    status, delete stamp, content hash or any of `tested`, the columns a list's head
    filters test, differ in it. A row's state then covers every column the statement
    judges a head by, at the cost of no column it does not read already. The delete
    stamp goes in as two values that are never NULL: the hash of a NULL argument is
    NULL, which compares as nothing."""
    columns = "".join(f", {column}" for column in tested)
    return (
        "cityHash64(toString(status), isNull(tombstoned_at),"
        f" ifNull(toUnixTimestamp(tombstoned_at), 0), content_sha256{columns})"
    )


def _head_of(column: str, order: str, among: str) -> str:
    """`column` of the key's newest counted version of the rows `among` keeps (an `AND`
    clause, or '' for every row). Where rows share that version, the one with the
    highest `order`, so every column is read from one row."""
    return f"argMaxIf({column}, (version, {order}), {_COUNTED}{among})"


# The clause that keeps the versions the label condition admits: `_reduced`, the list
# form of `heads_behind` and a search's set (`past_time_search.as_of_set`) take a key's
# head from them.
_READABLE = " AND /*label*/"


def _admitted(world: datetime | None, params: dict[str, Any], among: str) -> str:
    """Whether the label condition admits a version of the key under one name that may
    decide at the record bound, of the counted versions `among` keeps (an `AND` clause:
    '' for every version, `_READABLE` for those the request may read, as in a namespace
    without the others), about the world time `world` when one is given; its parameter
    is set in `params`. It is an aggregate over the versions of a key under one name,
    which `scope_reduction` reduces apart. It compares plain versions, so a group keeps a
    few numbers rather than a tuple; maxIf answers 0 where no row matched, and a version
    is never 0.

    About the record alone the version that decides is the head there then: the test is
    that the newest counted version the condition admits is that one. The condition is
    tested on each row read without `FINAL`: a version's row changes in place only by a
    redaction, which keeps its label columns, and where rows share the head version an
    admitted one counts, so a key the read may list is never left out.

    About a world time it is the head too where every row of the head version starts by
    the world time, to the second, so every counted version with a later start is below
    the head: the start tested is the one `domain.past_time.world_start` takes, or a
    later stand-in where that one falls back past it. A bounded correction does not
    change this: `memory.amend` writes the copy above it with a start no earlier than the
    span's end, where `decide` would lift it to, and writes both in one microsecond, so
    no record time holds the correction as the head. Otherwise any version that is not a
    delete and is not below the newest counted delete may decide, as `decide` serves only
    a version above the last delete: the test is that the condition admits one. A live
    row that shares the delete's version counts, as either may be read first. Before 1970
    no stored start is at or before the world time, so every name takes the live-version
    test; past the end of a DateTime column every stored start is, so every name takes
    the head test."""
    head = f"maxIf(version, {_COUNTED} AND /*label*/) = maxIf(version, {_COUNTED}{among})"
    if world is None:
        return head
    live = (
        f"maxIf(version, {_COUNTED} AND tombstoned_at IS NULL AND /*label*/)"
        f" >= greatest(maxIf(version, {_COUNTED} AND tombstoned_at IS NOT NULL{among}), 1)"
    )
    world_s = math.floor(as_aware_utc(world).timestamp())
    if not fits_datetime_column(world):
        return live if world_s < 0 else head
    params["w_s"] = world_s
    decides = (
        f"maxIf(version, {_COUNTED}{among} AND coalesce(valid_at, temporal_anchor, created_at)"
        f" > toDateTime({{w_s:UInt32}}, 'UTC')) < maxIf(version, {_COUNTED}{among})"
    )
    return f"if({decides}, {head}, {live})"


def first_write_by(record_ns: int) -> int:
    """The latest second a key's first write (`created_at`) may carry while the key held a
    version stamped at or below `record_ns`: a write lands at most the settle window
    after its stamp."""
    return int(record_ns) // 1_000_000_000 + int(settle_seconds()) + 1


def _reduction_params(
    query: ScopeQuery, record_ns: int, since_s: int, margin_s: int
) -> dict[str, Any]:
    """The parameters every reduction of a scope binds."""
    return {
        "org": query.org,
        "k": int(record_ns),
        "k_settle": first_write_by(record_ns),
        "since": int(since_s),
        "margin": int(margin_s),
    }


def _key_filters(query: ScopeQuery, scope: ReadFilters, params: dict[str, Any]) -> str:
    """The identity and prefix of `query` and the caller's read scope, as `AND` clauses
    on the key columns; their values are set in `params`."""
    where = ""
    for column, name, value in (
        ("agent", "agent", query.agent),
        ("user_id", "uid", query.user_id),
        ("session_id", "sid", query.session_id),
    ):
        if value != "*":
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    if query.prefix:
        where += " AND startsWith(memory_key, {prefix:String})"
        params["prefix"] = query.prefix
    return where + scope_and(scope, params)


@dataclass(frozen=True, slots=True)
class _Reduced:
    """How the naming statement reduces a key's versions under one name to its head there
    at the record bound (`_reduced`), with `/*label*/` where the label condition goes: the
    caller fills the statement it puts them in."""

    # The select list after the key columns: the head's columns, `head_differs` and
    # `counted_rows`.
    columns: str
    # The test that names a key under the name, over those columns, as it is in a
    # namespace without the versions the request may not read.
    named: str
    # The test that the condition admits the version that decides at the bound, judged
    # over every version the statement reads (`_admitted`); '' under a scope with nothing
    # to leave out.
    admitted: str


def _reduced(
    query: ScopeQuery, world: datetime | None, params: dict[str, Any], among: str
) -> _Reduced:
    """The aggregates `scope_reduction` names a key by under one name, with their
    parameters set in `params`: the key's newest counted version there is not a delete
    and passes `query.head`, or its rows differ (`head_differs`). Under a scope that
    reads label columns `among` is `_READABLE`, and the head and its rows are those of
    the versions the condition admits, so a hidden row that shares the head's version
    neither turns a head the reader reads down nor flags it as differing, and the key is
    named as in a namespace without that row; whether the condition admits the version
    that decides is judged over every version the statement reads, hidden ones too
    (`admitted`). A scope with nothing to leave out passes '' and tests nothing by
    label."""
    heads = {"head_version": "version", "head_deleted": "isNotNull(tombstoned_at)"}
    having = ["NOT head_deleted"]
    # The columns a head filter tests, beside the status and the delete stamp.
    tested: dict[str, str] = {}
    head = query.head
    if head is not None:
        heads["head_status"] = "toString(status)"
        having.append("head_status IN {served:Array(String)}")
        params["served"] = list(head.served)
        if head.conflicted_only:
            having.append("head_status = 'conflicted'")
        if head.memory_type is not None:
            tested["head_type"] = "toString(memory_type)"
            having.append("head_type = {mt:String}")
            params["mt"] = head.memory_type
        if head.source_trace is not None:
            # A moved row matches its trace as written, without the move marker.
            tested["head_trace"] = TRACE_BODY_SQL
            having.append("head_trace = {st:String}")
            params["st"] = head.source_trace
        if head.pinned_only:
            tested["head_pinned"] = "pinned"
            having.append("head_pinned = 1")
        if head.tag_filter is not None:
            tested["head_tags"] = "tags"
            having.append(tag_where(head.tag_filter, params, "head_tags"))
    state = _state(tested.values())
    columns = [f"{_head_of(c, state, among)} AS {name}" for name, c in (heads | tested).items()]
    columns += [
        f"{_head_of(state, state, among)} != {_head_of(state, f'bitNot({state})', among)}"
        " AS head_differs",
        f"countIf({_COUNTED}{among}) AS counted_rows",
    ]
    return _Reduced(
        columns=",\n               ".join(columns),
        named=f"counted_rows > 0 AND (head_differs OR ({' AND '.join(having)}))",
        admitted=_admitted(world, params, "") if among else "",
    )


def scope_reduction(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    limit: int,
    since_s: int,
    margin_s: int,
    world: datetime | None,
) -> tuple[str, dict[str, Any]]:
    """The statement that reduces a namespace's versions to the keys held at
    `record_ns`, in key order after `after`, with each key's head version then, and its
    parameters. It is the rule about the record alone (`domain.past_time.decide` with no
    world time) written in SQL: a key is returned when its newest counted version is not
    a delete and passes `query.head`. One aggregation over the namespace's range of the
    mirror after the position, which no setting stops early; `created_at` prunes the
    monthly partitions written after the bound, since a key's first write is never
    later than the settle window after its first stamp. The keys of a user under an
    erasure unfinished since `since_s`, less `margin_s`, are left out (`_UNFENCED`).

    Under a head tag filter that names a people tag a key under a name where one of its
    versions is `high` is left out whatever its head passes, so a page reads, judges and
    counts no key by such a name; the list then judges each key it reads across the names
    the request may read (`decision_filters.keeps_high`). That statement reads the
    partitions written after the bound too: a key deleted and written again holds its
    later versions there, and one of them may be `high`.

    The mirror is read without `FINAL`, which costs the statement an eighth to a half
    more time by the scope's size. Two rows may share a key and a version with different
    state, so a key whose head version holds rows that differ in a column the statement
    judges a head by (`head_differs`, over `_state` of the columns `query.head` tests)
    is returned whatever its head passes: the caller judges it over the versions it
    reads with `FINAL`.

    Each name a key is held under, the target and each readable shadow, is reduced apart,
    as a read by key judges each (`app.past_time.judge_names`), and the key is returned
    when its head under some name passes: a delete under one name, such as the one a
    rewrite that moved the key to the other name leaves, does not hide the version the
    other name serves. The guards then pick across the names as a read by key does.
    `head_version` is the newest of the heads that pass.

    A name passes only when `label` admits a version of the key under it that may decide
    at the bound (`_admitted`), so a key whose deciding version is hidden under each name
    takes no place among the keys a page names and checks in the common shapes, and
    another writer's rows of a set the request reads on its own rows alone name nothing.
    About the record alone the version that decides is the name's head then. About the
    world time `world` it is too, unless a row of the head version starts after the world
    time, and then any live version not below that name's last delete may decide. A scope
    with nothing to leave out admits every row the statement reads, so it renders the
    statement the plain filter had, whose whole condition is the names alone. The caller
    still judges each key it names over its versions, read by the names alone with their
    label columns.

    Under a scope that reads label columns the statement reads the names alone less the
    kept sets the request does not read (`label_scope.unkept_and`), as a read by key
    reads a key's versions: another person's kept version decides nothing at the bound
    and labels no key `high`, so where a version the reader may read decides below such
    a version, the key is named as in a namespace without it.

    The statement leaves out two kinds of key the read lists. The retention window drops
    a version whose first write it has passed before the rule runs (`app.past_time.judge`),
    and a restore writes a snapshot's older first write at a new version. Where such a
    restored version is hidden and is the head at the bound, and the window has passed
    its first write but not that of a readable version below it, the read serves the
    version below while the statement judges the restored head and leaves the key out.
    Under the Postgres authority the statement reads the versions the authority lost
    (`held_and`), since its journal is read for the keys the statement names: where such
    a version is a key's head at the bound and is a delete or fails `query.head`, the
    key is left out, though the read would list the version below it.

    The head under each name, its rows and `head_differs` are those of the versions
    `label` admits (`_reduced`), so a hidden row that shares the head's version changes
    neither which keys the statement names nor whether their heads differ. A key it
    leaves out because under a name the version that decides is hidden, where no other
    name passes, which a namespace without the hidden versions names, and where the head
    check answers before the label check for the head a read by key serves today, under
    any name, counts in the page's gaps through `heads_behind`."""
    params = _reduction_params(query, record_ns, since_s, margin_s)
    params["page"] = int(limit)
    where = _key_filters(query, scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    unkept = label_scope.unkept_and(label, query.namespace, params, table="loom.memory_versions")
    where += unkept + _UNFENCED
    heads = _reduced(query, world, params, _READABLE if label.reads_labels else "")
    selected = f",\n               {heads.admitted} AS admitted" if heads.admitted else ""
    kept = " AND admitted" if heads.admitted else ""
    names = "/*key*/" if heads.admitted else "/*label*/"
    ever_high, never_high, written_by = "", "", _BEGUN_BY_UNTIL
    head = query.head
    if head is not None and not keeps_high(head.tag_filter):
        # Outside the head test, which a key whose head rows differ passes untested, and
        # over every version of the key under the name the statement reads, those of a
        # life begun after the bound too.
        ever_high = f",\n               {_EVER_HIGH}"
        never_high = f" AND {_NEVER_HIGH}"
        written_by = ""
        del params["k_settle"]
    sql = f"""
        SELECT {_KEY_COLS}, max(head_version) AS head_version,
               max(head_differs) AS head_differs
        FROM (
        SELECT namespace, {_KEY_COLS},
               {heads.columns}{selected}{ever_high}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND {names}{where}{written_by}
        GROUP BY namespace, {_KEY_COLS}
        HAVING {heads.named}{kept}{never_high}
        )
        GROUP BY {_KEY_COLS}
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        """
    return label_scope.fill(sql, label, params, table="loom.memory_versions"), params


@dataclass(frozen=True, slots=True)
class ReducedKey:
    """One key the reduction returned."""

    key: KeyId
    # The newest of the key's counted versions at the bound, under each name, that pass.
    head_version: int
    # Rows of a name's head version differ in state: the reduction did not test that
    # head.
    head_differs: bool


async def keys_at(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    after: KeyId | None,
    limit: int,
    since_s: int,
    margin_s: int,
    world: datetime | None,
    ch: _CHClient | None = None,
) -> list[ReducedKey]:
    """The first `limit` keys `scope_reduction` returns after `after`, about the world
    time `world` when one is given. The statement reads every version of the scope's
    range by the names alone and judges it by its label columns after, so the request
    holds its store figures back by its scope (`request_work.scope_and_withhold`), as a
    page whose keys are then read does: a page that names no key reads nothing else."""
    ch = ch or _default_client()
    sql, params = scope_reduction(
        query,
        record_ns,
        scope=scope,
        label=await request_work.scope_and_withhold(query.org, [query.namespace]),
        after=after,
        limit=limit,
        since_s=since_s,
        margin_s=margin_s,
        world=world,
    )
    return [
        ReducedKey(_key_id(r), int(r["head_version"]), bool(r["head_differs"]))
        for r in await ch.query_all(sql, params)
    ]


# The most heads one read of `heads_behind` returns; the list's form adds the rest of its
# last key's heads (`_whole_keys`). The heads the history lacks and the heads of the keys
# a list reads for a hidden version share it; a scope that holds more counts only the
# keys among them, less those its caller judged.
# not a setting: bounds what one request holds of the heads the history lacks
HEADS_BEHIND_MAX = 1000

# A head's life began by the settle window after the record bound: the reduction leaves
# out the partitions written later (`first_write_by`).
_SETTLED = "created_at <= toDateTime({k_settle:UInt32}, 'UTC')"


def _window_due_sql(first_write: str, expires_at: str, days: str) -> str:
    """The head check's test of a head the retention window of `days` removes
    (`app.past_time.window_due`), over a head's columns `first_write` and `expires_at`:
    its life's first write plus the window has passed, or its own expiry has. Both columns
    hold whole seconds, so against the second `now_s` it answers as that test does at any
    instant of that second."""
    return (
        f"toUInt64(toUnixTimestamp({first_write})) + {days} * 86400 <= {{now_s:UInt64}}"
        f" OR ifNull(toUnixTimestamp({expires_at}) <= {{now_s:UInt64}}, 0)"
    )


# The test over a head of `heads_behind`, its window bound as `w_days`.
_WINDOW_DUE = _window_due_sql("first_write", "head_expires_at", "{w_days:UInt64}")


def _registered_window_sql(params: dict[str, Any], namespace: str, fallback: int) -> str:
    """The days of the retention window in force on `namespace`, as one scalar expression
    (`app.past_time._window`): the days its directory row sets (`_REGISTERED_DAYS`), else
    `fallback`, the deployment's; 0 for no window. Its parameters are set in `params`,
    which name the org."""
    params["w_ns"] = namespace
    params["w_fallback"] = int(fallback)
    return f"""coalesce(nullIf((
                SELECT {_REGISTERED_DAYS}
                FROM loom.namespaces FINAL
                WHERE org = {{org:String}} AND namespace = {{w_ns:String}}
                LIMIT 1), 0), {{w_fallback:UInt64}})"""


@dataclass(frozen=True, slots=True)
class Listed:
    """What a list asks `heads_behind` beside its scope: the world time it names its keys
    about, the retention window in force with the instant the head check judges it at
    (`app.past_time.window_due`), and what the rule the list judges the keys it names by
    serves (`app.past_time.read_scope`), which the statement ranks the names of a key it
    reads for a hidden deciding version by (`_decides`)."""

    world: datetime | None
    # The window's days; None when no window is in force.
    window_days: int | None
    now: datetime
    # The statuses the list serves about either time (`domain.past_time.list_served_statuses`).
    served: tuple[str, ...]
    # The list serves a version only by a start its writer stated (`stated_dates_only`).
    stated_dates_only: bool


async def heads_behind(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    after: KeyId | None,
    up_to: KeyId | None,
    since_s: int,
    margin_s: int,
    keeps: Callable[[Mapping[str, Any]], bool] | None = None,
    listed: Listed | None = None,
    ch: _CHClient | None = None,
) -> dict[KeyId, Head | HiddenKey]:
    """The heads of `query`'s scope whose key the history holds no row of under the
    head's name that the request may read, in key order after `after` and up to `up_to`,
    at most `HEADS_BEHIND_MAX` of them: what a write cut off between the head and its
    history row leaves. Each name is judged apart (`ByName`), so another name's history
    of the key does not stand for the head's, and a row the request may not read there,
    such as another writer's own row, does not either. `scope_reduction` names keys from
    the history alone, so it names none of these but a key the history holds a row of
    under the other name; the caller leaves out the keys it judged. A deleted head is
    left out, and so is a head first written later than the settle window after the
    bound, as the reduction leaves its partition out. With `keeps`, only the heads whose
    row it keeps, by the row's namespace, label set and writer. With `listed` (a list)
    under a scope that reads label columns, also the keys the reduction leaves out for a
    hidden version, each as a `HiddenKey` (`_with_hidden_keys`). For a request that reads
    a set of the shadow, that form's heads take the head of a row key whose stored head is
    another person's kept version from its history (`_heads_taken`), as a read by key does
    under either authority (`bounds_and_heads`).

    The keys of a user under an unfinished erasure are left out (`_UNFENCED`). One
    statement, over the scope's range of the heads and of the history. The heads are
    ClickHouse's under either authority: the question is which key of its head table its
    history lacks. The statement reads every version of the range by the names alone and
    judges it after, so the request holds its store figures back by its scope
    (`request_work.scope_and_withhold`).

    The key columns are the sort key's, so ClickHouse would build the set of the
    history's keys as a key condition, which `NOT IN` cannot narrow a read by: on a
    scope of 150,000 keys that costs thirty times the statement's time and seventeen
    times its memory. The plain form's setting (`use_index_for_in_with_subqueries = 0`)
    leaves each of its sets a plain hash set; the list form's sets are judged in
    `_with_hidden_keys`. A head the request may not read is left out. The history's rows
    are those the request may read, so another person's kept version is no row of it: a
    head whose key the history holds only such a version of under the head's name is
    named here."""
    ch = ch or _default_client()
    params = _reduction_params(query, record_ns, since_s, margin_s)
    where = _key_filters(query, scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    if up_to is not None:
        where += _UP_TO
        params |= dict(zip(("e_agent", "e_user", "e_session", "e_key"), up_to, strict=True))
    # The test that the history holds no row of the key under the head's name that the
    # request may read.
    unread = f"""(namespace, {_KEY_COLS}) NOT IN (
                  SELECT namespace, {_KEY_COLS}
                  FROM loom.memory_versions
                  WHERE org = {{org:String}} AND /*label*/{where})"""
    label = label_scope.without_requested(
        await request_work.scope_and_withhold(query.org, [query.namespace])
    )
    # The heads of the range the request may read, under the whole condition
    # (`/*label*/`): the live ones alone, but for the list's form under a scope that
    # reads label columns, which reads every one.
    alive = "" if listed is not None and label.reads_labels else "tombstoned_at IS NULL AND "
    head_select = f"""
            SELECT {_KEY_COLS}, version AS newest, created_at AS first_write,
                   tombstoned_at AS head_tombstoned_at, expires_at AS head_expires_at,
                   ('', toString(status)) AS newest_state, namespace, label_set_id, actor"""
    heads = f"""{head_select}
            FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND /*key*/
            WHERE {alive}/*label*/{where}{_UNFENCED}"""
    if listed is None or not label.reads_labels:
        params["page"] = HEADS_BEHIND_MAX
        sql = f"""{heads}
              AND {_SETTLED}
              AND {unread}
            ORDER BY {_KEY_COLS}
            LIMIT {{page:UInt32}}
            SETTINGS use_index_for_in_with_subqueries = 0
            """
        sql = label_scope.fill(sql, label, params, table="loom.memory")
        rows = await ch.query_all(sql, params)
        return {_key_id(r): _head(r) for r in rows if keeps is None or keeps(r)}
    unkept = label_scope.unkept_and(label, query.namespace, params, table="loom.memory_versions")
    if unkept:
        # A row key whose stored head is another person's kept version takes its head from
        # its history, as a read by key takes it (`bounds_and_heads`).
        keyed = f"org = {{org:String}} AND /*key*/{where}"
        taken = _heads_taken(
            keyed + _UNFENCED, keyed, unkept, (*_HEAD_COLS, "label_set_id", "actor")
        )
        heads = f"""{head_select}
            FROM ({taken}
            )"""
    sql = _with_hidden_keys(
        query, listed, params, where=where, heads=heads, unread=unread, unkept=unkept
    )
    sql = label_scope.fill(sql, label, params, table="loom.memory")
    # The key set reads the rows the label condition refuses (`NOT /*label*/`): a
    # condition cache entry made before a label set was removed could skip a granule
    # whose rows are hidden since, and the page would count no gap for its keys.
    rows = await ch.query_all(sql, params, settings=decision_settings())
    return _behind(r for r in _whole_keys(rows) if keeps is None or keeps(r))


def _with_hidden_keys(
    query: ScopeQuery,
    listed: Listed,
    params: dict[str, Any],
    *,
    where: str,
    heads: str,
    unread: str,
    unkept: str,
) -> str:
    """`heads_behind`'s statement for a list under a scope that reads label columns, over
    its key filters `where`, its heads statement `heads` and its test `unread` that the
    history holds no readable row of a head; its parameters are set in `params`. Beside
    the heads the history holds no readable row of, it returns the keys `scope_reduction`
    leaves out because no name passes it where, under a name, the version that decides
    at the bound is hidden and the versions the request may read there alone pass, so a
    namespace without the others names the key (`_reduced`, `_admitted`). Of each it
    returns every head the request may read under each name, a deleted one too, whenever
    it was first written, with the bounds the head check reads under each name, as a read
    by key and that namespace judge the key (`app.past_time.judge_names`), and whether
    the key is `high` in a version under a name whose head the request may read, another
    person's kept version left out, as a read by key takes it (`bounds_and_heads`,
    `app.past_time.key_wide`), and under each name what the page ranks that name by
    (`app.past_time._picked_name`): the newest version at or below the bound the request
    may read there, and whether the version that decides there is one the condition
    admits that the list's rule finds, one the condition does not admit, or neither
    (`_decides`). `_behind` makes them a `HiddenKey`. Only a key one of whose heads the
    head check answers for before the label check is returned: one not deleted above
    every history row the request may read under its name (`pending`), or one the
    retention window removes (`_WINDOW_DUE`), deleted or not. Its heads carry
    `Head.consolidated`. Under a head tag filter that names a people tag a key `high` in
    any version under a name passes under no name, as in the naming statement.

    Its grouping reads the versions the naming statement reads: the names alone, less
    another person's kept versions (`unkept`, the term of `label_scope.unkept_and`).

    It groups by name and key only the keys of the range that hold a hidden version
    counted at the bound, which `created_at` finds in the partitions written by the
    settle window after it, as the naming statement does: only such a key can have its
    deciding version hidden. It reads the history's range three times, the third time
    only those partitions, and the heads twice: the heads of the grouped keys, which it
    judges by key in the join's right side, and every head of the range, of which the
    heads the history holds no readable row of reach only the limit. Where `heads` takes a
    head from the history (`_heads_taken`), each read of the heads also reads the history
    of the range's shadow row keys whose stored head is another person's kept version,
    and `loom.memory` once more for the subquery that names them. It holds the set of
    the history's keys, one row a grouped name and key and one a grouped key, the heads
    of the grouped keys, and the first heads it returns in key order, which a partial
    sort keeps. The history's keys are tested only in `plain`, after the read, so they
    are no set the primary index could take. The sets that filter a read, the hidden keys
    and the users under an unfinished erasure (`_UNFENCED`), go to the primary index up
    to `sql.INDEX_SET_CAP` keys: a range with few hidden keys reads only their granules
    in the grouping, and a larger set filters the read unpruned. It asks for one head past
    the cap and keeps that one only beside its own key's other head (`_whole_keys`): a key
    has at most two heads, under the namespace and under its derived shadow, so no key
    comes with part of its heads. A `WITH TIES` limit would give the same rows, but
    ClickHouse sorts every row in full under one. It runs with the query condition cache
    off (`ch.decision_settings`)."""
    # One head past the cap, which `_whole_keys` keeps only beside its key's other head.
    params["page"] = HEADS_BEHIND_MAX + 1
    reduced = _reduced(query, listed.world, params, _READABLE)
    # About a world time, whether the readable versions under a name alone admit one
    # that may decide, as a namespace without the others judges it; about the record
    # alone the head they decide by is the newest of them, so it always holds.
    unhidden = tested = ""
    if listed.world is not None:
        unhidden = f", {_admitted(listed.world, params, _READABLE)} AS unhidden"
        tested = " AND unhidden"
    # Under a head tag filter that names a people tag no namespace names a key under a
    # name with a `high` version, hidden or not, but for another person's kept version
    # (`ever_high`), which is also the key's `high` under that name.
    never_high = ""
    if query.head is not None and not keeps_high(query.head.tag_filter):
        never_high = f" AND {_NEVER_HIGH}"
    # A head the head check answers for before the label check, under its name's
    # readable newest version (`held`, 0 for none).
    answers = "head_tombstoned_at IS NULL AND newest > held"
    if listed.window_days is not None:
        params["w_days"] = int(listed.window_days)
        params["now_s"] = math.floor(as_aware_utc(listed.now).timestamp())
        answers = f"({answers}) OR {_WINDOW_DUE}"
    # What the list's rule ranks each name's answer by (`app.past_time._picked`): the
    # newest version at or below the bound the request may read there (`at_bound`, 0 for
    # none), and what decides there and its version (`_decides`).
    decides = _decides(listed, params)
    # The keys no name passes where a name's readable versions alone pass, of those
    # holding a hidden counted version, with each name's readable newest version and
    # newest delete, and `Head.consolidated`: those one of whose heads answers, judged
    # over the heads of those keys alone, so the heads the history holds no readable row
    # of reach only the limit, which keeps the first of them in key order. The settle
    # window bounds only the heads the history holds no readable row of: a key named for
    # its life at the bound counts whenever its head today was first written.
    return f"""
        SELECT {_KEY_COLS}, newest, first_write, head_tombstoned_at, head_expires_at,
               newest_state, namespace, label_set_id, actor, plain, hidden, held,
               held_delete, consolidated, high, at_bound, decides, decided
        FROM (
            SELECT *, held_by[namespace] AS held, deleted_by[namespace] AS held_delete,
                   at_bound_by[namespace] AS at_bound, decides_by[namespace] AS decides,
                   decided_by[namespace] AS decided,
                   head_tombstoned_at IS NULL
                     AND first_write <= toDateTime({{k_settle:UInt32}}, 'UTC')
                     AND {unread} AS plain
            FROM ({heads})
            LEFT ANY JOIN (
                SELECT {_KEY_COLS}, 1 AS hidden, any(held_by) AS held_by,
                       max(high_by[namespace]) AS high,
                       any(deleted_by) AS deleted_by, any(consolidated) AS consolidated,
                       any(at_bound_by) AS at_bound_by, any(decides_by) AS decides_by,
                       any(decided_by) AS decided_by
                FROM (
                    SELECT *, held_by[namespace] AS held
                    FROM ({heads})
                    INNER JOIN (
                        SELECT {_KEY_COLS},
                               mapFromArrays(groupArray(namespace), groupArray(held))
                                   AS held_by,
                               mapFromArrays(groupArray(namespace), groupArray(held_delete))
                                   AS deleted_by,
                               mapFromArrays(groupArray(namespace), groupArray(ever_high))
                                   AS high_by,
                               mapFromArrays(groupArray(namespace), groupArray(at_bound_here))
                                   AS at_bound_by,
                               mapFromArrays(groupArray(namespace), groupArray(decides_here))
                                   AS decides_by,
                               mapFromArrays(groupArray(namespace), groupArray(decided_here))
                                   AS decided_by,
                               max(consolidated_here) AS consolidated
                        FROM (
                            SELECT namespace, {_KEY_COLS},
                                   {reduced.columns},
                                   {reduced.named} AS named,
                                   {reduced.admitted} AS admitted{unhidden}, {_EVER_HIGH},
                                   maxIf(version, /*label*/) AS held,
                                   maxIf(version, tombstoned_at IS NOT NULL AND /*label*/)
                                       AS held_delete,
                                   maxIf(has(tags, 'consolidated'), version <= {{k:UInt64}})
                                       AS consolidated_here,
                                   maxIf(version, version <= {{k:UInt64}} AND /*label*/)
                                       AS at_bound_here,
                                   {decides}
                            FROM loom.memory_versions
                            WHERE org = {{org:String}} AND /*key*/{where}{unkept}
                              AND ({_KEY_COLS}) IN (
                                  SELECT {_KEY_COLS}
                                  FROM loom.memory_versions
                                  WHERE org = {{org:String}} AND /*key*/{where}{unkept}
                                    AND {_SETTLED} AND {_COUNTED} AND NOT /*label*/)
                            GROUP BY namespace, {_KEY_COLS})
                        GROUP BY {_KEY_COLS}
                        HAVING max(named{tested}{never_high})
                           AND NOT max(named AND admitted{never_high})
                    ) USING ({_KEY_COLS}))
                GROUP BY {_KEY_COLS}
                HAVING max({answers})
            ) USING ({_KEY_COLS}))
        WHERE plain OR hidden
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        {INDEX_SET_CAP}, join_use_nulls = 0
        """


def _decides(listed: Listed, params: dict[str, Any]) -> str:
    """The select-list columns that say what decides a key at the record bound under one
    name, of the versions a read by key reads there, which the statement reads, as the
    list's rule judges it where the list names the key (`app.past_time.judge` under the
    rule `Listed` carries): `decides_here` is 2 for a version the label condition admits
    that the rule finds, 1 for one the condition does not admit, for which the rule
    drops the name, and 0 otherwise: no version that decides, or one the condition
    admits that the rule answers without finding, of a status the list does not serve,
    with `stated_dates_only` one with no stated start that is not redacted, which it
    withholds, or about the world time of `listed` one that ended by then.
    `decided_here` is the version that decides where the condition admits it, which the
    rule ranks the name by when it finds none, and 0 otherwise. Its parameters are set
    in `params`, the window's by the caller. They are aggregates over the versions of a
    key under one name.

    The rule drops a version whose first write the window has passed before it decides
    (`app.past_time.aged_out`), so no test counts one. About the record alone the version
    that decides is the newest counted one, where it is not a delete. About a world time
    it is the newest counted version that is not a delete and may hold then
    (`_holds_by`), where it is above the newest counted delete, as `decide` walks the
    versions above the last delete; none decides where none is. The condition admits it
    where the newest such version it admits is that one, as `_admitted` compares plain
    versions; the rule's other tests are of that version alone, which `decider_unserved`
    keeps as one number."""
    counted = _COUNTED
    if listed.window_days is not None:
        counted += (
            " AND toUInt64(toUnixTimestamp(created_at)) + {w_days:UInt64} * 86400 > {now_s:UInt64}"
        )
    params["rule_served"] = list(listed.served)
    unserved = ["toString(status) NOT IN {rule_served:Array(String)}"]
    decides = f"{counted} AND tombstoned_at IS NULL"
    if listed.world is not None:
        holds, ended = _holds_by(listed.world, params)
        decides += f" AND {holds}"
        unserved.append(ended)
    if listed.stated_dates_only:
        # A redacted version answers as redacted before the rule withholds it.
        unserved.append("valid_at IS NULL AND redacted_at IS NULL")
    tests = " OR ".join(f"({test})" for test in unserved)
    deletes = f"{counted} AND tombstoned_at IS NOT NULL"
    return ",\n".join(
        (
            f"maxIf(version, {decides}) AS decider_version",
            f"decider_version > maxIf(version, {deletes}) AS decider_live",
            f"maxIf(version, {decides} AND /*label*/) = decider_version AS decider_read",
            f"argMaxIf(toUInt8({tests}), version, {decides}) AS decider_unserved",
            "multiIf(NOT decider_live, 0, NOT decider_read, 1, decider_unserved, 0, 2)"
            " AS decides_here",
            "if(decider_live AND decider_read, decider_version, 0) AS decided_here",
        )
    )


def _holds_by(world: datetime, params: dict[str, Any]) -> tuple[str, str]:
    """The tests of a version about the world time `world`, as `decide` judges one above
    the last delete: whether it may hold then, its start at or before `world`, to the
    second, or no start, as `domain.past_time.world_start` takes it; and whether it
    ended by then. Their parameter is set in `params`. No stored start or end is at or
    before a world time before 1970, and every one is at or before a world time past the
    end of a DateTime column. A bounded correction is read as any version: `decide`
    passes over one whose span ended by `world`, where these tests take it as one that
    ended."""
    world_s = math.floor(as_aware_utc(world).timestamp())
    if fits_datetime_column(world):
        params["w_s"] = world_s
        by = "{col} <= toDateTime({{w_s:UInt32}}, 'UTC')"
        ended = "ifNull(toUnixTimestamp(valid_to) <= {w_s:UInt32}, 0)"
    else:
        by = "0" if world_s < 0 else "1"
        ended = "0" if world_s < 0 else "valid_to IS NOT NULL"
    holds = (
        f"ifNull(multiIf(valid_at IS NOT NULL, {by.format(col='valid_at')},"
        " temporal_anchor IS NOT NULL AND (valid_to IS NULL OR temporal_anchor < valid_to),"
        f" {by.format(col='temporal_anchor')},"
        f" valid_to IS NULL OR created_at < valid_to, {by.format(col='created_at')}, 1), 0)"
    )
    return holds, ended


def _whole_keys(rows: list[Any]) -> list[Any]:
    """The rows of `heads_behind`'s list form, which asks for one head past
    `HEADS_BEHIND_MAX`, less that one unless it shares the key of the head before it: a
    key has at most two heads, under the namespace and under its derived shadow, so the
    cap takes every head of its last key and no more."""
    if len(rows) > HEADS_BEHIND_MAX and _key_id(rows[-1]) != _key_id(rows[-2]):
        return rows[:-1]
    return rows


def _behind(rows: Iterable[Any]) -> dict[KeyId, Head | HiddenKey]:
    """The rows of `heads_behind`'s list form by key, in their order: a head the history
    holds no readable row of under its name, or the key's `HiddenKey` where the
    statement read the key for a hidden deciding version."""
    order: dict[KeyId, None] = {}
    plain: dict[KeyId, Head] = {}
    heads: dict[KeyId, ByName[Head]] = {}
    bounds: dict[KeyId, ByName[KeyBounds]] = {}
    at_bound: dict[KeyId, ByName[int]] = {}
    decided: dict[KeyId, ByName[int]] = {}
    # By key, the names where a version the request may read decides at the bound and the
    # list's rule finds it, and those where one it may not read decides.
    decides: dict[KeyId, tuple[set[str], set[str]]] = {}
    for r in rows:
        key, name, head = _key_id(r), str(r["namespace"]), _head(r)
        order[key] = None
        if r["plain"]:
            plain[key] = replace(head, consolidated=False)
        if not r["hidden"]:
            continue
        heads.setdefault(key, {})[name] = head
        at_bound.setdefault(key, {})[name] = int(r["at_bound"])
        decided.setdefault(key, {})[name] = int(r["decided"])
        readable, hidden = decides.setdefault(key, (set(), set()))
        if int(r["decides"]) == 2:
            readable.add(name)
        elif int(r["decides"]) == 1:
            hidden.add(name)
        if int(r["held"]):
            bounds.setdefault(key, {})[name] = KeyBounds(
                newest=int(r["held"]),
                last_delete=int(r["held_delete"]) or None,
                next_above=None,
                anonymized_through=None,
                high=bool(r["high"]),
                first_write=UNIX_EPOCH,
                newest_sha256="",
                newest_status="",
            )
    return {
        key: (
            HiddenKey(
                heads=heads[key],
                bounds=bounds.get(key, {}),
                at_bound=at_bound[key],
                readable_decides=frozenset(decides[key][0]),
                hidden_decides=frozenset(decides[key][1]),
                decided=decided[key],
            )
            if key in heads
            else plain[key]
        )
        for key in order
    }


async def ledger_and_sizes(
    org: str,
    namespace: str,
    since_s: int,
    margin_s: int,
    probes: Sequence[refusal_store.ReadProbe],
    *,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str]], list[list[int]]]:
    """The erasures unfinished since `since_s` that may reach `namespace`, as
    `(scope_type, scope_value)`, and the sizes the refusal scope of each of `probes`
    holds (`refusal_store.refused_sized` takes them), in one statement for any number
    of probes: the ledger leg is the erasure fence's own predicate, and one leg reads
    the refusal scopes of the probes' users, each probe then taking the rows of its
    own scope. User ids past one parameter's size ride a further statement. A decision
    statement, read with sequential consistency, as the fence is when read apart; a leg
    that fails fails the statement."""
    ch = ch or _default_client()
    ledger = unfinished_reaching_params(org, namespace, None, since_s, margin_s)
    erasures: set[tuple[str, str]] = set()
    held: list[tuple[str, str, str, int]] = []
    # With no probe the one statement is the ledger alone.
    for uids in list(chunks(sorted({probe.key[2] for probe in probes}))) or [[]]:
        sql, params = _LEDGER_LEG_SQL, ledger
        if uids:
            leg, binds = refusal_store.read_sizes_leg(probes, uids)
            if (binds["org"], binds["names"]) != (org, naming.key_names(namespace)):
                raise ValueError("a read's refusal probes are of the namespace it reads")
            sql, params = f"{sql} UNION ALL {leg}", ledger | binds
        # What a refusal leg reads depends on the refusals of both names of a key, the
        # derived shadow's among them, as the rest of the probe's does, so a statement
        # with one runs uncounted.
        with sequential_reads(), decision_reads(), uncounted_in_request(bool(uids)):
            rows = await ch.query_all(sql, params)
        for r in rows:
            scope, kind = (str(r["scope_type"]), str(r["scope_value"])), str(r["kind"])
            if kind:
                held.append((*scope, kind, int(r["units"])))
            else:
                erasures.add(scope)
    return sorted(erasures), refusal_store.sizes_of(probes, held)


async def holders_at(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    record_ns: int,
    *,
    user_id: str | None,
    session_id: str | None = None,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, KeyId]:
    """For each key, the identity in the namespace whose version at or below `record_ns`
    a read by key serves: the lookup a read by key widens to when the exact identity holds
    none. Each identity counts its newest version by the bound: one served then (undeleted,
    `active` or `conflicted`, and not past its `expires_at`) answers first, then one not
    deleted, then a deleted one, the newest first within each, as a read with no time
    field drops deleted and expired rows before it ranks (`reads.WILDCARD_KEY_ORDER`).
    `user_id` and `session_id` keep it to one user's and one session's rows; None reads
    every one in scope. An identity whose version at the bound the request may not read
    holds nothing to it: the label condition is tested on that version's label columns,
    so another identity answers in its place, and the read holds the request's store
    figures back by its scope (`request_work.withhold_store_parts_under`). Another person's
    kept version is no version of its identity (`label_scope.unkept_and`): it is left out
    before the versions are grouped, so the version the request reads under that identity
    in the shadow, its own kept version or a labelled shared one, is the one judged."""
    if not memory_keys:
        return {}
    ch = ch or _default_client()
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    params: dict[str, Any] = {"org": org, "keys": list(memory_keys), "k": int(record_ns)}
    identity_clause = ""
    if user_id is not None:
        identity_clause = " AND user_id = {uid:String}"
        params["uid"] = user_id
    if session_id is not None:
        identity_clause += " AND session_id = {sid:String}"
        params["sid"] = session_id
    # The select list names the newest version's label set `label_set_id`.
    unkept = label_scope.unkept_and(
        label, namespace, params, of="memory_versions.", table="loom.memory_versions"
    )
    sql = f"""
        SELECT memory_key, argMax(identity, (served, kept, newest)) AS holder
        FROM (
            SELECT memory_key, (agent, user_id, session_id) AS identity,
                   max(version) AS newest,
                   argMax({SERVED_ROWS} AND (expires_at IS NULL
                          OR toUInt64(toUnixTimestamp(expires_at)) * 1000000000 > {{k:UInt64}}),
                          version) AS served,
                   argMax(tombstoned_at IS NULL, version) AS kept/*newest_label*//*newest_writer*/
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/
              AND memory_key IN {{keys:Array(String)}}{identity_clause}{scope_and(scope, params)}
              AND version <= {{k:UInt64}}{unkept}
            GROUP BY namespace, memory_key, agent, user_id, session_id
            HAVING /*label*/
        )
        GROUP BY memory_key
        """
    sql = label_scope.fill(sql, label, params, table="loom.memory_versions")
    rows = await query_all_sliced(ch, sql, params, "keys")
    out: dict[str, KeyId] = {}
    for r in rows:
        agent, user, session = (str(p) for p in r["holder"])
        out[str(r["memory_key"])] = (agent, user, session, str(r["memory_key"]))
    return out


async def before_retained_history(
    org: str,
    namespace: str,
    record_ns: int,
    *,
    label: LabelScope,
    scope: ReadFilters,
    fenced_users: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> bool:
    """Whether `record_ns` is before every version of the namespace's history inside
    `scope` that `label`, the request's label scope of the namespace, admits, what the
    fence of `fenced_users` drops aside (`fenced_and`, which leaves another person's kept
    versions out of the fence's keys, as `label` leaves them out of the rest); False for a
    history that holds none it admits (`oldest_version`). The first statement reads in key
    order up to the first key that held one the caller may read by the bound, and the
    second, sent when the first finds none, up to the first key that held one the caller
    may read at all: one granule for a caller who may read most of the namespace and a
    recent time, and for a caller who may not, such as one who lacks a removal most rows
    carry, past every row it leaves out before that key, up to the versions written by the
    bound and then the namespace's range again. One thread and one granule per block, so
    the statement stops after the block that holds the first match. Under a fence each
    statement first reads `tags` over the namespace's whole version range, for the keys
    `fenced_and` leaves out. A caller that has read a version at or below the bound inside
    `scope` that `label` admits knows the answer is False and does not call this."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "k": int(record_ns)}
    held = f"""
        SELECT 1 AS held
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*label*/{scope_and(scope, params)}"""
    held += fenced_and(fenced_users, params, label=label, namespace=namespace)
    held = label_scope.fill(held, label, params, table="loom.memory_versions")
    first = " LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8192"
    if await ch.query_one(held + " AND version <= {k:UInt64}" + first, params=params):
        return False
    del params["k"]
    return await ch.query_one(held + first, params=params) is not None


async def oldest_version(
    org: str,
    namespace: str,
    *,
    label: LabelScope,
    scope: ReadFilters,
    fenced_users: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """The oldest version stamp of the namespace's history inside `scope` that `label`,
    the request's label scope of the namespace, admits, what the fence of `fenced_users`
    drops aside (`fenced_and`); 0 when it admits none. Where a read of the past says the
    history starts: a version the request may not read, kept for another person or
    carrying a removal it does not hold, starts nothing it is served. One aggregate over
    the namespace's whole version range, the least of two legs that each leave out an
    empty side's 0: the namespace's own rows under its removals (`without_shadows`), and
    where the request reads a set of its derived shadow, that shadow's rows of those sets
    (`shadows_alone`), so only the shadow's range reads `label_set_id`. Each row is judged
    by its own label columns, with no `FINAL`: a version's row changes in place only by a
    redaction, which keeps them. The fence's keys are read by every name of the label
    condition (`/*key*/`), less another person's kept versions (`fenced_and`), so a key a
    consolidation wrote under either name is left out of both legs."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    rest = scope_and(scope, params) + fenced_and(
        fenced_users, params, label=label, namespace=namespace
    )
    targets = label_scope.without_shadows(label)
    conditions = [label_scope.namespaces_sql(targets, params, table="loom.memory_versions")]
    if label_scope.reads_shadows(label, [namespace], table="loom.memory_versions"):
        shadow = label_scope.namespaces_sql(
            label_scope.shadows_alone(label), params, prefix="lh", table="loom.memory_versions"
        )
        conditions.append(shadow)
    legs = "\n        UNION ALL".join(
        f"""
        SELECT min(version) AS v FROM loom.memory_versions
        WHERE org = {{org:String}} AND {condition}{rest}"""
        for condition in conditions
    )
    sql = f"SELECT minIf(v, v > 0) AS v FROM ({legs}\n)"
    sql = label_scope.fill(sql, label, params, table="loom.memory_versions")
    row = await ch.query_one(sql, params=params)
    return int((row or {}).get("v") or 0)


async def key_of_id(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> KeyId | None:
    """The key in `namespace` whose newest version under `memory_id` is the newest of
    the id there, found by the id's skip index; None when the history holds none in
    scope. Of a key of the namespace and one of its derived shadow at one version, the
    namespace's own, whose name sorts first, as the read by id answers that tie
    (`reads._row_by_id`). The namespace is read by its names alone: the key's versions
    are read again under the whole label condition, and the read holds the request's
    store figures back by its scope (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id}
    sql = f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/
          AND memory_id = {{mid:UUID}}{scope_and(scope, params)}
        ORDER BY version DESC, namespace
        LIMIT 1
        """
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = label_scope.fill(sql, label, params, table="loom.memory_versions")
    row = await ch.query_one(sql, params=params)
    return None if row is None else _key_id(row)


async def namespaces_of_id(org: str, memory_id: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` whose history holds a version under `memory_id`: where a
    read of the past looks for an id that has no live head. Empty when the id is held
    by `NAMESPACES_PER_ID` namespaces or more: the list would be cut, and the read
    answers as for an id held by none. A reserved namespace is not named: the caller
    reads each namespace named under its label condition. The statement reads the
    versions of namespaces the caller cannot reach too, so inside a request it runs
    uncounted in it (`ch.uncounted_in_request`), as the read of an id's live holders does
    (`id_namespace.apart_read`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id, "cap": NAMESPACES_PER_ID}
    sql = await label_scope.filled(
        """
        SELECT DISTINCT namespace
        FROM loom.memory_versions
        WHERE org = {org:String} AND memory_id = {mid:UUID} AND /*key*/
        ORDER BY namespace
        LIMIT {cap:UInt32}
        """,
        params,
        org=org,
        targets=None,
        table="loom.memory_versions",
    )
    with uncounted_in_request():
        rows = await ch.query_all(sql, params=params)
    if len(rows) >= NAMESPACES_PER_ID:
        return []
    return [str(r["namespace"]) for r in rows]


@dataclass(frozen=True, slots=True)
class ChangeQuery:
    """The keys of a namespace whose newest counted version differs between two record
    bounds."""

    org: str
    namespace: str
    # None on an axis reads every value of it the read scope allows.
    agent: str | None
    user_id: str | None
    session_id: str | None
    # A version is in the window when it counts at `until_ns` and not at `since_ns`.
    since_ns: int
    until_ns: int
    # The epoch second the statement judges a head's expiry and the retention window at.
    now_s: int
    # The retention window in force, in days; None for no window.
    retention_days: int | None = None
    # The users an erasure's fence holds, lowercased: none of their keys is read, nor
    # any key that holds a version a consolidation wrote (`fenced_and`).
    fenced_users: tuple[str, ...] = ()
    # A speaker erasure's fence covers the namespace: none of the extractor's keys is
    # read (`extractor_fenced_and`).
    fenced_extractor: bool = False


@dataclass(frozen=True, slots=True)
class ChangedKey:
    """One key the change statement returned."""

    key: KeyId
    # `domain.past_time.change_kind` of the key, as the statement computed it.
    kind: str
    # The key's newest counted version at each bound; None for none at the earlier one.
    version_before: int | None
    version_after: int
    # The `invalid_at` of the after version: when a judged retirement took effect, or
    # the time of an earlier one that a later write of the key carried forward.
    retired_at: datetime | None
    actor: str
    source_class: str
    source_trace: str
    # The content hashes of the two versions differ.
    text_changed: bool
    versions_in_window: int
    # For a key the request reads under the namespace and its shadow, when the after
    # version began to be the one a read by key serves with no break, after the window's
    # start (`_took_effect`): the change took effect then. None otherwise.
    took_effect: int | None = None


@dataclass(frozen=True, slots=True)
class ChangedPage:
    """One page of changed keys, as the statement that names them cut it."""

    # In key order, at most as many as the page asked.
    keys: list[ChangedKey]
    # The statement named a key after the last of `keys`.
    more: bool


# A version in the window of a change read: it counts at the later bound and not at the
# earlier one.
_AT_SINCE = _COUNTED.replace("{k:UInt64}", "{since:UInt64}")
_AT_UNTIL = _COUNTED.replace("{k:UInt64}", "{until:UInt64}")
_IN_WINDOW = f"{_AT_UNTIL} AND NOT ({_AT_SINCE})"
# The lives of a key begun by a read's bound (the later bound of a change read), which
# hold every version that counts at it: the partitions written by then (`created_at`).
_BEGUN_BY_UNTIL = "\n          AND created_at <= toDateTime({k_settle:UInt32}, 'UTC')"
# The keys a page statement reads, as a number of keys the window touches: the keys of
# the page, and at least this many, so a short page is not read in many small steps.
_SPAN_FLOOR = 512
# How much further the next statement of a page reads when the keys read so far did
# not fill it: a page of one rare kind then ends in a few statements.
_SPAN_GROWTH = 4
# Ends the change statement, whose `IN` sets hold the keys the window touches: a few
# prune the aggregate's and the heads' reads to their granules, and past the cap they
# filter those reads unpruned, as a lookup of many keys in the index outlasts the read
# (`_changes`).
_KEYS_CAP = f"\n        {INDEX_SET_CAP}"


def _change_range(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    up_to: KeyId | None,
) -> tuple[str, dict[str, Any]]:
    """The predicates of the versions a change read may read after the org and the
    namespace condition, and their parameters: the axes sent, the read scope, the keys
    after `after` and up to `up_to` and what an erasure's fence leaves, the fence's keys
    less another person's kept versions (`fenced_and`). They name key columns alone, so
    the statement reads the heads of those keys under them too. A read puts the names
    before them (`_NAMES`) and the term that leaves out the kept sets the request does not
    read after them (`label_scope.unkept_and`), or the whole condition (`_EACH`) where it
    tests each row, which leaves those sets out already. `_BEGUN_BY_UNTIL` narrows a read
    that is not `FINAL` to the partitions written by the later bound."""
    params: dict[str, Any] = {
        "org": query.org,
        "since": int(query.since_ns),
        "until": int(query.until_ns),
        "k_settle": int(query.until_ns) // 1_000_000_000 + int(settle_seconds()) + 1,
    }
    where = ""
    for column, name, value in (
        ("agent", "agent", query.agent),
        ("user_id", "uid", query.user_id),
        ("session_id", "sid", query.session_id),
    ):
        if value is not None:
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    where += scope_and(scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    if up_to is not None:
        where += _UP_TO
        params |= dict(zip(("e_agent", "e_user", "e_session", "e_key"), up_to, strict=True))
    where += fenced_and(query.fenced_users, params, label=label, namespace=query.namespace)
    where += extractor_fenced_and(query.fenced_extractor, params)
    return where, params


# Where a change read takes the namespace condition before `_change_range`'s predicates:
# the names alone, for the aggregate, which judges the versions it compares by their
# label columns (`_READ`) and takes the kept term after them; the whole condition on each
# row, for a read that names keys, so no key is named for rows the request may not read
# alone.
_NAMES = "org = {org:String} AND /*key*/"
_EACH = "org = {org:String} AND /*label*/"


def _picked_rank(column: str) -> str:
    """The order in which a change read picks one name's version of a key at a bound,
    as a read by key picks an answer across the names (`app.past_time._picked`): a
    version the request may read that is not a delete, of a served status first
    (`SERVED_STATUSES`), then a delete it may read, then the newest. `column` is a
    `(version, status, deleted, readable)` tuple, all zero where the name holds no
    version at the bound."""
    held = f"({column}.1 > 0 AND {column}.4)"
    found = f"({held} AND NOT {column}.3)"
    served = f"({found} AND has({{served:Array(String)}}, {column}.2))"
    return f"({found}, {served}, {held}, if({held}, {column}.1, 0))"


def _held_at_start(seed: str) -> str:
    """Whether `seed`, a name's newest version the request may read at a change window's
    start (`(version, status, deleted, 1)`, all zero for none), is there and is no delete."""
    return f"({seed}.1 > 0 AND NOT {seed}.3)"


def _found_at(turns: str, held: str, at: str) -> str:
    """Whether a name's version at `at` among those the request may read is there and is no
    delete: that of its last turn at or before `at` (`_turns`), else `held`, whether its
    version where the turns begin is one."""
    last = f"arrayLast(turn -> turn.1 <= {at}, {turns})"
    return f"if(arrayExists(turn -> turn.1 <= {at}, {turns}), bitTest({last}.3, 0), {held})"


def _key_delete(ns: tuple[str, str], shadow: tuple[str, str], deletes: int) -> str:
    """The newest delete that ended the key (`domain.past_time.key_delete`) among the turns
    of the namespace and of its shadow (`ns`, `shadow`, each `(turns, held)`: the name's
    turns, and whether its version where they begin is one the request may read that is
    no delete), of those whose `_TURN_FLAGS` hold every bit of `deletes`; 0 for none. A
    delete under one name ended the key when the other name's version there, of the
    versions its turns hold, was not one the request may read that is no delete."""

    def ended(own: str, other: tuple[str, str]) -> str:
        found = _found_at(other[0], other[1], "deleted.1")
        of_own = f"arrayFilter(turn -> bitAnd(turn.3, {deletes}) = {deletes}, {own})"
        return f"arrayMax(arrayMap(deleted -> if({found}, 0, deleted.2), {of_own}))"

    return f"greatest({ended(ns[0], shadow)}, {ended(shadow[0], ns)})"


def _took_effect(other: tuple[str, str, str], after: str, floor: str) -> str:
    """When the after version of a change began to be the one a read by key serves with no
    break (`app.past_time._picked`), from the other name's turns, its newest version the
    request may read at the window's start and when its version at the window's end counts
    from (`other`, `(turns, seed, from)`): the turn after the last place, after `floor`,
    where the other name's version was one that is no delete and was picked over `after`.
    The turns hold only the versions the request may read, so a version it may not read
    dates nothing, as in a namespace without it, and a delete dates the change only where
    it ends such a version. Where no turn follows that place, the other name's version at
    the window's end is one the request may not read, which the bounds take as no version
    (`_picked_rank`), so the change took effect no earlier than that version counts. 0
    where the other name was never picked over `after` after `floor`."""
    turns, seed, tail = other
    found = f"({after}.4 AND NOT {after}.3)"
    rank = f"({found}, {found} AND has({{served:Array(String)}}, {after}.2), {after}.4, {after}.1)"

    def picked(flags: str, version: str) -> str:
        return (
            f"(bitTest({flags}, 0) AND (bitTest({flags}, 0), bitTest({flags}, 2),"
            f" bitTest({flags}, 3), {version}) > {rank})"
        )

    held = _held_at_start(seed)
    seed_picked = (
        f"({held} AND ({held}, {held} AND has({{served:Array(String)}}, {seed}.2),"
        f" {seed}.4, {seed}.1) > {rank})"
    )
    last = f"arrayLast(turn -> turn.1 <= {floor}, {turns})"
    at_floor = (
        f"if(arrayExists(turn -> turn.1 <= {floor}, {turns}),"
        f" {picked(f'{last}.3', f'{last}.2')}, {seed_picked})"
    )
    stood = f"arrayLastIndex(turn -> turn.1 > {floor} AND {picked('turn.3', 'turn.2')}, {turns})"
    later = f"arrayExists(turn -> turn.1 > {floor}, {turns})"
    return (
        f"if({stood} > 0, if({stood} < length({turns}), {turns}[{stood} + 1].1, {tail}),"
        f" if({at_floor}, if({later}, arrayFirst(turn -> turn.1 > {floor}, {turns}).1, {tail}),"
        " 0))"
    )


def _turn_parts(*, two: bool) -> tuple[str, str, str, str]:
    """The fragments of `_changes` that decide which delete ended a key and when its after
    version took effect: under two names each name's turns in the window decide them, under
    one its own deletes and stamps do. The per-name columns, the per-key columns, the
    restore test and the `took_effect` expression."""
    if not two:
        return "", "", "last_delete > before.1", "0"
    read_before = (
        "argMaxIf((version, toString(status), isNotNull(tombstoned_at), toUInt8(1)), version,"
        f" {_AT_SINCE} AND {_READ})"
    )
    named_turns = (
        f",\n               {read_before} AS n_read_before,"
        f"\n               {_turns(f'{_IN_WINDOW} AND {_READ}', 'n_read_before.1')} AS n_turns,"
        f"\n               argMaxIf({_COUNTS_FROM}, version, {_AT_UNTIL}) AS n_from"
    )
    in_ns, in_shadow = f"NOT {_IN_SHADOW}", _IN_SHADOW
    ended = _key_delete(
        ("ns_turns", _held_at_start("ns_before")),
        ("shadow_turns", _held_at_start("shadow_before")),
        _DELETE,
    )
    of_other = naming.shadow_name_sql("after_name")
    other = (
        f"if({of_other}, ns_turns, shadow_turns)",
        f"if({of_other}, ns_before, shadow_before)",
        f"if({of_other}, ns_from, shadow_from)",
    )
    effect = _took_effect(other, "after", "greatest(after_from, {since:UInt64})")
    keyed_turns = f""",
               anyIf(n_turns, ok AND {in_ns}) AS ns_turns,
               anyIf(n_read_before, ok AND {in_ns}) AS ns_before,
               anyIf(n_from, ok AND {in_ns}) AS ns_from,
               anyIf(n_turns, ok AND {in_shadow}) AS shadow_turns,
               anyIf(n_read_before, ok AND {in_shadow}) AS shadow_before,
               anyIf(n_from, ok AND {in_shadow}) AS shadow_from,
               argMaxIf(namespace, {_picked_rank("n_after")}, ok) AS after_name,
               argMaxIf(n_from, {_picked_rank("n_after")}, ok) AS after_from,
               {ended} AS key_delete,
               {effect} AS took_effect"""
    return named_turns, keyed_turns, "key_delete > 0", "took_effect"


def _window_parts(
    query: ChangeQuery, params: dict[str, Any], judged_at: str
) -> tuple[str, str, str, str]:
    """The fragments of `_changes` a retention window in force adds, binding its days in
    `params`: the after version's first write per name, its place in the picked tuple, the
    test on the life of the version that counts at `until_ns`, and the head test
    `app.past_time.window_due` applies to each name's head. Empty with no window."""
    if query.retention_days is None:
        return "", "", "", ""
    params["n"] = int(query.retention_days)
    window = "toIntervalDay({n:UInt32})"
    head_due = f"""
                 AND (head_expires_at IS NULL OR head_expires_at > {judged_at})
                 AND head_created_at + {window} > {judged_at}"""
    return (
        f",\n               argMaxIf(created_at, version, {_AT_UNTIL}) AS after_born",
        ", after_born",
        f"\n           AND picked.3 + {window} > {judged_at}",
        head_due,
    )


def _changes(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    up_to: KeyId | None = None,
    held: Holdings | None = None,
) -> tuple[str, dict[str, Any]]:
    """The statement that reduces the versions of the keys a window touches, after
    `after` and up to `up_to`, to one row a changed key, with its kind, and its
    parameters.

    A key is returned when a version of it counts at `until_ns` and not at `since_ns`
    and its newest counted version differs between the two. The counted test is the
    rule's (`_COUNTED`), so a judged retirement is dated by its `invalid_at`. The kind
    is `domain.past_time.change_kind` written as a `multiIf` over the two versions.

    The aggregate reads the mirror with `FINAL`, so rows that share a key and a version
    are reduced to the one the mirror keeps, and it reads only the keys a narrow pass
    over the same range found a version of in the window that the request may read
    (`_EACH`), as the aggregate counts no other. The narrow pass reads the partitions
    written by `until_ns` (`_BEGUN_BY_UNTIL`). The aggregate reads every life of those
    keys: a bound on `created_at` narrows no partition of a `FINAL` read, and a later
    life holds the key's head. With a retention window in force, a key is not returned
    when a read by key at `until_ns` would not serve it: the head that read serves is
    due (`app.past_time.window_due`: the head's own expiry or the window, and the day
    the versions of its life leave together), or the window has removed the life of the
    version that counts at `until_ns` (`app.past_time.aged_out`), an earlier life of a
    key deleted and written again.

    A key is one row across its names, decided as a read by key decides it
    (`app.past_time.judge_names`). The aggregate reduces each key's versions under each
    name apart, the target and each readable shadow, and keeps a name only where its head
    is one the request may read and passes the head check below: a name whose head it may
    not read, such as another writer's own row in the shadow, adds nothing. Of the names
    kept, each bound takes the version a read by key picks there (`_picked_rank`): one the
    request may read that is not a delete, of a served status first, then a delete, then
    the newest. A version in the window counts under any name kept. Under one name, a
    delete of it in the window makes the key `restored`. Under two (a request that reads a
    shadow), each name's turns in the window, over the versions the request may read
    (`_turns`), say which of its deletes there ended the key: one stamped where the other
    name's version among those was none or a delete (`_key_delete`), so a version the
    request may not read ends the key nowhere, as in a namespace without it. Any such
    delete makes the key `restored`, under either name, and no other does, so a rewrite
    that moved the key to the other name and deleted its row under the first is `revised`,
    and a person's delete of their kept version that leaves the shared version standing is
    no restore. The turns also tell when the after version last began to be the one a read
    by key picks (`ChangedKey.took_effect`, `_took_effect`), which the change is dated no
    earlier than.

    The two versions carry only what the kind is decided from, and whether the request
    may read them: the label condition is tested on each version's label columns inside
    the aggregate, so it judges the version each bound resolves to. A key whose version
    at `until_ns` the request may not read is not returned, and one whose version at
    `since_ns` it may not read compares as one with no version then; a delete and a
    version in the window count only where the request may read them. Another person's
    kept version is not read at all (`label_scope.unkept_and`, added after
    `_change_range`'s predicates, and `_EACH` for the narrow pass): it is no bound's
    version, and no newest, delete, `high` version or head of the head check
    below. With `held`, the aggregate leaves out the versions of its row keys the Postgres
    authority lost (`held_and`) as it leaves out such a kept version; the heads stay
    ClickHouse's. The content hash
    and the writer the after version stores are read apart, for the keys of one page alone
    (`_change_details`). The aggregate's time is that of the keys in its range, so a
    page bounds the range (`changed_keys`) and only the counts read the whole window.

    A key is returned only when its heads pass the head check a read by key applies
    (`app.past_time.head_verdict`), written over each name's row in `loom.memory` with
    `FINAL` and the bounds the aggregate reads of that name's history: the head is there
    and the request may read it (the label condition, inside the read scope), it is not
    deleted unless the name's newest delete the request may read is its version (else an
    erasure stamped it), it is not above the name's newest version the request may read
    (the history is behind, or holds no row of the name it may read: every readable head
    is joined, with no such history it reads the name's newest version as 0), as
    `bounds_and_heads` reads those two, and it is not past its own expiry where any
    version of the key under a name whose head the request may read is `high`. A window in
    force is judged by each head's own expiry and first write, and by the first write of
    the version that counts at `until_ns`, which the aggregate reads. The heads are read
    for the keys the window touches alone: those the narrow pass names. The name of the
    head a read by key serves (`app.past_time.served_head`: a live head first, neither
    deleted nor past its own expiry, then a served one, then the newest) decides for the
    whole key: where its head fails the check, the key is not returned, as a read by key
    answers with that name's `pending`, `not_retained` or drop. So a page and the counts
    hold the same keys, which are those a read by key serves. For a request that reads a
    set of the shadow, a row key whose stored head is another person's kept version takes
    its head from its history, as the heads leg of `bounds_and_heads` does (`_heads_taken`):
    the history is read for the range's such row keys alone, touched or not, so the narrow
    pass runs no third time. The heads are ClickHouse's under either authority; the
    Postgres authority's can be ahead of them. A page's keys are then judged against the
    heads a read by key reads (`app.changes`), which under the Postgres authority take such
    a row key's head from the history too, checked against the authority head's version
    (`bounds_and_heads`).

    The head read takes the range the history read takes (`_change_range`). The `IN` sets
    of touched keys go to the index up to `sql.INDEX_SET_CAP` keys: a few prune the reads
    to their granules, and many take longer to look up than to read unpruned. Measured
    on 2,500,000 version rows and 250,000 heads, the median of three runs: with 100,000
    keys touched, a page of 500 reads 16,128 rows in 70 ms and the counts 7,753,968 rows
    in 335 ms with 151 MiB, where looking the whole set up took 4,022 ms and 445 MiB;
    with 50 keys touched, the page and the counts each read 5,001,162 rows in 162 ms
    (the narrow pass twice, and the granules of those keys), where reading unpruned read
    7,754,362 rows in 236 ms."""
    where, params = _change_range(query, scope=scope, label=label, after=after, up_to=up_to)
    unkept = label_scope.unkept_and(label, query.namespace, params, table="loom.memory_versions")
    lost = held_and(held, params)
    params |= {
        "live": list(CHANGE_LIVE_STATUSES),
        "served": list(SERVED_STATUSES),
        "now_s": int(query.now_s),
    }
    two = label_scope.reads_shadows(label, [query.namespace], table="loom.memory_versions")
    named_turns, keyed_turns, restores, took_effect = _turn_parts(two=bool(two))
    judged_at = "toDateTime({now_s:UInt32}, 'UTC')"
    born, born_picked, having, head_due = _window_parts(query, params, judged_at)
    before_live = "(NOT before.3 AND has({live:Array(String)}, before.2))"
    after_live = "has({live:Array(String)}, after.2)"
    touched = f"""
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE {_EACH}{where}{_BEGUN_BY_UNTIL}
                AND {_IN_WINDOW}"""
    heads = f"""FROM loom.memory FINAL
        WHERE {_EACH}{where}
          AND ({_KEY_COLS}) IN ({touched})"""
    if unkept:
        keyed = f"{_NAMES}{where}"
        heads = (
            f"FROM ({_heads_taken(f'{keyed} AND ({_KEY_COLS}) IN ({touched})', keyed, unkept)}"
            "\n        )"
        )
    sql = f"""
        SELECT {_KEY_COLS}, before, rows_before, after, versions_in_window,
               {took_effect} AS took_effect,
               multiIf(after.3, 'deleted',
                       rows_before = 0, 'added',
                       {after_live} AND (before.3 OR {restores}), 'restored',
                       {after_live} AND NOT {before_live}, 'added',
                       {before_live} AND NOT {after_live}, 'retired',
                       'revised') AS kind
        FROM (
        SELECT {_KEY_COLS},
               argMax(ok, (head_live, head_served, head_version, head_created_at)) AS gate_ok,
               argMaxIf(n_before, {_picked_rank("n_before")}, ok) AS before,
               if(before.4 AND before.1 > 0, 1, 0) AS rows_before,
               argMaxIf((n_after, n_last_delete{born_picked}), {_picked_rank("n_after")}, ok)
                   AS picked,
               picked.1 AS after,
               picked.2 AS last_delete,
               sumIf(n_in_window, ok) AS versions_in_window{keyed_turns}
        FROM (
        SELECT *,
               (head_expires_at IS NULL OR head_expires_at > {judged_at}) AND NOT head_deleted
                   AS head_live,
               head_version <= held_newest
                 AND (NOT head_deleted OR head_version = held_delete)
                 AND (NOT key_high OR head_expires_at IS NULL
                      OR head_expires_at > {judged_at}){head_due} AS ok
        FROM (
        SELECT *, max(held_high) OVER (PARTITION BY {_KEY_COLS}) AS key_high
        FROM (
        SELECT namespace, {_KEY_COLS},
               argMaxIf((version, toString(status), isNotNull(tombstoned_at), {_READ}),
                        version, {_AT_SINCE}) AS n_before,
               argMaxIf((version, toString(status), isNotNull(tombstoned_at), {_READ}),
                        version, {_AT_UNTIL}) AS n_after,
               maxIf(version, {_AT_UNTIL} AND tombstoned_at IS NOT NULL AND {_READ})
                   AS n_last_delete,
               countIf({_IN_WINDOW} AND {_READ}) AS n_in_window,
               maxIf(version, {_READ}) AS held_newest,
               maxIf(version, tombstoned_at IS NOT NULL AND {_READ}) AS held_delete,
               max(sensitivity = 'high') AS held_high{born}{named_turns}
        FROM loom.memory_versions FINAL
        WHERE {_NAMES}{where}{unkept}{lost}
          AND ({_KEY_COLS}) IN ({touched})
        GROUP BY namespace, {_KEY_COLS}
        ) AS named
        RIGHT JOIN (
        SELECT namespace, {_KEY_COLS}, version AS head_version,
               isNotNull(tombstoned_at) AS head_deleted, expires_at AS head_expires_at,
               created_at AS head_created_at,
               isNull(tombstoned_at) AND has({{served:Array(String)}}, toString(status))
                   AS head_served
        {heads}
        ) AS heads USING (namespace, {_KEY_COLS})
        )
        )
        GROUP BY {_KEY_COLS}
        HAVING gate_ok AND versions_in_window > 0 AND after.4
           AND (rows_before = 0 OR before.1 != after.1){having}
        )"""
    return label_scope.fill(sql, label, params, table="loom.memory_versions"), params


async def _span_end(
    ch: _CHClient,
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    span: int,
) -> KeyId | None:
    """The key that ends the next `span` keys after `after` the window touches with a
    version the request may read (`_EACH`), in key order; None when fewer follow.

    The grouping follows the mirror's sort order only within one namespace. A scope
    that reads a shadow puts the namespace before the key in that order, so the
    statement reads every row of the range after `after` before it can name the key:
    measured on 2,500,000 version rows under a namespace and its shadow, for the 512th
    of 100,000 touched keys, it read all of them (110 MB uncompressed under the whole
    condition, 90 MB under the names alone)."""
    where, params = _change_range(query, scope=scope, label=label, after=after, up_to=None)
    sql = f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE {_EACH}{where}{_BEGUN_BY_UNTIL}
          AND {_IN_WINDOW}
        GROUP BY {_KEY_COLS}
        ORDER BY {_KEY_COLS}
        LIMIT 1 OFFSET {{skip:UInt64}}
        SETTINGS optimize_aggregation_in_order = 1
        """
    sql = label_scope.fill(sql, label, params, table="loom.memory_versions")
    row = await ch.query_one(sql, params=params | {"skip": int(span) - 1})
    return None if row is None else _key_id(row)


# What an entry says of its two versions beyond the kind, read by key and version.
_CHANGE_DETAILS_SQL = f"""
        SELECT {_KEY_COLS}, version, toStringCutToZero(content_sha256) AS sha256, invalid_at,
               actor, toString(source_class) AS source_class, source_trace
        FROM loom.memory_versions FINAL
        PREWHERE org = {{org:String}} AND /*key*/
          AND ({_KEY_COLS}, version)
              IN {{ids:Array(Tuple(String, String, String, String, UInt64))}}
        WHERE /*label*/
        """


async def _change_details(
    ch: _CHClient, query: ChangeQuery, label: LabelScope, versions: Sequence[tuple[KeyId, int]]
) -> dict[tuple[KeyId, int], Any]:
    """The detail row of each of `versions`, a key and a version of it the change
    statement returned, so inside the read scope and the label condition that statement
    applied."""
    params: dict[str, Any] = {
        "org": query.org,
        "ids": [(*key, int(version)) for key, version in versions],
    }
    sql = label_scope.fill(_CHANGE_DETAILS_SQL, label, params, table="loom.memory_versions")
    rows = await query_all_sliced(ch, sql, params, "ids")
    return {(_key_id(r), int(r["version"])): r for r in rows}


async def _change_scope(query: ChangeQuery) -> LabelScope:
    """The scope a change read reads under, the request's figures held back by it
    (`request_work.withhold_store_parts_under`)."""
    label = await label_scope.scope(query.org, [query.namespace])
    await request_work.withhold_store_parts_under(query.org, label)
    return label


async def changed_keys(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    kinds: Sequence[str],
    after: KeyId | None,
    limit: int,
    held: Holdings | None = None,
    through: KeyId | None = None,
    ch: _CHClient | None = None,
) -> ChangedPage | None:
    """The first `limit` keys that changed in the window of `query`, of `kinds` (every
    kind when empty), in key order after `after`, and whether another follows. One
    statement names the keys, with their kinds and versions, and one key more than the
    page holds: the page and its cut are what that statement returned. A second reads
    what else an entry says, for the page's keys alone. None when a version the first
    named was gone when the second read it: the history changed between the two, and
    no key of that reading is returned.

    The statement that names the keys reads up to the key that ends the next keys the
    window touches (`_span_end`), as many as the page asks, so a page's time follows
    the page and not the keys that follow it. Where those keys did not fill the page
    (some did not change, or are not of `kinds`), the next statement reads on from
    there, `_SPAN_GROWTH` times as far, and the last one to the end of the scope. With
    `through`, one statement reads the keys up to that one, less the versions `held` says
    the Postgres authority lost (`held_and`): a page's keys read again (`app.changes`)."""
    ch = ch or _default_client()
    label = await _change_scope(query)
    reach = int(limit) + 1
    named: list[Any] = []
    span = max(reach, _SPAN_FLOOR)
    while len(named) < reach:
        end = (
            through
            if through is not None
            else await _span_end(ch, query, scope=scope, label=label, after=after, span=span)
        )
        sql, params = _changes(query, scope=scope, label=label, after=after, up_to=end, held=held)
        if kinds:
            # The statement ends at the subquery the outer select reads from: the
            # filter on the kind that select names is its only condition.
            sql += "\n        WHERE kind IN {kinds:Array(String)}"
            params["kinds"] = list(kinds)
        sql += f"\n        ORDER BY {_KEY_COLS}\n        LIMIT {{page:UInt32}}{_KEYS_CAP}"
        params["page"] = reach - len(named)
        named += await ch.query_all(sql, params)
        if end is None or through is not None:
            break
        after, span = end, span * _SPAN_GROWTH
    more, page = len(named) > limit, named[:limit]
    asked: list[tuple[KeyId, int]] = []
    for r in page:
        asked.append((_key_id(r), int(r["after"][0])))
        if int(r["rows_before"]):
            asked.append((_key_id(r), int(r["before"][0])))
    details = await _change_details(ch, query, label, asked)
    out: list[ChangedKey] = []
    for r in page:
        key = _key_id(r)
        version_before = int(r["before"][0]) if int(r["rows_before"]) else None
        version_after = int(r["after"][0])
        written = details.get((key, version_after))
        before = None if version_before is None else details.get((key, version_before))
        if written is None or (version_before is not None and before is None):
            return None
        out.append(
            ChangedKey(
                key=key,
                kind=str(r["kind"]),
                version_before=version_before,
                version_after=version_after,
                retired_at=written["invalid_at"],
                actor=str(written["actor"]),
                source_class=str(written["source_class"]),
                source_trace=str(written["source_trace"]),
                # A key with no version at the earlier bound compares with no text.
                text_changed=("" if before is None else before["sha256"]) != written["sha256"],
                versions_in_window=int(r["versions_in_window"]),
                took_effect=int(r["took_effect"]) or None,
            )
        )
    return ChangedPage(out, more)


async def change_counts(
    query: ChangeQuery, *, scope: ReadFilters, ch: _CHClient | None = None
) -> dict[str, int]:
    """How many keys changed in the window of `query`, by kind; a kind with none is
    absent."""
    ch = ch or _default_client()
    label = await _change_scope(query)
    sql, params = _changes(query, scope=scope, label=label, after=None)
    rows = await ch.query_all(
        f"SELECT kind, count() AS n FROM ({sql}\n        ) GROUP BY kind{_KEYS_CAP}", params
    )
    return {str(r["kind"]): int(r["n"]) for r in rows}


# -- shared copies ------------------------------------------------------------------
# `loom.shared` holds one current row a key; `loom.shared_versions` keeps every row
# committed to it (`loom.shared_versions_mv`). A read at a record bound takes the text of
# a shared copy from the history alone, and the head only to decide whether the copy may
# still be served.

_SHARED_KEYS_SQL = """
        SELECT memory_key,
               maxIf(version, version <= {k:UInt64}) AS at_k,
               argMaxIf(tombstoned_at IS NOT NULL, version, version <= {k:UInt64})
                   AS retired_at_k,
               max(version) AS newest,
               argMax(tombstoned_at IS NOT NULL, version) AS retired_now,
               minIf(version, version > {k:UInt64}) AS next_after,
               min(version) AS first
        FROM loom.shared_versions
        WHERE org = {org:String} AND namespace = {ns:String}/*prefix*/
        GROUP BY memory_key
        """

_SHARED_HEADS_SQL = """
        SELECT memory_key, version, tombstoned_at IS NOT NULL AS retired
        FROM loom.shared FINAL
        WHERE org = {org:String} AND namespace = {ns:String}/*prefix*/
        """

# Where the two statements above take a key prefix, which is a prefix of the sort key of
# both tables.
_SHARED_PREFIX = "/*prefix*/"


def _under_prefix(sql: str, prefix: str, params: dict[str, Any]) -> str:
    """`sql` narrowed to the shared keys that start with `prefix`, bound into `params`;
    every key of the namespace for an empty one."""
    if not prefix:
        return sql.replace(_SHARED_PREFIX, "")
    params["prefix"] = prefix
    return sql.replace(_SHARED_PREFIX, " AND startsWith(memory_key, {prefix:String})")


# The versions of named keys, newest first, with no text: a primary-key range a key.
_SHARED_LADDER_SQL = """
        SELECT memory_key, version, tombstoned_at IS NOT NULL AS retired
        FROM loom.shared_versions FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY memory_key
        """

_SHARED_HEADS_OF_SQL = (
    _SHARED_HEADS_SQL.replace(_SHARED_PREFIX, "")
    + "  AND memory_key IN {keys:Array(String)}\n        "
)

# Every column of a shared row, as `loom.shared` and its history hold them.
_SHARED_COLUMNS = (
    "org, namespace, memory_key, value, memory_type, confidence, promoted_from, "
    "promotion_event, promoted_from_candidate_id, promoted_by, rationale, promoted_at, "
    "reversible_until, superseded_by, tombstoned_at, version"
)

# The first `limit` of `pairs`, in their order, that a read may serve: a pair the history
# no longer holds, and one whose value a redaction scrubbed, takes no place.
_SHARED_ROWS_SQL = f"""
        SELECT {_SHARED_COLUMNS}
        FROM loom.shared_versions FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
          AND value != {{redacted:String}}
        ORDER BY indexOf({{pairs:Array(Tuple(String, UInt64))}}, (memory_key, version))
        LIMIT {{limit:UInt32}}
        """


@dataclass(frozen=True, slots=True)
class SharedKey:
    """One key of the history of shared copies, against a record bound. A version of 0
    is none."""

    memory_key: str
    # The newest version at or below the bound, and whether it is a demote's row.
    at_k: int
    retired_at_k: bool
    # The newest version held, and whether it is a demote's row.
    newest: int
    retired_now: bool
    # The lowest version above the bound.
    next_after: int
    # The oldest version held.
    first: int


async def shared_keys(
    org: str, namespace: str, record_ns: int, prefix: str = "", *, ch: _CHClient | None = None
) -> list[SharedKey]:
    """Every key under `prefix` that the namespace's history of shared copies holds,
    against `record_ns`. One aggregate statement over that range of the history; no text
    is read."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "k": int(record_ns)}
    rows = await ch.query_all(_under_prefix(_SHARED_KEYS_SQL, prefix, params), params)
    return [
        SharedKey(
            str(r["memory_key"]),
            int(r["at_k"]),
            bool(r["retired_at_k"]),
            int(r["newest"]),
            bool(r["retired_now"]),
            int(r["next_after"]),
            int(r["first"]),
        )
        for r in rows
    ]


async def shared_heads(
    org: str,
    namespace: str,
    prefix: str = "",
    *,
    keys: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, tuple[int, bool]]:
    """The current row of each shared key of the namespace under `prefix`, or of `keys`
    alone: its version, and whether it is retired (a demote's row, or one an erasure
    stamped in place). No text is read."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if keys is None:
        rows = await ch.query_all(_under_prefix(_SHARED_HEADS_SQL, prefix, params), params)
    else:
        rows = await query_all_sliced(
            ch, _SHARED_HEADS_OF_SQL, params | {"keys": list(keys)}, "keys"
        )
    return {str(r["memory_key"]): (int(r["version"]), bool(r["retired"])) for r in rows}


async def shared_ladder(
    org: str, namespace: str, memory_keys: Sequence[str], *, ch: _CHClient | None = None
) -> tuple[dict[str, list[tuple[int, bool]]], dict[str, int]]:
    """The versions the history of shared copies holds of each of `memory_keys`, newest
    first, each with whether it is a demote's row, with no text; and, for each key that
    holds more than `LADDER_VERSIONS` versions, the lowest version its list names: a
    version below it may be held and not listed. A key the history holds no version of
    is absent."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(memory_keys),
        "per": LADDER_VERSIONS + 1,
    }
    out: dict[str, list[tuple[int, bool]]] = {}
    cut: dict[str, int] = {}
    for r in await query_all_sliced(ch, _SHARED_LADDER_SQL, params, "keys"):
        held = out.setdefault(str(r["memory_key"]), [])
        if len(held) >= LADDER_VERSIONS:
            cut[str(r["memory_key"])] = held[-1][0]
            continue
        held.append((int(r["version"]), bool(r["retired"])))
    return out, cut


def shared_key_at(memory_key: str, held: Sequence[tuple[int, bool]], bound: int) -> SharedKey:
    """`memory_key` against `bound`, from its versions newest first (`shared_ladder`),
    as `shared_keys` reads it from the whole history."""
    at_or_below = [(version, retired) for version, retired in held if version <= bound]
    above = [version for version, _ in held if version > bound]
    at_k, retired_at_k = at_or_below[0] if at_or_below else (0, False)
    newest, retired_now = held[0]
    return SharedKey(
        memory_key,
        at_k,
        retired_at_k,
        newest,
        retired_now,
        min(above, default=0),
        held[-1][0],
    )


async def shared_rows(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, int]],
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    """The first `limit` of `pairs`, each a shared key and a version of it, that the
    history of shared copies holds with a value no redaction scrubbed: whole and with
    its text, in the order of `pairs`. The statement skips a pair the history no longer
    holds and a scrubbed one, so the pair after it takes its place. The pairs are bound
    a slice at a time, in order, until `limit` rows are read."""
    ch = ch or _default_client()
    params = {"org": org, "ns": namespace, "redacted": REDACTED_VALUE}
    rows: list[dict[str, Any]] = []
    for part in chunks([(key, int(version)) for key, version in pairs]):
        if len(rows) >= limit:
            break
        rows += await ch.query_all(
            _SHARED_ROWS_SQL, params | {"pairs": part, "limit": limit - len(rows)}
        )
    return {(str(r["memory_key"]), int(r["version"])): dict(r) for r in rows}


# The shared definitions among `pairs`, as `store.shared.definition_rows` lists the
# current ones: the most recently promoted first, the count of them all, at most twice
# `ceiling`, the value '' past the first `ceiling`. A pair the history no longer holds,
# and one whose value a redaction scrubbed, is not listed and not counted.
_DEFINITIONS_AT_SQL = f"""
        SELECT memory_key, version, if(rn <= {{ceiling:UInt32}}, value, '') AS value,
               promoted_from, promoted_at, promotion_event, total
        FROM (
            SELECT {_SHARED_COLUMNS},
                   row_number() OVER (
                       ORDER BY promoted_at DESC, toString(promotion_event) DESC
                   ) AS rn,
                   count() OVER () AS total
            FROM loom.shared_versions FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
              AND memory_type = {{type:String}} AND value != {{redacted:String}}
        )
        ORDER BY rn
        LIMIT {{lim:UInt32}}
        """


async def definition_rows_at(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, int]],
    ceiling: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The shared definitions among `pairs`, each a shared key and the version of it a
    read at a record bound serves, read from the history of shared copies in the order
    and with the count `store.shared.definition_rows` gives the current ones. The pairs
    are bound whole: the order and the count are of them all, so a list too long for
    one parameter is refused by ClickHouse and nothing is listed."""
    if not pairs:
        return []
    ch = ch or _default_client()
    rows = await ch.query_all(
        _DEFINITIONS_AT_SQL,
        {
            "org": org,
            "ns": namespace,
            "pairs": [(key, int(version)) for key, version in pairs],
            "type": DEFINITION,
            "redacted": REDACTED_VALUE,
            "ceiling": ceiling,
            "lim": 2 * ceiling,
        },
    )
    return [dict(r) for r in rows]

"""The statements of a read of memory at a past record time or about a world time.

Content comes from `loom.memory_versions` alone: the versions of a key at or below a
record bound (`versions_at`) and one aggregate row over the key's whole range. The head
of the key is read only to decide whether its history may be served, in the statement
that reads the aggregate (`bounds_and_heads`), which also reads the namespace's
directory row for the retention window. One more statement reads the erasure ledger and
the sizes of the refusal probe (`ledger_and_sizes`). Every statement is bounded to the
caller's read scope and binds every value, and takes its namespace condition from
`label_scope` where the version it serves is decided. A key's versions are read by the
namespace's names alone, with their label columns, and the version that decides at the
bound is judged by them (`app.past_time.judge`): one the request may not read hides the
key, and the version below it does not answer in its place. A head, a holder's version
at the bound and the two versions a change compares are judged where the statement
resolves them, and a version read whole after the caller decided it on its own row. A
statement that only names keys or versions, or reads a fact of a key's whole history
(its newest version, whether any version is `high`), reads the names alone.

A person's kept version of a key lies in the shadow beside the shared version, under the
same identity. The versions, the bounds, the reduction, the change statements, the
ladder, the holders, the history's start and gaps and the keys an erasure's fence drops
for a consolidated version (`versions_at`, `versions_naming`, `bounds_and_heads`,
`scope_reduction`, the search's as-of set, `changed_keys`, `change_counts`, `ladder`,
`holders_at`, `heads_behind`, `before_retained_history`,
`history.earliest_version_in_namespace` and `fenced_and`) leave out the rows of the kept
sets the request does not read (`label_scope.unkept_and`) before they group a key's
versions, so among the versions they group another person's kept version decides nothing
a reader is answered: no delete, `high` label, bound, change, holder, ladder rung, start
of history or fenced key. Nor is it a head: a row key keeps one stored row, so a kept
version stored over a readable delete under the same row key is its stored head. The
heads leg, the authority's heads and the change statement's heads take the head of a row
key whose stored head the term leaves out from its history instead, as its newest version
the term keeps, read under the whole condition (`_heads_taken`), and read history only
for such row keys. A row key whose history holds no version at or above its stored head
gives no head, so the head check drops the key (`app.past_time.head_verdict`), as for a
version not yet in the history that may be a delete. Under the Postgres authority the
newest revision the term keeps that the history lacks, owed or parked, is the head where
it is newer than the history's, and leaves no head where the request may not read it; on
ClickHouse a write cut off below a kept head the history holds is not seen.
`heads_behind` reads the stored heads: a head taken from the history is one of its rows.
The term is sent whenever the request reads a set of the shadow, with an empty list when
the shadow holds no kept set it does not read, so whether the shadow holds one changes no
statement and no column it reads, only the values it binds and, past one form field of
sets, how many parameters bind them. Every other hidden version stays, and still hides
the key where it decides and labels it `high`. The other statements read rows under the
whole label condition, which leaves such a version out, or read the names alone for a
fact no kept version changes: `version_rows`, `rows_today` and the change details read
under the condition; `key_of_id` names a key, which a kept version shares with the shared
one; `namespaces_of_id` names no shadow; the shared copies carry no label.

A key's versions under the namespace and under a shadow the request reads are two lines,
one row of the key under each name, and a delete ends only its own line. At a bound, of
each name's newest counted version, the one the request may read stands first, then the
one it may read that is no delete, then the one it may read that is served (not a
version stored unserved), then the newer (`domain.past_time.standing_lines`), as a read
with no time field leaves out a head the request may not read and a delete, and serves a
served one first (`reads.get_by_key`). So a holder who
deleted their kept version reads the shared one, the tombstone a labelled write leaves on
the version under the other name, above its own, is no delete of the key for a reader of
the version it wrote, and for a reader who may not read that version it is the key's
delete, as for a reader of no shadow. A delete ended the key only where the other name's
version at its stamp was not one the request may read that is no delete (`_ended`): the
`deleted` a served version answers, the `restored` of a change and the keys a search at
a past time leaves out read that. The bounds, the reduction, the search's as-of set and
the change statement pick each key's line where they read two names (`_shadow_stands`);
a request that reads no shadow reads one line, the namespace's, with the statements of
one name. Each judges a version's label on its own row inside the aggregate, so a
version the request may not read stands only where the other name's newest is one it may
not read either, and then hides the key.

A list names its keys with one more statement (`scope_reduction`): one row a key of the
scope, in key order after a cursor, holding the head the history had at the record
bound. It reads without `FINAL`: over ten unmerged parts, `FINAL` took a tenth more time
over 2,510,000 version rows and four times as much over 50,000, though without it each
thread holds a state of every key, 3.4 times the memory over 2,510,000 rows and 1.6 times
over 50,000 (the forms `tests/integration/test_past_time_list_scale.py` compares, whose
memory it prints). So it flags a key whose head version holds rows that differ and leaves
that key to the statements above, which do read with `FINAL`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.core import label_scope, naming, pg
from server.core.ch import sequential_reads
from server.core.ch_params import bound_rows, chunks, chunks_multi, rendered_width
from server.core.datetimes import as_aware_utc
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
from server.memory.domain.delete_marks import TRACE_BODY_SQL
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.past_time import CHANGE_LIVE_STATUSES
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import pg_memory
from server.memory.store import refusals as refusal_store
from server.memory.store.reads import SERVED_ROWS, WILDCARD_KEY_ORDER
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION, INDEX_SET_CAP, SERVED_VALUE

# not a setting: the most versions of one key under one name the rule walks, so up to twice
# as many for a request that reads the namespace's shadow; a key with more under a name is
# reported as cut when the walk runs off them
VERSIONS_PER_KEY = 256

# not a setting: the most namespaces one id's history is looked up in. The caller's reach
# is checked on each after the statement, so an id held by this many or more answers as
# one held by none: a cut list could leave out the namespace the caller reaches, or a
# second one it reaches
NAMESPACES_PER_ID = 16

# (agent, user_id, session_id, memory_key): one key of a namespace.
KeyId = tuple[str, str, str, str]
_KEY_COLS = "agent, user_id, session_id, memory_key"
# Where a statement takes the caller's read scope.
_SCOPE = "/*scope*/"
# Where a statement leaves out the kept sets the request does not read
# (`label_scope.unkept_and`): as an `AND` term of its `WHERE`, or as the `WHERE` of a read
# with `FINAL` that has none.
_UNKEPT = "/*unkept*/"
_UNKEPT_WHERE = "/*unkept_where*/"
# One head a key, the one a read by key serves: a key may hold a head in the namespace
# and one in each shadow the request reads, as its history holds the versions of all.
_HEAD_BY_KEY = f"ORDER BY {_KEY_COLS}, {WILDCARD_KEY_ORDER} LIMIT 1 BY {_KEY_COLS}"

# The projection names the stored text by its table (`memory.value`), so the history's
# names it by its own.
_STORED_TEXT = "memory_versions.value"
_VERSION_PROJECTION = _MEMORY_FINAL_PROJECTION.replace(
    "FROM loom.memory FINAL", "FROM loom.memory_versions FINAL"
).replace("memory.value AS value_text", f"{_STORED_TEXT} AS value_text")

# The versions at or below the record bound, newest first: a primary-key range per key.
# Every predicate is on the sort key, so PREWHERE reads the value columns of the
# matching rows only. The namespace is read by its names alone, so a version the
# request may not read is held too, with its label columns: the caller judges the
# version that decides at the bound (`app.past_time.judge`), and a hidden one hides the
# key rather than give its place to the version below it. Another person's kept version
# is no version of the key for the request: left out after `FINAL`, since the label set
# is no column of the sort key, and before the `LIMIT`. The `LIMIT` is each name's, so a
# page of one name's versions leaves the other name's read (`app.past_time.judge`).
_VERSIONS_SQL = (
    _VERSION_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
          AND version <= {k:UInt64}/*unkept_where*/
        ORDER BY version DESC
        LIMIT {per_key:UInt32} BY namespace, agent, user_id, session_id, memory_key
        """
)

# The same versions with the three value columns empty: the rule, the fence and the
# item fields read no text, so a walk of many keys leaves every version's text unread.
_TEXT_COLUMNS = _VERSION_PROJECTION[
    _VERSION_PROJECTION.index(SERVED_VALUE) : _VERSION_PROJECTION.index("confidence,")
]
_VERSIONS_NO_TEXT_SQL = _VERSIONS_SQL.replace(
    _TEXT_COLUMNS, "'' AS value, '' AS value_text, '' AS value_json,\n            "
)

# The same versions in one read for a caller that names the versions it serves: a row
# of `named` keeps its text and every other row's three value columns are empty.
_NAMED = (
    "(agent, user_id, session_id, memory_key, version)"
    " IN {named:Array(Tuple(String, String, String, String, UInt64))}"
)
_VERSIONS_NAMED_TEXT_SQL = _VERSIONS_SQL.replace(
    _TEXT_COLUMNS,
    f"""if({_NAMED}, {SERVED_VALUE}, '') AS value,
            if({_NAMED}, {_STORED_TEXT}, '') AS value_text,
            if({_NAMED}, toString(value_json), '') AS value_json,
            """,
)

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

# A key's versions lie under the namespace and, for a request that reads its derived
# shadow, under the shadow too. Each name holds one row of the key at a time, so the
# versions under one name are a line of their own, and a delete ends only its own line
# (`domain.past_time.standing_lines`): a person's delete of their kept version leaves them
# the shared version, and the tombstone a keyed write leaves on the version under the
# other name (`labels.supersede_other_name`) leaves the key to the row it wrote. Of the
# two lines, the one whose newest version the request may read stands first, then the
# one whose newest version is readable and not a delete, then the one whose newest
# version is readable and served (`reads.SERVED_ROWS`), then the newer: a read with no
# time field leaves out a head the request may not read, then a delete, and takes a
# served one first (`reads.get_by_key`), so a version the request may not read never
# stands over a version it may. A statement that reads both names judges a key at a bound by the
# line that stands there (`_shadow_stands`) and reads the key's version then from that
# line alone (`_of_line`); a statement for a request that reads no shadow reads one line,
# the namespace's.
_IN_NAMESPACE = "namespace = {ln_ns:String}"
_IN_SHADOW = "namespace != {ln_ns:String}"
# Whether the request may read a version, tested on its own label columns inside the
# aggregate (`label_scope.fill`), so each version is judged on its own row.
_READ = "/*label*/"


def _and(*tests: str) -> str:
    """`tests` joined by `AND`, those that are '' left out."""
    return " AND ".join(t for t in tests if t)


# The rule's test of a version at the record bound (`domain.past_time._counts`): stamped
# at or below it, and a judged retirement only once its `invalid_at` second had come.
_COUNTED = (
    "version <= {k:UInt64} AND (invalid_at IS NULL"
    " OR toUInt64(toUnixTimestamp(assumeNotNull(invalid_at))) * 1000000000 <= {k:UInt64})"
)
# When a version begins to count (`_COUNTED`): its stamp, or a judged retirement's
# `invalid_at` where that is later.
_EFFECTIVE = (
    "greatest(version, if(invalid_at IS NULL, toUInt64(0),"
    " toUInt64(toUnixTimestamp(assumeNotNull(invalid_at))) * 1000000000))"
)
# Of a version, whether the request may read it (4), whether it may read it and it is no
# delete (2), and whether it may read it and it is served (1), so of two names' newest
# versions the higher stands first: 0, 4, 6 or 7. The label condition is written once.
_STANDS_BITS = f"toUInt8(if({_READ}, 4 + 2 * (tombstoned_at IS NULL) + ({SERVED_ROWS}), 0))"
# A row's place among the rows of its key: its version, then its state (`_state`). A
# head is the counted row that is highest in it, so every column of a head is read from
# one row. One number, not a pair: an aggregate function compares a number in less time
# and holds it in less memory than a pair.
_ORDER = "bitOr(bitShiftLeft(toUInt128(version), 64), toUInt128({state}))"
# What the highest row in `_ORDER` and the highest in it with the state inverted differ
# in when every row of the head version has one state: the 64 bits of the state.
_ONE_STATE = "toUInt128(18446744073709551615)"


def _shadow_stands(test: str = "", order: str = "version") -> str:
    """Whether the key's line under the shadow decides among the versions that pass
    `test` (every version for ''): of each name's newest such version by `order`, the one
    the request may read, then the one it may read that is not a delete, then the one it
    may read that is served, then the newer. A name
    that holds no such version never decides. Each name's side is a pair of numbers, the
    `_STANDS_BITS` of its newest version and that version, which the statement holds in
    two numeric states rather than one state of a tuple."""

    def head(line: str) -> str:
        t = _and(test, line)
        return f"(argMaxIf({_STANDS_BITS}, {order}, {t}), maxIf(version, {t}))"

    return f"{head(_IN_SHADOW)} > {head(_IN_NAMESPACE)}"


def _of_line(aggregate: Callable[[str], str], shadow: str) -> str:
    """`aggregate`, an aggregate over the versions that pass the test it is given, over
    those of the line `shadow` (`_shadow_stands`) says decides."""
    return f"if({shadow}, {aggregate(_IN_SHADOW)}, {aggregate(_IN_NAMESPACE)})"


def _two_names(label: LabelScope, namespace: str, params: dict[str, Any]) -> bool:
    """Whether a statement of `namespace` under `label` reads the namespace's shadow beside
    it, so a key's versions may lie on two lines; its name is then bound in `params`."""
    if not label_scope.reads_shadows(label, [namespace]):
        return False
    params["ln_ns"] = namespace
    return True


class _Seed(NamedTuple):
    """A name's state at the bound the rows a replay gathers count past (`_ended`): whether
    its newest version there is one the request may read that is no delete, and that
    version (0 for none)."""

    stood: str
    version: str


def _ended(
    deletes: str = "",
    gathered: str = "",
    seeds: tuple[_Seed, _Seed] | None = None,
    versions: bool = False,
) -> str:
    """The newest delete that ended the key, of those that pass `deletes` (every delete
    for ''), by the time it counts from (`_EFFECTIVE`); 0 for none. A delete under one
    name ended the key when the other name's newest version at or below it was not one
    the request may read that is no delete, or the other name held none: a read with no
    time field, which leaves out a delete and a version the request may not read and
    serves any other (`reads.get_by_key`), then found no version. A delete stamped while
    the other name held such a version ended its own line alone.

    One array a key, of its versions in the order they count from with the deletes of a
    time after its other rows, gathered as two arrays of numbers (that time and the row's
    bits), which hold a fraction of the memory one array of tuples does: each row carries
    whether it is a delete (32), whether it lies under the shadow (16), whether it is a
    delete that passes `deletes` (8), and its `_STANDS_BITS` (whether it is readable and
    no delete is 2). Each name's bit of 2 is carried forward over the other name's rows
    (`arrayFill`), so a delete reads the other name's at its place in one pass: a sort and
    two scans of the key's versions. The sorted array is named `ended_rows`, which the
    change statement and the bounds statement read again (`_line_turned`,
    `_next_above`); with `versions`, each row carries its version third, by which those
    replays find the newer of two names that rank alike.

    A name's newest version is its newest by stamp that counts (`_line_heads`). A judged
    retirement counts from after its stamp, and the arrays gather it apart, as a tuple
    with its version (`ended_late`), to join the sort only where it becomes its name's
    newest version (`_stamp_ordered`): a name's rows are replayed in the order of their
    stamps.

    With `gathered`, the arrays hold only the rows that pass it, and `seeds` are each
    name's state at the bound the rows gathered count past (`_Seed`): the rows above a
    bound, or those in a window, beside each name's version at its start. A name that
    holds no row gathered yet at a place reads its seed."""
    bits = (
        f"toUInt8((tombstoned_at IS NOT NULL) * 32 + ({_IN_SHADOW}) * 16"
        f" + ({_and(deletes, 'tombstoned_at IS NOT NULL')}) * 8 + {_STANDS_BITS})"
    )
    on_time = _and(gathered, "ended_from = version")

    def gather(column: str, test: str = on_time) -> str:
        return f"groupArrayIf({column}, {test})"

    # Each is written once and named, as the scans after the sort read them.
    columns = [
        gather(f"({_EFFECTIVE} AS ended_from)"),
        gather(f"({bits} AS ended_bits)"),
        *([gather("version")] if versions else []),
    ]
    late = gather("(ended_from, ended_bits, version)", _and(gathered, "ended_from > version"))
    floors = ("0", "0") if seeds is None else (seeds[0].version, seeds[1].version)
    rows = (
        f"(arraySort(arrayConcat(arrayZip({', '.join(columns)}) AS ended_on_time,"
        f" {_stamp_ordered(late, floors, versions)})) AS ended_rows)"
    )

    def stood(shadow: int) -> str:
        # The bit of 2 of the name's newest row at or before each place: 1 or 0 at its
        # own rows, -1 where it held none yet.
        own = f"if(bitTest(r.2, 4) = {shadow}, toInt8(bitTest(r.2, 1)), toInt8(-1))"
        return f"arrayFill(b -> b >= 0, arrayMap(r -> {own}, ended_rows))"

    ns, shadow = "ns_stood", "shadow_stood"
    if seeds is not None:
        ns, shadow = (
            f"if(ns_stood < 0, {seeds[0].stood}, ns_stood)",
            f"if(shadow_stood < 0, {seeds[1].stood}, shadow_stood)",
        )
    return (
        f"arrayMax(arrayMap((r, ns_stood, shadow_stood) ->"
        f" if(bitTest(r.2, 3) AND if(bitTest(r.2, 4), {ns}, {shadow}) != 1, r.1, 0),"
        f" {rows}, {stood(0)}, {stood(1)}))"
    )


def _stamp_ordered(late: str, floors: tuple[str, str], versions: bool) -> str:
    """Of the judged retirements `late` gathers (`ended_late`), those that become their
    name's newest version, as rows of `ended_rows`. A judged retirement is stamped one
    above the version it retires and counts from when it was judged (`invalid_at`), which
    is later (`lifecycle.supersede_duplicates`); a version of its name stamped between the
    two, by a write that raced the resolver or one from a replica whose clock lags, is
    newer and counts first. Such a retirement is left out: one under whose time a version
    of its name stamped above it counted first, whether a version that counts from its
    stamp (`ended_on_time`), another judged retirement, or the name's version at the
    bound the rows count past (`floors`, the namespace's and the shadow's, 0 for none). A
    key holds few judged retirements, and most keys none, so each is matched against
    every row."""
    floor = f"if(bitTest(l.2, 4), {floors[1]}, {floors[0]})"
    newer = (
        "arrayExists(r -> bitTest(bitXor(r.2, l.2), 4) = 0 AND r.1 > l.3 AND r.1 <= l.1,"
        " ended_on_time)"
    )
    raced = (
        "arrayExists(q -> bitTest(bitXor(q.2, l.2), 4) = 0 AND q.3 > l.3 AND q.1 <= l.1,"
        " ended_late)"
    )
    row = "(l.1, l.2, l.3)" if versions else "(l.1, l.2)"
    return (
        f"arrayMap(l -> {row}, arrayFilter(l -> NOT ({newer} OR {raced} OR {floor} > l.3),"
        f" {late} AS ended_late))"
    )


def _line_states(seeds: tuple[str, str] = ("", "")) -> tuple[str, str]:
    """At each place of `ended_rows` (`_ended` with `versions`), the namespace's and the
    shadow's newest version as one number, its `_STANDS_BITS` above its version, so the
    higher of the two decides (`_shadow_stands`): `seeds` where a name holds no row yet,
    0 for none ('')."""

    def line(shadow: int, seed: str) -> str:
        own = (
            f"if(bitTest(r.2, 4) = {shadow},"
            " bitOr(bitShiftLeft(toUInt128(bitAnd(r.2, 7)), 64), toUInt128(r.3)), toUInt128(0))"
        )
        filled = f"arrayFill(s -> s > 0, arrayMap(r -> {own}, ended_rows))"
        return f"arrayMap(s -> if(s = 0, {seed}, s), {filled})" if seed else filled

    return line(0, seeds[0]), line(1, seeds[1])


def _line_turned(stands: str, seeds: tuple[str, str]) -> str:
    """The time from which the line `stands` names (`_shadow_stands`) has stood with no
    break, over the rows `ended_rows` holds (`_ended` with `versions`), those of a window
    in the order they count from: the row after the last place where the other line
    stood, by each name's state at each place (`_line_states`), where `seeds` are the
    namespace's and the shadow's at the window's start. The other line stood at a place
    where it outranked this one with a version the request may read that is no delete
    (`_STANDS_BITS` of 6 or 7): a row the request may not read dates the turn only where
    it ends such a version of the line it lies under, as `_next_above` dates the version
    it supersedes, and one that follows a delete of its line moves nothing the request
    may read. 0 where the other line stood at the last place."""
    ns, shadow = _line_states(seeds)
    # The other line's state at or above `stood` is a version the request may read that
    # is no delete.
    stood = "bitShiftLeft(toUInt128(6), 64)"
    other = (
        f"arrayMap((sh, ns) -> (sh > ns) != {stands} AND if({stands}, ns, sh) >= {stood},"
        f" {shadow}, {ns})"
    )
    return f"ended_rows[arrayLastIndex(x -> x, {other}) + 1].1"


def _next_above() -> str:
    """The first time above the bound that changes the version the key's lines decide,
    over every version of the key in the order they count from (`ended_rows`, `_ended`
    with `versions`): the first place above the bound where the higher of the two names'
    states (`_line_states`) differs from the one at the place before (`arrayShiftRight`),
    which is the first that differs from the one at the bound; 0 for none."""
    ns, shadow = _line_states()
    decided = f"(arrayMap((ns, sh) -> greatest(ns, sh), {ns}, {shadow}) AS line_decided)"
    changed = f"arrayMap((d, before) -> d != before, {decided}, arrayShiftRight(line_decided, 1))"
    return (
        f"ended_rows[arrayFirstIndex((c, r) -> c AND r.1 > {{k:UInt64}}, {changed}, ended_rows)].1"
    )


# One row per key over its whole range, with no value column, read by the namespace's
# names: a fact of the key's whole history, so a hidden version still counts as `high`;
# another person's kept version is no version of the key and counts for nothing
# (`label_scope.unkept_and`). `first_write` is the first write of the key's earliest
# retained life: a key deleted and written again carries a later `created_at` on its
# later versions. The two NULL columns are the head leg's, under names of their own: a
# select alias shadows the column of its name, and `tombstoned_at` here would make
# `last_delete` count nothing. `next_above` is the first time a version stamped above the
# bound counts from: under one name the first of them to count becomes the key's version,
# as it is newer than every version that counted before it.
_NEXT_ABOVE = f"minIf({_EFFECTIVE}, version > {{k:UInt64}}) AS next_above"
_BOUNDS_SQL = f"""
        SELECT 0 AS head, agent, user_id, session_id, memory_key,
               max(version) AS newest,
               maxIf(version, tombstoned_at IS NOT NULL) AS last_delete,
               {_NEXT_ABOVE},
               max(sensitivity = 'high') AS high,
               maxIf(version, startsWith(redaction_reason, {{anonymized:String}}))
                   AS anonymized_through,
               argMaxIf(redacted_at, version,
                        startsWith(redaction_reason, {{anonymized:String}})) AS anonymized_at,
               min(created_at) AS first_write,
               argMax((toStringCutToZero(content_sha256), status), version) AS newest_state,
               NULL AS head_tombstoned_at, NULL AS head_expires_at
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {{ids:Array(Tuple(String, String, String, String))}}/*scope*//*unkept*/
        GROUP BY agent, user_id, session_id, memory_key
        """

# The columns of a head that the head check and the pick of one head a key read.
_HEAD_COLS = "version, created_at, tombstoned_at, expires_at, status"


def _heads_taken(keyed: str, history_keys: str, unkept: str) -> str:
    """The head of each row key (a namespace and a key) of `loom.memory` that `keyed`
    names, one row a row key in the key's columns and `_HEAD_COLS`. `keyed` and
    `history_keys` test the sort key's columns alone, so each holds for every version of a
    row key alike, and `history_keys` names at least the row keys `keyed` does.

    A row key's head is its newest row, unless the request leaves that row out as another
    person's kept version (`unkept`, the request's `label_scope.unkept_and`). Such a row
    key's head is its newest version in the history the request does not leave out, the
    head that row key would hold had the kept version never been written. Either head is
    judged under the whole label condition after it is taken: one the request may not read
    leaves its row key out, so a hidden version that is not kept still hides its key when
    it is the newest the request does not leave out. The kept version's holder reads the
    kept set, so its head is the kept version.

    A row key whose history holds no version at or above its newest row is behind it and is
    left out too: a version the history lacks may delete what it holds. A write cut off
    between its row and its history row below a kept head that the history holds is not
    seen: the history's newest version the request does not leave out stands in for it, so
    a delete the history lacks there serves the version below it, where a namespace that
    never held the kept version drops the key (`app.past_time.head_verdict`). The history
    is read only for the shadow's row keys that `history_keys` names whose newest row the
    request leaves out, which a subquery over those heads names: `history_keys` is a
    cheaper test than `keyed` where `keyed` holds a subquery of its own, which would
    otherwise run twice. So a kept head also makes the statement read its row key's history
    again. The term is tested twice, over both reads at once and in that subquery, which
    reads `loom.memory` on its own. Each test is a `has` over the bound sets
    (`ch_params.one_of_unfolded`), which builds no set; only a capped shadow whose sets are
    stored in ClickHouse runs the term's subquery over `loom.label_sets` in each."""
    return f"""
            SELECT {_KEY_COLS}, picked.1 AS version, picked.2 AS created_at,
                   picked.3 AS tombstoned_at, picked.4 AS expires_at, picked.5 AS status
            FROM (
                SELECT namespace, {_KEY_COLS},
                       argMaxIf(({_HEAD_COLS}, readable), version, NOT left_out) AS picked,
                       max(stored) AS has_stored,
                       maxIf(version, stored AND left_out) AS stored_left_out,
                       maxIf(version, NOT stored) AS held
                FROM (
                    SELECT *, NOT (1{unkept}) AS left_out
                    FROM (
                        SELECT 1 AS stored, namespace, {_KEY_COLS}, {_HEAD_COLS},
                               label_set_id, /*label*/ AS readable
                        FROM loom.memory FINAL
                        PREWHERE {keyed}
                        UNION ALL
                        SELECT 0 AS stored, namespace, {_KEY_COLS}, {_HEAD_COLS},
                               label_set_id, /*label*/ AS readable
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
                HAVING has_stored AND picked.6 AND stored_left_out <= held
            )"""


# The heads of the asked keys, as the heads leg reads them.
_ASKED_HEADS = (
    "org = {org:String} AND /*key*/ AND (agent, user_id, session_id, memory_key)"
    " IN {ids:Array(Tuple(String, String, String, String))}/*scope*/"
)

# The head of each key, which decides whether its history may be served, in the columns
# of the bounds leg: `newest` is the head's version and `first_write` its `created_at`. A
# head the request may not read is absent, so its key is dropped, and of a key's heads in
# the namespace and the shadows the request reads the leg keeps one (`_HEAD_BY_KEY`). A
# request that reads the shadow takes the heads leg below instead (`_bounds_legs`).
_HEADS_LEG_SQL = f"""
        UNION ALL
        SELECT 1 AS head, agent, user_id, session_id, memory_key,
               version AS newest, 0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, tombstoned_at, expires_at
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {{ids:Array(Tuple(String, String, String, String))}}/*scope*/
        WHERE /*label*/
        {_HEAD_BY_KEY}
        """

# The heads leg of a request that reads the shadow, where a row key's newest row can be
# another person's kept version: its row keys' heads are `_heads_taken`'s.
_HEADS_TAKEN_LEG_SQL = f"""
        UNION ALL
        SELECT 1 AS head, agent, user_id, session_id, memory_key,
               version AS newest, 0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, tombstoned_at, expires_at
        FROM ({_heads_taken(_ASKED_HEADS, _ASKED_HEADS, _UNKEPT)}
        )
        {_HEAD_BY_KEY}
        """

# The namespace's directory row, which sets the retention window, in the columns of the
# bounds leg: `newest` is its `retention_days`, else its org's default, and `first_write`
# its `created_at`. The row is read by its whole sort key. The LIMIT is this leg's alone.
_DIRECTORY_LEG_SQL = """
        SELECT 2 AS head, '' AS agent, '' AS user_id, '' AS session_id, '' AS memory_key,
               if(retention_days > 0, retention_days,
                  (SELECT any(retention_days) FROM loom.org_retention FINAL
                   WHERE org = {org:String})) AS newest,
               0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, NULL AS head_tombstoned_at, NULL AS head_expires_at
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        LIMIT 1
        """

# The legs above for a request that reads the namespace's shadow (`_two_names`), where the
# key's lines decide (`_shadow_stands`): `last_delete` stays the newest delete under either
# name, which a deleted head must be (`app.past_time.head_verdict`); `key_delete` is the
# newest that ended the key (`_ended`), and `ns_delete` and `shadow_delete` each name's
# newest; `newest_state` is of the newest version of the line that stands, and
# `next_above` (`_next_above`) is the first time above the bound that changes the version
# the lines decide, which reads the rows `key_delete` sorts. The other two legs answer 0
# in the three added columns, and the heads leg is `_HEADS_TAKEN_LEG_SQL`, since such a
# request is the one whose row key's newest row can be a kept version it does not read.
_LINE_COLUMNS = "0 AS key_delete, 0 AS ns_delete, 0 AS shadow_delete, "
_LINE_BOUNDS_SQL = _BOUNDS_SQL.replace(
    _NEXT_ABOVE,
    f"{_ended(versions=True)} AS key_delete,\n"
    f"               maxIf(version, tombstoned_at IS NOT NULL AND {_IN_NAMESPACE}) AS ns_delete,\n"
    f"               maxIf(version, tombstoned_at IS NOT NULL AND {_IN_SHADOW}) AS shadow_delete,\n"
    f"               {_next_above()} AS next_above",
).replace(
    "argMax((toStringCutToZero(content_sha256), status), version) AS newest_state",
    _of_line(
        lambda line: f"argMaxIf((toStringCutToZero(content_sha256), status), version, {line})",
        _shadow_stands(),
    )
    + " AS newest_state",
)
_LINE_HEADS_LEG_SQL = _HEADS_TAKEN_LEG_SQL.replace(
    "0 AS last_delete, ", "0 AS last_delete, " + _LINE_COLUMNS
)
_LINE_DIRECTORY_LEG_SQL = _DIRECTORY_LEG_SQL.replace(
    "0 AS last_delete, ", "0 AS last_delete, " + _LINE_COLUMNS
)


def _bounds_legs(two: bool) -> tuple[str, str, str]:
    """The bounds, heads and directory legs, for a request that reads the shadow (`two`)
    or the namespace alone."""
    if two:
        return _LINE_BOUNDS_SQL, _LINE_HEADS_LEG_SQL, _LINE_DIRECTORY_LEG_SQL
    return _BOUNDS_SQL, _HEADS_LEG_SQL, _DIRECTORY_LEG_SQL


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

    newest: int
    # The newest delete of the key under either name; None when there is none.
    last_delete: int | None
    # The newest delete that ended the key (`_ended`): not one stamped while the key's
    # version under the other name was served. None when there is none.
    key_delete: int | None
    # The first time above the record bound that changes the version the key's names
    # decide, as the time a version counts from (`_next_above`), and the newest version
    # an expiry anonymized; None when there is none.
    next_above: int | None
    anonymized_through: int | None
    # Any version of the key is labelled `high`.
    high: bool
    first_write: datetime
    # The content hash and status of the version a read with no time field serves: the
    # newest of the name whose line stands (`_shadow_stands`).
    newest_sha256: str
    newest_status: str
    # When the expiry anonymized `anonymized_through`; None when there is none.
    anonymized_at: datetime | None = None
    # Each name's newest delete, for a read of two names; empty for a read of one, whose
    # newest delete is `last_delete`.
    name_deletes: tuple[tuple[str, int | None], ...] = ()

    def retains(self, namespace: str, version: int) -> bool:
        """Whether a delete under `namespace`, the name a version of the key is stored
        under, is at or above `version`: the version is then retained history of its
        line. A name the read did not tell apart takes the newest delete of either."""
        newest = dict(self.name_deletes).get(namespace, self.last_delete)
        return newest is not None and newest >= version


@dataclass(frozen=True, slots=True)
class Head:
    """The head of one key, as the head check reads it."""

    version: int
    tombstoned_at: datetime | None
    expires_at: datetime | None
    created_at: datetime


def _key_id(row: Any) -> KeyId:
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


def _base(org: str, ids: Sequence[KeyId]) -> dict[str, Any]:
    return {"org": org, "ids": [tuple(i) for i in ids]}


async def scope_filled(
    sql: str,
    scope: ReadFilters,
    params: dict[str, Any],
    *,
    org: str,
    namespace: str,
    label: LabelScope | None = None,
) -> str:
    """`sql` with the caller's read scope at `/*scope*/`, the request's label condition of
    `namespace` at its places (`label_scope.fill`), and the kept sets it does not read left
    out at `/*unkept*/`, or as a `WHERE` at `/*unkept_where*/` (`label_scope.unkept_and`).
    `label` is the request's scope of `namespace` when the caller has read it."""
    label = label or await label_scope.scope(org, [namespace])
    sql = sql.replace(_SCOPE, scope_and(scope, params))
    if _UNKEPT in sql or _UNKEPT_WHERE in sql:
        unkept = label_scope.unkept_and(label, namespace, params)
        where = "\n        WHERE " + unkept.removeprefix(" AND ") if unkept else ""
        sql = sql.replace(_UNKEPT, unkept).replace(_UNKEPT_WHERE, where)
    return label_scope.fill(sql, label, params)


async def versions_at(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    text: bool = True,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """Each key's versions at or below `record_ns`, newest first, at most
    `VERSIONS_PER_KEY` of them under each name, those the request may not read too; a key
    with none is absent. With `text` off every row has an empty value: the caller reads
    the text of the versions it serves with `version_rows`."""
    if not ids:
        return {}
    ch = ch or _default_client()
    params = {**_base(org, ids), "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    sql = await scope_filled(
        _VERSIONS_SQL if text else _VERSIONS_NO_TEXT_SQL,
        scope,
        params,
        org=org,
        namespace=namespace,
    )
    out: dict[KeyId, list[MemoryRow]] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        out.setdefault(_key_id(r), []).append(_hydrate(r))
    return out


async def versions_naming(
    org: str,
    namespace: str,
    named: Sequence[tuple[KeyId, int]],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """The versions at or below `record_ns` of each key `named` names a version of,
    newest first, at most `VERSIONS_PER_KEY` a key under each name, those the request may
    not read too, in one read: a version of `named` is whole, with its text, and every
    other has an empty value. A key named at version 0 alone has no version read whole.
    A key with none is absent, and a named version the list does not reach is not in it."""
    of_key: dict[KeyId, list[int]] = {}
    for key, version in named:
        of_key.setdefault(key, []).append(int(version))
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    sql = await scope_filled(_VERSIONS_NAMED_TEXT_SQL, scope, params, org=org, namespace=namespace)
    out: dict[KeyId, list[MemoryRow]] = {}
    # A key travels with the versions named of it, so no slice names a key twice.
    for keys in chunks_multi(
        list(of_key),
        widths=lambda key: (
            rendered_width(key),
            sum(rendered_width((*key, v)) for v in of_key[key]),
        ),
    ):
        named_here = [(*key, v) for key in keys for v in of_key[key]]
        for r in await ch.query_all(sql, params | {"ids": keys, "named": named_here}):
            out.setdefault(_key_id(r), []).append(_hydrate(r))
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
    if not versions:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ids": [(*key, int(version)) for key, version in versions],
    }
    sql = await scope_filled(_VERSION_ROWS_SQL, scope, params, org=org, namespace=namespace)
    return {
        (_key_id(r), int(r["version"])): _hydrate(r)
        for r in await query_all_sliced(ch, sql, params, "ids")
    }


# not a setting: the most versions of one key under one identity a ladder names; a key
# with more is reported as cut
LADDER_VERSIONS = 512

# Every version of each key, under every identity that holds it, with no value column.
# A receipt names a key and no identity, so the inner read names the identities that
# hold each key from the table's `by_key` projection, which is sorted by the key: it
# reads each key's range. It runs without FINAL, which no projection serves, and only
# names identities: every version comes from the outer read, a primary-key range an
# identity and key, as every other read of the history reads it. Both read the
# namespace by its names alone: the ladder only names versions, and each one a receipt
# matches is read again and judged by its own label columns (`app.past_time.
# read_versions`), so a hidden version is never stood in for by the one below it.
# Another person's kept version is no version of the key (`label_scope.unkept_and`): the
# outer read leaves it out after `FINAL`, before the `LIMIT`, so it is not listed above
# the version a run was served, nor takes a place in a cut list.
_LADDER_SQL = """
        SELECT agent, user_id, session_id, memory_key, version,
               toStringCutToZero(content_sha256) AS sha256
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND /*key*/
                AND memory_key IN {keys:Array(String)}/*scope*/
          )/*scope*//*unkept_where*/
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY agent, user_id, session_id, memory_key
        """

# Today's row of each key, a live one, whole: a primary-key range a key.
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
) -> tuple[dict[str, list[tuple[KeyId, int, str]]], dict[str, int]]:
    """The versions the history holds of each of `memory_keys`, newest first, each as
    its identity, its version stamp and its stored content hash, with no text; and, for
    each key an identity holds more than `LADDER_VERSIONS` versions of, the lowest
    version its list names (the highest such, when several identities' lists of the key
    are cut): a version below it may be held and not listed. A key the history holds no
    version of is absent. A version the request may not read is listed too: the caller
    reads the versions it serves under the label condition. Another person's kept version
    is not (`label_scope.unkept_and`)."""
    if not memory_keys:
        return {}, {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": list(memory_keys),
        "per": LADDER_VERSIONS + 1,
    }
    sql = await scope_filled(_LADDER_SQL, scope, params, org=org, namespace=namespace)
    out: dict[str, list[tuple[KeyId, int, str]]] = {}
    listed: dict[KeyId, list[int]] = {}
    cut: dict[str, int] = {}
    for r in await query_all_sliced(ch, sql, params, "keys"):
        key_id = _key_id(r)
        versions = listed.setdefault(key_id, [])
        if len(versions) >= LADDER_VERSIONS:
            cut[key_id[3]] = max(cut.get(key_id[3], 0), versions[-1])
            continue
        versions.append(int(r["version"]))
        out.setdefault(key_id[3], []).append((key_id, versions[-1], str(r["sha256"])))
    return out, cut


async def rows_today(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, MemoryRow]:
    """Today's row of each of `ids` inside `scope`, whole and with its text; a key that
    is deleted or holds no row is absent. Under the Postgres authority the rows are the
    authority's heads."""
    if not ids:
        return {}
    if pg.enabled():
        label = await label_scope.scope(org, [namespace])
        found = await pg_memory.heads_by_keys([(org, namespace, *i) for i in ids])
        rows = [_hydrate(raw) for raw in found.values()]
        return {
            (r.agent, r.user_id, r.session_id, r.memory_key): r
            for r in rows
            if row_in_read_scope(scope, r.user_id, r.session_id) and label_scope.admits(r, label)
        }
    ch = ch or _default_client()
    params = _base(org, ids)
    sql = await scope_filled(_TODAY_SQL, scope, params, org=org, namespace=namespace)
    return {_key_id(r): _hydrate(r) for r in await query_all_sliced(ch, sql, params, "ids")}


def _key_bounds(r: Any, namespace: str, two: bool) -> KeyBounds:
    """The bounds of one row of the bounds leg, for a request that reads the namespace's
    shadow (`two`, `_LINE_BOUNDS_SQL`) or the namespace alone."""
    sha, status = r["newest_state"]
    # maxIf, minIf and arrayMax answer 0 when no row matched
    last_delete = int(r["last_delete"]) or None
    return KeyBounds(
        newest=int(r["newest"]),
        last_delete=last_delete,
        key_delete=(int(r["key_delete"]) or None) if two else last_delete,
        next_above=int(r["next_above"]) or None,
        anonymized_through=int(r["anonymized_through"]) or None,
        high=bool(r["high"]),
        first_write=r["first_write"],
        newest_sha256=str(sha),
        newest_status=str(status),
        anonymized_at=r["anonymized_at"],
        name_deletes=(
            (
                (namespace, int(r["ns_delete"]) or None),
                (naming.shadow_of(namespace), int(r["shadow_delete"]) or None),
            )
            if two
            else ()
        ),
    )


def _head(r: Any) -> Head:
    return Head(
        version=int(r["newest"]),
        tombstoned_at=r["head_tombstoned_at"],
        expires_at=r["head_expires_at"],
        created_at=r["first_write"],
    )


# A head and its status: what the pick of one head a key orders by.
_StatusedHead = tuple[Head, str]


# The `head` of a row of `_authority_heads_taken` whose pick the request may not read, or
# that holds no version the request does not leave out (`newest` 0).
_UNREAD_PICK = 3


def _authority_heads_taken(params: dict[str, Any], kept: Sequence[tuple[KeyId, int]]) -> str:
    """A leg of the bounds statement of a request that reads the shadow (`_LINE_BOUNDS_SQL`),
    in the columns of its heads leg: for each key of `kept`, whose head under the Postgres
    authority is another person's kept version in the shadow, the newest version of its row
    key in the history that the request does not leave out, as `_heads_taken` picks it,
    with its status as the second part of `newest_state`. `head` is 1 where the request may
    read the pick and `_UNREAD_PICK` where it may not or where the history holds no such
    version (`newest` 0), so a revision the history lacks above it can still stand for the
    row key (`_authority_bounds_and_heads`). The version beside each key is the least
    version its history must hold: a key whose history holds no version at or above it
    gives no row, as there, and so does one whose history holds no version. The keys are
    bound as a table in `params` (`bound_rows`, one empty chunk for none), so the leg is the
    same whether any key is kept or not, but for how many parameters bind the keys past one
    form field of them, which the `arrayConcat` of their chunks names."""
    rows = bound_rows(
        params,
        "authority_kept",
        ("agent", "user_id", "session_id", "memory_key", "version"),
        ("String", "String", "String", "String", "UInt64"),
        [(*key, int(version)) for key, version in kept],
    )
    return f"""
        UNION ALL
        SELECT toUInt8(if(picked.6, 1, {_UNREAD_PICK})) AS head, {_KEY_COLS},
               picked.1 AS newest, 0 AS last_delete,
               {_LINE_COLUMNS}0 AS next_above, 0 AS high, 0 AS anonymized_through,
               NULL AS anonymized_at, picked.2 AS first_write,
               ('', toString(picked.5)) AS newest_state,
               picked.3 AS head_tombstoned_at, picked.4 AS head_expires_at
        FROM (
            SELECT {_KEY_COLS},
                   argMaxIf(({_HEAD_COLS}, /*label*/), version, 1{_UNKEPT}) AS picked,
                   max(version) AS held
            FROM loom.memory_versions FINAL
            PREWHERE org = {{org:String}} AND namespace = {{uk_shadow:String}}
              AND ({_KEY_COLS})
                  IN {{ids:Array(Tuple(String, String, String, String))}}/*scope*/
              AND ({_KEY_COLS}) IN (SELECT {_KEY_COLS} FROM ({rows}))
            GROUP BY {_KEY_COLS}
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
) -> tuple[dict[KeyId, KeyBounds], dict[KeyId, _KeptLine]]:
    """`KeyBounds` of each key, and with `kept` (`_authority_kept`) the head the history
    gives each key of it (`_authority_heads_taken`)."""
    params = {**_base(org, ids), "k": int(record_ns), "anonymized": ANONYMIZED_REASON}
    two = _two_names(label, namespace, params)
    sql = _bounds_legs(two)[0]
    if kept is not None:
        sql += _authority_heads_taken(params, kept)
    sql = await scope_filled(sql, scope, params, org=org, namespace=namespace, label=label)
    bounds: dict[KeyId, KeyBounds] = {}
    taken: dict[KeyId, _KeptLine] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        if leg := int(r["head"]):
            head = (_head(r), str(r["newest_state"][1])) if leg != _UNREAD_PICK else None
            taken[_key_id(r)] = _KeptLine(int(r["newest"]), head)
        else:
            bounds[_key_id(r)] = _key_bounds(r, namespace, two)
    return bounds, taken


class _KeptLine(NamedTuple):
    """The newest version of a kept row key that the request does not leave out, in the
    history or among the revisions it lacks: its version, 0 for none, and it as a head with
    its status, None for none or where the request may not read it."""

    version: int
    head: _StatusedHead | None


class _AuthorityKept(NamedTuple):
    """`_authority_kept`'s answer: each key whose head in the shadow is another person's
    kept version, with the least version its history must hold, and of those whose history
    lacks a revision the request does not leave out, the newest such revision."""

    heads: list[tuple[KeyId, int]]
    undelivered: dict[KeyId, _KeptLine]


def _undelivered_head(revision: Mapping[str, Any], shadow: str, label: LabelScope) -> _KeptLine:
    """A revision the history lacks (`pg_memory.heads_with_undelivered`), its times a stored
    row's text (`pg_memory.DATETIME_COLS`: ISO, naive UTC), judged under `label` as a head
    of `shadow` is (`label_scope.admits`)."""
    version = int(revision["version"])
    if not label_scope.admits({**revision, "namespace": shadow}, label):
        return _KeptLine(version, None)

    def at(field: str) -> datetime | None:
        text = revision[field]
        return None if text is None else datetime.fromisoformat(text)

    created_at = datetime.fromisoformat(revision["created_at"])
    head = Head(version, at("tombstoned_at"), at("expires_at"), created_at)
    return _KeptLine(version, (head, str(revision["status"])))


async def _authority_kept(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters, label: LabelScope
) -> _AuthorityKept | None:
    """Each key of `ids` inside `scope` whose head in the shadow under the Postgres
    authority is another person's kept version: its label set is one of the shadow's kept
    sets the request does not read (`label_scope.kept_unread`). None when the request reads
    no set of the shadow, and so none of its rows. One statement for each
    `pg_memory.KEPT_KEYS_MAX` of the keys reads the shadow's heads of the keys inside
    `scope` under those sets, sent whether any is kept, and reads the journal rows of the
    keys and the delivery of each whenever there is such a set, whatever the keys hold, so
    neither the statements nor what they read depend on a kept head. A kept set the loader
    did not reach (a shadow read short, a set stored since the request's copy was loaded) is
    not among them: such a head stays one the request may not read, and its key has no head
    there, which fails closed.

    The same statement reads each revision of those row keys whose memory row the history
    lacks, owed or parked (`pg_memory.heads_with_undelivered`). Beside each key is the
    least version its history must hold: the kept head's, or 0 where the kept head's own
    revision is among those, since every revision the history lacks is then listed. Of
    them, the newest the request does not leave out is `undelivered`: where it is above the
    history's head, it is the row key's head, as it is in a namespace that never held the
    kept version, so an undelivered delete drops the key and an undelivered write answers
    that the history is behind (`app.past_time.head_verdict`), and one the request may not
    read leaves the row key no head, as a head it may not read does there. One under a kept
    set the request does not read is one that namespace lacks too, and changes nothing."""
    if not label_scope.reads_shadows(label, [namespace]):
        return None
    unread = label_scope.kept_unread(label, namespace)
    shadow = naming.shadow_of(namespace)
    heads: list[tuple[KeyId, int]] = []
    undelivered: dict[KeyId, _KeptLine] = {}
    for head in await pg_memory.heads_with_undelivered(
        org, shadow, ids, sorted(unread), scope=scope
    ):
        version, revisions = int(head["version"]), head["undelivered"]
        owed = any(int(r["version"]) == version for r in revisions)
        heads.append((_key_id(head), 0 if owed else version))
        lacking = [r for r in revisions if int(r["label_set_id"] or 0) not in unread]
        if lacking:
            newest = max(lacking, key=lambda r: int(r["version"]))
            undelivered[_key_id(head)] = _undelivered_head(newest, shadow, label)
    return _AuthorityKept(sorted(heads), undelivered)


async def _authority_heads(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters, label: LabelScope
) -> dict[KeyId, MemoryRow]:
    """The Postgres authority's heads, as rows: of each key's heads in the namespace and
    the shadows the request reads, inside `scope`, the one a read by key serves, as the
    heads leg keeps it (`_HEAD_BY_KEY`). `label` is the request's scope of `namespace`.
    They are read under the live heads' condition, which names the writer, so it lets in a
    kept version its holder reads on its own rows alone (`own`, `own_only`) and a version
    an open publication request names, where `unkept_and` leaves both out of the history:
    such a head is above the history's newest version, and the key answers `pending`,
    where the heads leg would serve the shared version."""
    found = await pg_memory.served_key_heads(
        org, ids, label=label, scope=scope, include_tombstoned=True
    )
    return {key: _hydrate(raw) for key, raw in found.items()}


def _served_first(heads: Sequence[_StatusedHead]) -> Head:
    """Of one key's heads, at least one, the one a read by key serves
    (`reads.WILDCARD_KEY_ORDER`): a served one (undeleted, of a served status) first, then
    the newest, then the latest written."""

    def order(statused: _StatusedHead) -> tuple[bool, int, datetime]:
        head, status = statused
        served = head.tombstoned_at is None and status in served_statuses()
        return served, head.version, as_aware_utc(head.created_at)

    return max(heads, key=order)[0]


async def _authority_bounds_and_heads(
    ch: _CHClient,
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    scope: ReadFilters,
) -> tuple[dict[KeyId, KeyBounds], dict[KeyId, Head]]:
    """`bounds_and_heads` under the Postgres authority: the shadow's kept heads
    (`_authority_kept`) and the bounds statement first, then the authority's heads, as the
    bounds were read before the heads; of the authority's head of a key and the head the
    history gives it, the one a read by key serves. The history's head of a kept row key
    gives way to a newer revision of it that the history lacks
    (`_AuthorityKept.undelivered`), as one name's newer head does, whether the request may
    read the history's head or not, and a kept row key whose history holds no version the
    request does not leave out has the newest such revision as its head, or none. A kept
    row key whose history is behind its head with no delivery owing the versions between
    has no head, whatever revision it lacks: what the history lacks there is not known."""
    label = await label_scope.scope(org, [namespace])
    found = await _authority_kept(org, namespace, ids, scope, label)
    kept = None if found is None else found.heads
    bounds, taken = await _bounds(ch, org, namespace, ids, record_ns, scope, label=label, kept=kept)
    authority = {
        key: (Head(int(row.version), row.tombstoned_at, row.expires_at, row.created_at), row.status)
        for key, row in (await _authority_heads(org, namespace, ids, scope, label)).items()
    }
    least = {} if found is None else dict(found.heads)
    undelivered = {} if found is None else found.undelivered

    def kept_line(key: KeyId) -> _StatusedHead | None:
        line = taken.get(key)
        if line is None:
            if least.get(key) != 0:
                return None
            line = _KeptLine(0, None)
        newer = undelivered.get(key)
        if newer is not None and newer.version >= line.version:
            return newer.head
        return line.head

    heads: dict[KeyId, Head] = {}
    for key in {*authority, *least}:
        line = [h for h in (authority.get(key), kept_line(key)) if h is not None]
        if line:
            heads[key] = _served_first(line)
    return bounds, heads


async def bounds_and_heads(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[KeyId, KeyBounds], dict[KeyId, Head], Registration | None]:
    """`KeyBounds` of each key the history holds a version of, the head of each key, a
    deleted one too, and the namespace's directory row; a key with no head row has no
    head, and a namespace that was never registered no row. One statement reads the
    three, each leg by its own key; with no key asked it is the directory leg alone.
    Under the Postgres authority the heads are the authority's, read apart, and the
    directory is not read: no memory window applies there.

    For a request that reads a set of the shadow, a row key whose head is another person's
    kept version takes its head from the history (`_heads_taken`). On ClickHouse the heads
    leg does that in the same statement. Under the Postgres authority one more statement
    for each `pg_memory.KEPT_KEYS_MAX` of the keys reads the shadow's heads of those keys
    first (`_authority_kept`), with the revisions the history lacks; the bounds statement
    then takes the history's head of each kept one (`_authority_heads_taken`), or the newest
    revision of the row key the history lacks, owed or parked, where it is newer, and of
    that head and the authority's head of the key the read serves one (`_served_first`)."""
    ch = ch or _default_client()
    if pg.enabled():
        if not ids:
            return {}, {}, None
        return (*await _authority_bounds_and_heads(ch, org, namespace, ids, record_ns, scope), None)
    two = False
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
        two = _two_names(label, namespace, params)
        bounds_leg, heads_leg, directory_leg = _bounds_legs(two)
        sql = await scope_filled(
            bounds_leg + heads_leg + "UNION ALL" + directory_leg,
            scope,
            params,
            org=org,
            namespace=namespace,
            label=label,
        )
        rows = await query_all_sliced(ch, sql, params, "ids")
    bounds: dict[KeyId, KeyBounds] = {}
    heads: dict[KeyId, Head] = {}
    registration: Registration | None = None
    for r in rows:
        leg = int(r["head"])
        if leg == 2:
            registration = Registration(int(r["newest"]), r["first_write"])
        elif leg:
            heads[_key_id(r)] = _head(r)
        else:
            bounds[_key_id(r)] = _key_bounds(r, namespace, two)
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
    # None for a list about a world time: every key whose head at the bound is not a
    # delete is a candidate, and the rule judges each over its versions.
    head: HeadFilters | None = None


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


def fenced_and(users: Sequence[str], params: dict[str, Any], *, unkept: str) -> str:
    """The predicate that leaves out what the fence of a user erasure drops
    (`app.past_time.Fence.drops`): the versions of `users`, lowercased, and every key of
    the namespace that holds a version a consolidation wrote, which may hold any user's
    text, whatever version a reader may see. Its parameter is set in `params`, which
    name the org; the namespace is the caller's `/*key*/`, the names alone of its label
    condition (`label_scope.fill`), less `unkept`, the caller's
    `label_scope.unkept_and`: the read by key judges the versions it read, which leave
    out another person's kept versions, so a consolidated one of those drops no key here
    either. Empty for no user."""
    if not users:
        return ""
    params["fenced"] = list(users)
    return f"""
          AND lower(user_id) NOT IN {{fenced:Array(String)}}
          AND ({_KEY_COLS}) NOT IN (
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE org = {{org:String}} AND /*key*/
                AND has(tags, 'consolidated'){unkept})"""


def extractor_fenced_and(fenced: bool, params: dict[str, Any]) -> str:
    """The predicate that leaves out what the fence of a speaker erasure drops
    (`app.past_time.Fence.drops`): the keys the decision extractor writes, under its agent
    with no user and no session. Its parameter is set in `params`. Empty when `fenced` is
    false."""
    if not fenced:
        return ""
    params["fenced_agent"] = EXTRACTOR_AGENT
    return """
          AND NOT (agent = {fenced_agent:String} AND user_id = '-' AND session_id = '-')"""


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


def _head_of(column: str, order: str) -> str:
    """`column` of the key's newest counted version. Where rows share that version, the
    one with the highest `order`, so every column is read from one row."""
    return f"argMaxIf({column}, (version, {order}), {_COUNTED})"


def _reduction_params(
    query: ScopeQuery, record_ns: int, since_s: int, margin_s: int
) -> dict[str, Any]:
    """The parameters every reduction of a scope binds."""
    return {
        "org": query.org,
        "k": int(record_ns),
        "k_settle": int(record_ns) // 1_000_000_000 + int(settle_seconds()) + 1,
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

    The mirror is read without `FINAL`: over unmerged parts, `FINAL` costs the statement
    a tenth more time to four times as much by the scope's size (the module docstring
    has the figures). Two rows may share a key and a version with different state, so a
    key whose head version holds rows that differ in a column the statement
    judges a head by (`head_differs`, over `_state` of the columns `query.head` tests)
    is returned whatever its head passes: the caller judges it over the versions it
    reads with `FINAL`. The namespace is read by the names of `label` alone, less the kept
    sets it does not read (`label_scope.unkept_and`): the versions of a key it names are
    read again under the whole condition. Where those names are the namespace and its
    shadow, the head is that of the name whose line stands at the bound (`_shadow_stands`),
    so a delete under one name with the other name's version standing is no head, and a
    key whose standing line turns on which of a version's rows the mirror keeps is
    `head_differs`."""
    params = _reduction_params(query, record_ns, since_s, margin_s)
    params["page"] = int(limit)
    two = _two_names(label, query.namespace, params)
    where = _key_filters(query, scope, params)
    where += label_scope.unkept_and(label, query.namespace, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    where += _UNFENCED
    heads = {"head_version": "version", "head_deleted": "isNotNull(tombstoned_at)"}
    having = ["counted_rows > 0", "NOT head_deleted"]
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
    passes = " AND ".join(having[1:])
    if not two:
        columns = ",\n               ".join(
            f"{_head_of(c, state)} AS {name}" for name, c in (heads | tested).items()
        )
        differs = f"{_head_of(state, state)} != {_head_of(state, f'bitNot({state})')}"
    else:
        # Each head column of the line that stands (`line_shadow`), under an order of one
        # number (`_ORDER`): a row's place, highest (`row_high`) or with its state inverted
        # (`row_low`), each written once and named. Which line stands can turn on the row a
        # version's duplicates resolve to too: the line of the lowest rows differs from
        # that of the highest.
        high = f"({_ORDER.format(state=f'({state} AS row_state)')} AS row_high)"
        low = f"({_ORDER.format(state='bitNot(row_state)')} AS row_low)"

        def head_of(column: str) -> str:
            # `column` of the head of the line that stands.
            return _of_line(
                lambda line: f"argMaxIf({column}, row_high, {_COUNTED} AND {line})",
                "line_shadow",
            )

        columns = ",\n               ".join(
            [f"{_shadow_stands(_COUNTED, high)} AS line_shadow"]
            + [f"{head_of(c)} AS {name}" for name, c in (heads | tested).items()]
        )
        highest = _of_line(lambda line: f"maxIf(row_high, {_COUNTED} AND {line})", "line_shadow")
        lowest = (
            f"if(line_shadow, maxIf({low}, {_COUNTED} AND {_IN_SHADOW}),"
            f" maxIf(row_low, {_COUNTED} AND {_IN_NAMESPACE}))"
        )
        differs = (
            f"(bitXor({highest}, {lowest}) != {_ONE_STATE})"
            f" OR (line_shadow != ({_shadow_stands(_COUNTED, 'row_low')}))"
        )
    sql = f"""
        SELECT {_KEY_COLS},
               {columns},
               {differs} AS head_differs,
               countIf({_COUNTED}) AS counted_rows
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/{where}
          AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
        GROUP BY {_KEY_COLS}
        HAVING counted_rows > 0 AND (head_differs OR ({passes}))
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        """
    return label_scope.fill(sql, label, params), params


@dataclass(frozen=True, slots=True)
class ReducedKey:
    """One key the reduction returned."""

    key: KeyId
    # The key's version that stands at the bound: under two names, of the line that stands.
    head_version: int
    # Rows of that version differ in state: the reduction did not test the key's head.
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
    ch: _CHClient | None = None,
) -> list[ReducedKey]:
    """The first `limit` keys `scope_reduction` returns after `after`."""
    ch = ch or _default_client()
    sql, params = scope_reduction(
        query,
        record_ns,
        scope=scope,
        label=await label_scope.scope(query.org, [query.namespace]),
        after=after,
        limit=limit,
        since_s=since_s,
        margin_s=margin_s,
    )
    return [
        ReducedKey(_key_id(r), int(r["head_version"]), bool(r["head_differs"]))
        for r in await ch.query_all(sql, params)
    ]


# The most heads with no history one read names; a scope that holds more counts this
# many keys in its `pending` gap.
# not a setting: bounds what one request holds of the heads the history lacks
HEADS_BEHIND_MAX = 1000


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
    ch: _CHClient | None = None,
) -> dict[KeyId, Head]:
    """The heads of `query`'s scope whose key the history holds no row of, in key order
    after `after` and up to `up_to`, at most `HEADS_BEHIND_MAX` of them: what a write
    cut off between the head and its history row leaves. `scope_reduction` names keys
    from the history alone, so it names none of these. With `keeps`, only the heads
    whose row it keeps, by the row's namespace, label set and writer.

    A deleted head is left out, and so are a head first written later than the settle
    window after the bound, as the reduction leaves its partition out, and the keys of
    a user under an unfinished erasure (`_UNFENCED`). One statement, over the scope's
    range of the heads and of the history. The heads are ClickHouse's under either
    authority: the question is which key of its head table its history lacks.

    The key columns are the sort key's, so ClickHouse would build the set of the
    history's keys as a key condition, which `NOT IN` cannot narrow a read by: on a
    scope of 150,000 keys that costs thirty times the statement's time and seventeen
    times its memory. The setting leaves the set a plain hash set. A head the request
    may not read is left out. Another person's kept version is no row of the key's
    history (`label_scope.unkept_and`), as the reduction reads none: a head whose key
    the history holds only such a version of is named here."""
    ch = ch or _default_client()
    label = await label_scope.scope(query.org, [query.namespace])
    params = _reduction_params(query, record_ns, since_s, margin_s)
    params["page"] = HEADS_BEHIND_MAX
    where = _key_filters(query, scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    if up_to is not None:
        where += _UP_TO
        params |= dict(zip(("e_agent", "e_user", "e_session", "e_key"), up_to, strict=True))
    history = where + label_scope.unkept_and(label, query.namespace, params)
    sql = f"""
        SELECT {_KEY_COLS}, version AS newest, created_at AS first_write,
               tombstoned_at AS head_tombstoned_at, expires_at AS head_expires_at,
               namespace, label_set_id, actor
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND /*key*/
        WHERE tombstoned_at IS NULL AND /*label*/{where}{_UNFENCED}
          AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
          AND ({_KEY_COLS}) NOT IN (
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE org = {{org:String}} AND /*key*/{history})
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        SETTINGS use_index_for_in_with_subqueries = 0
        """
    sql = label_scope.fill(sql, label, params)
    rows = await ch.query_all(sql, params)
    return {_key_id(r): _head(r) for r in rows if keeps is None or keeps(r)}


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
    own scope. User ids past one parameter's size ride a further statement. Read with
    sequential consistency, as the fence and the probe each are when read apart; a
    leg that fails fails the statement."""
    ch = ch or _default_client()
    ledger = unfinished_reaching_params(org, namespace, None, since_s, margin_s)
    erasures: set[tuple[str, str]] = set()
    held: list[tuple[str, str, str, int]] = []
    # With no probe the one statement is the ledger alone.
    for uids in list(chunks(sorted({probe.key[2] for probe in probes}))) or [[]]:
        sql, params = _LEDGER_LEG_SQL, ledger
        if uids:
            leg, binds = refusal_store.read_sizes_leg(probes, uids)
            if (binds["org"], binds["ns"]) != (org, namespace):
                raise ValueError("a read's refusal probes are of the namespace it reads")
            sql, params = f"{sql} UNION ALL {leg}", ledger | binds
        with sequential_reads():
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
    so another identity answers in its place. Another person's kept version is no version
    of its identity (`label_scope.unkept_and`): it is left out before the versions are
    grouped, so the version the request reads under that identity in the shadow, its own
    kept version or a labelled shared one, is the one judged."""
    if not memory_keys:
        return {}
    ch = ch or _default_client()
    label = await label_scope.scope(org, [namespace])
    params: dict[str, Any] = {"org": org, "keys": list(memory_keys), "k": int(record_ns)}
    identity_clause = ""
    if user_id is not None:
        identity_clause = " AND user_id = {uid:String}"
        params["uid"] = user_id
    if session_id is not None:
        identity_clause += " AND session_id = {sid:String}"
        params["sid"] = session_id
    # The select list names the newest version's label set `label_set_id`.
    unkept = label_scope.unkept_and(label, namespace, params, of="memory_versions.")
    sql = f"""
        SELECT memory_key, argMax(identity, (served, kept, newest)) AS holder
        FROM (
            SELECT memory_key, (agent, user_id, session_id) AS identity,
                   max(version) AS newest,
                   argMax({SERVED_ROWS} AND (expires_at IS NULL
                          OR toUInt64(toUnixTimestamp(expires_at)) * 1000000000 > {{k:UInt64}}),
                          version) AS served,
                   argMax(tombstoned_at IS NULL, version) AS kept/*newest_label*/
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/
              AND memory_key IN {{keys:Array(String)}}{identity_clause}{scope_and(scope, params)}
              AND version <= {{k:UInt64}}{unkept}
            GROUP BY namespace, memory_key, agent, user_id, session_id
            HAVING /*label*/
        )
        GROUP BY memory_key
        """
    sql = label_scope.fill(sql, label, params)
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
    scope: ReadFilters,
    fenced_users: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> bool:
    """Whether `record_ns` is before every version the namespace's history holds inside
    `scope`, what the fence of `fenced_users` drops aside (`fenced_and`); False for a
    history that holds none. The first statement reads in key order
    up to the first key that held a version by the bound: one granule for a recent time,
    and up to the namespace's whole version range for a time near the start of its
    history or before it. One thread and one granule per block, so the statement stops
    after the block that holds the first match. Under a fence each statement first reads
    `tags` over the namespace's whole version range, for the keys `fenced_and` leaves
    out. A caller that has read a version at or below the bound inside `scope` knows
    the answer is False and does not call this. A fact of the namespace's whole history:
    it is read by the namespace's names alone, less another person's kept versions, which
    are no version of it for this reader (`label_scope.unkept_and`)."""
    ch = ch or _default_client()
    label = await label_scope.scope(org, [namespace])
    params: dict[str, Any] = {"org": org, "k": int(record_ns)}
    held = f"""
        SELECT 1 AS held
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/{scope_and(scope, params)}"""
    unkept = label_scope.unkept_and(label, namespace, params)
    held += fenced_and(fenced_users, params, unkept=unkept) + unkept
    held = label_scope.fill(held, label, params)
    first = " LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8192"
    if await ch.query_one(held + " AND version <= {k:UInt64}" + first, params=params):
        return False
    del params["k"]
    return await ch.query_one(held + first, params=params) is not None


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
    scope. The namespace is read by its names alone: the key's versions are read again
    under the whole label condition."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id}
    sql = f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/
          AND memory_id = {{mid:UUID}}{scope_and(scope, params)}
        ORDER BY version DESC
        LIMIT 1
        """
    sql = await label_scope.filled(sql, params, org=org, targets=[namespace])
    row = await ch.query_one(sql, params=params)
    return None if row is None else _key_id(row)


async def namespaces_of_id(org: str, memory_id: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` whose history holds a version under `memory_id`: where a
    read of the past looks for an id that has no live head. Empty when the id is held
    by `NAMESPACES_PER_ID` namespaces or more: the list would be cut, and the read
    answers as for an id held by none. A reserved namespace is not named: the caller
    reads each namespace named under its label condition."""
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
    )
    rows = await ch.query_all(sql, params=params)
    if len(rows) >= NAMESPACES_PER_ID:
        return []
    return [str(r["namespace"]) for r in rows]


@dataclass(frozen=True, slots=True)
class ChangeQuery:
    """The keys of a namespace whose version that stands differs between two record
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
    # The key's version that stands at each bound (under two names, of the line that
    # stands there); None for none at the earlier one.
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
    # Where the after version lies under the other name, the time from which its line
    # stood at `until` with no break in place of a version of the other line the request
    # reads that is no delete (`_line_turned`), and never below `since_ns`: the change
    # took effect then. None otherwise.
    ended: int | None = None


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
# The lives of a key begun by the later bound of a change read, which hold every version
# that counts at it: the partitions written by then (`created_at`, as in
# `scope_reduction`).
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
) -> tuple[str, str, dict[str, Any]]:
    """The predicate of the versions a change read may read, in two parts, and its
    parameters: the keys, which are the namespace's names (the statement judges the versions
    it compares by their label columns), the axes sent, the read scope, the keys after
    `after` and up to `up_to` and what an erasure's fence leaves; and the term that leaves
    out the kept sets the request does not read (`label_scope.unkept_and`), '' for a request
    that reads no set of the shadow. The keys part tests the sort key's columns alone, and
    the term a row's namespace and label set, so the statement applies the two to the
    heads of those keys too, and in its aggregate after `FINAL`. `_BEGUN_BY_UNTIL` narrows a
    read that is not `FINAL` to the partitions written by the later bound."""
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
    unkept = label_scope.unkept_and(label, query.namespace, params)
    where += fenced_and(query.fenced_users, params, unkept=unkept)
    where += extractor_fenced_and(query.fenced_extractor, params)
    keyed = label_scope.fill(f"org = {{org:String}} AND /*key*/{where}", label, params)
    return keyed, unkept, params


@dataclass(frozen=True, slots=True)
class _ChangeLines:
    """The columns of the change statement that read a key's version at each bound, the
    deletes between and the after version's first write, for a key's versions under one
    name or two (`_shadow_stands`)."""

    before: str
    after: str
    # The newest delete that ended the key between the two versions, which the kind's
    # `restored` reads.
    last_delete: str
    # Where the after version lies under the other name, the time from which its line
    # stood at `until` with no break (`_line_turned`), and never below `since_ns`: the
    # change took effect then. 0 otherwise.
    ended: str
    after_born: str


# A version of a change read, as the statement compares it: its stamp, whether its status
# is one the kinds count as live (the `live` parameter), whether it is a delete, and
# whether the request may read it (`_READ`).
_CHANGE_VERSION = (
    f"(version, has({{live:Array(String)}}, toString(status)), isNotNull(tombstoned_at), {_READ})"
)
# The flags of the same version as one number, for a statement of two names: whether it is
# a delete (16) and live (8), then its `_STANDS_BITS` (readable 4, readable and no delete
# 2, readable and served 1).
_CHANGE_BITS = (
    "toUInt8(isNotNull(tombstoned_at) * 16 + has({live:Array(String)}, toString(status)) * 8"
    f" + {_STANDS_BITS})"
)


def _change_lines(two: bool) -> _ChangeLines:
    """The version-reading columns of the change statement (`_ChangeLines`). Under one name
    each bound's version is the newest that counts there, and a delete between is any
    delete the request may read. Under two, each bound's version is of the line that
    stands there, and a delete between is one that ended the key (`_ended`): a delete
    stamped while the key's version under the other name stood ended its own line
    alone."""

    def newest(bound: str, line: str = "") -> str:
        return f"argMaxIf({_CHANGE_VERSION},\n                        version, {_and(bound, line)})"

    def deleted(line: str = "") -> str:
        test = f"{_AT_UNTIL} AND tombstoned_at IS NOT NULL AND {_READ}"
        return f"maxIf(version, {_and(test, line)})"

    def born(line: str = "") -> str:
        return f"argMaxIf(created_at, version, {_and(_AT_UNTIL, line)})"

    if not two:
        return _ChangeLines(newest(_AT_SINCE), newest(_AT_UNTIL), deleted(), "0", born())

    def version(bound: str, at: str) -> str:
        # `_CHANGE_VERSION` of the line that stands at the bound, from two numeric states a
        # name: its newest version there and that version's `_CHANGE_BITS` (under `FINAL`
        # a name holds one row a version). Each is written once and named after `at`, and
        # so is whether the shadow's line stands (`{at}_shadow`): of each name's newest
        # version, its `_STANDS_BITS`, then the version (`_shadow_stands`).
        def rank(line: str, name: str) -> str:
            test = _and(bound, line)
            return (
                f"(bitAnd(argMaxIf({_CHANGE_BITS}, version, {test}) AS {name}_bits, 7),"
                f" maxIf(version, {test}) AS {name}_version)"
            )

        stands = f"({rank(_IN_SHADOW, f'{at}_shadow')} > {rank(_IN_NAMESPACE, f'{at}_ns')})"
        return (
            f"(if(({stands}) AS {at}_shadow, {at}_shadow_version, {at}_ns_version),"
            f" bitTest(if({at}_shadow, {at}_shadow_bits, {at}_ns_bits) AS {at}_bits, 3),"
            f" bitTest({at}_bits, 4), bitTest({at}_bits, 2))"
        )

    # The window's rows alone are replayed (`_IN_WINDOW`), each name seeded with its
    # version at `since`: a delete that ended the key after the before version lies in
    # the window, and so does the turn. Where the after version's line is not the before
    # version's, the change took effect when the after version's line last began to stand
    # (`_line_turned`).
    def seed(name: str) -> str:
        return (
            f"bitOr(bitShiftLeft(toUInt128(bitAnd(at_since_{name}_bits, 7)), 64),"
            f" toUInt128(at_since_{name}_version))"
        )

    stood = (
        _Seed("bitTest(at_since_ns_bits, 1)", "at_since_ns_version"),
        _Seed("bitTest(at_since_shadow_bits, 1)", "at_since_shadow_version"),
    )
    turned = _line_turned("at_until_shadow", (seed("ns"), seed("shadow")))
    return _ChangeLines(
        before=version(_AT_SINCE, "at_since"),
        after=version(_AT_UNTIL, "at_until"),
        last_delete=_ended(f"{_AT_UNTIL} AND {_READ}", _IN_WINDOW, stood, versions=True),
        ended=(
            "if(rows_before > 0 AND at_since_shadow != at_until_shadow,"
            f" greatest({turned}, {{since:UInt64}}), 0)"
        ),
        after_born=_of_line(born, "at_until_shadow"),
    )


def _changes(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    up_to: KeyId | None = None,
) -> tuple[str, dict[str, Any]]:
    """The statement that reduces the versions of the keys a window touches, after
    `after` and up to `up_to`, to one row a changed key, with its kind, and its
    parameters.

    A key is returned when a version of it counts at `until_ns` and not at `since_ns`
    and the version that stands differs between the two. The counted test is the
    rule's (`_COUNTED`), so a judged retirement is dated by its `invalid_at`. The kind
    is `domain.past_time.change_kind` written as a `multiIf` over the two versions.

    The aggregate reads the mirror with `FINAL`, so rows that share a key and a version
    are reduced to the one the mirror keeps, and it reads only the keys a narrow pass
    over the same range found a version of in the window. The narrow pass reads the
    partitions written by `until_ns` (`_BEGUN_BY_UNTIL`). The aggregate reads every life
    of those keys: a bound on `created_at` narrows no partition of a `FINAL` read, and a
    later life holds the key's head. With a retention window in force, a key is not
    returned when a read by key at `until_ns` would not serve it: the head that read
    serves is due (`app.past_time.window_due`: the head's own expiry or the window, and
    the day the versions of its life leave together), or the window has removed the life
    of the version that counts at `until_ns` (`app.past_time.aged_out`), an earlier life
    of a key deleted and written again.

    The two versions carry only what the kind is decided from, and whether the request
    may read them: the label condition is tested on each version's label columns inside
    the aggregate, so it judges the version each bound resolves to. A key whose version
    at `until_ns` the request may not read is not returned, and one whose version at
    `since_ns` it may not read compares as one with no version then; a delete and a
    version in the window count only where the request may read them. Another person's
    kept version is not read at all (`_change_range`): it is no bound's version, and no
    newest, delete or `high` version of the head check below. The content hash
    and the writer the after version stores are read apart, for the keys of one page alone
    (`_change_details`). The aggregate's time is that of the keys in its range, so a
    page bounds the range (`changed_keys`) and only the counts read the whole window.

    Where the request reads a shadow of the namespace, each bound's version is of the
    key's line that stands there (`_change_lines`): a delete under one name stamped while
    the other held a version the request reads changes nothing and restores nothing after
    it, and a change to a version under the other name is dated by when that version's
    line last began to stand in place of a version of the other line the request reads
    that is no delete (`_line_turned`), never before `since`: the after version itself,
    or the version that ended the other line's stand, whether a delete, a version stored
    unserved, a judged retirement from when it counts, or a version the request may not
    read, which a read at a past time gives as the `superseded_at` of the version it
    ended. A version the request may not read that follows a delete of its line ends no
    version the request reads, and dates nothing.

    A key is returned only when its head passes the head check a read by key applies
    (`app.past_time.head_verdict`), written over each key's row in `loom.memory` with
    `FINAL` and the bounds the aggregate reads of its whole history: the head is there
    and the request may read it (the label condition, inside the read scope), it is not
    deleted unless the history's newest delete is its version (else an erasure stamped
    it), it is not above the history's newest version (the history is behind), and it
    is not past its own expiry where any version of the key is `high`. A window in force
    is judged by the head's own expiry and first write, and by the first write of the
    version that counts at `until_ns`, which the aggregate reads. The heads are read for
    the keys the window touches alone: those the narrow pass names. A key may hold a
    head in the namespace and one in a shadow the request reads, as its history holds
    the versions of both: the check judges the one a read by key serves
    (`_HEAD_BY_KEY`), so the join holds one row a key, and that head can be below a
    newer version of the other namespace that no read serves. So a page and the counts
    hold the same keys, which are those a read by key serves. The heads are ClickHouse's
    under either authority; the Postgres authority's can be ahead of them. For a request
    that reads a set of the shadow, a row key whose head is another person's kept version
    takes its head from its history (`_heads_taken`), which is read for the range's such
    row keys alone, touched or not, so the narrow pass runs no third time.

    The heads are read under the range the history is (`_change_range`). The `IN` sets
    of touched keys go to the index up to `sql.INDEX_SET_CAP` keys: a few prune the reads
    to their granules, and many take longer to look up than to read unpruned. Measured
    on 2,510,000 version rows and 318,752 heads, the median of three runs: with 100,000
    keys touched, a page of 500 (its three statements) reads 124,804 rows in 125 ms and
    the counts 4,999,106 rows in 358 ms with 142 MiB, where looking the whole set up took
    13,720 ms and 447 MiB; with 50 keys touched, the page reads 42,756 rows in 172 ms and
    the counts 29,378 rows in 115 ms, where reading unpruned read 296,258 rows in 130 ms.
    For a request that also reads the shadow's 572,499 rows, the counts of 100,000 keys
    read 6,136,387 rows in 484 ms with 183 MiB, the line columns included."""
    keyed, unkept, params = _change_range(query, scope=scope, label=label, after=after, up_to=up_to)
    in_range = keyed + unkept
    params |= {"live": list(CHANGE_LIVE_STATUSES), "now_s": int(query.now_s)}
    judged_at = "toDateTime({now_s:UInt32}, 'UTC')"
    lines = _change_lines(_two_names(label, query.namespace, params))
    born = having = head_due = ""
    if query.retention_days is not None:
        born = f",\n               {lines.after_born} AS after_born"
        window = "toIntervalDay({n:UInt32})"
        having = f"\n           AND after_born + {window} > {judged_at}"
        # Tested on the head a read by key serves, as `app.past_time.window_due` tests
        # it: the history's newest version can be another namespace's, above that head.
        head_due = f"""
          AND (head_expires_at IS NULL OR head_expires_at > {judged_at})
          AND head_created_at + {window} > {judged_at}"""
        params["n"] = int(query.retention_days)
    before_live = "(NOT before.3 AND before.2)"
    after_live = "after.2"
    touched = f"""
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE {in_range}{_BEGUN_BY_UNTIL}
                AND {_IN_WINDOW}"""
    heads = f"""FROM loom.memory FINAL
        WHERE {in_range} AND /*label*/
          AND ({_KEY_COLS}) IN ({touched})"""
    if unkept:
        heads = (
            f"FROM ({_heads_taken(f'{keyed} AND ({_KEY_COLS}) IN ({touched})', keyed, unkept)}"
            "\n        )"
        )
    sql = f"""
        SELECT {_KEY_COLS}, before, rows_before, after, versions_in_window, line_ended,
               multiIf(after.3, 'deleted',
                       rows_before = 0, 'added',
                       {after_live} AND (before.3 OR last_delete > before.1), 'restored',
                       {after_live} AND NOT {before_live}, 'added',
                       {before_live} AND NOT {after_live}, 'retired',
                       'revised') AS kind
        FROM (
        SELECT {_KEY_COLS},
               {lines.before} AS before,
               if(before.4, countIf({_AT_SINCE}), 0) AS rows_before,
               {lines.after} AS after,
               {lines.last_delete}
                   AS last_delete,
               {lines.ended} AS line_ended,
               countIf({_IN_WINDOW} AND {_READ}) AS versions_in_window,
               max(version) AS held_newest,
               maxIf(version, tombstoned_at IS NOT NULL) AS held_delete,
               max(sensitivity = 'high') AS held_high{born}
        FROM loom.memory_versions FINAL
        WHERE {in_range}
          AND ({_KEY_COLS}) IN ({touched})
        GROUP BY {_KEY_COLS}
        HAVING versions_in_window > 0 AND after.4
           AND (rows_before = 0 OR before.1 != after.1){having}
        ) AS changed
        INNER JOIN (
        SELECT {_KEY_COLS}, version AS head_version,
               isNotNull(tombstoned_at) AS head_deleted, expires_at AS head_expires_at,
               created_at AS head_created_at
        {heads}
        {_HEAD_BY_KEY}
        ) AS heads USING ({_KEY_COLS})
        WHERE head_version <= held_newest
          AND (NOT head_deleted OR head_version = held_delete)
          AND (NOT held_high OR head_expires_at IS NULL
               OR head_expires_at > {judged_at}){head_due}"""
    return label_scope.fill(sql, label, params), params


async def _span_end(
    ch: _CHClient,
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    span: int,
) -> KeyId | None:
    """The key that ends the next `span` keys after `after` the window touches, in key
    order; None when fewer follow. The statement groups in the mirror's sort order, so
    it reads in key order and stops at that key: its time is that of the keys up to it,
    and of the range that is left when the window touches few of them. Measured on
    2,500,000 version rows for the 512th of 100,000 touched keys: 49,920 rows read in
    key order, 1,344,913 as a `DISTINCT`, which reads the whole range and sorts it."""
    keyed, unkept, params = _change_range(query, scope=scope, label=label, after=after, up_to=None)
    in_range = keyed + unkept
    row = await ch.query_one(
        f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE {in_range}{_BEGUN_BY_UNTIL}
          AND {_IN_WINDOW}
        GROUP BY {_KEY_COLS}
        ORDER BY {_KEY_COLS}
        LIMIT 1 OFFSET {{skip:UInt64}}
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params=params | {"skip": int(span) - 1},
    )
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
    sql = label_scope.fill(_CHANGE_DETAILS_SQL, label, params)
    rows = await query_all_sliced(ch, sql, params, "ids")
    return {(_key_id(r), int(r["version"])): r for r in rows}


async def changed_keys(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    kinds: Sequence[str],
    after: KeyId | None,
    limit: int,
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
    there, `_SPAN_GROWTH` times as far, and the last one to the end of the scope."""
    ch = ch or _default_client()
    label = await label_scope.scope(query.org, [query.namespace])
    reach = int(limit) + 1
    named: list[Any] = []
    span = max(reach, _SPAN_FLOOR)
    while len(named) < reach:
        end = await _span_end(ch, query, scope=scope, label=label, after=after, span=span)
        sql, params = _changes(query, scope=scope, label=label, after=after, up_to=end)
        if kinds:
            sql += "\n          AND kind IN {kinds:Array(String)}"
            params["kinds"] = list(kinds)
        sql += f"\n        ORDER BY {_KEY_COLS}\n        LIMIT {{page:UInt32}}{_KEYS_CAP}"
        params["page"] = reach - len(named)
        named += await ch.query_all(sql, params)
        if end is None:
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
                ended=int(r["line_ended"]) or None,
            )
        )
    return ChangedPage(out, more)


async def change_counts(
    query: ChangeQuery, *, scope: ReadFilters, ch: _CHClient | None = None
) -> dict[str, int]:
    """How many keys changed in the window of `query`, by kind; a kind with none is
    absent."""
    ch = ch or _default_client()
    label = await label_scope.scope(query.org, [query.namespace])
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

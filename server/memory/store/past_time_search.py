"""The statements of a search of memory at a past record time or about a world time.

The set searched is the as-of set: one row a key of the scope, holding the head the
history had at the record bound, reduced as a list at that time reduces its keys
(`server.memory.store.past_time`) and narrowed by the search's own tests. Both legs
read it as a subquery, so the versions that counted at the bound are chosen, scoped and
fenced inside ClickHouse and no key of the scope reaches this process but a candidate.
Under a scope that reads label columns it also reads the heads today of the scope, so a
key it leaves out for a hidden version is still a candidate where the head check answers
for it before the label check (`as_of_set`).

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
from datetime import datetime
from typing import Any

from server.core import label_scope
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client
from server.core.tag_sql import TagFilter, tag_where
from server.core.vectors.patch_parts import fact_codes_first
from server.core.vectors.search_settings import vector_search_settings
from server.identity.domain.read_scope import ReadFilters
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_THROUGH_SQL
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.search_sql import EMBEDDINGS, _build_where, names_key_sql
from server.memory.domain.search_types import SHARED_AGENT, SearchQuery
from server.memory.store.past_time import (
    _COUNTED,
    _DELETE,
    _EVER_HIGH,
    _HEAD_COLS,
    _IN_SHADOW,
    _KEY_COLS,
    _NEVER_HIGH,
    _READ,
    _READABLE,
    _TURN_FLAGS,
    _UNFENCED,
    KeyId,
    ScopeQuery,
    _admitted,
    _heads_taken,
    _holds_by,
    _key_delete,
    _key_filters,
    _key_id,
    _reduction_params,
    _registered_window_sql,
    _state,
    _turns,
    _window_due_sql,
)
from server.memory.store.reads import SERVED_ROWS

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
# A counted version at the record bound that the request may read: the versions
# `_by_name` takes each name's head at the bound from.
_READ_AT_BOUND = f"{_COUNTED} AND {_READ}"


@dataclass(frozen=True, slots=True)
class SearchSet:
    """The keys a search at a record bound may match."""

    # The identity searched; its `head` is unused, the tests below are the search's.
    query: ScopeQuery
    # The statuses the search serves; None for every status. About the record alone the
    # set tests them on each key's head; about a world time the rule judges each
    # candidate's status, expiry and validity end over its versions, and the set tests
    # the status only on the version that decides a name for a reader of the shadow
    # (`_found`).
    served: tuple[str, ...] | None
    # The one type asked for, or the types an unfiltered search leaves out.
    memory_type: str | None = None
    excluded_types: tuple[str, ...] = ()
    # The request's hard tag filter (`hard_tag_filter`); None = none.
    tag_filter: TagFilter | None = None
    run_id: str | None = None
    session_ids: tuple[str, ...] = ()
    exclude_keys: tuple[str, ...] = ()
    # Whether the search serves only versions that state when they start, as a read by
    # key with `stated_dates_only` does.
    stated_dates_only: bool = False


@dataclass(frozen=True, slots=True)
class HeadsToday:
    """What the set judges a key's readable heads today by, as the head check judges
    them (`app.past_time.head_verdict`): the second it tests the retention window at, and
    the days of the window where neither the namespace nor its org sets one
    (`app.past_time._window`). The guards judge at their own instant, after the legs; a
    head only falls due as time passes, so a second no earlier than theirs keeps every key
    they count `retention_window`, and may keep one whose head falls due after them. With a
    window in force they refuse a search they judge past that second where its set tested
    a readable head today at it (`search_outlived_horizon`, `AsOfSet.due_by_s`). The set of
    a caller with nothing to leave out reads no head today and tests its deletes alone at
    that second, and nothing refuses its search past it: a delete that falls due after
    that second still ends its key there, so the search may miss that key's
    `retention_window` count, which depends on no version the caller may not read."""

    now_s: int
    # None where no window applies (the Postgres authority); 0 for none.
    window_fallback: int | None


@dataclass(frozen=True, slots=True)
class AsOfSet:
    """The as-of set as a statement: one row a key, with `head_version` and `head_sha`."""

    sql: str
    params: dict[str, Any]
    # The second the statement tests the retention window of the readable heads today at
    # (`HeadsToday.now_s`), and, for a reader of the shadow, the life of each name's head
    # at the bound; None where it tests no head today against the window: a scope with
    # nothing to leave out, whose statement reads none, or no window can apply.
    due_by_s: int | None = None

    def by_hash(self) -> str:
        """The key and content hash of each head: what a stored vector must match."""
        return f"SELECT {_KEY_COLS}, head_sha FROM ({self.sql})"

    def by_version(self) -> str:
        """The key and version of each head: the rows the words leg scores."""
        return f"SELECT {_KEY_COLS}, head_version FROM ({self.sql})"


def as_of_set(
    search: SearchSet,
    record_ns: int,
    *,
    world: datetime | None,
    scope: ReadFilters,
    label: LabelScope,
    since_s: int,
    margin_s: int,
    today: HeadsToday,
) -> AsOfSet:
    """The keys of `search` held at `record_ns` that a search may return by meaning,
    each with its head version then and that version's content hash; `world` is the
    world time the search is asked about, None about the record alone.

    The head test is the rule about the record alone with the search's served set and
    with expiry and validity ends applied (`domain.past_time.decide`), written in SQL:
    the head is not a delete, is in a served status, and neither its `expires_at` nor
    its `valid_to` had come. About a world time those three are left to the rule, which
    judges each candidate over its versions. The test is computed on every row and read
    from the head (`head_passes`), so a key carries one value for it, not one for each
    column it reads.

    Left out whatever the head passes, before any leg ranks a row: a key with a delete the
    request may read at or above that head, a head that is redacted or at or below the
    key's newest anonymizing expiry, a key that is `high` in any version, and a key that
    carried the tag `consolidated` in any version (a summary may quote rows removed
    since). For a request that reads a shadow of the namespace, a key held under two names
    is judged as a read by key judges it (`_by_name`): each name's versions apart, a name
    whose newest version the request may not read left out, and a key left out where a
    delete above the bound ended it, which a delete under one name does only where the
    other name's version then, of those the request may read, was none or a delete: a
    version the request may not read decides nothing there, as a read by key's `since`
    judges. The keys of a user under an unfinished erasure are left out as a list leaves
    them out. As in the list's reduction, a key whose head version holds rows that differ
    passes the head test untested, and the caller judges it over the versions it reads
    with `FINAL`. The namespace is read by the names of `label` alone, less the kept sets
    it does not read (`label_scope.unkept_and`), so another person's kept version is no
    as-of head, delete or `high` version of a key: each leg reads the head version it
    ranks under the whole condition. Where such a kept version is a key's newest version
    under its name, `app.past_time.read_ranked` judges each ranked key under each name
    against that name's head (`bounds_and_heads`): the head taken from the history below
    the kept version (`past_time._heads_taken`, and under the Postgres authority
    `past_time._authority_heads_taken`), so the name serves what it would serve had the
    kept version never been written.

    Under a scope that reads label columns, the head, its rows, whether they differ and
    their count are those of the versions the condition admits (`past_time._READABLE`),
    over the namespace in the one-name statement and under each name apart in
    `_by_name`, as the bounds a read by key judges a key by and the statement that names
    a list's keys take them: a hidden head that starts after the world time, above a
    version the reader reads that holds then, leaves the legs that version to rank, and
    a hidden row of the head version changes neither the version a leg ranks nor whether
    the key is in the set. A consolidation leaves the key out when the reader may read
    it, and otherwise when it is at or before the bound, hidden or not: every version at
    or below the bound, where a read by key judges its 256 newest
    (`app.past_time._by_meaning`). Whether a version the condition admits decides at the
    bound is judged over every version under its name, hidden ones too
    (`past_time._admitted`), as a read by key answers a key whose deciding version is
    hidden as one that never existed; under two names, a name whose deciding version is
    hidden counts for nothing, and the other name's version ranks the key where a read
    by key serves it. About a world time the test admits a key whose head starts after
    that time where the reader may read a live version of it, so a key whose deciding
    version below that head is hidden is ranked, and the guards drop it, as in a
    namespace without that version.

    A key those tests leave out for a hidden version, which the versions the condition
    admits pass alone, is kept where the head check answers for it before the label check
    (`app.past_time.judge`, `judge_names`): one of its readable heads today is not a delete
    and lies above every version of its name the condition admits, or the retention window
    removes one by `today` (`_heads_today`). A namespace without the hidden versions
    ranks that key for its readable version and the guards count it `pending` or
    `retention_window`, so the search counts it as that namespace does, with the same
    candidates. The test reads every head today the condition admits, against the versions
    the statement reads, so it may keep a key whose head the check then passes, which the
    label check drops, and it leaves out none the check answers for.

    A key a delete ended after the bound is kept where the head check answers for it too,
    as the guards count such a key in `pending` or `retention_window` before they read the
    delete, as a read by key answers it: under a scope that reads label columns where the
    test above holds, and for a scope with nothing to leave out, whose statement reads no
    head today, where the retention window removes each delete above the head as a head,
    by its own expiry or its life's first write. The newest such delete is the key's head
    today unless a later life followed it, which the guards judge the key by: they then
    serve no version the delete ended, so the statement may rank a key they count in no
    gap."""
    params = _reduction_params(search.query, record_ns, since_s, margin_s)
    params["anonymized"] = ANONYMIZED_REASON
    where = _key_filters(search.query, scope, params)
    if search.session_ids:
        where += " AND session_id IN {session_ids:Array(String)}"
        params["session_ids"] = list(search.session_ids)
    if search.exclude_keys:
        where += " AND memory_key NOT IN {exclude_keys:Array(String)}"
        params["exclude_keys"] = list(search.exclude_keys)
    keys = where
    unkept = label_scope.unkept_and(
        label, search.query.namespace, params, table="loom.memory_versions"
    )
    where += unkept + _UNFENCED
    heads_of = _HeadsOf(keys, unkept)
    tested, passes = _head_test(search, params, world)
    state = _state(tested)
    head, lowest = _HEAD_ORDER.format(state=state), _HEAD_ORDER.format(state=f"bitNot({state})")
    if label_scope.reads_shadows(label, [search.query.namespace], table="loom.memory_versions"):
        return _by_name(
            where,
            head,
            lowest,
            " AND ".join(passes),
            label,
            params,
            world,
            today=today,
            namespace=search.query.namespace,
            heads_of=heads_of,
            served=search.served,
            stated_dates_only=search.stated_dates_only,
        )
    # A delete the request may not read ended nothing, as a read by key's `since` judges.
    deleted = "tombstoned_at IS NOT NULL" + (f" AND {_READ}" if label.reads_labels else "")
    # For a scope with nothing to leave out, whose statement reads no head today, neither
    # does a delete the retention window removes as a head: where it is the key's head
    # today the guards count the key `retention_window` before they read it. The window is
    # tested at `today.now_s` and nothing refuses the guards past it: a delete that falls
    # due after that second still ends the key here, which depends on no version the
    # caller may not read.
    days = ""
    if not label.reads_labels:
        days, removed = _window_removed(today, search.query.namespace, params)
        deleted += f" AND NOT ({removed})" if removed else ""
    # A scope with nothing to leave out admits every row the statement reads, so it
    # renders the statement with no label test.
    among = _READABLE if label.reads_labels else ""
    counted = f"{_COUNTED}{among}"
    # A consolidation counts at or before the bound whoever may read it, as in the list's
    # gap statement: every version at or below the bound, where a read by key judges its
    # 256 newest (`app.past_time._by_meaning`). A later one counts only where the reader
    # may read it.
    consolidated = "has(tags, 'consolidated')"
    if among:
        consolidated += " AND (version <= {k:UInt64} OR /*label*/)"
    anonymized = "startsWith(redaction_reason, {anonymized:String})"
    # Under a scope that reads label columns, beside the tests over every version: whether
    # a version the condition admits decides at the bound, and the tests that may only
    # leave a key out, over the versions it admits alone, with the newest of those.
    selected = (
        f""",
               {_admitted(world, params, "")} AS admitted,
               maxIf(version, {anonymized} AND /*label*/) AS anonymized_read,
               max(sensitivity = 'high' AND /*label*/) AS high_read,
               max(has(tags, 'consolidated') AND /*label*/) AS consolidated_read,
               maxIf(version, /*label*/) AS newest_read"""
        if among
        else ""
    )
    grouped = f"""{days}
            SELECT {_KEY_COLS},
               maxIf(version, {counted}) AS head_version,
               argMaxIf(toStringCutToZero(content_sha256), {head}, {counted}) AS head_sha,
               argMaxIf({" AND ".join(passes)}, {head}, {counted}) AS head_passes,
               bitXor(maxIf({head}, {counted}), maxIf({lowest}, {counted})) != {_ONE_STATE}
                   AS head_differs,
               countIf({counted}) AS counted_rows,
               maxIf(version, {deleted}) AS newest_delete,
               {_EVER_HIGH},
               max({consolidated}) AS ever_consolidated,
               {ANONYMIZED_THROUGH_SQL} AS anonymized_through{selected}
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/{where}
              AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
            GROUP BY {_KEY_COLS}"""
    every = f"anonymized_through < head_version AND {_NEVER_HIGH} AND NOT ever_consolidated"
    if not among:
        sql = f"""
        SELECT {_KEY_COLS}, head_version, head_sha
        FROM ({grouped}
            HAVING counted_rows > 0
               AND newest_delete < head_version AND {every}
               AND (head_differs OR head_passes)
        )
        """
        return AsOfSet(label_scope.fill(sql, label, params, table="loom.memory_versions"), params)
    join, first = _heads_today(today, search.query.namespace, params, heads_of, by_name=False)
    sql = f"""
        SELECT {_KEY_COLS}, head_version, head_sha
        FROM ({grouped}
            HAVING counted_rows > 0
               AND anonymized_read < head_version
               AND NOT high_read AND NOT consolidated_read
               AND (head_differs OR head_passes)
        ){join}
        WHERE (newest_delete < head_version AND {every} AND admitted) OR {first}
        """
    return AsOfSet(
        label_scope.fill(sql, label, params, table="loom.memory_versions"),
        params,
        _due_by_s(today),
    )


def _head_test(
    search: SearchSet, params: dict[str, Any], world: datetime | None
) -> tuple[list[str], list[str]]:
    """The head test of `as_of_set` for `search`: the columns a row's state covers beside
    its status, delete stamp and content hash (`store.past_time._state`), and the tests a
    head passes (`head_passes`), with their parameters set in `params`. About the world
    time `world` the status, the expiry and the validity end are left to the rule."""
    tested = ["isNotNull(redacted_at)", "toString(memory_type)"]
    passes = ["tombstoned_at IS NULL", "redacted_at IS NULL"]
    if search.served is not None and world is None:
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
    return tested, passes


def _due_by_s(today: HeadsToday) -> int | None:
    """The second a statement that reads the heads today tests the window at, None where
    no window can apply and it tests none (`_heads_today`)."""
    return None if today.window_fallback is None else int(today.now_s)


def _window_removed(today: HeadsToday, namespace: str, params: dict[str, Any]) -> tuple[str, str]:
    """The clause that binds the days of the retention window in force on `namespace` as
    `w_days` (`_registered_window_sql`), and the head check's test that the window removes
    a row as a head, over its `created_at` and `expires_at`, by `today.now_s`
    (`app.past_time.window_due`); both empty where no window applies (the Postgres
    authority). Its parameters are set in `params`."""
    if today.window_fallback is None:
        return "", ""
    params["now_s"] = int(today.now_s)
    window = _registered_window_sql(params, namespace, today.window_fallback)
    removed = _window_due_sql("created_at", "expires_at", "w_days")
    return f"\n            WITH {window} AS w_days", f"w_days > 0 AND ({removed})"


@dataclass(frozen=True, slots=True)
class _HeadsOf:
    """What the heads today are read by: the statement's key filters, and the term that
    leaves out the kept sets the request does not read (`label_scope.unkept_and`), ''
    where it reads no set of the shadow."""

    keys: str
    unkept: str


def _heads_today(
    today: HeadsToday,
    namespace: str,
    params: dict[str, Any],
    heads_of: _HeadsOf,
    *,
    by_name: bool,
) -> tuple[str, str]:
    """The scope's readable heads today, as the head check reads them
    (`app.past_time.head_verdict`), as a join onto the keys of a grouped statement, and the
    test that one of them answers for a key before the label check: a live head, one that
    is no delete, above the readable versions the statement reads under its name, or one
    the retention window removes by `today.now_s` (`due`), the second past which the guards
    refuse the search (`search_outlived_horizon`). The statement names those versions'
    newest `newest_read`, or where `by_name` the newest under the namespace and under its
    shadow apart (`newest_ns`, `newest_shadow`), as the check judges each name's head
    against that name's history. The heads are ClickHouse's under either authority, as the
    list's gap statement reads them (`past_time.heads_behind`): for a request that reads a
    set of the shadow, a row key whose stored head is another person's kept version takes
    its head from its history, as the head check and that statement take it
    (`past_time._heads_taken`, and the head check `past_time._authority_heads_taken` under
    the Postgres authority), which returns only heads the request may read. The label
    condition is in the aggregates of the stored heads alone, so no filter of the statement
    tests a label column.

    Where `by_name` the join is onto the rows of each name of a key, before they are
    grouped by key, so the test is in aggregates, and it also carries each name's readable
    head today, the one of the highest version, as (version, whether it is a delete,
    whether the window removes it): `head_ns` and `head_shadow`, which `_SERVES` judges."""
    taken = bool(heads_of.unkept)
    # A head taken from the history is one the request may read; a stored head is judged
    # under the whole condition.
    readable = "1" if taken else "/*label*/"
    days, removed = _window_removed(today, namespace, params)
    due = f",\n                   max({removed} AND {readable}) AS due" if removed else ""
    if by_name:
        live = "maxIf(version, tombstoned_at IS NULL AND {} AND " + readable + ")"

        def head(name: str) -> str:
            held = f"(version, tombstoned_at IS NOT NULL, {removed or 'false'})"
            return f"argMaxIf({held}, version, {name} AND {readable})"

        heads = (
            f"{live.format(f'NOT {_IN_SHADOW}')} AS live_ns,\n"
            f"                   {live.format(_IN_SHADOW)} AS live_shadow,\n"
            f"                   {head(f'NOT {_IN_SHADOW}')} AS head_ns,\n"
            f"                   {head(_IN_SHADOW)} AS head_shadow"
        )
        first = "max(live_ns) > newest_ns OR max(live_shadow) > newest_shadow"
        first += " OR max(due)" if due else ""
    else:
        heads = f"maxIf(version, tombstoned_at IS NULL AND {readable}) AS live_head"
        first = "live_head > newest_read" + (" OR due" if due else "")
    keyed = f"org = {{org:String}} AND /*key*/{heads_of.keys}"
    if taken:
        source = f"""({_heads_taken(keyed + _UNFENCED, keyed, heads_of.unkept, _HEAD_COLS)}
            )"""
    else:
        source = f"""loom.memory FINAL
            WHERE {keyed}{heads_of.unkept}{_UNFENCED}"""
    join = f"""
        LEFT ANY JOIN ({days}
            SELECT {_KEY_COLS},
                   {heads}{due}
            FROM {source}
            GROUP BY {_KEY_COLS}
        ) USING ({_KEY_COLS})"""
    return join, first


# Whether the head check serves a name's head today (`app.past_time.head_verdict`), on a
# row of the name in `_by_name`, from the name's readable head today (`head_ns`,
# `head_shadow`: its version, whether it is a delete, whether the window removes it) and
# the name's versions the request may read: there is such a head, the window does not
# remove it, and it is a delete the history holds at its version, or is no delete and the
# history holds a version at or above it. A read by key finds a version only of a name the
# check serves, and serves a version it finds before any other answer
# (`app.past_time._picked`).
_TODAY_HEAD = f"if({_IN_SHADOW}, head_shadow, head_ns)"
_SERVES = (
    f"({_TODAY_HEAD}.1 > 0 AND NOT {_TODAY_HEAD}.3"
    f" AND if({_TODAY_HEAD}.2, {_TODAY_HEAD}.1 = n_newest_delete,"
    f" {_TODAY_HEAD}.1 <= n_newest_read))"
)


def _by_name(
    where: str,
    head: str,
    lowest: str,
    passes: str,
    label: LabelScope,
    params: dict[str, Any],
    world: datetime | None,
    *,
    today: HeadsToday,
    namespace: str,
    heads_of: _HeadsOf,
    served: tuple[str, ...] | None,
    stated_dates_only: bool,
) -> AsOfSet:
    """`as_of_set`'s statement for a request that reads a shadow of the namespace, whose
    keys may hold versions under two names. Each name's versions are reduced apart, as a
    read by key judges each (`app.past_time.judge_names`), and the key carries the head at
    the bound of the name a read by key picks (`app.past_time._picked`): one that is no
    delete, of a served status first (`_TURN_FLAGS`), then the newest, in one number
    (`n_rank`), which an aggregate holds in less memory than a tuple. Where rows of a
    name's head version differ, the flags are read from one of them, and the key passes
    untested (`head_differs`). Before those goes a name a read by key finds a version of
    (`_found`). The read finds none of a name whose head today the check removes, drops or
    finds the history behind, nor of one whose head at the bound is a delete, is of a life
    the retention window has passed, or, where the request asks for stated dates alone,
    states no start: where the window removes the namespace's head it serves the shadow's
    version though the namespace's is newer, and where the shadow's head at the bound is a
    delete it judges the namespace's. About a world time it judges each name by the version
    that decides then, below any that starts later, and withdraws one of a status the
    search does not serve, so `_found` reads that version; the key still carries the
    name's head at the bound. The check and the window are judged at
    `today.now_s`, at or after the guards' instant, so a head that falls due between the
    two, or a head at the bound or a version that decides of a life the window passes
    between the two, counts as removed here and served there. The anonymizing expiry is
    tested against the highest of the heads of the names that count, which that order does
    not move, as the one-name statement tests it against the key's head.

    Each name's head at the bound, its rows, whether they differ and their count are
    those of the versions the request may read, and a name gives the key a head only
    where it holds such a version at the bound and the condition admits a version of it
    that may decide then (`past_time._admitted`), as the one-name statement judges the
    namespace under a scope that reads label columns. A consolidation under a name
    counts at or before the bound whoever may read it, and a later one only where the
    request may read it.

    A name whose newest version the request may not read contributes nothing, as a read
    by key leaves out a name whose head today it may not read (`judge_names`, `_ended`,
    `_key_wide`): no head, delete, `high`, `consolidated` or anonymizing expiry of it
    counts, and a key with no other name is left out. The test is of the newest version
    the statement reads: another person's kept version is none of them
    (`label_scope.unkept_and`), so where it is a name's newest, that name is judged by its
    newest version below. So is its head today under either authority, as the head check
    takes it: the head its history holds below the kept version (`_heads_today`).

    The key is left out where a delete above the bound ended it, which a read by key reads
    as `since: deleted` (`app.past_time._ended`): a delete under one name ended the key
    only where the other name's version then, of those the request may read, was none or a
    delete (`store.past_time._key_delete`). Each name's versions the request may read that
    count after the bound are placed by their turns (`store.past_time._turns`), begun at
    its newest such version at the bound, which says whether the name then held one that
    is no delete (`n_held`), so a version it may not read, a delete or not, is no place
    there, as in a namespace without it. A later life of the key decides that too, so the
    statement reads every version of a key one of whose lives began by the bound, which it
    finds in the partitions of those lives, as the one-name statement reads them; a key
    whose every life began after the bound is not read. `high`, `consolidated` and the
    anonymizing expiry are read over the lives begun by the bound alone, as the one-name
    statement reads them.

    A key those tests leave out for a version the request may not read is kept where the
    same tests over the versions it may read alone pass (`readable`), as in a namespace
    without the others: each name counts where it holds such a version at the bound and
    the condition admits one of them that may decide then, whatever its newest version,
    its turns are placed as they are, the pick finds and places it by those versions
    alone (`_found`'s second pick), and `high`, `consolidated` and the anonymizing expiry
    are those of such versions. It is kept where, beside that, one of its readable
    heads today answers for it before the label check (`_heads_today`), each name's
    against the versions of that name the request may read, and it carries the head those
    tests pick. A key both statements' tests keep carries the head the first picks. Those
    tests read no delete that ended the key: the head check answers for the key before the
    guards read one, so a key a delete ended after the bound is kept where a readable head
    today answers for it. The heads today are joined onto each name's row before the rows
    are grouped by key."""
    begun = "created_at <= toDateTime({k_settle:UInt32}, 'UTC')"
    ended = _key_delete(
        ("ns_turns_today", "ns_held_today"), ("shadow_turns_today", "shadow_held_today"), _DELETE
    )
    # A name counts where its newest version is one the request may read, it holds a
    # version the request may read at the bound, and the condition admits a version of it
    # that may decide then.
    counts = "n_today AND n_counted_rows > 0 AND n_admitted"
    # As in the one-name statement: a consolidation at or before the bound whoever may
    # read it, a later one only where the request may read it.
    consolidated = "has(tags, 'consolidated') AND (version <= {k:UInt64} OR /*label*/)"
    # As in a namespace without the versions the request may not read: a name counts where
    # it holds a version the request may read at the bound and, about a world time, the
    # condition admits one of those that may decide then (about the record alone that
    # version is one), and its turns count whatever its newest version is.
    read_counts = "n_counted_rows > 0" + (" AND n_admitted_read" if world is not None else "")
    admitted_read = (
        f",\n                   {_admitted(world, params, _READABLE)} AS n_admitted_read"
        if world is not None
        else ""
    )
    join, first = _heads_today(today, namespace, params, heads_of, by_name=True)
    days, found_columns, pick, read_pick = _found(
        today,
        namespace,
        params,
        world,
        head=head,
        lowest=lowest,
        passes=passes,
        served=served,
        stated_dates_only=stated_dates_only,
    )
    sql = f"""
        SELECT {_KEY_COLS}, head_version, head_sha
        FROM (
            SELECT {_KEY_COLS},
               argMaxIf(n_head_version, {pick}, {counts}) AS named_version,
               argMaxIf(n_head_sha, {pick}, {counts}) AS named_sha,
               argMaxIf(n_head_passes, {pick}, {counts}) AS head_passes,
               maxIf(n_head_differs, {counts}) AS head_differs,
               sumIf(n_counted_rows, {counts}) AS counted_rows,
               anyIf(n_today, NOT {_IN_SHADOW}) AS ns_today,
               anyIf(n_today, {_IN_SHADOW}) AS shadow_today,
               anyIf(n_turns, NOT {_IN_SHADOW}) AS ns_turns,
               anyIf(n_held, NOT {_IN_SHADOW}) AS ns_held,
               anyIf(n_turns, {_IN_SHADOW}) AS shadow_turns,
               anyIf(n_held, {_IN_SHADOW}) AS shadow_held,
               if(ns_today, ns_turns, []) AS ns_turns_today,
               ns_today AND ns_held AS ns_held_today,
               if(shadow_today, shadow_turns, []) AS shadow_turns_today,
               shadow_today AND shadow_held AS shadow_held_today,
               {ended} AS key_delete,
               maxIf(n_ever_high, n_today) AS ever_high,
               maxIf(n_ever_consolidated, n_today) AS ever_consolidated,
               maxIf(n_anonymized_through, n_today) AS anonymized_through,
               counted_rows > 0 AND key_delete = 0
                   AND anonymized_through < maxIf(n_head_version, {counts})
                   AND NOT ever_high AND NOT ever_consolidated
                   AND (head_differs OR head_passes) AS named,
               argMaxIf(n_head_version, {read_pick}, {read_counts}) AS read_version,
               argMaxIf(n_head_sha, {read_pick}, {read_counts}) AS read_sha,
               sumIf(n_counted_rows, {read_counts}) > 0
                   AND max(n_anonymized_read) < maxIf(n_head_version, {read_counts})
                   AND NOT max(n_high_read) AND NOT max(n_consolidated_read)
                   AND (maxIf(n_head_differs, {read_counts})
                        OR argMaxIf(n_head_passes, {read_pick}, {read_counts})) AS readable,
               maxIf(n_newest_read, NOT {_IN_SHADOW}) AS newest_ns,
               maxIf(n_newest_read, {_IN_SHADOW}) AS newest_shadow,
               if(named, named_version, read_version) AS head_version,
               if(named, named_sha, read_sha) AS head_sha
            FROM ({days}
                SELECT namespace, {_KEY_COLS},
                   argMax(toUInt8(/*label*/), version) AS n_today,
                   {_admitted(world, params, "")} AS n_admitted,
                   maxIf(version, {_READ_AT_BOUND}) AS n_head_version,
                   argMaxIf(toStringCutToZero(content_sha256), {head}, {_READ_AT_BOUND})
                       AS n_head_sha,
                   argMaxIf({passes}, {head}, {_READ_AT_BOUND}) AS n_head_passes,
                   bitXor(maxIf({head}, {_READ_AT_BOUND}), maxIf({lowest}, {_READ_AT_BOUND}))
                       != {_ONE_STATE} AS n_head_differs,
                   argMaxIf({_TURN_FLAGS}, {head}, {_READ_AT_BOUND}) AS n_head_flags{found_columns},
                   argMaxIf(tombstoned_at IS NULL, version, {_READ_AT_BOUND}) AS n_held,
                   {_turns(f"NOT ({_COUNTED}) AND {_READ}", "n_head_version")} AS n_turns,
                   countIf({_READ_AT_BOUND}) AS n_counted_rows,
                   maxIf(sensitivity = 'high', {begun}) AS n_ever_high,
                   maxIf({consolidated}, {begun}) AS n_ever_consolidated,
                   maxIf(version, startsWith(redaction_reason, {{anonymized:String}})
                       AND {begun}) AS n_anonymized_through{admitted_read},
                   maxIf(version, /*label*/) AS n_newest_read,
                   maxIf(version, tombstoned_at IS NOT NULL AND /*label*/) AS n_newest_delete,
                   maxIf(sensitivity = 'high' AND /*label*/, {begun}) AS n_high_read,
                   maxIf(has(tags, 'consolidated') AND /*label*/, {begun})
                       AS n_consolidated_read,
                   maxIf(version, startsWith(redaction_reason, {{anonymized:String}})
                       AND /*label*/ AND {begun}) AS n_anonymized_read
                FROM loom.memory_versions
                WHERE org = {{org:String}} AND /*key*/{where}
                  AND ({_KEY_COLS}) IN (
                      SELECT {_KEY_COLS}
                      FROM loom.memory_versions
                      WHERE org = {{org:String}} AND /*key*/{where} AND {begun}
                  )
                GROUP BY namespace, {_KEY_COLS}
            ){join}
            GROUP BY {_KEY_COLS}
            HAVING named OR (readable AND ({first}))
        )
        """
    return AsOfSet(
        label_scope.fill(sql, label, params, table="loom.memory_versions"),
        params,
        _due_by_s(today),
    )


# A name's place in the pick of `_by_name` after the found bit, from its head at the bound:
# that head's `_TURN_FLAGS` as `_picked` orders an answer (the request may read it and it
# is no delete, then it is of a served status, then the request may read it), then its
# version, in one number. The break and indent continue the line at the depth of the
# column list `_by_name` renders it in.
_HEAD_RANK = (
    "bitOr(bitShiftLeft(toUInt128(bitTest(n_head_flags, 0) * 4 + bitTest(n_head_flags, 2) * 2"
    " + bitTest(n_head_flags, 3)), 64),\n                         toUInt128(n_head_version))"
)


def _aged(first_write: str) -> str:
    """Whether the retention window in force, bound as `w_days` (`_window_removed`), has
    passed a life first written at `first_write` by `now_s`, as the guards drop each version
    of such a life before the rule decides (`app.past_time.aged_out`)."""
    return (
        f"w_days > 0 AND toUInt64(toUnixTimestamp({first_write})) + w_days * 86400"
        " <= {now_s:UInt64}"
    )


def _pick(found: str, rank: str) -> str:
    """A pick of `_by_name`: a name a read by key finds a version of first, then by its
    place `rank`. The found bit is bit 67, the next above the place's flags at bits 64 to
    66."""
    return f"bitOr(bitShiftLeft(toUInt128({found}), 67), {rank})"


def _found(
    today: HeadsToday,
    namespace: str,
    params: dict[str, Any],
    world: datetime | None,
    *,
    head: str,
    lowest: str,
    passes: str,
    served: tuple[str, ...] | None,
    stated_dates_only: bool,
) -> tuple[str, str, str, str]:
    """The two picks of `_by_name`, each of a name a read by key finds a version of
    (`app.past_time.judge`), which `_picked` puts before any other answer, then the name's
    place: the pick over every version of the name (`n_rank`), and the pick as in a
    namespace without the versions the request may not read (`n_read_rank`), which picks
    the name of a key kept for its readable versions alone. Each reads the versions the
    request may read at the bound (`_READ_AT_BOUND`), under `_by_name`'s head order
    `head`, the same order over the opposite state `lowest`, and the set's tests
    `passes`. Also the clause that binds the window's days in the statement that reduces
    each name, and the columns the picks read there. Where no window applies (the
    Postgres authority) no life is tested.

    The head check serves the name's head today (`_SERVES`), and the version the rule
    decides by passes the set's tests, or goes untested where its rows differ, and, with
    `stated_dates_only`, states its start, as the rule withholds one that does not
    (`no_recorded_assertion`). About the record alone that version is the name's head at
    the bound, of the versions the request may read there, whose life the retention
    window must not have passed at `today.now_s`, and the name is placed by that head
    (`_HEAD_RANK`); those are versions the request may read, so the two picks are one.

    About the world time `world` the rule walks the name's versions down from its head and
    decides by the first that may hold then (`domain.past_time.decide`), so the test reads
    that version, found as the list's statement finds it (`past_time._decides`): the newest
    counted version that is no delete and starts by the world time or has no start it could
    hold from (`past_time._holds_by`), above the newest counted delete, of the versions of
    a life the window has not passed, as the guards drop those before the rule walks. The
    first pick finds it over every version, hidden ones too, and the request must be able
    to read it, as a read by key answers a name whose deciding version is hidden as one
    that never existed; the second finds it over the versions the request may read alone.
    It must not have ended by the world time, where the rule answers `ended`, and must be
    of a status in `served` (None for every status), where the rule answers `withdrawn`.
    Such a version is placed by it, as `_picked` orders a found answer by the version
    decided: one the request may read that is no delete, then of a default served status,
    then its version. A name with none keeps the head's place. A head that starts after
    the world time, or that states its start where the version below it that decides does
    not, then neither finds the name nor places it, so the pick takes the other name's
    version where a read by key serves it."""
    days = ""
    window = today.window_fallback is not None
    if window:
        days, _ = _window_removed(today, namespace, params)
    if world is None:
        columns, found = "", f"{_SERVES} AND (n_head_passes OR n_head_differs)"
        if window:
            first_write = f"argMaxIf(created_at, {head}, {_READ_AT_BOUND})"
            columns += f",\n                   {_aged(first_write)} AS n_head_aged"
            found += " AND NOT n_head_aged"
        if stated_dates_only:
            columns += (
                f",\n                   argMaxIf(valid_at IS NOT NULL, {head}, {_READ_AT_BOUND})"
                " AS n_head_stated"
            )
            found += " AND n_head_stated"
        columns += f",\n                   {_HEAD_RANK} AS n_rank"
        pick = _pick(found, "n_rank")
        return days, columns, pick, pick
    holds, ended = _holds_by(world, params)
    walked = _COUNTED + (f" AND NOT ({_aged('created_at')})" if window else "")
    decides = f"{walked} AND tombstoned_at IS NULL AND {holds}"
    read = f"{decides} AND {_READ}"
    deletes = f"{walked} AND tombstoned_at IS NOT NULL"
    # The deciding version's tests as bits: it passes the set's tests (0), it ended by the
    # world time (1), it states its start (2), it is of a default served status (3), it
    # is of a status the search serves (4).
    tests = f"({passes}) + 2 * ({ended}) + 4 * isNotNull(valid_at) + 8 * ({SERVED_ROWS})"
    tested = " AND (bitTest(n_decider_tests, 0) OR n_decider_differs)"
    tested += " AND NOT bitTest(n_decider_tests, 1)"
    if stated_dates_only:
        tested += " AND bitTest(n_decider_tests, 2)"
    if served is not None:
        tests += " + 16 * (toString(status) IN {served:Array(String)})"
        tested += " AND bitTest(n_decider_tests, 4)"
        params["served"] = list(served)

    def placed(found_by: str, decider: str) -> str:
        # A version the request may read that is no delete holds flags 0 and 3
        # (`_HEAD_RANK`).
        return (
            f"if({found_by}, bitOr(bitShiftLeft(toUInt128(5 + 2 * bitTest(n_decider_tests, 3)),"
            f" 64), toUInt128({decider})), {_HEAD_RANK})"
        )

    columns = (
        f",\n                   maxIf(version, {decides}) AS n_decider,"
        f"\n                   maxIf(version, {read}) AS n_decider_read,"
        "\n                   n_decider_read = n_decider"
        f" AND n_decider > maxIf(version, {deletes}) AS n_decides,"
        f"\n                   n_decider_read > maxIf(version, {deletes} AND {_READ})"
        " AS n_decides_read,"
        f"\n                   argMaxIf(toUInt8({tests}), {head}, {read}) AS n_decider_tests,"
        f"\n                   bitXor(maxIf({head}, {read}), maxIf({lowest}, {read}))"
        f" != {_ONE_STATE} AS n_decider_differs,"
        f"\n                   {placed('n_decides', 'n_decider')} AS n_rank,"
        f"\n                   {placed('n_decides_read', 'n_decider_read')} AS n_read_rank"
    )
    return (
        days,
        columns,
        _pick(f"{_SERVES} AND n_decides{tested}", "n_rank"),
        _pick(f"{_SERVES} AND n_decides_read{tested}", "n_read_rank"),
    )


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
    names_key = label_scope.key_sql(label, params, alias="e", table=EMBEDDINGS)
    names = label_scope.namespaces_sql(label, params, alias="e", table=EMBEDDINGS)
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
    return label_scope.fill(sql, label, params, table="loom.memory_versions"), params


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

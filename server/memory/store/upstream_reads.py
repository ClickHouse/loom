"""The version reads of the upstream rule (`server.memory.domain.upstream`).

`ladder_versions` reads, for a list of keys, every identity's newest versions with the
columns the rule reads and no value: the identities holding each key from
`loom.memory_versions`' `by_key` projection, then their versions by full sort-key prefix,
as `past_time.ladder` does. Only for a key where it read a requirement, hypothesis or
experiment version, or a decision version carrying `memory.set_aside`'s trace mark, a
second statement reads the state and cause of each kind version (`version_states`), so a
namespace without kinds reads no `tags`; a caller that reads no state, or the states it
needs beside the ladder, turns it off. The value of a version is read only where two
hashes differ (`past_time.version_rows`). Under the Postgres authority `pg_head_versions`
reads the heads the history must hold for the read to be caught up, and the identities
whose head the label scope hides. The worklist narrows the upstream keys it evaluates to
those whose rows changed after the first edge into them (`changed_upstreams`), and in a
namespace that holds kind rows (`holds_state_rows`) also to those whose refuted or
set-aside state began after it or before an edge into them was declared, or ended after
it, but for a decision restored since it was set aside: it holds no `set-aside:` tag to
find it by. `keys_of_ids` finds the key a row named by id is stored at: where a moved row
went.

`decision_changes_since` and `decision_lapses_since` read a namespace's decision keys
whose rows or records took a version, or whose live rows lapsed, since a cursor: a check
costs the namespace's change rate, whatever number of its keys a caller watches.

The namespace condition comes from `label_scope`. The statements read the namespace by its
names alone: the ladder judges each version it reads by its label columns
(`ladder_versions`), and the states and the reads that name identities or keys only name
what the ladder then judges. The oldest version of each row that `memory.chain`'s ladder
reads beside it (`ladder_versions_by_name`), the check that decides whether a state leg
runs (`holds_state_rows`) and the change reads (`changed_upstreams`) take the whole
condition, each version judged by its own label columns and writer: a row the request may
not read lists no key and adds no leg. The rule reads a key's versions as a run in time,
so a version the request may not read is not dropped from the run, which would give its
time to the version below it: the identity's list ends above it and reads as cut there,
and the rule answers unknown where it would need the versions below. An identity's list
under the target and its list under the derived shadow are judged apart, as the live read
resolves a head under each name. Another person's kept version is left out before a list
is judged (`label_scope.unkept_and`), so beside the shared version or over the shared line
under the shadow it decides nothing for a reader who does not read its set. A list whose
newest version is hidden answers as missing and leaves the other as it reads alone, so
another writer's own row in the shadow decides nothing for a reader who may not read it. A
hidden version below a readable one ends its list there. It cuts the identity under both
names, the versions of both at or below it left out, only when the run of its name below
it is not known: a version the request may read is below it there, or the list was read to
its limit. With nothing readable below it, its name held no head the request may read at
its time, as the live read then served the other name's head, so it cuts nothing. A
version left out under a label state read short is judged as any other the condition
leaves out: a read serves fewer rows. Under the Postgres authority the heads read beside
the ladder are judged the same way, each name's apart, so a list whose head is hidden
keeps no version even before the history holds that head, though a cut the ladder made
under that name below it stands until then (`upstream.read_ladder`). Another person's kept
version stored as an identity's head under the shadow is no head: the newer of the newest
revision of its row key the history lacks and the history's newest version of it, each
under no set the request leaves out, stands in its place (`heads_beside`), else nothing,
so the identity's shared versions stand as where it was never written. The ladder, the
change reads and the Postgres heads read the versions a label leaves out too, so a request
holds its store figures back by its scope (`request_work.withhold_store_parts_under`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, NamedTuple, cast
from uuid import UUID

from server.core import label_scope, naming, pg, request_work
from server.core.background import gather_or_cancel
from server.core.ch_params import chunks_multi, rendered_width
from server.core.datetimes import as_aware_utc, to_naive_utc_second
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain import code_change
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.delete_marks import AMEND_TRACE, MOVE_MARK, SET_ASIDE_TRACE, moved_from
from server.memory.domain.memory_types import KIND_TYPES
from server.memory.domain.record_kinds import (
    NON_DECISION_KINDS,
    SET_ASIDE_TAGS,
    Pursuit,
    cause_sql,
    state_sql,
)
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.transcript_rows import EVENT_SOURCE_TRACE
from server.memory.domain.upstream import (
    EPOCH,
    NO_UNTIL,
    ChangeCursor,
    DecisionChanges,
    DecisionLapses,
    LapseCursor,
    Version,
    VersionState,
    merge_change_reads,
)
from server.memory.store import pg_memory
from server.memory.store.past_time import LADDER_VERSIONS, KeyId, heads_filled, scope_filled
from server.memory.store.rows import version_time

_SCOPE = "/*scope*/"
_UNKEPT_WHERE = "/*unkept_where*/"
_LABEL_COLUMNS = "/*label_columns*/"
_MICROSECOND = timedelta(microseconds=1)

# The identities that hold each of `keys`, from the `by_key` projection: what both reads
# below take their versions by.
_HOLDERS = """(agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND /*key*/
                AND memory_key IN {keys:Array(String)}/*scope*/
          )/*scope*/"""

# `past_time._LADDER_SQL` with the columns the rule reads, each identity's newest versions
# under each name it is held under: whether the request's label condition admits each
# version (`readable`), judged as the receipt ladder judges it, and, while the condition
# reads them (`/*label_columns*/`), the label columns a version carries. The move marker is
# cut out of the trace here, so no trace leaves the server; a `memory.amend` correction and
# an event distilled from a run are flagged.
_LADDER_VERSIONS_SQL = (
    """
        SELECT namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS memory_id/*label_columns*/, (/*label*/) AS readable,
               version, toString(status) AS status,
               toStringCutToZero(content_sha256) AS sha256, actor, memory_type,
               tombstoned_at, invalid_at, expires_at, valid_to, on_expire, superseded_by,
               duplicate_of, verified_by, verified_at, verified_sha256, confirmed_at,
               redacted_at, redaction_reason, pinned, lock_mode, lock_until,
               startsWith(source_trace, {amend:String}) AS correction,
               startsWith(source_trace, {aside:String}) AS aside,
               startsWith(source_trace, {event:String}) AS event,
               if(position(source_trace, {marker:String}) > 0,
                  substring(source_trace,
                            position(source_trace, {marker:String}) + length({marker:String})),
                  '') AS moved
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND /*key*/
          AND """
    + _HOLDERS
    + """/*unkept_where*/
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key
        """
)


# The oldest version of each row of the identities holding a key that the request's label
# scope admits, under each name, by (namespace, memory_id), with the label columns it is
# stored with: read whole, with no limit, so a version past where the ladder's statement
# ends a list counts as one before it. The label columns take aliases of their own: one
# named for its column would stand for the aggregate in the label condition.
_OLDEST_ADMITTED_SQL = (
    """
        SELECT namespace, toString(memory_id) AS memory_id, min(version) AS oldest,
               argMin(label_set_id, version) AS oldest_set,
               argMin(reach_removed, version) AS oldest_removed
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND /*key*/
          AND """
    + _HOLDERS
    + """
        WHERE /*label*/
        GROUP BY namespace, memory_id
        """
)


# The state and cause of each requirement, hypothesis, experiment and decision version of
# the identities holding a key, newest first as the ladder reads them: kind versions only,
# less the kept sets the request does not read (`/*unkept_where*/`, as `ladder_versions`
# leaves them out), so an identity's `per` newest under each name hold every kind version
# among the `per` the ladder lists there.
# What `Version.state` and `Version.state_cause` hold, set only on the versions the
# ladder lists and judged.
_VERSION_STATES_SQL = (
    f"""
        SELECT toString(memory_id) AS memory_id, version,
               {state_sql()} AS kind_state, {cause_sql()} AS state_cause
        FROM loom.memory_versions FINAL
        PREWHERE org = {{org:String}} AND /*key*/
          AND memory_type IN {{kinds:Array(String)}}
          AND """
    + _HOLDERS
    + """/*unkept_where*/
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key
        """
)


def _version(r: dict[str, Any]) -> Version:
    """A version as the ladder's statement answers it, with the label columns it selected."""
    sha = str(r["sha256"])
    return Version(
        namespace=str(r["namespace"]),
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        version=int(r["version"]),
        stamped_at=as_aware_utc(version_time(int(r["version"]))),
        status=str(r["status"]),
        content_sha256=sha,
        actor=str(r["actor"] or ""),
        memory_type=str(r["memory_type"] or ""),
        tombstoned_at=as_aware_utc(r["tombstoned_at"]),
        invalid_at=as_aware_utc(r["invalid_at"]),
        expires_at=as_aware_utc(r["expires_at"]),
        valid_to=as_aware_utc(r["valid_to"]),
        on_expire=str(r["on_expire"] or ""),
        superseded_by=str(r["superseded_by"] or ""),
        duplicate_of=str(r["duplicate_of"] or ""),
        verified_by=str(r["verified_by"] or ""),
        verified_at=as_aware_utc(r["verified_at"]),
        verified_sha256=str(r["verified_sha256"] or ""),
        confirmed_at=as_aware_utc(r["confirmed_at"]),
        redacted_at=as_aware_utc(r["redacted_at"]),
        redaction_reason=str(r["redaction_reason"] or ""),
        moved_from=moved_from(MOVE_MARK + r["moved"]) if r["moved"] else None,
        correction=bool(r["correction"]),
        event=bool(r["event"]),
        held=code_change.held(r | {"sha": sha}),
        pinned=bool(r["pinned"]),
        label_set_id=int(r.get("label_set_id") or 0),
        reach_removed=tuple(map(str, r.get("reach_removed") or ())),
    )


class StandIn(NamedTuple):
    """A version of a shadow row key that stands for another person's kept head there, as
    the head a namespace that never held the kept version holds: its memory id, its version
    and whether the request may read it."""

    memory_id: str
    version: int
    admitted: bool


class Ladder(NamedTuple):
    """`ladder_versions`' answer: each key's versions, the identities whose list of a key
    was cut, and each identity's newest version under the derived shadow that the statement
    read, listed or not (`NamedLadder.shadow_newest`)."""

    versions: dict[str, list[Version]]
    cut: set[KeyId]
    shadow_newest: dict[KeyId, StandIn]


async def ladder_versions(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    label: LabelScope | None = None,
    states: bool = True,
    ch: _CHClient | None = None,
) -> Ladder:
    """The versions of each of `keys` inside `scope`, every identity's newest
    `LADDER_VERSIONS` under each name, with no value, each kind version with its state
    unless `states` is False; and the identities whose list of a key was cut, so a version
    older than its oldest listed one may be held. A key the history holds no version of
    maps to an empty list. Each identity's newest version under the shadow that the
    statement read comes beside them, which `heads_beside` weighs for another person's kept
    head there.

    Each version is judged under `label` in the statement, the request's label scope of
    the namespace unless a write passes the plain filter of the one it rewrites
    (`label_scope.every_row`). An identity's list under each name, the target and its
    derived shadow, ends above the newest version `label` leaves out there, or past
    `LADDER_VERSIONS`; the lists are judged apart, as the live read resolves a head under
    each name, since a kept version and the shared one beside it can hold one identity
    and one memory id. Another person's kept version is left out before a list is judged
    (`label_scope.unkept_and`), so it never ends the identity's list under the shadow
    above a shared line. A list that a hidden head ends answers as missing, and the
    identity reads as its list under the other name reads. The end past `LADDER_VERSIONS`
    cuts the identity there under both names, its versions at or below that version left
    out, and so does a hidden version below a readable one when the list holds a version
    `label` admits below it, or was read to its limit: the rule runs an identity's
    versions under both names as one history (`upstream.event_times`), so a hidden
    version never lets a version below it stand for a time its name's run is not known.
    A hidden version with no readable one below it cuts nothing: before the next
    readable version above it, its name held no head `label` admits, so a row the
    request cannot read, such as another writer's own row in the shadow, changes no
    list. The limit counts the versions `label` leaves out too, as a cap on a read by
    the names alone does: in the rare list where they fill it below a hidden version,
    the identity is cut there, where without them it would read whole. Each version is
    judged under the whole condition, with its writer and table named, so the reader's
    own rows of a set read on those rows alone are listed, as the live read serves them,
    and so is a row of a set judged by its entries (`loom.label_sets`), as the
    worklist's change read judges it. A version left out under a label state the scope
    read short (`summary_unread`, `shadows_unread`, `capped`, `items_unchecked`,
    `items_past_bound`) is judged as any other the scope leaves out, as every read of it
    serves fewer rows: whether it exists changes no answer a hidden head gives. The
    state statement is sent for the kind versions each name's list holds, so a version a
    list never reaches sends none. A scope with nothing to leave out selects and judges
    no label column."""
    read = await _ladder(
        org, namespace, keys, scope=scope, label=label, states=states, ch=ch, by_name=False
    )
    return Ladder(read.versions, {key_id for _, key_id in read.cut}, read.shadow_newest)


class OldestVersion(NamedTuple):
    """The oldest version of a row the request's label scope admits, with the name and
    label columns it is stored with."""

    namespace: str
    version: int
    label_set_id: int
    reach_removed: tuple[str, ...]


class NamedLadder(NamedTuple):
    """`ladder_versions_by_name`'s answer: each key's versions, each with its label
    columns; each name's list of an identity cut short, by (namespace, identity); and the
    oldest version of each row the request's label scope admits, by (namespace,
    memory_id), from a read of every version (`_OLDEST_ADMITTED_SQL`). `_ladder` fills
    `oldest` by name alone, and `shadow_newest`, each identity's newest version under the
    shadow as the statement judged it, for `ladder_versions` alone."""

    versions: dict[str, list[Version]]
    cut: set[tuple[str, KeyId]]
    oldest: dict[tuple[str, str], OldestVersion]
    shadow_newest: dict[KeyId, StandIn]


async def ladder_versions_by_name(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> NamedLadder:
    """`ladder_versions` for a read that shows one row, with no state: the same lists,
    each identity's under the target and under the derived shadow listed and ended
    apart, and every version carries its label columns, which the statement selects
    whatever the scope reads. Each list stands as it was read and its end cuts it alone,
    named by the name it is under and the identity, a hidden head's too: such a reader
    times and judges a row by its own name's versions (`chain._facts`), never as one
    history with the other name's, so an end there, a hidden head's or a hidden
    version's below a readable one, says nothing of the other name's row. A version
    hidden under one name leaves the other's list as it reads without it, so a reader is
    served a row's versions as if a row it cannot read, another person's kept version
    beside the shared one, were not there. Each row's oldest admitted version is read
    beside the ladder, whole, so whether a row of the same id under the other name
    started earlier hangs neither on where that name's list was cut nor on how many
    hidden versions it holds."""
    return await _ladder(
        org, namespace, keys, scope=scope, label=None, states=False, ch=ch, by_name=True
    )


class _Ended(NamedTuple):
    """Each identity's list under each name, by (namespace, identity), and where each list
    that ended did: the version that ended it, or None for a hidden head, which answers
    as missing; the ended lists whose run below their end is not known; and the keys a
    listed version of which may carry a state."""

    lists: dict[tuple[str, KeyId], list[Version]]
    ends: dict[tuple[str, KeyId], int | None]
    unknown: set[tuple[str, KeyId]]
    stated: set[str]


def _ended_lists(rows: Sequence[dict[str, Any]], per: int) -> _Ended:
    """`_ladder`'s lists of `rows`, newest first by key, each version judged by the
    statement (`readable`): a list ends above its first hidden version, or past
    `LADDER_VERSIONS`. Its run below the end is not known for the end past
    `LADDER_VERSIONS`, or a hidden version above a version the request may read or above
    the last row the statement read of a list it read to its limit (`per` rows)."""
    lists: dict[tuple[str, KeyId], list[Version]] = {}
    ends: dict[tuple[str, KeyId], int | None] = {}
    unknown: set[tuple[str, KeyId]] = set()
    read_of: dict[tuple[str, KeyId], int] = {}
    # A decision is set aside anew only on a version carrying `memory.set_aside`'s trace
    # mark (`delete_marks` names the writes that stamp it, a restore and a copy included):
    # a key with none read needs no state.
    stated: set[str] = set()
    for r in rows:
        key_id: KeyId = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), r["memory_key"])
        held = (str(r["namespace"]), key_id)
        read_of[held] = read_of.get(held, 0) + 1
        hidden = not r["readable"]
        if held in ends:
            if not hidden and ends[held] is not None:
                unknown.add(held)
            continue
        listed = lists.setdefault(held, [])
        if hidden or len(listed) >= LADDER_VERSIONS:
            ends[held] = None if hidden and not listed else int(r["version"])
            if not hidden:
                unknown.add(held)
            continue
        listed.append(_version(r))
        kind = r["memory_type"]
        if kind in NON_DECISION_KINDS or (kind == "decision" and r["aside"]):
            stated.add(key_id[3])
    unknown |= {held for held, end in ends.items() if end and read_of[held] >= per}
    return _Ended(lists, ends, unknown, stated)


def _shadow_newest(rows: Sequence[dict[str, Any]], shadow: str) -> dict[KeyId, StandIn]:
    """Each identity's newest version under `shadow` among the ladder's `rows`, newest first
    by key, whether its list reached it or not, judged as the statement judged it."""
    newest: dict[KeyId, StandIn] = {}
    for r in rows:
        key_id: KeyId = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), r["memory_key"])
        if r["namespace"] == shadow and key_id not in newest:
            newest[key_id] = StandIn(str(r["memory_id"]), int(r["version"]), bool(r["readable"]))
    return newest


async def _ladder(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    label: LabelScope | None,
    states: bool,
    ch: _CHClient | None,
    by_name: bool,
) -> NamedLadder:
    """The ladder both reads share: each identity's list under each name ends at the
    newest version `label` leaves out there, or past `LADDER_VERSIONS`. With `by_name`
    each end cuts its own list, named by its name. Else a hidden head answers as missing,
    and an end cuts the identity under both names, named under '', where the run of its
    name below it is not known (`ladder_versions`). Only `by_name` reads each row's oldest
    admitted version beside it. The versions are read by the names alone and judged after,
    so the read holds the request's store figures back by `label`
    (`request_work.withhold_store_parts_under`), a plain one where the org may hold a
    labelled row."""
    out: dict[str, list[Version]] = {k: [] for k in keys}
    if not keys:
        return NamedLadder(out, set(), {}, {})
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted(set(keys)),
        "per": LADDER_VERSIONS + 1,
        "amend": AMEND_TRACE,
        "marker": MOVE_MARK,
        "aside": SET_ASIDE_TRACE,
        "event": EVENT_SOURCE_TRACE,
    }
    if label is None:
        label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = _LADDER_VERSIONS_SQL.replace(_SCOPE, scope_and(scope, params))
    # Another person's kept version is left out before a list is judged: as the newest
    # version of the identity's list under the shadow it would answer that list as missing,
    # the shared line below it with it. A list by name leaves nothing out, so there such a
    # kept version over a shared line under the shadow ends that list.
    unkept = (
        ""
        if by_name
        else label_scope.unkept_and(label, namespace, params, table="loom.memory_versions")
    )
    where = "\n        WHERE " + unkept.removeprefix(" AND ") if unkept else ""
    sql = sql.replace(_UNKEPT_WHERE, where)
    if by_name:
        sql = sql.replace(_LABEL_COLUMNS, f", {', '.join(label_scope.DEPENDENT_COLUMNS)}")
    sql = label_scope.fill(sql, label, params, table="loom.memory_versions")
    reads = [query_all_sliced(ch, sql, params, "keys")]
    if by_name:
        # Read on every call, whatever the lists hold: the statements a read sends never
        # hang on how many hidden versions a list holds.
        first: dict[str, Any] = {"org": org, "keys": params["keys"]}
        first_sql = _OLDEST_ADMITTED_SQL.replace(_SCOPE, scope_and(scope, first))
        first_sql = label_scope.fill(first_sql, label, first, table="loom.memory_versions")
        reads.append(query_all_sliced(ch, first_sql, first, "keys"))
    rows, *firsts = await gather_or_cancel(*reads)
    lists, ends, unknown, stated = _ended_lists(rows, params["per"])
    cut: set[tuple[str, KeyId]] = set(ends)
    cut_at: dict[KeyId, int] = {}
    if not by_name:
        for held in unknown:
            end = ends[held] or 0
            cut_at[held[1]] = max(cut_at.get(held[1], 0), end)
        cut = {("", key_id) for key_id in cut_at}
    for (_, key_id), listed in lists.items():
        end = cut_at.get(key_id, 0)
        out.setdefault(key_id[3], []).extend(v for v in listed if v.version > end)
    for versions in out.values():
        versions.sort(key=lambda v: v.version, reverse=True)
    if states and stated:
        found = await version_states(org, namespace, sorted(stated), scope=scope, ch=ch)
        for key in stated:
            out[key] = [
                replace(v, state=kind_state.state, state_cause=kind_state.cause)
                if (kind_state := found.get((v.memory_id, v.version)))
                else v
                for v in out[key]
            ]
    oldest = {
        (str(r["namespace"]), str(r["memory_id"])): OldestVersion(
            str(r["namespace"]),
            int(r["oldest"]),
            int(r["oldest_set"]),
            tuple(map(str, r["oldest_removed"])),
        )
        for read in firsts
        for r in read
    }
    newest = {} if by_name else _shadow_newest(rows, naming.shadow_of(namespace))
    return NamedLadder(out, cut, oldest, newest)


async def version_states(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], VersionState]:
    """The kind state (`record_kinds.state_value`) and cause (`cause_value`) of each
    version of `keys` inside `scope` that holds a state, by (memory_id, version), every
    identity's newest `LADDER_VERSIONS` kind versions under each name read, less the kept
    sets the request does not read (`label_scope.unkept_and`), as `ladder_versions` leaves
    them out. The namespace is read by its names alone: a caller sets a state only on a
    version its ladder lists, which `ladder_versions` judged under the whole condition in
    its statement."""
    if not keys:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted(set(keys)),
        "kinds": sorted(KIND_TYPES),
        "per": LADDER_VERSIONS,
    }
    sql = await scope_filled(_VERSION_STATES_SQL, scope, params, org=org, namespace=namespace)
    rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    return {
        (str(r["memory_id"]), int(r["version"])): VersionState(
            cast(Pursuit, r["kind_state"]), str(r["state_cause"])
        )
        for r in rows
        if r["kind_state"]
    }


class PgHeads(NamedTuple):
    """`pg_head_versions`' answer, each by the name it is under and its identity: the heads
    the history must hold, the heads the request's label scope hides, and, by identity,
    each shadow head that is another person's kept version, as `(memory_id, version)`."""

    heads: dict[tuple[str, KeyId], tuple[str, int]]
    hidden: set[tuple[str, KeyId]]
    kept: dict[KeyId, tuple[str, int]]


async def pg_head_versions(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    label: LabelScope | None = None,
) -> PgHeads:
    """Under the Postgres authority, the `(memory_id, version)` of each head at `keys`
    inside `scope` that `label` admits, and each head it hides, both by the name the head
    is under and its identity: an identity can hold a head under the target and under its
    derived shadow, and the history must hold each (`upstream.lagging_ids`). All are
    empty under ClickHouse. `label` defaults to the request's label scope of the
    namespace; a write that decides on every row passes the plain filter of the names it
    decides on (`label_scope.every_row`). A caller reads the identity's list under a
    hidden head's name as missing, as `ladder_versions` reads a list a hidden head ends,
    on label state read whole or short, whatever version of it the history holds yet: one
    the history has not received would otherwise leave its older version standing for the
    key. The heads are judged after they are read, so the read holds the request's store
    figures back by `label` (`request_work.withhold_store_parts_under`).

    A head in the shadow under a kept set that `ladder_versions` leaves out
    (`label_scope.kept_unread`) is another person's kept version: it is no head here
    either, and goes in `kept`, for `heads_beside` to put the head a namespace that never
    held it holds in its place."""
    if not pg.enabled():
        return PgHeads({}, set(), {})
    if label is None:
        label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    shadow = naming.shadow_of(namespace)
    unread = label_scope.kept_unread(label, namespace, table="loom.memory_versions") or frozenset()
    # The heads the history's versions are of: not a version a publication request lets in.
    label = label_scope.without_requested(label)
    found = PgHeads({}, set(), {})
    for r in await pg_memory.head_versions_at_keys(org, namespace, keys, scope=scope, label=label):
        key_id: KeyId = (
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        named = (str(r["namespace"]), key_id)
        head = (str(r["memory_id"]), int(r["version"]))
        if r["namespace"] == shadow and int(r["label_set_id"] or 0) in unread:
            found.kept[key_id] = head
        elif label_scope.admits(r, label, table="loom.memory"):
            found.heads[named] = head
        else:
            found.hidden.add(named)
    return found


class KeptHead(NamedTuple):
    """Another person's kept head in the shadow, as `(memory_id, version)`, and the newest
    revision of its row key that the history lacks and the request does not leave out
    (None for none)."""

    head: tuple[str, int]
    lacking: StandIn | None


async def pg_kept_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    label: LabelScope,
) -> dict[KeyId, KeptHead]:
    """Under the Postgres authority, by identity, each head of the shadow at `keys` inside
    `scope` under a kept set that `ladder_versions` leaves out (`label_scope.kept_unread`),
    with the revisions of its row key the history lacks, owed or parked
    (`pg_memory.kept_heads_at_keys`): one statement for each `pg_memory.KEPT_KEYS_MAX` of
    `keys`, sent whatever the shadow holds for a request that reads a set of it, which
    reads the journal rows of its keys inside `scope` and the delivery of each whenever the
    request has such a set, whatever `keys` hold. Of those revisions, the newest under no
    such set stands beside the head, judged by `label` as `pg_head_versions` judges a head.
    Nothing for a request that reads no set of the shadow. The kept heads are read by the
    names alone and judged after, so the read holds the request's store figures back by
    `label` (`request_work.withhold_store_parts_under`)."""
    unread = label_scope.kept_unread(label, namespace, table="loom.memory_versions")
    if unread is None:
        return {}
    await request_work.withhold_store_parts_under(org, label)
    shadow = naming.shadow_of(namespace)
    judged = label_scope.without_requested(label)
    found: dict[KeyId, KeptHead] = {}
    for r in await pg_memory.kept_heads_at_keys(org, shadow, keys, sorted(unread), scope=scope):
        key_id: KeyId = (
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        lacking = [u for u in r["undelivered"] if int(u["label_set_id"] or 0) not in unread]
        newest = max(lacking, key=lambda u: int(u["version"]), default=None)
        stand_in = None
        if newest is not None:
            row = {**newest, "namespace": shadow}
            admitted = label_scope.admits(row, judged, table="loom.memory")
            stand_in = StandIn(str(newest["memory_id"]), int(newest["version"]), admitted)
        found[key_id] = KeptHead((str(r["memory_id"]), int(r["version"])), stand_in)
    return found


class Beside(NamedTuple):
    """`heads_beside`' answer, as `upstream.KeysRead` takes it."""

    heads: dict[tuple[str, KeyId], tuple[str, int]]
    hidden: set[tuple[str, KeyId]]
    unknown: set[KeyId]


def heads_beside(
    namespace: str, pg_heads: PgHeads, kept: Mapping[KeyId, KeptHead], ladder: Ladder
) -> Beside:
    """The heads the ladder is checked against, the heads hidden from the request, and the
    identities read as cut, from the Postgres heads (`pg_head_versions`), the kept heads
    read before the ladder (`pg_kept_heads`) and the ladder itself. In place of another
    person's kept head stands the newer of the newest revision of its row key the history
    lacks and the history's newest version of it the ladder read (`Ladder.shadow_newest`),
    as the head a namespace that never held the kept version holds: a head where the
    request may read it, which reports the identity as lagging if the history lacks it
    (`upstream.lagging_ids`), and a hidden one where it may not, which leaves its list
    under the shadow missing. With neither, the kept head leaves the identity's versions as
    they are. A kept head the first read did not find, or found at another version, was
    written between the two reads, so what its row key lacked is not known: its identity
    reads as cut."""
    shadow = naming.shadow_of(namespace)
    found = Beside(dict(pg_heads.heads), set(pg_heads.hidden), set())
    for key_id, head in pg_heads.kept.items():
        seen = kept.get(key_id)
        if seen is None or seen.head != head:
            found.unknown.add(key_id)
            continue
        stood = [s for s in (seen.lacking, ladder.shadow_newest.get(key_id)) if s is not None]
        if not stood:
            continue
        top = max(stood, key=lambda s: s.version)
        if top.admitted:
            found.heads[(shadow, key_id)] = (top.memory_id, top.version)
        else:
            found.hidden.add((shadow, key_id))
    return found


# Whether the namespace holds a requirement, hypothesis or experiment row, or a decision row
# the server set aside, inside the scope: each leg is pruned by its own skip index
# (`type_skip`, then `tags_skip` on the set-aside tags), so a namespace without kind rows
# reads no granule. Any version the request may read counts, which can only add a state
# leg that finds nothing; each is judged by its own label columns and writer, so a row the
# request may not read never adds the leg, and its own rows of a set it reads on them
# alone do.
_HOLDS_STATE_ROWS_SQL = """
        SELECT 1 AS held FROM loom.memory
        WHERE org = {org:String} AND /*label*/
          AND memory_type IN {ndk:Array(String)}/*scope*/
        LIMIT 1
        UNION ALL
        SELECT 1 AS held FROM loom.memory
        WHERE org = {org:String} AND /*label*/
          AND memory_type = 'decision' AND hasAny(tags, {aside:Array(String)})/*scope*/
        LIMIT 1
        """

# The identities holding each of `keys` with a requirement, hypothesis or experiment row, or
# a decision row the server set aside, read from `loom.memory` in the same two legs. Tags
# carry the state on every version, so a decision written again since it was set aside is
# still found, and one restored since is not.
_STATE_HOLDERS = """(agent, user_id, session_id, memory_key) IN (
                  SELECT agent, user_id, session_id, memory_key FROM loom.memory
                  WHERE org = {org:String} AND /*key*/
                    AND memory_key IN {keys:Array(String)}
                    AND memory_type IN {ndk:Array(String)}/*scope*/
                  UNION ALL
                  SELECT agent, user_id, session_id, memory_key FROM loom.memory
                  WHERE org = {org:String} AND /*key*/
                    AND memory_key IN {keys:Array(String)}
                    AND memory_type = 'decision' AND hasAny(tags, {aside:Array(String)})/*scope*/
              )/*scope*/"""


def _legs(*columns: str) -> str:
    """Each version read twice, once under its own name and once under '' for both names,
    and the window that compares each with the one before it in the same row and leg, and
    with the same value of each of `columns`."""
    by = "".join(f"{c}, " for c in columns)
    return f"""
            ARRAY JOIN [toString(namespace), ''] AS leg
            WINDOW w AS (PARTITION BY leg, {by}memory_key, memory_id ORDER BY version
                         ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)"""


# The keys whose rows changed state (hash, status, deleted, or when the row stops being
# served) after the key's `since`, or whose expiry or stated end passed since then; each
# with its newest such time. A version whose state equals the one before it (a touch, a
# tag edit, a verification) changes no claim, so it neither lists a key nor moves it up. A
# new expiry or stated end is a new state: a row re-set after its expiry passed is served
# again under the same id and hash. A tuple holding a NULL compares as NULL, so the two
# times are read as 0 when unset. `{keys}` and `{sinces}` are parallel arrays.
# Each row's versions are compared twice (`_legs`): under each name alone, as a reader of
# one name reads them, and under both names together, as the rule runs a reader's history
# of both. A kept version and the shared one beside it hold one memory id, so a shared
# version that matches the kept one before it changed against its own, and one that
# matches its own changed against the kept one between. Each name's list is limited apart,
# the versions the request may not read counted, as the ladder limits it. The versions the
# request may read, each judged by its own label columns and writer (`/*label*/`), are
# compared with each other alone (`changed`). The ladder depends on a version the request
# may not read only through the newest such version of a list, so a version is a change
# where it is readable and the version directly below it in its name's list of the
# identity is not, or the other way round (`flipped`), at the time it was written: the
# list then ends at it, or no longer does. A later version the request may not read above
# one it may not read, or a redaction or a delete stamped on such a version in place,
# changes nothing, and an identity that holds only versions the request may not read lists
# no key, so the worklist runs no batch for it.
_CLAIM_CHANGES_SQL = (
    """
        SELECT memory_key, max(if(changed, ev, written)) AS newest
        FROM (
            SELECT memory_key, ev, written,
                   readable AND ((ev > since AND (n = 1 OR state != before))
                                 OR (on_expire != 'demote' AND expires_at > since
                                     AND expires_at <= now())
                                 OR (valid_to > since AND valid_to <= now())) AS changed,
                   readable != readable_before AND written > since AS flipped
            FROM (
                SELECT memory_key, ev, written, since, expires_at, valid_to, on_expire,
                       readable, readable_before, state,
                       lagInFrame(state) OVER w AS before, row_number() OVER w AS n
                FROM (
                    SELECT namespace, memory_key, memory_id, version, expires_at, valid_to,
                           on_expire,
                           transform(memory_key, {keys:Array(String)},
                                     {sinces:Array(DateTime)}, toDateTime(0)) AS since,
                           fromUnixTimestamp64Nano(toInt64(version)) AS written,
                           greatest(written, ifNull(invalid_at, toDateTime(0)),
                                    ifNull(tombstoned_at, toDateTime(0)),
                                    ifNull(redacted_at, toDateTime(0))) AS ev,
                           tuple(toStringCutToZero(content_sha256), toString(status),
                                 isNull(tombstoned_at), ifNull(expires_at, toDateTime(0)),
                                 ifNull(valid_to, toDateTime(0)), on_expire) AS state,
                           (/*label*/) AS readable,
                           lagInFrame(readable) OVER (
                               PARTITION BY namespace, agent, user_id, session_id, memory_key
                               ORDER BY version
                               ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS readable_before
                    FROM loom.memory_versions FINAL
                    PREWHERE org = {org:String} AND /*key*/
                      AND """
    + _HOLDERS
    + """
                    ORDER BY memory_key, version DESC
                    LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key
                )
                """
    + _legs("readable")
    + """
            )
        )
        WHERE changed OR flipped
        GROUP BY memory_key"""
)

# The keys whose kind row is refuted or set aside in a run of versions that started after
# the key's `since`, or before the key's `declared`, the latest declaration of an edge into
# it no later write re-affirmed: such an edge raises a note for a state that began before
# it (`upstream.state_reference`), whatever its write time; and the keys whose kind row's
# last such run ended after `since`, which a dependent set aside for that premise hears
# (`upstream.reinstated_changes`), but for a decision restored since it was set aside: it
# holds no `set-aside:` tag for `_STATE_HOLDERS` to find, so the `reinstated` notes of
# rows resting on it show on reads only. `{declared}` (epoch microseconds, 0 for none) is
# parallel to `{keys}`. Each row's runs are read under each name alone and under both names
# together (`_legs`), over the versions the request may read alone.
_STATE_CHANGES_SQL = (
    """
        SELECT memory_key, if(head_state != '', run_start, ended) AS newest
        FROM (
            SELECT memory_key, argMax(kind_state, version) AS head_state,
                   maxIf(ev, n = 1 OR kind_state != before) AS run_start,
                   maxIf(ev, n > 1 AND kind_state = '' AND before != '') AS ended,
                   any(since) AS since, any(declared) AS declared
            FROM (
                SELECT leg, memory_key, memory_id, version, ev, since, declared, kind_state,
                       lagInFrame(kind_state) OVER w AS before, row_number() OVER w AS n
                FROM (
                    SELECT namespace, memory_key, memory_id, version,
                           fromUnixTimestamp64Nano(toInt64(version)) AS ev,
                           transform(memory_key, {keys:Array(String)},
                                     {sinces:Array(DateTime)}, toDateTime(0)) AS since,
                           fromUnixTimestamp64Micro(transform(
                               memory_key, {keys:Array(String)},
                               {declared:Array(Int64)}, toInt64(0))) AS declared,
                           """
    + state_sql()
    + """ AS kind_state
                    FROM loom.memory_versions FINAL
                    PREWHERE org = {org:String} AND /*key*/
                      AND memory_type IN {kinds:Array(String)}
                      AND """
    + _STATE_HOLDERS
    + """
                    WHERE /*label*/
                    ORDER BY memory_key, version DESC
                    LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key
                )
                """
    + _legs()
    + """
            )
            GROUP BY leg, memory_key, memory_id
        )
        WHERE (head_state != '' AND (run_start > since OR run_start < declared))
           OR (head_state = '' AND ended > since)
        """
)

_NEWEST_FIRST = """
        ORDER BY newest DESC, memory_key
        LIMIT {limit:UInt32}
        """


def _changed_sql(states: bool, label: LabelScope, params: dict[str, Any]) -> str:
    """The claim changes alone, or with the state changes beside them, newest first,
    under `label`."""
    sql = _CLAIM_CHANGES_SQL + _NEWEST_FIRST
    if states:
        sql = (
            "SELECT memory_key, max(newest) AS newest FROM ("
            + _CLAIM_CHANGES_SQL
            + " UNION ALL "
            + _STATE_CHANGES_SQL
            + ") GROUP BY memory_key"
            + _NEWEST_FIRST
        )
    return label_scope.fill(sql, label, params, table="loom.memory_versions")


async def holds_state_rows(
    org: str, namespace: str, *, scope: ReadFilters, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace may hold a refuted or set-aside row inside `scope` that the
    request may read: a requirement, hypothesis or experiment row, or a decision row set
    aside. Without one, `changed_upstreams` needs no state leg."""
    params: dict[str, Any] = {
        "org": org,
        "ndk": sorted(NON_DECISION_KINDS),
        "aside": list(SET_ASIDE_TAGS),
    }
    sql = await heads_filled(_HOLDS_STATE_ROWS_SQL, scope, params, org=org, namespace=namespace)
    return bool(await (ch or _default_client()).query_all(sql, params))


async def changed_upstreams(
    org: str,
    namespace: str,
    since: Mapping[str, datetime],
    *,
    scope: ReadFilters,
    limit: int,
    states: bool = False,
    declared: Mapping[str, datetime] | None = None,
    ch: _CHClient | None = None,
) -> list[tuple[str, datetime]]:
    """The keys of `since` whose rows inside `scope` changed state after the key's time,
    or whose expiry or stated end passed since then, each with its newest such time:
    newest first, then by key, at most `limit`. With `states` (`holds_state_rows`), also
    those whose refuted or set-aside state began after it or before the key's time in
    `declared`, or ended after it. Every key whose claim or state can differ from what a
    dependent stood behind is listed, unless `limit` cuts it, or it is a decision restored
    since it was set aside: it holds no `set-aside:` tag for `_STATE_HOLDERS` to find, so
    the `reinstated` notes of rows resting on it show on reads only. A row's versions are
    compared under each name alone and under both names together (`_legs`), so a version
    under one name, such as a kept version a reader may not read, never hides a change
    the other name's versions hold; a change only one comparison shows lists the key all
    the same, and the ladder then judges it. Only the versions the request may read are
    compared with each other; one it may not read is a change where the version directly
    below it in its name's list is readable, and one it may read where the version below
    is not (`_CLAIM_CHANGES_SQL`), as the ladder ends a list at its newest hidden version:
    an identity that holds only rows it may not read lists no key and adds no batch to the
    worklist, and another writer's write over its own hidden row lists none. The versions
    are read by the names alone and judged after, so the read holds the request's store
    figures back by its scope (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "per": LADDER_VERSIONS + 1, "limit": int(limit)}
    columns: tuple[str, ...] = ("keys", "sinces")
    rows_in: list[tuple[Any, ...]] = sorted(since.items())
    if states:
        params |= {
            "kinds": sorted(KIND_TYPES),
            "ndk": sorted(NON_DECISION_KINDS),
            "aside": list(SET_ASIDE_TAGS),
        }
        columns += ("declared",)
        declared = declared or {}
        rows_in = [
            (key, at, (declared[key] - EPOCH) // _MICROSECOND if key in declared else 0)
            for key, at in rows_in
        ]
    if not rows_in:
        return []
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = _changed_sql(states, label, params).replace(_SCOPE, scope_and(scope, params))
    found: list[tuple[str, datetime]] = []
    for part in chunks_multi(rows_in, widths=lambda r: tuple(map(rendered_width, r))):
        arrays = (list(col) for col in zip(*part, strict=True))
        rows = await (ch or _default_client()).query_all(
            sql, params | dict(zip(columns, arrays, strict=True))
        )
        found += [(str(r["memory_key"]), as_aware_utc(r["newest"])) for r in rows]
    found.sort(key=lambda kt: (-kt[1].timestamp(), kt[0]))
    return found[:limit]


# The key each of a list of row ids is stored at: `memory_id` has a bloom filter index.
_ID_KEYS_SQL = """
        SELECT DISTINCT toString(memory_id) AS id, memory_key
        FROM loom.memory
        WHERE org = {org:String} AND /*key*/
          AND memory_id IN {ids:Array(UUID)}/*scope*/
        """


async def keys_of_ids(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """The key each of `ids` is stored at inside `scope`, deleted rows included; an id no
    row in scope holds is absent."""
    wanted = sorted({str(UUID(i)) for i in ids})
    if not wanted:
        return {}
    params: dict[str, Any] = {"org": org, "ids": wanted}
    sql = await heads_filled(_ID_KEYS_SQL, scope, params, org=org, namespace=namespace)
    rows = await query_all_sliced(ch or _default_client(), sql, params, "ids")
    return {str(r["id"]): str(r["memory_key"]) for r in rows}


# The decision keys of a namespace whose newest row version in [{since}, {until}) comes
# after the cursor ({since}, {after}) in (version, key) order. PREWHERE reads the `version`
# column of the namespace's history (the sort-key prefix narrows to the namespace;
# `created_at`, the partition key, is kept across updates, so no partition is pruned) and
# `memory_key` only in the granules holding a version in the window. No FINAL: a version
# read twice names the same key. Oldest first with the key as tiebreak, so a read cut by
# the limit resumes after its last (version, key).
_DECISION_ROW_CHANGES_SQL = """
        SELECT memory_key, max(version) AS newest
        FROM loom.memory_versions
        PREWHERE org = {org:String} AND /*key*/
          AND version >= {since:UInt64} AND version < {until:UInt64}
        WHERE startsWith(memory_key, {prefix:String})
        GROUP BY memory_key
        HAVING (newest, memory_key) > ({since:UInt64}, {after:String})
        ORDER BY newest ASC, memory_key ASC
        LIMIT {limit:UInt32}
        """

# The same over the record plane (decision.record and decision.outcome write a record
# version): the sort-key prefix (org, namespace, schema_name) holds decision records only.
_DECISION_RECORD_CHANGES_SQL = """
        SELECT memory_key, max(version) AS newest
        FROM loom.memory_record_versions
        PREWHERE org = {org:String} AND /*key*/ AND schema_name = {schema:String}
          AND version >= {since:UInt64} AND version < {until:UInt64}
        GROUP BY memory_key
        HAVING (newest, memory_key) > ({since:UInt64}, {after:String})
        ORDER BY newest ASC, memory_key ASC
        LIMIT {limit:UInt32}
        """

# A row standing as the upstream rule reads one (`upstream.standing`): a duplicate is not,
# so its lapse changes no key's state.
_LIVE_ROW = f"tombstoned_at IS NULL AND {served_status_sql()}"

# An expiry that demotes the row keeps it served (`upstream._ends`), so it is no lapse.
_LAPSING_EXPIRY = "if(on_expire != 'demote', expires_at, NULL)"

# The decision keys of a namespace whose live rows lapse (expiry, stated end or
# invalidation) after the cursor ({at}, {after}) and before {until}: each key once, at its
# first such lapse, oldest first with the key as tiebreak, so a read cut by the limit
# resumes after its last (lapse, key). PREWHERE reads the namespace's decision granules
# (`memory_type`, which the `type_skip` index prunes) and the three lapse columns;
# `memory_key` and the state columns, `on_expire` among them, only in the granules holding
# a lapse in the window. No FINAL: an older version's lapse names a key whose state then
# reads unchanged. Nothing writes a row when `valid_to` or `invalid_at` passes (the expiry
# worker acts on `expires_at` only), so this read, not the version history, finds those
# lapses.
_DECISION_LAPSES_SQL = f"""
        SELECT memory_key, min(t) AS first
        FROM (
            SELECT memory_key, arrayJoin([{_LAPSING_EXPIRY}, valid_to, invalid_at]) AS t
            FROM loom.memory
            PREWHERE org = {{org:String}} AND /*key*/
              AND memory_type = {{schema:String}}
              AND ((expires_at >= {{at:DateTime}} AND expires_at < {{until:DateTime}})
                   OR (valid_to >= {{at:DateTime}} AND valid_to < {{until:DateTime}})
                   OR (invalid_at >= {{at:DateTime}} AND invalid_at < {{until:DateTime}}))
            WHERE {_LIVE_ROW})
        WHERE (t > {{at:DateTime}} OR (t = {{at:DateTime}} AND memory_key > {{after:String}}))
          AND t < {{until:DateTime}}
        GROUP BY memory_key
        ORDER BY first ASC, memory_key ASC
        LIMIT {{limit:UInt32}}
        """

# The earliest lapse at or after {until} among the namespace's live decision rows (no
# FINAL, as above: an older version's lapse makes a caller look once for nothing). Each
# column is NULL when no row has one.
_DECISION_LAPSE_AHEAD_SQL = f"""
        SELECT minIf({_LAPSING_EXPIRY}, expires_at >= {{until:DateTime}}) AS e,
               minIf(valid_to, valid_to >= {{until:DateTime}}) AS v,
               minIf(invalid_at, invalid_at >= {{until:DateTime}}) AS i
        FROM loom.memory
        PREWHERE org = {{org:String}} AND /*key*/
          AND memory_type = {{schema:String}}
        WHERE {_LIVE_ROW}
        """


async def decision_changes_since(
    org: str,
    namespace: str,
    cursor: ChangeCursor,
    *,
    limit: int,
    until: int = NO_UNTIL,
    ch: _CHClient | None = None,
) -> DecisionChanges:
    """The decision keys whose rows or records took a version after `cursor` and below
    `until`, each with its newest such version, oldest first, at most `limit`. The two
    statements run concurrently, each with `limit`, and `merge_change_reads` joins them: a
    statement is cut when it answers `limit` rows, and the answer's `frontier` is where the
    next read starts. `limit` 0 reads nothing and answers the cursor as `frontier`."""
    if limit <= 0:
        return DecisionChanges([], cursor)
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "since": cursor.version,
        "after": cursor.key,
        "until": until,
        "limit": limit,
    }
    label = await label_scope.scope(org, [namespace])
    rows_sql = label_scope.fill(
        _DECISION_ROW_CHANGES_SQL, label, params, table="loom.memory_versions"
    )
    # A record version names no writer: the reader's own records of a set read on those
    # rows alone are not read.
    records_sql = label_scope.fill(
        _DECISION_RECORD_CHANGES_SQL, label, params, table="loom.memory_record_versions"
    )
    reads = await gather_or_cancel(
        ch.query_all(rows_sql, params | {"prefix": f"{SCHEMA_NAME}:"}),
        ch.query_all(records_sql, params | {"schema": SCHEMA_NAME}),
    )
    return merge_change_reads(
        [
            ([(str(r["memory_key"]), int(r["newest"])) for r in rows], len(rows) >= limit)
            for rows in reads
        ],
        limit=limit,
    )


async def decision_lapses_since(
    org: str,
    namespace: str,
    cursor: LapseCursor,
    *,
    until: datetime,
    limit: int,
    ch: _CHClient | None = None,
) -> DecisionLapses:
    """The decision keys whose live rows lapse after `cursor` and before `until`, each at
    its first such lapse, oldest first, at most `limit`; cut when it answers `limit` rows
    (`frontier` its last (lapse, key)). Uncut, `ahead` is the earliest lapse at or after
    `until`, read concurrently. Times are naive UTC to the second; `limit` 0 reads nothing
    and answers the cursor as `frontier`."""
    if limit <= 0:
        return DecisionLapses([], cursor, None)
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "schema": SCHEMA_NAME,
        "at": to_naive_utc_second(cursor.at),
        "after": cursor.key,
        "until": to_naive_utc_second(until),
        "limit": limit,
    }
    # The namespace's rows, not a version a publication request lets in.
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    lapses_sql = label_scope.fill(_DECISION_LAPSES_SQL, label, params, table="loom.memory")
    ahead_sql = label_scope.fill(_DECISION_LAPSE_AHEAD_SQL, label, params, table="loom.memory")
    rows, ahead = await gather_or_cancel(
        ch.query_all(lapses_sql, params),
        ch.query_all(ahead_sql, params),
    )
    keys = [(str(r["memory_key"]), r["first"]) for r in rows]
    if len(rows) >= limit:
        last_key, last_at = keys[-1]
        return DecisionLapses(keys, LapseCursor(last_at, last_key), None)
    nexts = [t for r in ahead for t in (r["e"], r["v"], r["i"]) if t is not None]
    return DecisionLapses(keys, None, min(nexts, default=None))

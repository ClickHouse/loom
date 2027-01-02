"""Every statement on `loom.memory_change_requests`: what agents asked a person to change on
a memory, one row a session or run that asks and one a principal whose asks name neither
(`change_requests.requester`), and what was decided, one row a change. A change is
open or not by its rows together (`change_requests.is_open`), so the read of the open ones
groups them. Every row is inserted under the refusal policy (`put`), so none holds a text
that was deleted and none lands after an erasure of its scope. An ask carries the label of
what its asker read in the label columns `loom.memory` stores (`label_columns`), and each
read that serves an ask returns its label with it. The erasure statements are
`server/erasure/store/steps_memory.py`'s and `steps_labels.py`'s."""

from __future__ import annotations

import heapq
import json
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from itertools import pairwise
from typing import Any, Final, NamedTuple
from uuid import UUID

from clickhouse_connect.driver.external import ExternalData

from server.core import label_scope, naming
from server.core.ch import decision_reads, sequential_reads, statement_ceilings
from server.core.ch_errors import MEMORY_LIMIT_EXCEEDED_CODE, error_code
from server.core.ch_params import none_of
from server.core.ch_writes import committed_insert_settings
from server.core.errors import BackendUnavailableError
from server.core.hashing import canonical_json, hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_where
from server.memory.domain.change_requests import (
    DECISION,
    TABLE,
    Asked,
    AskLabel,
    Group,
    Place,
    State,
)
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import RefusedChange
from server.memory.store import refusals
from server.memory.store.rows import KeyInNamespace, next_version

# not a setting: the open changes one read returns, the last asked first. A caller that needs
# more reads the next ones below the last it was given (`open_changes`'s `below`).
OPEN_READ_MAX: Final = 5_000
# not a setting: the change rows, about, that one statement of an open read groups. The
# read cuts the namespace's rows by (memory id, fingerprint) into ranges of this many
# (`_cuts_sql`), so a change's rows fall in one range and a memory's changes in several,
# groups each range in a statement of its own (`_waiting_sql`), and reads the changes it
# keeps whole a batch of their rows at a time (`OPEN_READ_BATCH`). A change holds at most
# `MAX_ASKS` asks of a read scope, up to `MAX_ASKS` more with each move of the decision
# between two stores, and one a principal past them, so what a statement holds follows
# these bounds, and neither the namespace's rows nor the table's parts: over
# 50,000 to 1,000,000 rows of changes of 1 to 1,000 asks, with texts and reasons of 16,000
# and 1,000 characters, in 300 to 900 parts, a range's statement held at most 69 MiB, the
# cut's 26 MiB and a batch's 55 MiB. One FINAL statement of the whole namespace held
# 85 MiB over 25 parts and up to 847 MiB over 310; with no FINAL and its groups spilled
# to disk past 16 MiB, 68 to 240 MiB, as each file it spills holds a buffer while they
# merge; and the changes kept read whole in one statement, 419 MiB at 1,000 asks a change.
OPEN_READ_SLICE: Final = 200_000
# not a setting: the rows of the changes an open read keeps that one statement reads whole
# (`_open_sql`), which holds more of a row than a range's statement does (`OPEN_READ_SLICE`)
OPEN_READ_BATCH: Final = 50_000
# not a setting: the (memory id, fingerprint) pairs an open read samples to cut the
# namespace's rows, and the hex digits of a fingerprint it keeps of each: a cut need only
# fall between two changes, and a shorter one holds less.
_CUT_SAMPLE: Final = 65_536
_CUT_HEX: Final = 16
# The second half of a UUID's bits.
_HALF: Final = (1 << 64) - 1
# The changes an open read reads whole, sent as an external table, and the settings of each
# statement it groups by.
_KEPT: Final = "(SELECT memory_id, fingerprint FROM kept)"
_ONE_THREAD: Final = "\n    SETTINGS max_threads = 1"
# not a setting: the memory one statement of an open read may hold, past which it is
# refused, not served (`_ceiling`). What a statement holds is bounded (`OPEN_READ_SLICE`),
# so the ceiling only catches a fault, or one change of more than about a million rows,
# which `MAX_ASKS` keeps a change from reaching.
OPEN_READ_MEMORY: Final = 256 << 20
# The reason of the 503 an open read past `OPEN_READ_MEMORY` answers.
OPEN_READ_REFUSED: Final = "open_changes_past_ceiling"
# not a setting: the rows one change's read answers
_CHANGE_ROWS: Final = 1_000

_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_ASKED: Final = "requester != ''"
_DECIDED: Final = "requester = ''"


def _open_columns(asked: str) -> str:
    """The columns of a change's rows together that say whether it waits, of the asks
    `asked` keeps and every decision on it."""
    return (
        f"countIf({asked}) AS asked, maxIf(asked_at, {asked}) AS last_asked, "
        f"anyIf(state, {_DECIDED}) AS decision, maxIf(decided_at, {_DECIDED}) AS decided"
    )


# Those columns over every ask, and the rule on them (`change_requests.is_open`): asked, and
# nobody decided it since its last ask, a rejected one never. An instance export counts the
# changes that wait by the same rule.
OPEN_COLUMNS: Final = _open_columns(_ASKED)
OPEN: Final = "asked > 0 AND (decision = '' OR (decision != 'rejected' AND last_asked > decided))"
# The columns of an ask's label (`AskLabel`), in its field order.
_LABEL_FIELDS: Final = ("input_namespaces", "label_set_id", "reach_removed", "label_recorded")
_LABEL: Final = ", ".join(_LABEL_FIELDS)
# An ask whose label names a namespace, a removal or an item, which a reader of the memory
# may not be served; every reader of it is served any other.
LABELLED_ASK: Final = f"{_ASKED} AND (label_set_id != 0 OR notEmpty(reach_removed))"
# What a change shows of its last ask, by name: the hash of its text, whose text stays in
# the store (a memory's own hash is compared with it), and its own columns.
_SHOWN: Final = {
    "value_sha256": "if(action = 'text', lower(hex(SHA256(suggested_value))), '')",
    **{c: c for c in ("memory_key", "action", "base_version", "base_sha256", "agent",
                      "user_id", "session_id", "asked_by", "asked_agent", "version")},
}  # fmt: skip
_ORDER: Final = "last_asked DESC, memory_id DESC, fingerprint DESC"
# What the read of the texts takes of each ask of a change to pick its last one.
_PICKED: Final = {c: c for c in ("asked_at", "version", "user_id", "session_id")}
# The rows of one change.
_ONE: Final = "memory_id = {mid:UUID} AND fingerprint = {fp:FixedString(64)}"
# The memory ids of `ids` with a row in {ns} newer than the stamp {sinces} holds for its
# memory id, one a memory id, change and requester as the table keeps them, whose newest
# version is newer than any {to} holds of it, unless that row is a `closed` decision: one
# store's verdict on a change against its own head, which the other store reaches from its
# own.
_NOT_HELD: Final = """
SELECT DISTINCT toString(memory_id) AS mid FROM (
  SELECT memory_id FROM loom.memory_change_requests
  WHERE org = {org:String} AND namespace IN ({ns:String}, {to:String})
    AND memory_id IN {ids:Array(UUID)}
    AND (namespace = {to:String}
      OR version > arrayElement({sinces:Array(UInt64)}, indexOf({ids:Array(UUID)}, memory_id)))
  GROUP BY memory_id, fingerprint, requester
  HAVING maxIf(version, namespace = {ns:String}) > maxIf(version, namespace = {to:String})
    AND argMaxIf(state, version, namespace = {ns:String}) != 'closed')
LIMIT {lim:UInt32}"""


def _newest_rows(columns: Mapping[str, str], where: str) -> str:
    """Each row `where` keeps at its newest version, as FINAL reads it, with `columns` by
    name, each the expression of the row it is read from: a row's key is grouped alone and
    its columns taken by `argMax` of the version, so no read merges the table's parts."""
    taken = ", ".join(columns.values())
    named = ", ".join(f"newest.{i} AS {name}" for i, name in enumerate(columns, start=1))
    return f"""(
      SELECT memory_id, fingerprint, requester, {named}
      FROM (
        SELECT memory_id, fingerprint, requester, argMax(({taken}), version) AS newest
        FROM loom.memory_change_requests
        WHERE {where}
        GROUP BY memory_id, fingerprint, requester))"""


def _cuts_sql(rows: str) -> str:
    """The (memory id, fingerprint prefix) pairs that cut the change rows of the namespace
    `rows` keeps into ranges of about `{slice}` rows, in the order of the table's key, so
    the rows of one change fall in one range and a memory's changes in several: of a sample
    of their pairs sorted in that order, one every `{slice}` rows, each once. The read
    holds the sample alone."""
    return f"""
    SELECT arrayDistinct(arrayMap(j -> ids[intDiv(j * length(ids), k) + 1], range(1, k))) AS cuts
    FROM (
      SELECT arraySort(groupArraySample({_CUT_SAMPLE}, 1)(
          (memory_id, substring(fingerprint, 1, {_CUT_HEX})))) AS ids,
        toUInt32(ceil(count() / {{slice:UInt32}})) AS k
      FROM loom.memory_change_requests
      WHERE {_NS}{rows})
    SETTINGS max_threads = 1"""


def _waiting_sql(where: str, asked: str, *, unserved: str = "", below: str = "") -> str:
    """Up to `{limit}` changes that wait of the rows `where` keeps, the last asked first,
    each judged open by the asks `asked` keeps and every decision on it, of those with no
    ask `unserved` holds and, past a change read before, those `below` keeps, with the
    number of its rows (`keys`). Each row is read at its newest version, as FINAL reads it:
    its key is grouped alone and what judges it taken by `argMax` of the version, so no
    read merges the table's parts. It holds the rows `where` keeps (`OPEN_READ_SLICE`)."""
    flag, held = (f", toUInt8({unserved})", " AND countIf(newest.5) = 0") if unserved else ("", "")
    return f"""
    SELECT memory_id, fingerprint, count() AS keys,
      countIf(newest.4) AS asked, maxIf(newest.1, newest.4) AS last_asked,
      anyIf(newest.3, {_DECIDED}) AS decision, maxIf(newest.2, {_DECIDED}) AS decided
    FROM (
      SELECT memory_id, fingerprint, requester,
        argMax((asked_at, decided_at, state, toUInt8({asked}){flag}), version) AS newest
      FROM loom.memory_change_requests
      WHERE {_NS}{where}
      GROUP BY memory_id, fingerprint, requester)
    GROUP BY memory_id, fingerprint
    HAVING {OPEN}{held}{below}
    ORDER BY {_ORDER}
    LIMIT {{limit:UInt32}}"""


def _open_sql(kept: str, asked: str) -> str:
    """The changes whose (memory id, fingerprint) is in `kept`, each counted, dated and
    shown by the asks `asked` keeps and every decision on it, with the label of every ask
    of it, of those with an ask there still: one erased since it was judged is left out.
    Each row is read at its newest version, as FINAL reads it: the newest version of each
    row's key is read first, and only the rows at it are grouped, by change, so the
    statement holds a key and a version a row and what it answers a change
    (`OPEN_READ_BATCH`), and an ask stored twice counts once."""
    shown = ", ".join(f"last.{i} AS last_{name}" for i, name in enumerate(_SHOWN, start=1))
    rows = f"{_NS} AND (memory_id, fingerprint) IN {kept}"
    return f"""
    WITH argMaxIf(({", ".join(_SHOWN.values())}), (asked_at, version), {asked}) AS last
    SELECT toString(memory_id) AS mid, fingerprint AS fp, {shown},
      uniqExactIf(asked_agent, {asked}) AS agents, uniqExactIf(requester, {asked}) AS asked,
      maxIf(asked_at, {asked}) AS last_asked, anyIf(state, {_DECIDED}) AS decision,
      maxIf(decided_at, {_DECIDED}) AS decided,
      groupUniqArrayIf(({_LABEL}), {LABELLED_ASK}) AS labels
    FROM loom.memory_change_requests
    WHERE {rows} AND (memory_id, fingerprint, requester, version) IN (
      SELECT memory_id, fingerprint, requester, max(version)
      FROM loom.memory_change_requests
      WHERE {rows}
      GROUP BY memory_id, fingerprint, requester)
    GROUP BY memory_id, fingerprint
    HAVING asked > 0
    SETTINGS max_threads = 1"""


def _scoped(read: ReadFilters, params: dict[str, Any]) -> str:
    """The asks of a memory of `read`'s scope (`read_scope.scope_where`), every ask for a
    read of the whole namespace, each value bound in `params`."""
    return " AND ".join([_ASKED, *scope_where(read, params)])


def _unserved_sql(namespace: str, label: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """An ask whose label `label` leaves out, judged as a row of its label in the memory's
    namespace, under the name such a row is stored under, the derived shadow for one with
    a label set (`audit_label.label_of`), by the condition every label-scoped read applies
    (`label_scope.namespaces_sql`), each value bound in `params`."""
    params["cr_shadow"] = naming.shadow_of(naming.target_of(namespace))
    stored = "if(label_set_id != 0, {cr_shadow:String}, namespace)"
    served = label_scope.namespaces_sql(label, params, column=stored, prefix="cl")
    return f"{LABELLED_ASK} AND NOT {served}"


def label_columns(label: LabelSet) -> dict[str, Any]:
    """The columns an ask records `label`, the label of what its asker read, in: those of
    `loom.memory` that say who reads a row of `label`, and the mark that it was recorded."""
    return {
        "input_namespaces": list(label.entries),
        "label_set_id": label.label_set_id,
        "reach_removed": list(label.reach_removed),
        "label_recorded": 1,
    }


def ask_row(
    change: RefusedChange,
    *,
    fingerprint: str,
    requester: str,
    identity: Mapping[str, Any],
    reason: str,
    base_sha256: str,
    asked_by: str,
    asked_agent: str,
    asked_session: str,
    now: datetime,
    label: LabelSet,
) -> dict[str, Any]:
    """One ask of `change`, every column set but its version, which `put` draws, filed
    under `requester`: its session's or run's, or its principal's when it names neither or
    comes past `MAX_ASKS`, which replaces that row's ask and keeps its session in
    `asked_session`. `identity` is the memory's own (agent, user_id, session_id), and
    `label` the label of what the asker read."""
    return {
        "org": change.org,
        "namespace": change.namespace,
        "memory_id": change.memory_id,
        "fingerprint": fingerprint,
        "requester": requester,
        "memory_key": change.memory_key,
        "agent": identity["agent"],
        "user_id": identity["user_id"],
        "session_id": identity["session_id"],
        "action": change.action,
        # The text whose hash is the value's own, so a read compares the two in SQL.
        "suggested_value": canonical_json(change.value) if change.action == "text" else "",
        "reason": reason,
        "base_version": change.version,
        "base_sha256": base_sha256,
        "asked_by": asked_by,
        "asked_agent": asked_agent,
        "asked_session": asked_session,
        "asked_at": now,
        "state": "open",
        "decided_by": "",
        "decided_at": None,
        **label_columns(label),
    }


def decision_row(
    org: str,
    namespace: str,
    group: Group,
    state: State,
    *,
    decided_by: str = "",
    decided_at: datetime | None = None,
) -> dict[str, Any]:
    """The decision on a change, with none of its text. A `closed` one, which a read of a
    settled change writes, is dated and versioned as the last ask: two readers write the
    same row, a person's decision made meanwhile stands over it, and a later ask opens the
    change again. Any other is versioned by `put`."""
    closed = state == "closed"
    return {
        "org": org,
        "namespace": namespace,
        "memory_id": group.memory_id,
        "fingerprint": group.fingerprint,
        "requester": DECISION,
        "memory_key": group.memory_key,
        "agent": group.agent,
        "user_id": group.user_id,
        "session_id": group.session_id,
        "action": group.action,
        "suggested_value": "",
        "reason": "",
        "base_version": 0,
        "base_sha256": "",
        "asked_by": "",
        "asked_agent": "",
        "asked_session": "",
        "asked_at": group.last_asked,
        "state": state,
        "decided_by": decided_by,
        "decided_at": group.last_asked if closed else decided_at,
        **({"version": group.last_version} if closed else {}),
        # A decision is no ask: it carries no label.
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "label_recorded": 0,
    }


async def put(
    rows: Sequence[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
    admit: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """The table's one write path. 422 `forgotten` when a row holds a text that was deleted
    or erased for the memory's user, and 503 while an erasure that may reach a row is
    unfinished. `admit` runs once the write holds its place (`refusals.publication`), before
    the rows are read for the insert; what it raises refuses them. Each row but a `closed`
    one is versioned then, after `admit`: a decision move draws its stamp once no write
    holding its place is left (`decision_purge.request_stamp`), so its copy, bounded by the
    stamp, reads every row versioned at or below it."""
    if not rows:
        return
    ch = ch or _default_client()
    sent = [dict(row) for row in rows]
    policy = [p for row in sent for p in _policy_rows(row)]

    async def placed() -> None:
        if admit is not None:
            await admit()
        for row in sent:
            if row["state"] != "closed":
                row["version"] = next_version()

    async with refusals.publication(ch, policy, content=True, admit=placed):
        await ch.insert(TABLE, sent, settings=committed_insert_settings())


def _policy_rows(row: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """What the refusal policy judges of `row`: its text and its reason, in the memory's
    session and in the asker's, since an erasure of either takes the row."""
    values = [json.loads(row["suggested_value"])] if row["suggested_value"] else []
    if row["reason"]:
        values.append(row["reason"])
    for session_id in {row["session_id"], row["asked_session"] or row["session_id"]}:
        yield refusals.content_policy_row({**row, "session_id": session_id}, values)


class ChangeRows(NamedTuple):
    """What a reader is told of one change (`for_change`)."""

    # The decision, first, and the newest requests, without their texts.
    rows: list[dict[str, Any]]
    # The label of every ask of the change, once each, whatever copy of the memory it names.
    labels: list[AskLabel]
    # The decision on the change when the reader is not told of it, which still decides
    # whether the change waits, as the open read judges it.
    apart: dict[str, Any] | None
    # The asks of the change in the reader's read scope, whatever their labels, which
    # bound the asks it stores (`MAX_ASKS`) and are told to nobody.
    stored: int
    # Whether the asker the reader files under (`own`) holds a row of the change, whatever
    # its label, so its next ask replaces that row past `MAX_ASKS` too.
    mine: bool = False


async def for_change(
    org: str,
    namespace: str,
    memory_id: str,
    fingerprint: str,
    *,
    read: ReadFilters = WHOLE_NAMESPACE,
    own: str = "",
    ch: _CHClient | None = None,
) -> ChangeRows:
    """What a reader is told of one change of one memory. Under a read scope bound to a
    user or a session, the requests asked of its memories (`read_scope.scope_where`), as
    `open_changes` groups them, and the decision only where it is of the reader's asks:
    filed under the scope's identity, which is that of an ask it decided, or dated at or
    after the reader's first ask. So a change asked only of another copy of the memory
    reads as one nobody asked for, and the decision on it stays untold once the reader
    asks too (`apart`). With `own`, whether that asker holds a row of the change."""
    params: dict[str, Any] = {
        "org": org, "ns": namespace, "mid": memory_id, "fp": fingerprint, "own": own
    }  # fmt: skip
    asked, told = _scoped(read, params), "1"
    if read.narrowed:
        own = " AND ".join(scope_where(read, params))
        first = f"countIf({asked}) OVER () > 0 AND minIf(asked_at, {asked}) OVER () <= decided_at"
        told = f"if({_DECIDED}, ({own}) OR ({first}), {asked})"
    client = ch or _default_client()
    rows = await client.query_all(
        f"""
        SELECT requester, asked_agent, asked_at, state, decided_at, {told} AS told
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND {_ONE}
        ORDER BY {_ASKED}, told DESC, version DESC
        LIMIT {_CHANGE_ROWS}
        """,
        params=params,
    )
    # Read after the rows, so every ask they hold has its label judged.
    (held,) = await client.query_all(
        f"""
        SELECT groupUniqArrayIf(({_LABEL}), {LABELLED_ASK}) AS labels, countIf({asked}) AS stored,
          countIf({_ASKED} AND requester = {{own:String}}) AS mine
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND {_ONE}
        """,
        params=params,
    )
    labels = [_ask_label(x) for x in held["labels"]]
    decision = rows[0] if rows and rows[0]["requester"] == DECISION else None
    apart = decision if decision is not None and not decision["told"] else None
    kept = [r for r in rows if r["told"]]
    return ChangeRows(kept, labels, apart, int(held["stored"]), int(held["mine"]) > 0)


async def labelled_asks(
    org: str, namespace: str, memory_ids: Collection[str], *, ch: _CHClient | None = None
) -> list[AskLabel]:
    """The label of each ask of `memory_ids` that names a namespace, a removal or an item
    (`LABELLED_ASK`), once each."""
    if not memory_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT {_LABEL}
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND memory_id IN {{ids:Array(UUID)}} AND {LABELLED_ASK}
        """,
        params={"org": org, "ns": namespace, "ids": sorted(memory_ids)},
    )
    return [AskLabel.of(r) for r in rows]


async def not_held_in(
    org: str,
    namespace: str,
    held_in: str,
    memory_ids: Collection[str],
    *,
    since: Mapping[str, int],
    ch: _CHClient | None = None,
) -> set[str]:
    """The memory ids of `memory_ids` with an ask or a decision in `namespace`, at a version
    newer than the id's stamp in `since` (0, every row, for one it leaves out), that
    `held_in` holds at no version as new: what a decision purge of `namespace`, which takes
    every row of the ids, would delete that `held_in` lacks, of the rows written since the
    move's stamp. `held_in` is the store the decision moves to, or, for the removal of a
    move's copy, the one it stays in. A row `held_in` holds newer stands over it there.
    Read with sequential consistency, as the purge's deletes follow it."""
    if not memory_ids:
        return set()
    ids = sorted(set(memory_ids))
    sinces = [since.get(i, 0) for i in ids]
    params = {"org": org, "ns": namespace, "to": held_in, "ids": ids, "sinces": sinces}
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            _NOT_HELD, params={**params, "lim": len(ids)}
        )
    return {str(r["mid"]) for r in rows}


def _group(r: Mapping[str, Any], places: Mapping[tuple[str, str], Place] | None = None) -> Group:
    """The change of a row of `_open_sql`, at its place in `places`, or at the place the
    row itself gives it."""
    last = {name: r[f"last_{name}"] for name in _SHOWN}
    mid, fp = str(r["mid"]), hash_text(r["fp"])
    return Group(
        memory_id=mid,
        memory_key=str(last["memory_key"]),
        fingerprint=fp,
        action=str(last["action"]),
        value_sha256=str(last["value_sha256"]),
        base_version=int(last["base_version"]),
        base_sha256=str(last["base_sha256"]),
        agent=str(last["agent"]),
        user_id=str(last["user_id"]),
        session_id=str(last["session_id"]),
        asked_by=str(last["asked_by"]),
        asked_agent=str(last["asked_agent"]),
        asked=int(r["asked"]),
        agents=int(r["agents"]),
        last_asked=r["last_asked"],
        last_version=int(last["version"]),
        place=(places or {}).get((mid, fp)) or Place(r["last_asked"], mid, fp),
        labels=tuple(sorted({_ask_label(x) for x in r["labels"]})),
    )


def _ask_label(columns: Sequence[Any]) -> AskLabel:
    """The label of an ask whose label columns, in `_LABEL_FIELDS` order, are `columns`."""
    return AskLabel.of(dict(zip(_LABEL_FIELDS, columns, strict=True)))


class Window(NamedTuple):
    """A read of the open changes (`open_changes`)."""

    # Up to `OPEN_READ_MAX`, the last asked first.
    changes: list[Group]
    # The place of the last change the read judged open when it judged `OPEN_READ_MAX`,
    # below which the next ones are read; None when no more wait.
    below: Place | None


async def open_changes(
    org: str,
    namespace: str,
    *,
    label: label_scope.LabelScope,
    memory_ids: Collection[str] = (),
    read: ReadFilters = WHOLE_NAMESPACE,
    below: Place | None = None,
    ch: _CHClient | None = None,
) -> Window:
    """Up to `OPEN_READ_MAX` open changes, the last asked first: with `memory_ids`, those
    memories' alone, and with `below`, those after that place in that order, so a read of
    more takes the next ones below the last the read before judged. Under a read scope bound
    to a user or a session, the changes asked of its memories (`read_scope.scope_where`),
    each counted, shown and judged open by its asks there and every decision on it: an ask
    carries the identity of the memory it was asked of, and a decision is read whichever
    copy of the memory its identity names, so a change decided is decided for each copy.
    Only the changes with no ask whose label `label` leaves out (`_unserved_sql`), whatever
    copy each ask names, so a change its caller is not shown takes no place in a read. The
    rows are judged a range of (memory id, fingerprint) pairs at a time (`OPEN_READ_SLICE`),
    cut by the asks of the read scope for a caller kept to a user or a session, the first
    changes of every range kept, and the first of those read whole, as many of their rows a
    statement: a statement for the cut, one a range and one a batch of the changes kept, so
    the number of statements follows the namespace's rows, those its caller is not shown
    too, which each caller's request holds back with its store figures. A change erased
    between its range's statement and its batch's is left out."""
    client = ch or _default_client()
    params: dict[str, Any] = {
        "org": org, "ns": namespace, "limit": OPEN_READ_MAX, "slice": OPEN_READ_SLICE
    }  # fmt: skip
    memory = ""
    if memory_ids:
        memory = " AND memory_id IN {mids:Array(UUID)}"
        params["mids"] = sorted(memory_ids)
    asked = _scoped(read, params)
    unserved, below_sql = _unserved_sql(namespace, label, params), _below_sql(below, params)
    cut = f"{memory} AND {asked}" if read.narrowed else memory
    with _ceiling():
        cuts = (await client.query_all(_cuts_sql(cut), params=params))[0]["cuts"]
        kept: list[_Kept] = []
        for j, (sliced, bounds) in enumerate(_slices(memory, cuts)):
            where = sliced + (_asked_there(sliced, asked) if read.narrowed else "")
            sql = _waiting_sql(where, asked, unserved=unserved, below=below_sql)
            rows = await client.query_all(f"{sql}{_ONE_THREAD}", params=params | bounds)
            ranked = (
                _Kept(r["last_asked"], j, -i, str(r["memory_id"]), hash_text(r["fingerprint"]),
                      int(r["keys"]))
                for i, r in enumerate(rows)
            )  # fmt: skip
            kept = heapq.nlargest(OPEN_READ_MAX, [*kept, *ranked])
        places = {(k.memory_id, k.fingerprint): k.place for k in kept}
        groups: list[Group] = []
        for batch in _batched(kept):
            sent = ExternalData(
                file_name="kept",
                data="\n".join(f"{mid}\t{fp}" for mid, fp in batch).encode(),
                fmt="TSV",
                structure=["memory_id UUID", "fingerprint FixedString(64)"],
            )
            rows = await client.query_all(_open_sql(_KEPT, asked), params, external_data=sent)
            groups += (_group(r, places) for r in rows)
    order = {pair: i for i, pair in enumerate(places)}
    groups.sort(key=lambda g: order[(g.memory_id, g.fingerprint)])
    return Window(groups, [*places.values()][-1] if len(kept) == OPEN_READ_MAX else None)


class _Kept(NamedTuple):
    """A change a range's statement judged open, in the order of the open ones as fields
    compare: the last asked first, then the earlier range, then the earlier row of it."""

    last_asked: datetime
    range_index: int
    # Its row's place in its range, negated, so the earlier row compares larger.
    row_rank: int
    memory_id: str
    fingerprint: str
    # Its row keys, the rows it adds to a batch.
    keys: int

    @property
    def place(self) -> Place:
        return Place(self.last_asked, self.memory_id, self.fingerprint)


def _batched(kept: Sequence[_Kept]) -> Iterator[list[tuple[str, str]]]:
    """The (memory id, fingerprint) of the changes `kept` holds, each with its rows last, in
    batches of at most `OPEN_READ_BATCH` rows, a change of more alone, in the order of the
    table's key, so each batch reads a stretch of it."""
    batch: list[tuple[str, str]] = []
    rows = 0
    for change in sorted(kept, key=_in_key_order):
        if batch and rows + change.keys > OPEN_READ_BATCH:
            yield batch
            batch, rows = [], 0
        batch.append((change.memory_id, change.fingerprint))
        rows += change.keys
    if batch:
        yield batch


def _in_key_order(change: _Kept) -> tuple[int, int, str]:
    """Where the rows of a kept change fall in the order of the table's key: ClickHouse
    orders a UUID by its second half first."""
    memory = UUID(change.memory_id).int
    return memory & _HALF, memory >> 64, change.fingerprint


def _slices(memory: str, cuts: Sequence[Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """The rows `memory` keeps cut at the (memory id, fingerprint prefix) pairs `cuts`, in
    the order of the table's key, the lowest first: each range's condition and the bounds
    it binds, written as the table's key reads them, a fingerprint's bound within its
    memory."""
    edges = [None, *((str(mid), hash_text(fp)) for mid, fp in cuts), None]
    for lo, hi in pairwise(edges):
        sliced = memory
        bounds: dict[str, str] = {}
        if lo is not None:
            sliced += (
                " AND (memory_id > {lo:UUID}"
                " OR (memory_id = {lo:UUID} AND fingerprint >= {lo_fp:FixedString(64)}))"
            )
            bounds |= {"lo": lo[0], "lo_fp": lo[1]}
        if hi is not None:
            sliced += (
                " AND (memory_id < {hi:UUID}"
                " OR (memory_id = {hi:UUID} AND fingerprint < {hi_fp:FixedString(64)}))"
            )
            bounds |= {"hi": hi[0], "hi_fp": hi[1]}
        yield sliced, bounds


def _asked_there(memory: str, asked: str) -> str:
    """The changes of the memories `memory` keeps with an ask `asked` keeps."""
    return (
        f" AND (memory_id, fingerprint) IN (SELECT memory_id, fingerprint"
        f" FROM loom.memory_change_requests WHERE {_NS}{memory} AND {asked})"
    )


def _below_sql(below: Place | None, params: dict[str, Any]) -> str:
    """The changes after the place `below` in the order of the open ones, its values bound
    in `params`; every change without it."""
    if below is None:
        return ""
    params |= {
        "below_at": below.last_asked,
        "below_mid": below.memory_id,
        "below_fp": below.fingerprint,
    }
    return (
        " AND (last_asked, memory_id, fingerprint)"
        " < ({below_at:DateTime64(3)}, {below_mid:UUID}, {below_fp:FixedString(64)})"
    )


async def open_change(
    org: str,
    namespace: str,
    memory_id: str,
    fingerprint: str,
    *,
    read: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> Group | None:
    """The change `fingerprint` of the memory `memory_id` when it waits, as `open_changes`
    groups it: under a read scope bound to a user or a session, counted, shown and judged
    open by its asks of a memory of the scope (`read_scope.scope_where`), so one with none
    there is not read; and with the label of every ask of it, whichever copy of the memory
    each names, since a decision decides it for every asker. One statement, which groups
    the rows of the one change."""
    params: dict[str, Any] = {
        "org": org, "ns": namespace, "mid": memory_id, "fp": fingerprint, "limit": 1
    }  # fmt: skip
    asked = _scoped(read, params)
    where = " AND memory_id = {mid:UUID} AND fingerprint = {fp:FixedString(64)}"
    kept = f"(SELECT memory_id, fingerprint FROM ({_waiting_sql(where, asked)}))"
    with _ceiling():
        rows = await (ch or _default_client()).query_all(_open_sql(kept, asked), params=params)
    return _group(rows[0]) if rows else None


@contextmanager
def _ceiling() -> Iterator[None]:
    """Each statement of an open read at or under `OPEN_READ_MEMORY`. Past it nothing is
    answered: a 503 `OPEN_READ_REFUSED`, not retryable and classed `configuration`, so no
    SDK resends it, since the same read holds as much again. The client answers the server
    or the user running short of memory as an overload, so a 241 that reaches the read is
    its own ceiling's."""
    try:
        with statement_ceilings(max_memory_usage=OPEN_READ_MEMORY):
            yield
    except Exception as e:  # narrowed to the read's own memory ceiling, re-raised otherwise
        if error_code(e) != MEMORY_LIMIT_EXCEEDED_CODE:
            raise
        refused = BackendUnavailableError(
            "the open changes of the namespace need more memory than one read may hold",
            retry_after_s=None,
            reason=OPEN_READ_REFUSED,
            retryable=False,
        )
        refused.extra["category"] = "configuration"
        raise refused from e


async def texts(
    org: str,
    namespace: str,
    changes: Collection[tuple[str, str]],
    *,
    read: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Asked]:
    """The last ask of each (memory id, fingerprint): its suggested text (JSON), its reason
    and its label, read together from its row, so the label is that of the text. Under a
    read scope bound to a user or a session, the last of its asks there
    (`read_scope.scope_where`), as `open_changes` groups them. The last ask is picked by
    each ask's dates and scope at its newest version (`_newest_rows`), and only its row's
    text is read, so the read holds one text a change, however many asked it."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "pairs": sorted(changes)}
    scope = " AND ".join(scope_where(read, params))
    asked = (
        f"{_NS} AND {_ASKED} AND (memory_id, fingerprint) IN {{pairs:Array(Tuple(UUID, String))}}"
    )
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT toString(memory_id) AS mid, fingerprint AS fp, suggested_value, reason, {_LABEL}
        FROM loom.memory_change_requests
        WHERE {asked} AND (memory_id, fingerprint, requester, version) IN (
          SELECT memory_id, fingerprint, last.1, last.2
          FROM (
            SELECT memory_id, fingerprint, argMax((requester, version), (asked_at, version)) AS last
            FROM {_newest_rows(_PICKED, asked)}
            {f"WHERE {scope}" if scope else ""}
            GROUP BY memory_id, fingerprint))
        LIMIT 1 BY memory_id, fingerprint
        SETTINGS max_threads = 1
        """,
        params,
        "pairs",
    )
    return {
        (str(r["mid"]), hash_text(r["fp"])): Asked(
            str(r["suggested_value"]), str(r["reason"]), AskLabel.of(r)
        )
        for r in rows
    }


# A request or decision row `loom restore-carry` names as one its store holds, which a copy
# keeps (`KeptAsks`): its memory id, fingerprint, requester and the hash of the text it
# holds (`ROW_TEXT_SHA`).
HeldRow = tuple[str, str, str, str]
# The hash of what a row holds that may quote a text, its suggested value and its reason:
# a copy's row is kept only where the store's holds the same.
ROW_TEXT_SHA = (
    "lower(hex(SHA256(concat(toString(length(suggested_value)), ':', suggested_value, reason))))"
)


class KeptAsks(NamedTuple):
    """The rows a store holds on the keys a `loom restore-carry` purge covers, by each key
    in the namespace, under either of its names (`HeldRow`), and the time past which a
    copy's row of one is kept: an ask replaces the row of the same change and requester, so
    a copy's earlier ask of it with the same text, after the store's redaction, was the
    store's too until it did."""

    rows: Mapping[KeyInNamespace, Collection[HeldRow]]
    after: datetime


async def held_on_keys(
    org: str,
    namespaces: Collection[str],
    keys: Collection[KeyInNamespace],
    *,
    through: datetime,
    kept: KeptAsks | None = None,
    ch: _CHClient | None = None,
) -> bool:
    """Whether a request or a decision on the memories at `keys` under any of `namespaces`
    asked by `through` is stored, which `purge_keys` with that bound deletes."""
    where, params = _keys_where(org, namespaces, keys, through, kept)
    rows = await (ch or _default_client()).query_all(
        f"SELECT 1 AS held FROM loom.memory_change_requests WHERE {where} LIMIT 1", params=params
    )
    return bool(rows)


async def purge_keys(
    org: str,
    namespaces: Collection[str],
    keys: Collection[KeyInNamespace],
    *,
    through: datetime | None = None,
    kept: KeptAsks | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Delete every request and decision on the memories at `keys` under each of
    `namespaces`, waited for on every replica: a request may quote the text that was
    removed. By key and not by id: a key written again after a delete takes a new id. With
    `through`, those asked by then alone (a decision is dated by its change's last ask),
    less the `kept` rows: `loom restore-carry` deletes what a redaction deleted, and the
    store keeps a request asked since, within the clocks' bound too. With kept rows the
    parameters ride the body, in form fields."""
    where, params = _keys_where(org, namespaces, keys, through, kept)
    sql = (
        f"DELETE FROM loom.memory_change_requests WHERE {where}"
        " SETTINGS lightweight_deletes_sync = 2"
    )
    if "kept_after" in params:  # the kept rows of the keys are bound
        await (ch or _default_client()).execute(sql, params=params, form_params=True)
    else:
        await (ch or _default_client()).execute(sql, params=params)


def _keys_where(
    org: str,
    namespaces: Collection[str],
    keys: Collection[KeyInNamespace],
    through: datetime | None,
    kept: KeptAsks | None = None,
) -> tuple[str, dict[str, Any]]:
    """The rows on the memories at `keys` under each of `namespaces`, asked by `through`
    when given, but those `kept` names of the keys, with the same text, asked after its
    time."""
    where = (
        "org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND (agent, user_id, session_id, memory_key)"
        " IN {keys:Array(Tuple(String, String, String, String))}"
    )
    params: dict[str, Any] = {"org": org, "nss": sorted(namespaces), "keys": sorted(keys)}
    if through is not None:
        where += " AND asked_at <= {through:DateTime64(3)}"
        params["through"] = through
    rows = sorted({r for k in keys for r in (kept.rows.get(k, ()) if kept else ())})
    if kept is not None and rows:
        # Cut to fit the form fields: a key can hold many requests.
        held, bound = none_of(
            f"(toString(memory_id), toString(fingerprint), requester, {ROW_TEXT_SHA})",
            rows,
            "kept",
            of="Tuple(String, String, String, String)",
        )
        where += f" AND ({held} OR asked_at <= {{kept_after:DateTime64(3)}})"
        params |= bound | {"kept_after": kept.after}
    return where, params

"""Every statement on `loom.memory_change_requests`: what agents asked a person to change on
a memory, one row an asking session, and what was decided, one row a change. A change is
open or not by its rows together (`change_requests.is_open`), so the read of the open ones
groups them. Every row is inserted under the refusal policy (`put`), so none holds a text
that was deleted and none lands after an erasure of its scope. An ask carries the label of
what its asker read in the label columns `loom.memory` stores (`label_columns`), and each
read that serves an ask returns its label with it. The erasure statements are
`server/erasure/store/steps_memory.py`'s and `steps_labels.py`'s."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import label_scope, naming
from server.core.ch_writes import committed_insert_settings
from server.core.hashing import canonical_json, hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_where
from server.memory.domain.change_requests import (
    DECISION,
    TABLE,
    Asked,
    AskLabel,
    Group,
    State,
)
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import RefusedChange
from server.memory.store import refusals
from server.memory.store.rows import KeyInNamespace, next_version

# not a setting: the open changes one statement returns, the last asked first. A caller that
# needs more reads the next ones below the last it was given (`open_changes`'s `below`).
OPEN_READ_MAX: Final = 5_000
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
# The columns of the last ask a change shows, beside the hash of its text.
_SHOWN: Final = (
    "memory_key", "action", "base_version", "base_sha256", "agent", "user_id", "session_id",
    "asked_by", "asked_agent", "version",
)  # fmt: skip
_VALUE_SHA256: Final = "if(action = 'text', lower(hex(SHA256(suggested_value))), '')"


def _newest(column: str, name: str = "", asked: str = _ASKED) -> str:
    """`column` of the group's last ask of those `asked` keeps."""
    return f"argMaxIf({column}, (asked_at, version), {asked}) AS {name or 'last_' + column}"


def _open_sql(where: str, having: str = "", asked: str = _ASKED) -> str:
    """The changes that wait, of the rows `where` keeps and the groups `having` keeps, each
    counted, dated, shown and judged open by the asks `asked` keeps and every decision on
    it, with the label of every ask of it. The text itself stays in the store: its hash is
    what a memory's own is compared with."""
    shown = ", ".join(
        [_newest(_VALUE_SHA256, "value_sha256", asked), *(_newest(c, "", asked) for c in _SHOWN)]
    )
    return f"""
    SELECT toString(memory_id) AS mid, fingerprint AS fp, {shown},
      uniqExactIf(asked_agent, {asked}) AS agents, {_open_columns(asked)},
      arrayDistinct(groupArrayIf(({_LABEL}), {LABELLED_ASK})) AS labels
    FROM loom.memory_change_requests FINAL
    WHERE {_NS}{where}
    GROUP BY memory_id, fingerprint
    HAVING {OPEN}{having}"""


def _scoped(read: ReadFilters, params: dict[str, Any]) -> str:
    """The asks of a memory of `read`'s scope (`read_scope.scope_where`), every ask for a
    read of the whole namespace, each value bound in `params`."""
    return " AND ".join([_ASKED, *scope_where(read, params)])


def _served_sql(namespace: str, label: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """The groups with no ask whose label `label` leaves out, each ask judged as a row of
    its label in the memory's namespace, under the name such a row is stored under, the
    derived shadow for one with a label set (`audit_label.label_of`), by the condition
    every label-scoped read applies (`label_scope.namespaces_sql`), each value bound in
    `params`."""
    params["cr_shadow"] = naming.shadow_of(naming.target_of(namespace))
    stored = "if(label_set_id != 0, {cr_shadow:String}, namespace)"
    served = label_scope.namespaces_sql(label, params, column=stored, prefix="cl")
    return f" AND countIf({LABELLED_ASK} AND NOT {served}) = 0"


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
    """One session's request for `change`: every column set. `identity` is the memory's own
    (agent, user_id, session_id), and `label` the label of what the asker read."""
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
        "version": next_version(),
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
    change again."""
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
        "version": group.last_version if closed else next_version(),
        # A decision is no ask: it carries no label.
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "label_recorded": 0,
    }


async def put(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The table's one write path. 422 `forgotten` when a row holds a text that was deleted
    or erased for the memory's user, and 503 while an erasure that may reach a row is
    unfinished."""
    if rows:
        ch = ch or _default_client()
        policy = [p for row in rows for p in _policy_rows(row)]
        async with refusals.publication(ch, policy, content=True):
            await ch.insert(TABLE, list(rows), settings=committed_insert_settings())


def _policy_rows(row: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """What the refusal policy judges of `row`: its text and its reason, in the memory's
    session and in the asker's, since an erasure of either takes the row."""
    values = [json.loads(row["suggested_value"])] if row["suggested_value"] else []
    if row["reason"]:
        values.append(row["reason"])
    for session_id in {row["session_id"], row["asked_session"] or row["session_id"]}:
        yield refusals.content_policy_row({**row, "session_id": session_id}, values)


async def for_change(
    org: str,
    namespace: str,
    memory_id: str,
    fingerprint: str,
    *,
    read: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> tuple[list[dict[str, Any]], list[AskLabel]]:
    """The decision on one change of one memory, first, and its newest requests, without
    their texts; and the label of every ask of it, once each. Under a read scope bound to
    a user or a session, the requests asked of its memories (`read_scope.scope_where`), as
    `open_changes` groups them, and the decision only beside one of them or filed under
    the scope's identity: a change none of whose rows the scope keeps, as one asked and
    decided only of another copy of the memory, reads as one nobody asked for."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "mid": memory_id, "fp": fingerprint}
    scope = " AND ".join(scope_where(read, params))
    asked = f"{_ASKED} AND {scope}" if scope else _ASKED
    kept = f"({scope}) OR ({_DECIDED} AND countIf({asked}) OVER () > 0)" if scope else "1"
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT requester, asked_agent, asked_at, state, decided_at, {kept} AS kept,
          arrayDistinct(groupArrayIf(({_LABEL}), {LABELLED_ASK}) OVER ()) AS labels
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND memory_id = {{mid:UUID}} AND fingerprint = {{fp:FixedString(64)}}
        ORDER BY kept DESC, {_ASKED}, version DESC
        LIMIT {_CHANGE_ROWS}
        """,
        params=params,
    )
    labels = rows[0]["labels"] if rows else []
    return [r for r in rows if r["kept"]], [_ask_label(x) for x in labels]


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


def _group(r: Mapping[str, Any]) -> Group:
    return Group(
        memory_id=str(r["mid"]),
        memory_key=str(r["last_memory_key"]),
        fingerprint=hash_text(r["fp"]),
        action=str(r["last_action"]),
        value_sha256=str(r["value_sha256"]),
        base_version=int(r["last_base_version"]),
        base_sha256=str(r["last_base_sha256"]),
        agent=str(r["last_agent"]),
        user_id=str(r["last_user_id"]),
        session_id=str(r["last_session_id"]),
        asked_by=str(r["last_asked_by"]),
        asked_agent=str(r["last_asked_agent"]),
        asked=int(r["asked"]),
        agents=int(r["agents"]),
        last_asked=r["last_asked"],
        last_version=int(r["last_version"]),
        labels=tuple(sorted({_ask_label(x) for x in r["labels"]})),
    )


def _ask_label(columns: Sequence[Any]) -> AskLabel:
    """The label of an ask whose label columns, in `_LABEL_FIELDS` order, are `columns`."""
    return AskLabel.of(dict(zip(_LABEL_FIELDS, columns, strict=True)))


async def open_changes(
    org: str,
    namespace: str,
    *,
    memory_ids: Collection[str] = (),
    read: ReadFilters = WHOLE_NAMESPACE,
    label: label_scope.LabelScope | None = None,
    below: Group | None = None,
    ch: _CHClient | None = None,
) -> list[Group]:
    """Up to `OPEN_READ_MAX` open changes, the last asked first, grouped by one statement:
    with `memory_ids`, those memories' alone, and with `below`, those after it in that
    order, so a read of more takes the next ones below the last it was given. Under a read
    scope bound to a user or a session, the changes asked of its memories
    (`read_scope.scope_where`), each counted, shown and judged open by its asks there and
    every decision on it: an ask carries the identity of the memory it was asked of, and a
    decision is read whichever copy of the memory its identity names, so a change decided
    is decided for each copy. Under `label`, only the changes with no ask whose label it
    leaves out (`_served_sql`), whatever copy each ask names, so a change its caller is not
    shown takes no place in a read."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": OPEN_READ_MAX}
    memory = ""
    if memory_ids:
        memory = " AND memory_id IN {mids:Array(UUID)}"
        params["mids"] = sorted(memory_ids)
    where, asked = memory, _scoped(read, params)
    if asked != _ASKED:
        where += (
            f" AND (memory_id, fingerprint) IN (SELECT memory_id, fingerprint"
            f" FROM loom.memory_change_requests WHERE {_NS}{memory} AND {asked})"
        )
    having = _served_sql(namespace, label, params) if label is not None else ""
    if below is not None:
        having += (
            " AND (last_asked, memory_id, fingerprint)"
            " < ({below_at:DateTime64(3)}, {below_mid:UUID}, {below_fp:FixedString(64)})"
        )
        params |= {
            "below_at": below.last_asked,
            "below_mid": below.memory_id,
            "below_fp": below.fingerprint,
        }
    rows = await (ch or _default_client()).query_all(
        f"""{_open_sql(where, having, asked)}
        ORDER BY last_asked DESC, memory_id DESC, fingerprint DESC
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )
    return [_group(r) for r in rows]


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
    each names, since a decision decides it for every asker."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "mid": memory_id, "fp": fingerprint}
    rows = await (ch or _default_client()).query_all(
        _open_sql(
            " AND memory_id = {mid:UUID} AND fingerprint = {fp:FixedString(64)}",
            asked=_scoped(read, params),
        ),
        params=params,
    )
    return _group(rows[0]) if rows else None


async def texts(
    org: str,
    namespace: str,
    changes: Collection[tuple[str, str]],
    *,
    read: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Asked]:
    """The last ask of each (memory id, fingerprint): its suggested text (JSON), its reason
    and its label, read together, so the label is that of the text. Under a read scope
    bound to a user or a session, the last of its asks there (`read_scope.scope_where`),
    as `open_changes` groups them."""
    newest = ", ".join(_newest(c) for c in _LABEL_FIELDS)
    params: dict[str, Any] = {"org": org, "ns": namespace, "pairs": sorted(changes)}
    scope = "".join(f" AND {p}" for p in scope_where(read, params))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT toString(memory_id) AS mid, fingerprint AS fp,
          {_newest("suggested_value")}, {_newest("reason")}, {newest}
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND (memory_id, fingerprint) IN {{pairs:Array(Tuple(UUID, String))}}{scope}
        GROUP BY memory_id, fingerprint
        """,
        params,
        "pairs",
    )
    return {
        (str(r["mid"]), hash_text(r["fp"])): Asked(
            str(r["last_suggested_value"]),
            str(r["last_reason"]),
            AskLabel.of({c: r[f"last_{c}"] for c in _LABEL_FIELDS}),
        )
        for r in rows
    }


async def purge_keys(
    org: str,
    namespaces: tuple[str, ...],
    keys: Collection[KeyInNamespace],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete every request and decision on the memories at `keys` under each of
    `namespaces`, waited for on every replica: a request may quote the text that was
    removed. By key and not by id: a key written again after a delete takes a new id."""
    await (ch or _default_client()).execute(
        "DELETE FROM loom.memory_change_requests"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND (agent, user_id, session_id, memory_key)"
        " IN {keys:Array(Tuple(String, String, String, String))}"
        " SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "nss": sorted(namespaces), "keys": sorted(keys)},
    )

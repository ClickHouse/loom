"""Every statement on `loom.memory_change_requests`: what agents asked a person to change on
a memory, one row an asking session, and what was decided, one row a change. A change is
open or not by its rows together (`change_requests.is_open`), so the page and the count group
them. Every row is inserted under the refusal policy (`put`), so none holds a text that was
deleted and none lands after an erasure of its scope. An ask carries the label of what its
asker read in the label columns `loom.memory` stores (`label_columns`), and each read that
serves an ask returns its label with it. The erasure statements are
`server/erasure/store/steps_memory.py`'s and `steps_labels.py`'s."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core.ch import decision_reads, sequential_reads
from server.core.ch_writes import committed_insert_settings
from server.core.hashing import canonical_json, hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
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

# not a setting: the groups one statement of the open page reads
PAGE: Final = 400
# not a setting: the rows one change's read answers
_CHANGE_ROWS: Final = 1_000

_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_ASKED: Final = "requester != ''"
_DECIDED: Final = "requester = ''"
# The columns of a change's rows together that say whether it waits, and the rule on them
# (`change_requests.is_open`): asked, and nobody decided it since its last ask, a rejected
# one never. An instance export counts the changes that wait by the same rule.
OPEN_COLUMNS: Final = (
    f"countIf({_ASKED}) AS asked, maxIf(asked_at, {_ASKED}) AS last_asked, "
    f"anyIf(state, {_DECIDED}) AS decision, maxIf(decided_at, {_DECIDED}) AS decided"
)
OPEN: Final = "asked > 0 AND (decision = '' OR (decision != 'rejected' AND last_asked > decided))"
# The columns of an ask's label (`AskLabel`), in its field order.
_LABEL_FIELDS: Final = ("input_namespaces", "label_set_id", "reach_removed", "label_recorded")
_LABEL: Final = ", ".join(_LABEL_FIELDS)
# An ask whose label names a namespace, a removal or an item, which a reader of the memory
# may not be served; every reader of it is served any other.
LABELLED_ASK: Final = f"{_ASKED} AND (label_set_id != 0 OR notEmpty(reach_removed))"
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


def _newest(column: str, name: str = "") -> str:
    """`column` of the group's last ask."""
    return f"argMaxIf({column}, (asked_at, version), {_ASKED}) AS {name or 'last_' + column}"


def _open_sql(*, one_memory: bool) -> str:
    """The changes that wait, each with every ask of it counted: those on the memory `mid`, or
    on every memory. The text itself stays in the store: its hash is what a memory's own is
    compared with."""
    memory = " AND memory_id = {mid:UUID}" if one_memory else ""
    return f"""
    SELECT toString(memory_id) AS mid, fingerprint AS fp,
      {_newest("memory_key")}, {_newest("action")},
      {_newest("if(action = 'text', lower(hex(SHA256(suggested_value))), '')", "value_sha256")},
      {_newest("base_version")}, {_newest("base_sha256")},
      {_newest("agent")}, {_newest("user_id")}, {_newest("session_id")},
      {_newest("asked_by")}, {_newest("asked_agent")}, {_newest("version")},
      uniqExactIf(asked_agent, {_ASKED}) AS agents, {OPEN_COLUMNS},
      arrayDistinct(groupArrayIf(({_LABEL}), {LABELLED_ASK})) AS labels
    FROM loom.memory_change_requests FINAL
    WHERE {_NS}{memory}
    GROUP BY memory_id, fingerprint
    HAVING {OPEN}"""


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
    """One session's request for `change`: every column set but its version, which `put`
    draws. `identity` is the memory's own (agent, user_id, session_id), and `label` the
    label of what the asker read."""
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
    holding its place is left (`decision_purge.request_stamp`), so its copy reads every row
    versioned below the stamp."""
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


async def for_change(
    org: str, namespace: str, memory_id: str, fingerprint: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The decision on one change of one memory, first, and its newest requests, without
    their texts, each with its label."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT requester, asked_agent, asked_at, state, decided_at, {_LABEL}
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND memory_id = {{mid:UUID}} AND fingerprint = {{fp:FixedString(64)}}
        ORDER BY {_ASKED}, version DESC
        LIMIT {_CHANGE_ROWS}
        """,
        params={"org": org, "ns": namespace, "mid": memory_id, "fp": fingerprint},
    )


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
    since: int | Mapping[str, int],
    ch: _CHClient | None = None,
) -> set[str]:
    """The memory ids of `memory_ids` with an ask or a decision in `namespace`, at a version
    newer than `since` (one for every id, or by memory id, 0 for one it leaves out), that
    `held_in` holds at no version as new: what a decision purge of `namespace`, which takes
    every row of the ids, would delete that `held_in` lacks, of the rows written since the
    move's stamp (0 for every row). `held_in` is the store the decision moves to, or, for
    the removal of a move's copy, the one it stays in. A row `held_in` holds newer stands
    over it there. Read with sequential consistency, as the purge's deletes follow it."""
    if not memory_ids:
        return set()
    ids = sorted(set(memory_ids))
    sinces = [since.get(i, 0) if isinstance(since, Mapping) else since for i in ids]
    params = {"org": org, "ns": namespace, "to": held_in, "ids": ids, "sinces": sinces}
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            _NOT_HELD, params={**params, "lim": len(ids)}
        )
    return {str(r["mid"]) for r in rows}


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
        labels=tuple(
            sorted({AskLabel.of(dict(zip(_LABEL_FIELDS, x, strict=True))) for x in r["labels"]})
        ),
    )


async def open_page(
    org: str,
    namespace: str,
    *,
    after: Group | None = None,
    memory_id: str = "",
    ch: _CHClient | None = None,
) -> list[Group]:
    """Up to `PAGE` open changes, the last asked first, below `after`, the last of the page
    before. With `memory_id`, that memory's alone."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "page": PAGE}
    statement = _open_sql(one_memory=bool(memory_id))
    if memory_id:
        params["mid"] = memory_id
    if after is not None:
        statement += (
            " AND (last_asked, memory_id, fingerprint)"
            " < ({at:DateTime64(3)}, {a_mid:UUID}, {a_fp:FixedString(64)})"
        )
        params |= {"at": after.last_asked, "a_mid": after.memory_id, "a_fp": after.fingerprint}
    rows = await (ch or _default_client()).query_all(
        f"""{statement}
        ORDER BY last_asked DESC, memory_id DESC, fingerprint DESC
        LIMIT {{page:UInt32}}
        """,
        params=params,
    )
    return [_group(r) for r in rows]


async def texts(
    org: str,
    namespace: str,
    changes: Collection[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Asked]:
    """The last ask of each (memory id, fingerprint): its suggested text (JSON), its reason
    and its label, read together, so the label is that of the text."""
    newest = ", ".join(_newest(c) for c in _LABEL_FIELDS)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT toString(memory_id) AS mid, fingerprint AS fp,
          {_newest("suggested_value")}, {_newest("reason")}, {newest}
        FROM loom.memory_change_requests FINAL
        WHERE {_NS} AND (memory_id, fingerprint) IN {{pairs:Array(Tuple(UUID, String))}}
        GROUP BY memory_id, fingerprint
        """,
        {"org": org, "ns": namespace, "pairs": sorted(changes)},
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

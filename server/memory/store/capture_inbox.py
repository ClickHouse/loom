"""loom.capture_inbox: the captures accepted under the ClickHouse authority whose rows have
not landed in loom.memory yet.

An `observe.record` answers once its loom.memory row is an entry here (`put`): a Keeper
write, where the row's insert into loom.memory is a part written to object storage. Its row
then lands through the checked insert (`server.memory.app.capture_landing`) and the entry is
deleted (`delete`). The table is a KeeperMap of at most 20,000 entries: a `put` past that
fails, and the caller writes the row to loom.memory itself. Entries are read by the age they
reached (`aged`), by session (`of_session`) and counted (`depth`); each read scans the
table, which holds the captures of the last seconds while landings keep up.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.core import ch_params, governance_journal
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client
from server.memory.store.rows import FIRST_VERSION_DEFAULTS, MEMORY_PERSISTED_COLS

TABLE = "loom.capture_inbox"
# The migration that creates the table (`489_capture_inbox.sql`): no capture is queued
# before every live replica runs it.
MIGRATION = 489

# A Keeper write per entry: no part, no deduplication window. Not strict: a retried insert
# of an entry writes the same value again.
_PUT_SETTINGS = {"keeper_map_strict_mode": 0, "async_insert": 0}
# A timestamp in an encoded row: an object with this key alone. No column of a loom.memory
# row holds an object. A later build reads the entries this one leaves, so this tag and the
# `value_json` that `encode_row` leaves out stay as they are.
_TIME = "$time"
_COLUMNS = "entry, accepted_at, judged, row"
# The longest encoded row an entry holds (`encode_row` writes ASCII); a longer one is
# written before its answer. Text outside ASCII takes 7 bytes a character (`\uXXXX` in
# `value`'s JSON, its backslash escaped again in the entry).
# not a setting: Keeper holds every entry in memory, 20,000 times this at most.
ENTRY_BYTES_MAX = 8192


@dataclass(frozen=True)
class Entry:
    """One accepted capture: its key, when it was accepted, whether the protection rule
    judges the call that wrote it, and its loom.memory row."""

    key: str
    accepted_at: datetime
    judged: bool
    row: dict[str, Any]

    @property
    def org(self) -> str:
        return str(self.row["org"])

    @property
    def namespace(self) -> str:
        return str(self.row["namespace"])


def entry_key(row: dict[str, Any]) -> str:
    """The key of `row`'s entry: its memory id and version, unique per write."""
    return f"{row['memory_id']}:{row['version']}"


def _encoded(value: Any) -> Any:
    if isinstance(value, datetime):
        return {_TIME: value.isoformat()}
    raise TypeError(f"a loom.memory row holds no {type(value).__name__}")


def _decoded(obj: dict[str, Any]) -> Any:
    if obj.keys() == {_TIME}:
        return datetime.fromisoformat(obj[_TIME])
    return obj


def encode_row(row: dict[str, Any]) -> str:
    """`row` as an entry holds it, without `value_json` when it repeats `value`, as a
    capture's does: Keeper holds every entry in memory."""
    if row.get("value_json") == row.get("value"):
        row = {k: v for k, v in row.items() if k != "value_json"}
    return json.dumps(row, default=_encoded, separators=(",", ":"))


def decode_row(text: str) -> dict[str, Any]:
    """The row an entry holds, in this build's columns: a column the accepting build did not
    write takes its DDL default, as that build's own insert gave it, and one this build does
    not write is left out, as this build's own insert leaves it. `value_json` left out
    repeats `value`."""
    stored: dict[str, Any] = json.loads(text, object_hook=_decoded)
    if "value_json" not in stored and "value" in stored:
        stored["value_json"] = stored["value"]
    row = {c: stored[c] for c in MEMORY_PERSISTED_COLS if c in stored}
    for c, default in FIRST_VERSION_DEFAULTS.items():
        row.setdefault(c, list(default) if isinstance(default, list) else default)
    return row


def _entry(r: dict[str, Any]) -> Entry:
    return Entry(
        key=str(r["entry"]),
        accepted_at=r["accepted_at"],
        judged=bool(r["judged"]),
        row=decode_row(str(r["row"])),
    )


async def put(row: dict[str, Any], *, judged: bool, ch: _CHClient | None = None) -> Entry | None:
    """Write `row` as an entry, or nothing when its encoding is over `ENTRY_BYTES_MAX`;
    raises when the write fails, the table full included."""
    encoded = encode_row(row)
    if len(encoded) > ENTRY_BYTES_MAX:
        return None
    entry = Entry(entry_key(row), naive_utc_now(), judged, row)
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "entry": entry.key,
                "org": row["org"],
                "namespace": row["namespace"],
                "agent": row["agent"],
                "user_id": row["user_id"],
                "session_id": row["session_id"],
                "accepted_at": entry.accepted_at,
                "judged": judged,
                "row": encoded,
            }
        ],
        settings=_PUT_SETTINGS,
    )
    return entry


async def aged(
    before: datetime,
    *,
    limit: int,
    per_org: int,
    skip: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[Entry]:
    """Up to `limit` entries accepted before `before`, at most `per_org` of one org and none
    of an org in `skip`: every org's oldest first, then every org's next, so orgs whose
    entries cannot land, which stay the oldest, leave room for the others'."""
    kept, params = ch_params.none_of("org", list(skip), "skip")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM (SELECT {_COLUMNS}, "
        "row_number() OVER (PARTITION BY org ORDER BY accepted_at) AS nth "
        f"FROM {TABLE} WHERE accepted_at < {{before:DateTime64(3)}} AND {kept}) "
        "WHERE nth <= {per_org:UInt32} ORDER BY nth, accepted_at LIMIT {limit:UInt32}",
        params={"before": before, "limit": limit, "per_org": per_org, **params},
    )
    return [_entry(r) for r in rows]


async def of_session(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[Entry]:
    """The entries of one session, oldest first, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND agent = {agent:String} AND user_id = {uid:String} "
        "AND session_id = {sid:String} ORDER BY accepted_at LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "agent": agent,
            "uid": user_id,
            "sid": session_id,
            "limit": limit,
        },
    )
    return [_entry(r) for r in rows]


async def delete(keys: list[str], *, ch: _CHClient | None = None) -> None:
    """Drop the entries of `keys` once landed or refused: Keeper key deletes, applied at
    once, never a part mutation."""
    if not keys:
        return
    with governance_journal.not_journalled("store.settled"):
        await (ch or _default_client()).execute(
            "ALTER TABLE loom.capture_inbox DELETE WHERE entry IN {entries:Array(String)}",
            params={"entries": keys},
        )


class Depth(NamedTuple):
    """The entries the table holds, those of held orgs among them, and when the oldest of
    the others was accepted (None for none)."""

    entries: int
    held: int
    oldest: datetime | None


async def depth(held_orgs: Sequence[str] = (), *, ch: _CHClient | None = None) -> Depth:
    """Count the table's entries, those of `held_orgs` apart (`Depth`)."""
    # The two terms bind the same parameters.
    in_held, params = ch_params.one_of("org", list(held_orgs), "held")
    not_held, _ = ch_params.none_of("org", list(held_orgs), "held")
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n, countIf({in_held}) AS held, "
        f"minIf(accepted_at, {not_held}) AS oldest FROM {TABLE}",
        params=params,
    )
    if row is None:
        return Depth(0, 0, None)
    entries, held = int(row["n"]), int(row["held"])
    return Depth(entries, held, row["oldest"] if entries > held else None)

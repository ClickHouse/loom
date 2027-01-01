"""`loom authority migrate --apply`'s freeze and fence, and the lift that gives Loom's
ClickHouse user back the hosts it could connect from: the order of their statements, a run
after a stop at each step, the checks on every replica, and the host lists on
clickhouse-local."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.cli import authority_mover as mover
from server.core import authority_copy, cell_ch, pg
from server.core.ch_writes import QUORUM_INSERT_TIMEOUT_MS
from server.core.errors import BackendTimeoutError
from server.core.schema.preflight import version_key
from tests.unit import clickhouse_local

# The freeze reads the marker (`authority_copy.marker`), which `_RecordCH` answers.
pytestmark = pytest.mark.authority_copy

_HOSTS = {
    "host_ip": ("192.0.2.0/24",),
    "host_names": ("a.example",),
    "host_names_regexp": (r".*\.b\.example",),
    "host_names_like": ("%.c.example",),
}
_NONE = dict.fromkeys(mover.HOST_LISTS, ())
_COPY = authority_copy.Marker("d1", "c1")
_TWO_SERVERS = (("a", 9000), ("b", 9000))
_LOCKED_US = 1_765_000_000_123_456  # what the fake ClickHouse answers for now64(6)


# `_RecordCH.overtaken` when no write is overtaken.
_UNSET = object()


class _RecordCH:
    """A ClickHouse holding the authority record `record`; each write goes to `events` too,
    when given."""

    def __init__(self, record: dict[str, Any] | None, events: list[Any] | None = None) -> None:
        self.record, self.writes, self.events = record, [], events if events is not None else []
        self.unread: Exception | None = None  # what a read of the record raises, if set
        self.unwritten: Exception | None = None  # what a write of it raises, if set
        self.lost = False  # a write it acknowledges and does not read back
        self.denied: set[str] = set()  # the grants the mover's user lacks
        self.reread: Exception | None = None  # what a read raises once a write landed
        self.replicas = 1  # the replicas `system.replicas` counts for the record's table
        self.memory_replicas = 0  # loom.memory's ReplicatedMergeTree replicas
        self.quorum_held = 0  # the quorum entries Keeper holds for the record's table
        self.overtaken: Any = _UNSET  # the record after a write, None for none, if set
        self.marked = [("d1", "c1")]  # the (deployment, copy) pairs the marker names
        self.unmarked: Exception | None = None  # what a read of the marker raises, if set
        self.uncounted: Exception | None = None  # what the read of its replicas raises, if set
        self.unheld: Exception | None = None  # what the read of Keeper's state raises, if set

    async def raw_bytes(self, sql: str) -> bytes:
        self.events.append(("ch", sql))
        assert sql.startswith("CHECK GRANT "), sql
        return b"0\n" if sql.removeprefix("CHECK GRANT ") in self.denied else b"1\n"

    async def query_one(self, sql: str, params: Any = None) -> Any:
        if "system.databases" in sql:
            return None  # not a Replicated database
        if "max(total_replicas)" in sql:
            return {"n": self.memory_replicas}
        if "FROM system.replicas" in sql:
            assert params == {"d": "loom", "t": "storage_authority"}, params
            self.events.append(("ch", "count replicas"))
            if self.uncounted:
                raise self.uncounted
            return {
                "total_replicas": self.replicas,
                "engine": "ReplicatedMergeTree",
                "zookeeper_path": "/z",
            }
        if "FROM system.zookeeper" in sql:
            assert params == {"p": "/z/quorum"}, params
            self.events.append(("ch", "read quorum state"))
            if self.unheld:
                raise self.unheld
            return {"n": self.quorum_held}
        if f"FROM {authority_copy.MARKER} " in sql:
            self.events.append(("ch", "read marker"))
            if self.unmarked:
                raise self.unmarked
            return {"m": self.marked}
        assert "FROM loom.storage_authority FINAL" in sql, sql
        if self.unread:
            raise self.unread
        if self.reread and self.writes:
            raise self.reread
        return self.record

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.storage_authority"
        # On a majority of the replicas before it answers, as the marker is: a read on
        # another replica finds it. On the one replica of a table with one, as `'auto'`
        # there fails once `insert_quorum_timeout` passes.
        assert settings == {
            "async_insert": 0,
            "wait_for_async_insert": 1,
            "insert_quorum": 1 if self.replicas == 1 else "auto",
            "insert_quorum_parallel": 0,
            "insert_quorum_timeout": QUORUM_INSERT_TIMEOUT_MS,
        }
        self.events.append(("ch", "write record"))
        if self.unwritten:
            raise self.unwritten
        self.writes.append(rows[0])
        if not self.lost:
            self.record = dict(rows[0])
        if self.overtaken is not _UNSET:
            self.record = None if self.overtaken is None else dict(self.overtaken)


_CLICKHOUSE = {"authority": "clickhouse", "epoch": 4, "deployment_id": "d1"}


@pytest.mark.asyncio
async def test_the_freeze_records_migrating_at_the_next_epoch_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the freeze writes at the same epoch (the older record could win), for
    another deployment, or writes again on a run after a stop, which would move the epoch a
    later step counts from; when it writes before the copy's row records the epoch (an
    `--abort` could not tell its own freeze), or outside a transaction holding the record
    `FOR SHARE` (an `--abort` beside it could empty the copy and leave the freeze), with an
    idle bound short of the insert's reads, the count of the record's replicas and its
    Keeper's quorum state among them, and its retry."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _RecordCH(dict(_CLICKHOUSE), events)
    frozen = await mover.freeze(ch, _COPY)
    assert ch.writes == [{"authority": "migrating", "epoch": 5, "deployment_id": "d1"}]
    assert frozen == ch.record and store.row["frozen_epoch"] == 5
    assert events == [
        ("ch", "CHECK GRANT ALTER USER ON *.*"),
        ("ch", "CHECK GRANT INSERT ON loom.storage_authority"),
        ("ch", "read marker"),
        ("ch", "count replicas"),
        ("ch", "read quorum state"),
        ("pg", "BEGIN"),
        ("pg", "held"),
        ("pg", "frozen at 5"),
        ("pg", "COMMIT"),
        ("pg", "BEGIN"),
        ("pg", "SET LOCAL idle_in_transaction_session_timeout = 240"),
        ("pg", "held"),
        ("ch", "count replicas"),
        ("ch", "read quorum state"),
        ("ch", "write record"),
        ("pg", "COMMIT"),
    ]
    del events[:]
    assert await mover.freeze(ch, _COPY) == frozen
    assert len(ch.writes) == 1
    # The run again checks the grants first too.
    assert events[:2] == [
        ("ch", "CHECK GRANT ALTER USER ON *.*"),
        ("ch", "CHECK GRANT INSERT ON loom.storage_authority"),
    ]


@pytest.mark.asyncio
async def test_the_freeze_refuses_a_copy_no_longer_held_and_a_freeze_it_did_not_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the freeze writes `migrating` for a copy an `--abort` emptied after the
    command's lock went (the deployment would stay frozen with no copy to move), takes as
    its own a `migrating` record another Postgres's `--apply` wrote, or, run again after its
    own freeze, answers for a copy an `--abort` emptied since."""
    events: list[Any] = []
    store = _FencePG(events)
    store.held = "other"
    _deployment(monkeypatch, store)
    ch = _RecordCH(dict(_CLICKHOUSE), events)
    with pytest.raises(mover.Refused, match="no longer holds the pre-copy c1"):
        await mover.freeze(ch, _COPY)
    assert ch.writes == [] and "frozen_epoch" not in store.row
    store.held = "c1"
    ch.record = {**_CLICKHOUSE, "authority": "migrating", "epoch": 5}
    with pytest.raises(
        mover.Refused,
        match="^ClickHouse records `migrating` at epoch 5, which this Postgres's copy did not "
        "write: undo an offline switch's freeze with `loom authority switch --abort`, or "
        "point LOOM_PG_DSN at the Postgres whose `--apply` froze the deployment$",
    ):
        await mover.freeze(ch, _COPY)
    store.row["frozen_epoch"] = 4  # a freeze of this copy that ClickHouse no longer holds
    with pytest.raises(mover.Refused, match="at epoch 5, which this Postgres's copy did not"):
        await mover.freeze(ch, _COPY)
    store.row["frozen_epoch"], store.held = 5, "other"  # its own freeze, then an `--abort`
    with pytest.raises(mover.Refused, match="no longer holds the pre-copy c1"):
        await mover.freeze(ch, _COPY)
    assert ch.writes == []


@pytest.mark.asyncio
async def test_the_freeze_refuses_a_record_no_sequentially_consistent_read_would_see(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the freeze records its epoch on the copy's row, or writes `migrating`, on
    a record table left with one replica whose Keeper holds a quorum insert's state: no
    boot's sequentially consistent read would see the freeze, and `--abort` would then need
    a second replica back to undo a freeze ClickHouse never took."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _RecordCH(dict(_CLICKHOUSE), events)
    ch.quorum_held = 1
    with pytest.raises(
        mover.Refused,
        match=r"^loom\.storage_authority has one replica, and Keeper holds the state of a "
        r"quorum insert into it, .*: add one back, then run the command again$",
    ):
        await mover.freeze(ch, _COPY)
    assert ch.writes == [] and "frozen_epoch" not in store.row
    assert [e for e in events if e[0] == "pg"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marked", "reason"),
    [
        ([("d1", "c2")], "^ClickHouse marks c2, not the pre-copy c1 this Postgres holds: "),
        (
            [],
            "^ClickHouse marks no pre-copy, and this Postgres holds the pre-copy c1, which "
            "erasures no longer reach: run --abort on this Postgres, then --precopy$",
        ),
        ([("d1", "c1"), ("d1", "c2")], "names more than one pre-copy \\(c1, c2\\)"),
    ],
    ids=["another", "none", "two"],
)
async def test_the_freeze_refuses_unless_clickhouse_marks_this_copy_alone(
    monkeypatch: pytest.MonkeyPatch, marked: list[tuple[str, str]], reason: str
) -> None:
    """Fails when the freeze writes while ClickHouse marks another copy beside this one, or
    instead of it: that copy's `--abort` thaws its own freeze before it deletes its marker,
    and this freeze could take the epoch that freeze recorded, which the abort would then
    undo."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _RecordCH(dict(_CLICKHOUSE), events)
    ch.marked = marked
    with pytest.raises(mover.Refused, match=reason):
        await mover.freeze(ch, _COPY)
    assert ch.writes == [] and "frozen_epoch" not in store.row
    assert [e for e in events if e[0] == "pg"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "denied"),
    [
        ((), "ALTER USER ON *.*"),
        (_TWO_SERVERS, "CLUSTER ON *.*"),
        ((), "INSERT ON loom.storage_authority"),
    ],
    ids=["alter", "cluster", "record"],
)
async def test_the_freeze_refuses_a_mover_that_may_not_fence_before_it_changes_anything(
    monkeypatch: pytest.MonkeyPatch, entries: tuple[Any, ...], denied: str
) -> None:
    """Fails when the freeze writes before it checks that the mover may lock Loom's user and
    give its hosts back, and on a cluster do so `ON CLUSTER`, and write ClickHouse's record:
    the fence would refuse with the deployment frozen, or the freeze after recording its
    epoch on the copy's row."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store, entries=entries)
    ch = _RecordCH(dict(_CLICKHOUSE), events)
    ch.denied = {denied}
    with pytest.raises(
        mover.Refused,
        match=f"^the mover's ClickHouse user lacks {re.escape(denied)}, which --apply needs",
    ):
        await mover.freeze(ch, _COPY)
    assert ch.writes == [] and "frozen_epoch" not in store.row
    assert [e for e in events if e[0] == "pg"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "reason"),
    [
        ({"authority": "postgres", "epoch": 6, "deployment_id": "d1"}, "already postgres"),
        ({"authority": "migrating", "epoch": 5, "deployment_id": "d2"}, "deployment d2, not d1"),
        (None, "records no authority"),
    ],
)
async def test_the_freeze_refuses_a_record_of_another_move(
    monkeypatch: pytest.MonkeyPatch, record: Any, reason: str
) -> None:
    """Fails when the freeze writes over a switched deployment's record or another
    deployment's."""
    _deployment(monkeypatch, _FencePG([]))
    ch = _RecordCH(record)
    with pytest.raises(mover.Refused, match=reason):
        await mover.freeze(ch, _COPY)
    assert ch.writes == []


# What a ClickHouse statement that is not answered raises: ClickHouse's error, or the
# client's own past its deadline.
_UNANSWERED = [
    DatabaseError("Code: 279. DB::Exception: All connection tries failed."),
    BackendTimeoutError("ClickHouse read statement exceeded 30 s"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _UNANSWERED, ids=["clickhouse", "deadline"])
@pytest.mark.parametrize(
    ("step", "what"),
    [
        ("unmarked", "the read of the marker"),
        ("unread", "the read of its authority record"),
        ("uncounted", "the read of loom.storage_authority's replicas and their quorum state"),
        ("unheld", "the read of loom.storage_authority's replicas and their quorum state"),
        ("unwritten", "the write of `migrating`"),
        ("reread", "the read of `migrating`"),
    ],
)
async def test_the_freeze_refuses_a_record_clickhouse_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, step: str, what: str, error: Exception
) -> None:
    """Fails when a read or a write of the record that ClickHouse does not answer ends the
    freeze with the error alone instead of saying to fix it or wait and run it again, or
    when the run again does not finish it."""
    _deployment(monkeypatch, _FencePG([]))
    ch = _RecordCH(dict(_CLICKHOUSE))
    setattr(ch, step, error)
    with pytest.raises(
        mover.Refused,
        match=f"^ClickHouse refused or did not answer {what} "
        + r"\(.+\): fix what the error names, or wait until it answers, then run the "
        "command again$",
    ):
        await mover.freeze(ch, _COPY)
    setattr(ch, step, None)
    assert (await mover.freeze(ch, _COPY))["authority"] == "migrating"


@pytest.mark.asyncio
async def test_the_freeze_refuses_a_record_it_does_not_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the freeze answers once ClickHouse acknowledged the `migrating` record and
    does not read it back: the fence would lock Loom's user while the deployment still
    records the ClickHouse authority. A run again writes it again."""
    _deployment(monkeypatch, _FencePG([]))
    ch = _RecordCH(dict(_CLICKHOUSE))
    ch.lost = True
    with pytest.raises(
        mover.Refused,
        match="^ClickHouse does not read back the `migrating` record just written: run the "
        "command again$",
    ):
        await mover.freeze(ch, _COPY)
    ch.lost = False
    assert (await mover.freeze(ch, _COPY))["epoch"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_back",
    [
        {"authority": "migrating", "epoch": 9, "deployment_id": "d1"},
        {"authority": "migrating", "epoch": 5, "deployment_id": "d2"},
        {"authority": "clickhouse", "epoch": 5, "deployment_id": "d1"},
        None,
    ],
    ids=["another epoch", "another deployment", "clickhouse", "none"],
)
async def test_the_freeze_refuses_a_migrating_record_it_did_not_write(
    monkeypatch: pytest.MonkeyPatch, read_back: dict[str, Any] | None
) -> None:
    """Fails when the freeze takes a `migrating` record at another epoch or of another
    deployment for the one it wrote (a lagging replica's older freeze, another Postgres's),
    a `clickhouse` record at its epoch (another Postgres's thaw) or no record for it: the
    fence would lock Loom's user for a freeze this copy's row does not record, or the freeze
    would end with a traceback."""
    _deployment(monkeypatch, _FencePG([]))
    ch = _RecordCH(dict(_CLICKHOUSE))
    ch.overtaken = read_back
    with pytest.raises(
        mover.Refused,
        match="^ClickHouse does not read back the `migrating` record just written: run the "
        "command again$",
    ):
        await mover.freeze(ch, _COPY)


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [1, 2])
async def test_the_thaw_writes_the_record_as_the_freeze_does_and_reads_back_its_own(
    replicas: int,
) -> None:
    """Fails when `--abort`'s thaw writes `clickhouse` without the quorum of the record's
    replicas, so a replica's sequentially consistent read can miss it, or answers once its
    read back finds another authority at its epoch: a `migrating` record another `--apply`
    wrote there wins, and the deployment would stay frozen."""
    ch = _RecordCH({"authority": "migrating", "epoch": 5, "deployment_id": "d1"})
    ch.replicas = replicas
    assert await mover._thaw(ch, "d1", 5) == 6
    assert ch.writes == [{"authority": "clickhouse", "epoch": 6, "deployment_id": "d1"}]
    ch = _RecordCH({"authority": "migrating", "epoch": 5, "deployment_id": "d1"})
    ch.overtaken = {"authority": "migrating", "epoch": 6, "deployment_id": "d1"}
    with pytest.raises(
        mover.Refused,
        match="^ClickHouse does not read back the `clickhouse` record just written: run "
        "--abort again$",
    ):
        await mover._thaw(ch, "d1", 5)


# ---- the fence and the lift ------------------------------------------------------------


class _UserCH:
    """ClickHouse servers, each holding Loom's user `u` with the host lists in `servers`
    (None: no such user there). An `ALTER USER … HOST` changes every server not in `stuck`
    (one the statement did not reach); each statement and read goes to `events`. `cluster`:
    the one the statements and reads must name."""

    def __init__(
        self,
        events: list[Any],
        servers: dict[str, dict[str, tuple[str, ...]] | None],
        cluster: str = "",
    ) -> None:
        self.events, self.servers, self.cluster = events, servers, cluster
        self.stuck: set[str] = set()
        self.refuse: Exception | None = None  # what an `ALTER USER` raises, if set
        self.unread: list[Exception] = []  # what the next reads of the users raise
        self.timeless: Exception | None = None  # what the read of ClickHouse's time raises
        self.replicated = ""  # the Replicated database's name, if the database is one
        self.memory_replicas = 0  # loom.memory's ReplicatedMergeTree replicas
        self.logins = 0  # the cluster's entries that log in as `u`
        self.landed = False  # an `ALTER USER` changes the servers, then raises `refuse`
        # What a server lists after an `ALTER USER` that sets lists, when it lists them
        # otherwise than they were set.
        self.misread: dict[str, tuple[str, ...]] = {}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.events.append(("ch", "read users"))
        if self.unread:
            raise self.unread.pop(0)
        assert params == ({"u": "u", "c": self.cluster} if self.cluster else {"u": "u"})
        if self.cluster:
            assert sql == (
                f"SELECT * FROM clusterAllReplicas({{c:String}}, view({mover._USERS})) "
                f"{cell_ch.CLUSTER_SQL}"
            )
        else:
            assert sql == f"{mover._USERS} SETTINGS {cell_ch.WHOLE_SETTINGS}"
        # "a#2": a second server answering under the host name "a".
        return [
            {"h": h.split("#")[0], "n": int(s is not None), **dict(s or _NONE)}
            for h, s in self.servers.items()
        ]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        if "system.databases" in sql:
            return {"name": self.replicated} if self.replicated else None
        if "max(total_replicas)" in sql:
            return {"n": self.memory_replicas}
        if "system.clusters" in sql:
            assert params == {"c": self.cluster, "u": "u"}
            self.events.append(("ch", "read cluster login"))
            return {"n": self.logins}
        assert sql == (
            f"SELECT toUnixTimestamp64Micro(now64(6)) AS us SETTINGS {cell_ch.WHOLE_SETTINGS}"
        ), sql
        self.events.append(("ch", "now"))
        if self.timeless:
            raise self.timeless
        return {"us": _LOCKED_US}

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.events.append(("ch", sql))
        on = f" ON CLUSTER `{self.cluster}`" if self.cluster else ""
        assert sql.startswith(f"ALTER USER `u`{on} HOST "), sql
        # On a cluster, 'none': no status rows before an error, which the client would take
        # for a dropped connection and send the statement again. On one server, no settings.
        assert settings == ({"distributed_ddl_output_mode": "none"} if self.cluster else None)
        if self.refuse is not None and not self.landed:
            raise self.refuse
        hosts = _hosts_of(sql)
        for h in self.servers:
            if h not in self.stuck and self.servers[h] is not None:
                self.servers[h] = {**hosts, **self.misread} if hosts != _NONE else hosts
        if self.refuse is not None:
            raise self.refuse


def _hosts_of(sql: str) -> dict[str, tuple[str, ...]]:
    """The host lists an `ALTER USER … HOST …` sets, sorted as `_host_lists` reads them."""
    keys = {kw: c for c, kw in mover.HOST_LISTS.items()}
    hosts: dict[str, list[str]] = {c: [] for c in mover.HOST_LISTS}
    tail = sql.split(" HOST ", 1)[1]
    for kind, value in re.findall(r"(\w+) '((?:[^'\\]|\\.)*)'", tail):
        hosts[keys[kind]].append(re.sub(r"\\(.)", r"\1", value))
    assert tail == "NONE" or any(hosts.values()), sql
    return {c: tuple(sorted(v)) for c, v in hosts.items()}


class _FencePG:
    """A Postgres holding the copy `copy` bound to the move, and its row `row` as `to_jsonb`
    reads it; each statement goes to `events`."""

    def __init__(self, events: list[Any], row: dict[str, Any] | None = None) -> None:
        self.events = events
        self.row = row if row is not None else {"id": True, "copy_id": "c1"}
        self.held = "c1"  # the copy `_check_held` finds bound

    @asynccontextmanager
    async def transaction(self) -> Any:
        self.events.append(("pg", "BEGIN"))
        before = json.loads(json.dumps(self.row))
        try:
            yield
        except BaseException:
            self.row = before  # what the transaction wrote is gone
            self.events.append(("pg", "ROLLBACK"))
            raise
        self.events.append(("pg", "COMMIT"))

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == mover._STILL_HELD and args == ("d1",), sql
        self.events.append(("pg", "held"))
        return self.held

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert sql == mover._COPY_ROW and args == ("c1",), sql
        self.events.append(("pg", "read fence"))
        return {"r": json.loads(json.dumps(self.row))}  # as the jsonb codec hands it back

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("SET LOCAL"):
            self.events.append(("pg", sql))
            return "SET"
        if "SET fenced_user" in sql:
            assert sql.endswith("WHERE copy_id = $1 AND fenced_user IS NULL"), sql
            self.events.append(("pg", "record fence"))
            assert args[0] == "c1"
            if self.row.get("fenced_user") is not None:
                return "UPDATE 0"
            self.row.update(fenced_user=args[1], fenced_hosts=json.loads(json.dumps(args[2])))
        elif "SET frozen_epoch" in sql:
            assert args[0] == "c1"
            self.events.append(("pg", f"frozen at {args[1]}"))
            self.row["frozen_epoch"] = args[1]
        else:
            assert sql == (
                "UPDATE loom.authority_mover_copy SET fenced_at = $2 "
                "WHERE copy_id = $1 AND fenced_at IS NULL"
            ), sql
            self.events.append(("pg", "fenced at"))
            if self.row.get("fenced_at") is None:
                self.row["fenced_at"] = args[1].isoformat()
        return "UPDATE 1"


def _deployment(
    monkeypatch: pytest.MonkeyPatch, store: _FencePG, *, entries: tuple[Any, ...] = ()
) -> None:
    @asynccontextmanager
    async def dedicated(**kwargs: Any) -> Any:
        assert kwargs == {}  # a short place: the pass lock holds the long one
        yield store

    async def read_topology(ch: Any, *, tag: str) -> cell_ch.Topology:
        return cell_ch.Topology("c", 1, entries)

    monkeypatch.setattr(pg, "enabled", lambda: False)  # the mover refuses otherwise
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(
        pg,
        "idle_across_ch_ms",
        lambda *, reads=0, writes=0, ddls=0: 10 * reads + 100 * writes + 1000 * ddls,
    )
    monkeypatch.setattr(cell_ch, "read_topology", read_topology)


@pytest.mark.asyncio
async def test_the_fence_records_the_user_then_locks_it_then_checks_and_stamps_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fence locks the user before its host lists are recorded and committed
    (a stop, a lost commit or a statement that lands and times out between the two would
    leave nothing to give back), records lists before ClickHouse took the statement that
    gives them back, outside the transaction holding the record `FOR SHARE` (an `--abort`
    beside it could miss the fence it then sets), with an idle bound that leaves out the
    client's read or the lock, without checking the lock held, or records the lock's time
    before the lock held or from another clock than ClickHouse's."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _UserCH(events, {"a": dict(_HOSTS)})
    assert await mover.fence(ch, _COPY, "u") == mover.Fence("u", _HOSTS)
    assert events == [
        ("pg", "BEGIN"),
        ("pg", "held"),
        ("pg", "read fence"),
        ("pg", "COMMIT"),
        ("ch", "read users"),
        ("ch", mover.hosts_statement("u", _HOSTS, "")),  # gives the lists back unchanged
        ("ch", "read users"),
        ("pg", "BEGIN"),
        ("pg", "held"),
        ("pg", "record fence"),
        ("pg", "read fence"),
        ("pg", "COMMIT"),
        ("pg", "BEGIN"),
        ("pg", "SET LOCAL idle_in_transaction_session_timeout = 1010"),
        ("pg", "held"),
        ("ch", "ALTER USER `u` HOST NONE"),
        ("pg", "COMMIT"),
        ("ch", "read users"),
        ("ch", "now"),
        ("pg", "BEGIN"),
        ("pg", "held"),
        ("pg", "fenced at"),
        ("pg", "COMMIT"),
    ]
    assert ch.servers == {"a": _NONE}
    assert store.row["fenced_hosts"] == {c: list(v) for c, v in _HOSTS.items()}
    assert store.row["fenced_at"] == datetime.fromtimestamp(_LOCKED_US / 1e6, UTC).isoformat()


@pytest.mark.asyncio
async def test_a_fence_run_again_keeps_the_record_of_the_user_before_the_first_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fence run after a stop records the user as it finds it, locked by the
    first run, so the lift would give back no host; or moves the lock's time later, past
    statements the switch must find."""
    events: list[Any] = []
    first = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    row = {
        "copy_id": "c1",
        "fenced_user": "u",
        "fenced_hosts": {c: list(v) for c, v in _HOSTS.items()},
        "fenced_at": first,
    }
    store = _FencePG(events, row)
    _deployment(monkeypatch, store)
    ch = _UserCH(events, {"a": dict(_NONE)})
    assert await mover.fence(ch, _COPY, "u") == mover.Fence("u", _HOSTS)
    assert ("pg", "record fence") not in events
    assert store.row["fenced_at"] == first


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "replicated", "cluster"),
    [(_TWO_SERVERS, "", "c"), ((), "loomdb", "loomdb")],
    ids=["configured cluster", "replicated database"],
)
async def test_a_fence_on_several_replicas_locks_and_checks_every_one(
    monkeypatch: pytest.MonkeyPatch, entries: tuple[Any, ...], replicated: str, cluster: str
) -> None:
    """Fails when a fence on more than one server locks or reads the user on the connected
    one alone: another would still let it connect."""
    events: list[Any] = []
    _deployment(monkeypatch, _FencePG(events), entries=entries)
    ch = _UserCH(events, {"a": dict(_HOSTS), "b": dict(_HOSTS)}, cluster)
    ch.replicated = replicated
    await mover.fence(ch, _COPY, "u")
    assert ch.servers == {"a": _NONE, "b": _NONE}
    assert ("ch", f"ALTER USER `u` ON CLUSTER `{cluster}` HOST NONE") in events


@pytest.mark.asyncio
async def test_the_fence_refuses_when_a_replica_still_lets_the_user_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fence the lock did not reach on every replica goes on, or records the
    lock's time: a statement of the old user could still land there. Fails too when a run
    again goes on past a replica that has no such user since the first run recorded it,
    where the check cannot see a lock."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store, entries=_TWO_SERVERS)
    ch = _UserCH(events, {"a": dict(_HOSTS), "b": dict(_HOSTS)}, "c")
    ch.stuck = {"b"}
    with pytest.raises(mover.Refused, match=r"fence on u does not hold: b still let it connect"):
        await mover.fence(ch, _COPY, "u")
    assert "fenced_at" not in store.row and store.row["fenced_user"] == "u"
    ch.stuck, ch.servers["b"] = set(), None
    with pytest.raises(
        mover.Refused,
        match="^the fence on u does not hold: b still let it connect, or have no such user$",
    ):
        await mover.fence(ch, _COPY, "u")
    assert "fenced_at" not in store.row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("servers", "reason"),
    [
        ({"a": _HOSTS, "b": None}, "has no user u on b"),
        ({"a": _HOSTS, "b": _NONE}, "host list differs between a, b"),
        ({"a": _HOSTS, "a#2": _HOSTS}, r"answer under one host name \(a, a\)"),
    ],
    ids=["missing", "different", "one host name"],
)
async def test_the_fence_refuses_a_user_it_cannot_record_once_for_every_replica(
    monkeypatch: pytest.MonkeyPatch, servers: dict[str, Any], reason: str
) -> None:
    """Fails when a fence records one replica's host lists for a user another replica holds
    apart (the lift would give that one the wrong lists), or misses a replica that answers
    under another's host name."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store, entries=_TWO_SERVERS)
    with pytest.raises(mover.Refused, match=reason):
        await mover.fence(_UserCH(events, dict(servers), "c"), _COPY, "u")
    assert "fenced_user" not in store.row
    assert not [e for e in events if e[1].startswith("ALTER")]


@pytest.mark.asyncio
async def test_the_fence_refuses_a_copy_no_longer_held_and_a_record_of_another_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fence runs on a copy an `--abort` emptied after the command's lock went,
    which would lock the user with no fence left to lift, or locks a user other than the one
    it recorded."""
    events: list[Any] = []
    store = _FencePG(events)
    store.held = "other"
    _deployment(monkeypatch, store)
    ch = _UserCH(events, {"a": dict(_HOSTS)})
    with pytest.raises(mover.Refused, match="no longer holds the pre-copy c1"):
        await mover.fence(ch, _COPY, "u")
    store.held = "c1"
    store.row.update(fenced_user="v", fenced_hosts={c: list(v) for c, v in _HOSTS.items()})
    with pytest.raises(mover.Refused, match="records the fence of v, not of u"):
        await mover.fence(ch, _COPY, "u")
    assert ch.servers == {"a": _HOSTS}


@pytest.mark.asyncio
async def test_the_lock_does_not_run_once_an_abort_dropped_the_copy_after_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the lock runs on a copy an `--abort` dropped after the fence record
    committed: the pass lock is another session, so the abort can lift and drop the copy in
    between, and the user would stay locked with no fence left to lift."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _UserCH(events, {"a": dict(_HOSTS)})
    checks = 0
    held = store.fetchval

    async def dropped_after_the_record(sql: str, *args: Any) -> Any:
        nonlocal checks
        checks += 1
        # The read before the record and the record's own transaction see the copy.
        store.held = "c1" if checks <= 2 else None
        return await held(sql, *args)

    store.fetchval = dropped_after_the_record  # type: ignore[method-assign]
    with pytest.raises(mover.Refused, match="no longer holds the pre-copy c1"):
        await mover.fence(ch, _COPY, "u")
    assert await mover.fence_record(store, "c1") == mover.Fence("u", _HOSTS)
    assert not [e for e in events if str(e[1]).endswith(" HOST NONE")]
    assert ch.servers == {"a": _HOSTS}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        DatabaseError("Code: 159. DB::Exception: Watching task is executing too long."),
        BackendTimeoutError("ClickHouse ddl statement exceeded 300 s"),
    ],
    ids=["clickhouse", "deadline"],
)
async def test_the_fence_refuses_a_lock_a_server_does_not_take(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Fails when a lock a server does not take, or does not answer in time, ends the
    command with the error alone instead of saying to fix it or wait and run it again; or
    when a lock that landed on the servers before its answer timed out (ON CLUSTER's wait,
    the client's deadline) leaves no record of the lists it took: the abort would give
    nothing back, and a run again would record the locked user's `NONE`."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store, entries=_TWO_SERVERS)
    ch = _UserCH(events, {"a": dict(_HOSTS), "b": dict(_HOSTS)}, "c")
    real = ch.execute

    async def lock_lands_then_raises(sql: str, params: Any = None, *, settings: Any = None) -> None:
        ch.refuse, ch.landed = (error, True) if sql.endswith(" HOST NONE") else (None, False)
        await real(sql, params, settings=settings)

    ch.execute = lock_lands_then_raises  # type: ignore[method-assign]
    with pytest.raises(
        mover.Refused,
        match=r"^ClickHouse refused or did not answer `ALTER USER `u` ON CLUSTER `c` HOST NONE` "
        r"\(.+\): fix what the error names, or wait until it answers, then run the command "
        "again$",
    ):
        await mover.fence(ch, _COPY, "u")
    assert ch.servers == {"a": _NONE, "b": _NONE}
    assert events[-1] == ("pg", "ROLLBACK")
    assert await mover.fence_record(store, "c1") == mover.Fence("u", _HOSTS)
    ch.execute = real  # type: ignore[method-assign]
    ch.refuse = None
    assert await mover.fence(ch, _COPY, "u") == mover.Fence("u", _HOSTS)
    await mover.lift(ch, mover.Fence("u", _HOSTS), "c")
    assert ch.servers == {"a": _HOSTS, "b": _HOSTS}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("none", "^u may connect from no host, as the fence leaves it: give it back the host"),
        (
            "misread",
            "^"
            + re.escape(
                "giving u its own host lists again changed them on a, b, so the fence could "
                "not give them back; ClickHouse listed them as HOST IP '192.0.2.0/24', NAME "
                r"'a.example', REGEXP '.*\\.b\\.example', LIKE '%.c.example': set them so "
                "that ClickHouse lists them as they were set"
            )
            + "$",
        ),
        ("refused", "^ClickHouse refused or did not answer `ALTER USER `u` ON CLUSTER `c` HOST IP"),
        ("login", "^the cluster c logs in to its servers as u, the user the fence locks"),
    ],
)
async def test_the_fence_refuses_a_user_it_could_not_give_its_hosts_back(
    monkeypatch: pytest.MonkeyPatch, setup: str, reason: str
) -> None:
    """Fails when the fence records and locks a user whose lists it could not give back: one
    that may connect from no host (a lock already, whose `NONE` would be recorded as its
    lists), one whose lists ClickHouse prints in a form it does not take back (an
    IPv4-mapped network) or lists otherwise once set, or one the cluster's servers log in to
    each other as (the reads that undo the lock would fail)."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store, entries=_TWO_SERVERS)
    ch = _UserCH(events, {"a": dict(_HOSTS), "b": dict(_HOSTS)}, "c")
    if setup == "none":
        ch.servers = {"a": dict(_NONE), "b": dict(_NONE)}
    elif setup == "misread":
        ch.misread = {"host_ip": ("::ffff:/96",)}
    elif setup == "refused":
        ch.refuse = DatabaseError("Code: 1000. DB::Exception: Invalid address: ::ffff:")
    else:
        ch.logins = 1
    with pytest.raises(mover.Refused, match=reason):
        await mover.fence(ch, _COPY, "u")
    assert "fenced_user" not in store.row
    assert not [e for e in events if e[1].endswith(" HOST NONE")]


@pytest.mark.asyncio
async def test_a_fence_reads_host_lists_listed_in_another_order_as_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fence compares two servers' host lists in the order each lists them,
    which ClickHouse does not keep: it would refuse a user whose lists are equal."""
    events: list[Any] = []
    _deployment(monkeypatch, _FencePG(events), entries=_TWO_SERVERS)
    two = ("192.0.2.0/24", "198.51.100.0/24")
    ch = _UserCH(
        events, {"a": {**_HOSTS, "host_ip": two}, "b": {**_HOSTS, "host_ip": two[::-1]}}, "c"
    )
    assert await mover.fence(ch, _COPY, "u") == mover.Fence("u", {**_HOSTS, "host_ip": two})


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _UNANSWERED, ids=["clickhouse", "deadline"])
@pytest.mark.parametrize(
    ("read", "what"),
    [
        ("first", "where u may connect from"),
        ("check", "where u may connect from"),
        ("time", "the time the lock held from"),
    ],
)
async def test_the_fence_refuses_a_read_clickhouse_does_not_answer_and_a_rerun_finishes(
    monkeypatch: pytest.MonkeyPatch, read: str, what: str, error: Exception
) -> None:
    """Fails when the read of the user's hosts before the lock, its check after the lock, or
    the read of ClickHouse's time, unanswered, ends the fence with the error alone instead
    of saying to run it again, or when the run again does not finish the fence with the
    lists the user had before the first lock."""
    events: list[Any] = []
    store = _FencePG(events)
    _deployment(monkeypatch, store)
    ch = _UserCH(events, {"a": dict(_HOSTS)})
    if read == "first":
        ch.unread = [error]
    elif read == "check":
        ch.unread = []
        real = ch.execute

        async def locked_then_unread(sql: str, params: Any = None, *, settings: Any = None) -> None:
            await real(sql, params, settings=settings)
            if sql.endswith(" HOST NONE"):
                ch.unread = [error]

        ch.execute = locked_then_unread  # type: ignore[method-assign]
    else:
        ch.timeless = error
    with pytest.raises(
        mover.Refused,
        match=f"^ClickHouse refused or did not answer {what} "
        + r"\(.+\): fix what the error names, or wait until it answers, then run the "
        "command again$",
    ):
        await mover.fence(ch, _COPY, "u")
    ch.unread, ch.timeless = [], None
    if read == "check":
        ch.execute = real  # type: ignore[method-assign]
    assert await mover.fence(ch, _COPY, "u") == mover.Fence("u", _HOSTS)
    assert ch.servers == {"a": _NONE} and store.row["fenced_at"] is not None


@pytest.mark.asyncio
async def test_a_lift_gives_back_the_host_lists_on_every_replica_and_a_rerun_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a lift gives the user back other host lists than the fence recorded,
    reaches one replica only, ends well while a replica has not taken it or has no such
    user, or cannot run again after that."""
    events: list[Any] = []
    _deployment(monkeypatch, _FencePG(events), entries=_TWO_SERVERS)
    ch = _UserCH(events, {"a": dict(_NONE), "b": None}, "c")
    fenced = mover.Fence("u", _HOSTS)
    with pytest.raises(mover.Refused, match="host list on b is not the one the fence recorded"):
        await mover.lift(ch, fenced, "c")
    ch.servers["b"] = dict(_NONE)
    ch.stuck = {"b"}
    with pytest.raises(mover.Refused, match="host list on b is not the one the fence recorded"):
        await mover.lift(ch, fenced, "c")
    ch.stuck = set()
    await mover.lift(ch, fenced, "c")
    assert ch.servers == {"a": _HOSTS, "b": _HOSTS}


def test_the_host_statement_writes_each_list_and_its_patterns_as_literals() -> None:
    """Fails when a list is left out, a quote or a backslash in a host pattern ends its
    literal, or a user with no host is not given `HOST NONE`."""
    hosts = {**_HOSTS, "host_names_regexp": ("a'b\\c",)}
    assert mover.hosts_statement("u", hosts, "") == (
        "ALTER USER `u` HOST IP '192.0.2.0/24', NAME 'a.example', REGEXP 'a\\'b\\\\c', "
        "LIKE '%.c.example'"
    )
    assert mover.hosts_statement("u", _NONE, "c") == "ALTER USER `u` ON CLUSTER `c` HOST NONE"


def _host_lists(*statements: str) -> dict[str, tuple[str, ...]]:
    """`u`'s host lists on clickhouse-local after `statements`, sorted as the fence reads
    them."""
    [row] = clickhouse_local.run(list(statements), "SELECT * FROM system.users WHERE name = 'u'")
    return {c: tuple(sorted(row[c])) for c in mover.HOST_LISTS}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    "hosts",
    [
        "ANY",
        "LOCAL",
        "IP '198.51.100.7', IP '192.0.2.0/24', IP '::1'",
        "NAME 'a.example', NAME 'b.example'",
        r"REGEXP '.*\\.b\\.example'",
        "LIKE '%.c.example'",
        r"IP '192.0.2.0/24', NAME 'a.example', REGEXP '.*\\.b\\.example', LIKE '%.c.example'",
        "NONE",
    ],
)
def test_the_lock_and_the_lift_on_clickhouse(hosts: str) -> None:
    """Fails when the lock leaves the user a host, or when the statement the lift writes
    from the lists `system.users` showed before the lock does not give the user back exactly
    those lists: `ANY` reads as the IP `::/0`, `LOCAL` and `::1` as the name `localhost`."""
    create = f"CREATE USER u HOST {hosts}"
    before = _host_lists(create)
    assert _host_lists(create, mover.hosts_statement("u", _NONE, "")) == _NONE
    lifted = [create, mover.hosts_statement("u", _NONE, ""), mover.hosts_statement("u", before, "")]
    assert _host_lists(*lifted) == before


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_the_read_of_the_host_lists_tells_a_server_without_the_user_on_clickhouse() -> None:
    """Fails when the read of where a user may connect from answers, for a server without
    the user, the lists of one that may connect from no host: the check after the fence's
    lock would take a server that has no such user for one where the lock holds."""
    ch = clickhouse_local.LocalCH("CREATE USER u HOST IP '192.0.2.0/24'")
    assert list((await mover._host_lists(ch, "", "u")).values()) == [
        {**_NONE, "host_ip": ("192.0.2.0/24",)}
    ]
    assert list((await mover._host_lists(ch, "", "v")).values()) == [None]


# The first ClickHouse release whose `system.users` shows the network `::ffff:0.0.0.0/96` as
# it was set. The releases before it, down to the oldest Loom runs on (`MIN_VERSION`), show
# it as `_MAPPED_NETWORK_SHOWN_BEFORE`, which no release parses.
_MAPPED_NETWORK_SHOWN_AS_SET = (26, 11)
_MAPPED_NETWORK_SHOWN_BEFORE = "::ffff:/96"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_network_clickhouse_shows_in_a_form_it_cannot_parse_fails_the_lift() -> None:
    """Fails when the lift statement written from `::ffff:/96`, what `system.users` shows
    for the network `::ffff:0.0.0.0/96` before ClickHouse 26.11, is taken: the fence gives
    the user its lists again before the lock and refuses a list ClickHouse rejects, so a
    lock is never set that the lift could not undo, and on those releases this is the list
    that needs it. From 26.11 `system.users` shows the network as it was set."""
    create = "CREATE USER u HOST IP '::ffff:0.0.0.0/96'"
    [row] = clickhouse_local.run([], "SELECT version() AS v")
    release = version_key(str(row["v"]))[:2]
    shown = (
        _MAPPED_NETWORK_SHOWN_BEFORE
        if release < _MAPPED_NETWORK_SHOWN_AS_SET
        else "::ffff:0.0.0.0/96"
    )
    assert _host_lists(create) == {**_NONE, "host_ip": (shown,)}
    unparsed = {**_NONE, "host_ip": (_MAPPED_NETWORK_SHOWN_BEFORE,)}
    with pytest.raises(AssertionError, match="Invalid address"):
        clickhouse_local.run([create, mover.hosts_statement("u", unparsed, "")], "SELECT 1")

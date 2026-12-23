"""The `LoomReplicaDown` runbook (`docs/operations/alerts.md#loomreplicadown`) on two
replicas: ch-2 stops, ch-1 takes a token revocation and a memory deletion, which reach the
governance journal, and then a grant revocation; ch-1 is lost with its disk two seconds
later, and its server stops. ch-2 comes back alone, drops the lost replica from both Loom
databases and from the cluster Loom reads through, and reconciles from the time it
stopped. The report makes again or lists to make again every restrictive change the
journal holds. Under the ClickHouse authority it places the grant revocation after the
journal's end when the journal lacks it; under the Postgres authority, whose outbox
outlives ch-1, it drains the revocation and makes it again or lists it. Once what it lists
is made again through a server no client uses, that server refuses the revoked token and
serves no deleted memory. A new replica then joins in place of the lost one under its name.

Under the ClickHouse authority the journal is a bucket on a local S3-compatible store
(`LOOM_TEST_S3_ENDPOINT`); under the Postgres authority it is Postgres (`LOOM_PG_DSN`).
Each case loses ch-1 of `dev/docker-compose.ch-replicas-2.yml`, so it runs only on a stack
of its own, with LOOM_TEST_REPLICA_LOSS=1, as the nightly `two-replica` job runs it."""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from tests.integration import _journal as journal
from tests.integration._eventually import wait_until
from tests.integration._replica_shapes import ReplicaStack, replica_stack
from tests.integration._required_receipts import AGENT, token
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.destructive,
    pytest.mark.recovery,
    pytest.mark.lite_differs("loses a ClickHouse replica of two; Lite is one node"),
    pytest.mark.skipif(
        os.environ.get("LOOM_TEST_REPLICA_LOSS") != "1",
        reason="loses ch-1 of the two-replica stack: set LOOM_TEST_REPLICA_LOSS=1 on a stack "
        "of its own",
    ),
]

COMPOSE = "dev/docker-compose.ch-replicas-2.yml"
PORTS = (28123, 28124)
# The lost replica's name and its shard (dev/clickhouse-replicas/replica.xml).
LOST, SHARD = "ch-1", "01"
_BOOT_S = 900.0
_QUEUE_S = 180.0
# A worker of the lost replica reported its last pass at most this long ago: two terms of
# the workers lease, which the reconcile waits out, at the floor the settings allow.
_LEASE_TTL_S = 24
_SUBJECT = "bob@example.com"
# The cluster Loom reads every replica through (LOOM_CH_CLUSTER), and the configuration
# that holds it to the surviving replica while the lost one is replaced.
_CLUSTER, _CLUSTER_FILE = "default", "zz-without-lost-replica.xml"
_ALONE = f"""<clickhouse>
    <remote_servers>
        <{_CLUSTER} replace="replace">
            <shard>
                <internal_replication>true</internal_replication>
                <replica>
                    <host>ch-2</host>
                    <port>9000</port>
                    <user>loom</user>
                    <password>loomdev</password>
                </replica>
            </shard>
        </{_CLUSTER}>
    </remote_servers>
</clickhouse>
"""
# Loom on the surviving replica, with no worker.
_ON_B = {"LOOM_CH_PORT": str(PORTS[1]), "LOOM_BACKGROUND_WORKERS": "off"}
# What the reconcile may make of a restrictive change it reads: made again, found already
# made, left to the store that holds it, or listed to make again.
_KEPT = ("applied", "held", "skipped", "re-issue")


@dataclass(frozen=True)
class Deployment:
    stack: ReplicaStack
    server: subprocess.Popen[bytes]  # the server on ch-1

    def stop_server(self) -> None:
        """Stop the server on ch-1, as the loss of its replica leaves no Loom serving."""
        self.server.terminate()
        self.server.wait(timeout=60)


@pytest.fixture(params=["clickhouse", "postgres"])
def deployment(request: pytest.FixtureRequest) -> Iterator[Deployment]:
    """A deployment of its own on the stack, its workers on so the drainer fills the
    journal, under the authority the case names."""
    authority = request.param
    env = {
        "LOOM_BACKGROUND_WORKERS": "on",
        "LOOM_SUPERVISOR_LEASE_TTL_S": str(_LEASE_TTL_S),
        "LOOM_JWT_KEYRING_REFRESH_SECONDS": "2",
        "LOOM_GOVERNANCE_JOURNAL_FAILURE_DOMAIN": "another zone",
    }
    if authority == "clickhouse":
        env |= journal.bucket_env("recovery/originals")
    processes: list[subprocess.Popen[bytes]] = []
    stacks = replica_stack(
        COMPOSE,
        PORTS,
        postgres=authority == "postgres",
        database=f"loom_recovery_{authority}",
        env=env,
        processes=processes,
    )
    stack = next(stacks)
    try:
        journal.first_key(stack.env)
        yield Deployment(stack, processes[0])
    finally:
        stacks.close()


def _query(stack: ReplicaStack, i: int, sql: str, **parameters: Any) -> list[tuple[Any, ...]]:
    client = stack.client(i)
    try:
        return [tuple(r) for r in client.query(sql, parameters=parameters).result_rows]
    finally:
        client.close()


def _command(stack: ReplicaStack, i: int, sql: str) -> None:
    client = stack.client(i)
    try:
        client.command(sql)
    finally:
        client.close()


class Outboxed(NamedTuple):
    record_id: str
    committed_at: datetime
    kind: str


def _restrictive_since(stack: ReplicaStack, since: datetime) -> list[Outboxed]:
    """The restrictive outbox rows committed since `since`, read where the server wrote
    them: Postgres under its authority, else ch-1."""
    if "LOOM_PG_DSN" in stack.env:
        rows = journal.pg_rows(
            stack.env,
            "SELECT record_id::text, committed_at, kind FROM loom.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= $1 ORDER BY committed_at",
            since,
        )
    else:
        rows = _query(
            stack,
            0,
            "SELECT toString(record_id), committed_at, kind"
            f" FROM {stack.database}.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= {since:DateTime64(6)}"
            " ORDER BY committed_at",
            since=since.replace(tzinfo=None),
        )
    return [
        Outboxed(str(r), at if at.tzinfo else at.replace(tzinfo=UTC), str(kind))
        for r, at, kind in rows
    ]


def _journalled(stack: ReplicaStack, since: datetime) -> dict[str, Outboxed]:
    """The restrictive outbox rows since `since` by record id, once the journal holds every
    one."""
    rows = {r.record_id: r for r in _restrictive_since(stack, since)}
    journal.wait_held(stack.env, rows)
    return rows


def _post(url: str, bearer: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=url, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"})


def _ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, r.text[:300]
    return dict(r.json())


def _without_lost_replica(stack: ReplicaStack) -> None:
    """Runbook steps 3.2 and 3.3 on ch-2: the lost replica out of every replicated table
    and both Replicated databases, and out of the cluster Loom reads every replica through;
    then no fetch left of a part only it had."""
    databases = [stack.database, f"{stack.database}_telemetry"]
    for db in databases:
        _command(stack, 1, f"SYSTEM DROP REPLICA '{LOST}' FROM DATABASE {db}")
        _command(
            stack,
            1,
            f"SYSTEM DROP DATABASE REPLICA '{LOST}' FROM SHARD '{SHARD}' FROM DATABASE {db}",
        )
    stack.configure(1, _CLUSTER_FILE, _ALONE)
    _wait_cluster(stack, 1)
    wait_until(
        lambda: (
            not _query(
                stack,
                1,
                "SELECT 1 FROM system.replication_queue"
                " WHERE database IN {dbs:Array(String)} AND type = 'GET_PART' LIMIT 1",
                dbs=databases,
            )
        ),
        max_wait=_QUEUE_S,
        interval=2,
        description="no fetch of a part only the lost replica had",
    )


def _wait_cluster(stack: ReplicaStack, hosts: int) -> None:
    wait_until(
        lambda: (
            _query(stack, 1, f"SELECT count() FROM system.clusters WHERE cluster = '{_CLUSTER}'")
            == [(hosts,)]
        ),
        max_wait=60,
        interval=1,
        description=f"the {_CLUSTER} cluster to hold {hosts} hosts",
    )


def _reconcile(stack: ReplicaStack, point: datetime, report: Path) -> dict[str, Any]:
    """Runbook step 3.4: a dry run, then the apply, each with its report."""
    args = ["reconcile", "--restored", "clickhouse", "--point", point.isoformat()]
    for apply in ((), ("--apply",)):
        path = report.with_suffix(".apply.json" if apply else ".dry.json")
        run = journal.cli({**stack.env, **_ON_B}, *args, "--report", str(path), *apply)
        assert run.returncode in (0, 3), journal.output(run)
    return dict(json.loads(path.read_text()))


def _new_replica(stack: ReplicaStack) -> None:
    """Runbook step 3.7: an empty ch-1 takes both databases, as on the first install, under
    the lost replica's name; once ch-2 counts its tables active, it joins the cluster."""
    stack.replace(0)
    stack.create_databases(0)
    wait_until(
        lambda: (
            _query(
                stack,
                1,
                "SELECT active_replicas FROM system.replicas"
                " WHERE database = {db:String} AND table = 'read_receipts'",
                db=stack.database,
            )
            == [(2,)]
        ),
        max_wait=_QUEUE_S,
        interval=2,
        description="the new replica active",
    )
    stack.configure(1, _CLUSTER_FILE, "")
    _wait_cluster(stack, 2)


def _revoke_token(url: str, bearer: str) -> None:
    """`loom logout`'s revocation of an access token."""
    with httpx.Client(base_url=url, timeout=60.0) as c:
        r = c.post("/oauth/revoke", data={"token": bearer, "client_id": "loom-cli"})
    assert r.status_code == 200, r.text[:300]


def test_the_stopped_replica_recovers_alone_after_the_live_one_is_lost(
    deployment: Deployment, tmp_path: Path
) -> None:
    """Fails when a step of the runbook fails on the surviving replica, when its reconcile
    neither makes again nor lists a restrictive change the journal holds, or places one
    it does not hold before the journal's end, or under the Postgres authority leaves out
    one the outbox holds, when the surviving replica serves a revoked token or a deleted
    memory once the reconcile's checklist is done, or when the new replica cannot take the
    lost one's name."""
    stack = deployment.stack
    org, namespace = unique_org("recovery"), "team"
    admin = token(org, namespace, f"sa:admin-{uuid.uuid4().hex[:6]}", role="admin")
    leaver = token(org, namespace, f"sa:leaver-{uuid.uuid4().hex[:6]}", role="writer")
    at = {"org": org, "namespace": namespace, "agent": AGENT}
    memory = {**at, "memory_key": "fact/plan"}
    grant = {**at, "subject": _SUBJECT}
    _ok(_post(stack.url, admin, "memory.set", {**memory, "value": "the plan moves to friday"}))
    _ok(_post(stack.url, admin, "grants.create", {**grant, "role": "writer"}))
    _ok(_post(stack.url, leaver, "memory.get", memory))

    # 1. ch-2 stops; the point is a little before, as the runbook takes it.
    point = datetime.now(UTC) - timedelta(seconds=5)
    stack.stop(1)
    stopped = time.monotonic()

    # 2-3. On ch-1, a token revocation and a memory deletion, then both in the journal.
    _revoke_token(stack.url, leaver)
    _ok(_post(stack.url, admin, "memory.delete", memory))
    made = _journalled(stack, point)
    assert {r.kind for r in made.values()} >= {"revoked_tokens", "memory.delete"}, made

    # 4-5. A grant revocation, then ch-1 lost with its disk two seconds later, and no Loom
    # left serving.
    revoked = datetime.now(UTC)
    _ok(_post(stack.url, admin, "grants.revoke", grant))
    late = [r for r in _restrictive_since(stack, revoked) if r.record_id not in made]
    assert late, "the grant revocation wrote no restrictive record"
    time.sleep(2)
    stack.lose(0)
    deployment.stop_server()

    # 6. The runbook's steps 3.1 to 3.4 on ch-2, once the last worker pass it holds is two
    # lease terms old.
    stack.start(1, active=1)
    _without_lost_replica(stack)
    time.sleep(max(0.0, stopped + 2 * _LEASE_TTL_S - time.monotonic()))
    report = _reconcile(stack, point, tmp_path / "reconcile.json")
    records = {r["record_id"]: r for r in report["restrictive"]}
    last = report["journal"]["last_record_committed_at"]
    for record_id in made:
        assert records[record_id]["status"] in _KEPT, records
    in_postgres = "LOOM_PG_DSN" in stack.env
    for r in late:
        if r.record_id in records:
            assert records[r.record_id]["status"] in _KEPT, records
        else:
            # Under the Postgres authority the outbox outlives ch-1, and the reconcile drains
            # every row the journal lacks.
            assert not in_postgres, (r, records)
            # Not drained before the loss: the report places it after the journal's end.
            assert last is not None and r.committed_at >= datetime.fromisoformat(last), (r, last)

    # 7. Steps 3.5 and 3.6: what the report lists to make again, and the changes after the
    # journal's end, made again through a server no client uses; then the token is refused
    # and the memory is gone.
    again = {
        records[r.record_id]["kind"] if r.record_id in records else r.kind
        for r in (*made.values(), *late)
        if r.record_id not in records or records[r.record_id]["status"] == "re-issue"
    }
    with loom_server("recovered", {**stack.env, **_ON_B}, ready_timeout=_BOOT_S) as url_b:
        for kind in sorted(again):
            if kind == "revoked_tokens":
                _revoke_token(url_b, leaver)
            elif kind == "memory.delete":
                _ok(_post(url_b, admin, "memory.delete", memory))
            else:
                assert kind == "namespace_grants", again
                _ok(_post(url_b, admin, "grants.revoke", grant))
        assert _post(url_b, leaver, "memory.get", memory).status_code == 401
        got = _post(url_b, admin, "memory.get", memory)
        assert got.status_code == 404 or not got.json().get("found"), got.text[:300]

    _new_replica(stack)

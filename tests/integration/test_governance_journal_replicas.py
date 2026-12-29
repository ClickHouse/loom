"""Removals and governance changes on replicated ClickHouse (`replicated_ch`), each case on
a stack of its own (`tests/integration/_replica_shapes.py`):

- with one replica of two stopped, a revocation, a legal hold and a `memory.delete` are
  each acknowledged, in force at the next read, and journalled within 60 seconds
  (`two_replica_shape_pg`, whose Postgres authority holds the outbox and the journal, and
  whose server runs no background worker: `_drainer` drains beside it);
- a removal sent right after a replica was killed, its Keeper session still open, is
  acknowledged within the quorum wait plus 10 seconds: its first quorum insert fails with
  a quorum code and the retry asks the active replica alone (`two_replica_shape`);
- `memory.clear` with a replica stopped answers 200, and once that replica is back it
  holds no live row of the scope (`two_replica_shape`);
- on three replicas all up, a clear is read on every replica at once, its inserts sent as
  quorum inserts and its mutations with `mutations_sync = 2` (`three_replica_shape`).

The removal rule holds with no journal store, as on the ClickHouse authority stacks.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.core.ch import QUORUM_RETRY_CODES, QUORUM_TIMEOUT_MS
from tests.integration import _journal as journal
from tests.integration._eventually import wait_until
from tests.integration._redact import redact
from tests.integration._replica_shapes import ReplicaStack
from tests.integration._required_receipts import token
from tests.integration._resources import unique_org
from tests.integration._spawn import ROOT

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.lite_differs("replicated tables need a replicated cluster; Lite is one node"),
]

AGENT = "itest"
KEYS = ("fact/launch", "fact/venue", "fact/owner")
VALUE = "the launch moved to friday"
DOCUMENT = "kb://matter/plan.md"
# The records the delete, the hold and the revocation write.
_KINDS = {"memory.delete", "legal_holds", "revoked_tokens"}
_REQUEST_S = 60.0
_JOURNALLED_S = 60.0
_PREPARE_S = 300.0  # past the drainer's own wait for the audit key
_DRAINER = (sys.executable, "-m", "tests.integration._journal_drainer")
# The removal's quorum wait, and the time left for its retry and its reply.
_ACKNOWLEDGED_S = QUORUM_TIMEOUT_MS / 1000 + 10
_LIVE = (
    "SELECT count() FROM {db}.memory FINAL WHERE org = {{org:String}}"
    " AND namespace = {{ns:String}} AND tombstoned_at IS NULL"
)
# A request's statements, as the replica that ran them logs them: the transports tag
# each with `<op> <request id>`.
_STATEMENTS = (
    "SELECT type, exception_code, Settings FROM system.query_log"
    " WHERE type != 'QueryStart' AND query_kind = {kind:String}"
    " AND has(tables, {table:String}) AND position(log_comment, {rid:String}) > 0"
    " ORDER BY event_time_microseconds"
)
# Each outbox row committed since the case began, and whether the journal holds it.
_JOURNALLED = (
    "SELECT o.kind, j.seq IS NOT NULL AS journalled FROM loom.governance_outbox o"
    " LEFT JOIN loom.governance_journal j USING (record_id)"
    " WHERE o.committed_at >= $1 AND o.org IN ($2, '')"
)


@dataclass(frozen=True)
class _Scope:
    """A fresh org and namespace on the server at `base`, and its admin's token."""

    base: str
    org: str
    namespace: str
    admin: str

    @classmethod
    def made(cls, base: str, label: str) -> _Scope:
        org, namespace = unique_org(label), f"team-{uuid.uuid4().hex[:6]}"
        return cls(base, org, namespace, token(org, namespace, _person(), role="admin"))

    def op(self, op: str, *, bearer: str = "", rid: str = "", **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {bearer or self.admin}"}
        if rid:
            headers["X-Request-Id"] = rid
        at = {"org": self.org, "namespace": self.namespace}
        return httpx.post(
            f"{self.base}/v1/{op}", json={**at, **body}, headers=headers, timeout=_REQUEST_S
        )

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.op(op, **body)
        assert r.status_code == 200, f"{op}: {r.text[:500]}"
        return dict(r.json())

    def remember(self) -> None:
        for key in KEYS:
            self.ok("memory.set", agent=AGENT, memory_key=key, value=VALUE)


def _person() -> str:
    return f"ops-{uuid.uuid4().hex[:6]}@example.com"


def _rid(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:12]}"


def _live(shape: ReplicaStack, i: int, scope: _Scope) -> int:
    client = shape.client(i)
    try:
        sql = _LIVE.format(db=shape.database)
        params = {"org": scope.org, "ns": scope.namespace}
        return int(client.query(sql, parameters=params).result_rows[0][0])
    finally:
        client.close()


def _synced(shape: ReplicaStack, i: int) -> None:
    """Replica `i` has fetched every part of the memory table the others hold."""
    client = shape.client(i)
    try:
        client.command(f"SYSTEM SYNC REPLICA {shape.database}.memory")
    finally:
        client.close()


def _statements(shape: ReplicaStack, kind: str, table: str, rid: str) -> list[tuple[Any, ...]]:
    """(type, exception code, settings) of each `kind` statement on `table` that request
    `rid` sent, as the server's replica logs them."""
    client = shape.client(0)
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        params = {"kind": kind, "table": f"{shape.database}.{table}", "rid": rid}
        return [tuple(r) for r in client.query(_STATEMENTS, parameters=params).result_rows]
    finally:
        client.close()


def _operator(base: str) -> httpx.Client:
    bearer = mint_token(
        subject="replicas-operator",
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        ttl_seconds=600,
    )
    return httpx.Client(
        base_url=base, timeout=_REQUEST_S, headers={"Authorization": f"Bearer {bearer}"}
    )


def _journal_kinds(dsn: str, since: datetime, org: str) -> dict[str, bool]:
    """Each outbox kind committed since `since` in `org` or on the deployment, and whether
    the journal holds every row of it."""
    import asyncpg

    async def read() -> dict[str, bool]:
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch(_JOURNALLED, since, org)
        finally:
            await conn.close()
        kinds: dict[str, bool] = {}
        for row in rows:
            kinds[row["kind"]] = kinds.get(row["kind"], True) and bool(row["journalled"])
        return kinds

    return asyncio.run(read())


@contextmanager
def _drainer(shape: ReplicaStack, log: Path) -> Iterator[None]:
    """A journal drainer process on `shape` for the block, which starts once the journal
    holds its genesis; its log is printed at the end."""
    env = {
        **os.environ,
        **shape.env,
        "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk/python")]),
    }
    with log.open("w") as out:
        subprocess.run(
            [*_DRAINER, "--prepare"],
            env=env,
            cwd=ROOT,
            stdout=out,
            stderr=out,
            timeout=_PREPARE_S,
            check=True,
        )
        proc = subprocess.Popen(
            [*_DRAINER, "--seconds", "3600"], env=env, cwd=ROOT, stdout=out, stderr=out
        )
    try:
        wait_until(
            lambda: _journal_begun(shape.env), max_wait=60, interval=1, description="the genesis"
        )
        yield
    finally:
        proc.kill()
        proc.wait()
        print(f"=== drainer log (tail) ===\n{redact(log.read_text(errors='replace')[-4000:])}")


def _journal_begun(env: Mapping[str, str]) -> bool:
    return bool(journal.pg_rows(env, "SELECT seq FROM loom.governance_journal LIMIT 1"))


def test_with_a_replica_stopped_removals_are_acknowledged_in_force_and_journalled(
    two_replica_shape_pg: ReplicaStack, tmp_path: Path
) -> None:
    """Fails when a removal or a governance change waits on the stopped replica, is not in
    force at the next read, or leaves a record the drainer does not journal within 60 s."""
    with _drainer(two_replica_shape_pg, tmp_path / "drainer.log"):
        _removals_with_a_replica_stopped(two_replica_shape_pg)


def _removals_with_a_replica_stopped(shape: ReplicaStack) -> None:
    scope = _Scope.made(shape.url, "journal-replicas")
    scope.remember()
    scope.ok(
        "knowledge.add",
        source_uri=DOCUMENT,
        title=DOCUMENT,
        content="Planning notes.\n\nThey name the launch date.",
    )
    victim = f"sa:{scope.org}"
    victim_token = token(scope.org, scope.namespace, victim)
    get = {"agent": AGENT, "memory_key": KEYS[0]}
    assert VALUE in scope.op("memory.get", **get).text
    assert scope.op("memory.get", bearer=victim_token, **get).status_code == 200
    since = datetime.now(UTC) - timedelta(seconds=5)
    shape.stop(1)
    try:
        scope.ok("memory.delete", agent=AGENT, memory_key=KEYS[0])
        placed = scope.ok(
            "knowledge.legal_hold.place",
            reason="A matter under review.",
            targets=[{"kind": "document", "value": DOCUMENT}],
        )
        with _operator(shape.url) as operator:
            revoked = operator.post(
                "/v1/admin/revoke_subject",
                json={"org": scope.org, "subject": victim, "reason": "credential retired"},
            )
        assert revoked.status_code == 200, revoked.text[:500]

        assert VALUE not in scope.op("memory.get", **get).text
        holds = scope.ok("knowledge.legal_hold.list")["holds"]
        assert placed["hold"]["hold_id"] in [h["hold_id"] for h in holds]
        assert scope.op("memory.get", bearer=victim_token, **get).status_code == 401

        def journalled() -> bool:
            kinds = _journal_kinds(shape.env["LOOM_PG_DSN"], since, scope.org)
            return _KINDS <= set(kinds) and all(kinds.values())

        wait_until(
            journalled,
            max_wait=_JOURNALLED_S,
            interval=1,
            description="each record journalled",
        )
    finally:
        shape.start(1)


def test_a_removal_right_after_a_replica_was_killed_retries_with_the_active_replica(
    two_replica_shape: ReplicaStack,
) -> None:
    """Fails when a removal's quorum insert waits on a replica killed with its Keeper
    session open past the quorum wait, or is not sent again with the active replica as its
    quorum: the delete would answer an error, or never."""
    shape = two_replica_shape
    scope = _Scope.made(shape.url, "journal-killed")
    scope.remember()
    _synced(shape, 1)
    rid = _rid("killed")
    shape.kill(1)
    try:
        started = time.monotonic()
        r = scope.op("memory.delete", rid=rid, agent=AGENT, memory_key=KEYS[0])
        took = time.monotonic() - started
    finally:
        shape.start(1)
    assert r.status_code == 200, r.text[:500]
    assert took < _ACKNOWLEDGED_S, took
    inserts = _statements(shape, "Insert", "memory", rid)
    assert inserts, "no insert of the removal was logged"
    failed, retried = inserts[0], inserts[-1]
    assert failed[0] == "ExceptionWhileProcessing" and failed[1] in QUORUM_RETRY_CODES, inserts
    assert retried[0] == "QueryFinish" and retried[2].get("insert_quorum") == "1", inserts
    assert _live(shape, 0, scope) == len(KEYS) - 1


def test_a_clear_with_a_replica_stopped_answers_and_leaves_it_no_live_row(
    two_replica_shape: ReplicaStack,
) -> None:
    """Fails when `memory.clear` waits on, or fails for, a stopped replica, or when that
    replica keeps a cleared row once it is back."""
    shape = two_replica_shape
    scope = _Scope.made(shape.url, "journal-clear")
    scope.remember()
    _synced(shape, 1)
    shape.stop(1)
    try:
        cleared = scope.ok("memory.clear", agent=AGENT, confirm_subject=AGENT)
    finally:
        shape.start(1)
    assert cleared["total"] >= len(KEYS), cleared
    _synced(shape, 1)
    assert _live(shape, 1, scope) == 0


def test_on_three_replicas_a_clear_is_read_on_every_replica_at_once(
    three_replica_shape: ReplicaStack,
) -> None:
    """Fails when a clear answers before every replica applied it, or sends its inserts
    without a quorum or its mutations without waiting for every replica."""
    shape = three_replica_shape
    scope = _Scope.made(shape.url, "journal-three")
    scope.remember()
    rid = _rid("three")
    r = scope.op("memory.clear", rid=rid, agent=AGENT, confirm_subject=AGENT)
    assert r.status_code == 200, r.text[:500]
    assert [_live(shape, i, scope) for i in range(3)] == [0, 0, 0]
    mutations = _statements(shape, "Alter", "memory", rid)
    assert mutations, "no mutation of the clear was logged"
    assert all(m[2].get("mutations_sync") == "2" for m in mutations), mutations
    inserts = _statements(shape, "Insert", "memory", rid)
    assert all(i[2].get("insert_quorum") == "auto" for i in inserts), inserts

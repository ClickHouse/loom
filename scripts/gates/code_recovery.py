"""Exercise a delayed edge replica, a code backup and tenant admission in private stores."""

from __future__ import annotations

import argparse
import asyncio
import math
import tempfile
import time
from pathlib import Path

import httpx

from scripts.gates.code_upgrade import CALLERS, NEIGHBOR, NS, ORG, CodeServer, post, read
from scripts.gates.mixed_version import ROOT, clickhouse, mint, sql

TABLES = ("code_edges", "code_call_sites_unresolved", "code_index_state")
BACKUP = "Disk('backups', 'code-recovery')"


class RecoveryServer(CodeServer):
    def env(self) -> dict[str, str]:
        return super().env() | {
            "LOOM_CODE_INGEST_DEPENDENTS_PENDING_MAX": "1",
            "LOOM_TENANT_MAX_CONCURRENT_REQUESTS": "1",
            "LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS": "1",
        }


def graph(server: CodeServer, token: str, *, pending: bool, lagging: bool = False) -> None:
    answer = server.call(token, "code.callers", CALLERS)
    assert "repair_state_unread" not in answer["causes"], answer
    assert ("repair_pending" in answer["causes"]) == pending, answer
    if pending:
        assert answer["epistemic"] == "lower_bound", answer
    if lagging:
        assert not answer["edges"], answer
    else:
        (edge,) = answer["edges"]
        assert edge["from_symbol"].endswith("::run") and edge["path"] == "src/probe.py", edge


def snapshot(port: int, table: str) -> str:
    # This fixture fits in memory. Compare every field, including nullable tombstones.
    result = sql(port, f"SELECT * FROM loom.{table} FINAL ORDER BY ALL FORMAT JSONEachRow")
    assert result, table
    return result


def replica_lag(server: CodeServer, token: str) -> None:
    """Two table replicas share a Keeper log. Only the reader stops applying it."""
    port = server.ch_port
    for name in ("publisher", "reader"):
        sql(
            port,
            f"""CREATE TABLE loom.{name} AS loom.code_edges
            ENGINE = ReplicatedReplacingMergeTree('/drill/edges', '{name}', version)
            ORDER BY (org, namespace, tier, to_symbol_id, edge_kind, from_symbol_id, path, line)
            SETTINGS deduplicate_merge_projection_mode = 'rebuild',
                     lightweight_mutation_projection_mode = 'rebuild'""",
        )
    before = snapshot(port, "code_edges")
    # Serve the replica as code_edges. The original rows now live under reader.
    sql(port, "EXCHANGE TABLES loom.code_edges AND loom.reader")
    try:
        sql(port, "SYSTEM STOP REPLICATION QUEUES loom.code_edges")
        try:
            sql(port, "INSERT INTO loom.publisher SELECT * FROM loom.reader FINAL")
            sql(port, "SYSTEM SYNC REPLICA loom.code_edges PULL")
            size = sql(
                port,
                "SELECT queue_size FROM system.replicas"
                " WHERE database='loom' AND table='code_edges'",
            )
            assert int(size) > 0 and snapshot(port, "publisher") == before, size
            graph(server, token, pending=True, lagging=True)
        finally:
            sql(port, "SYSTEM START REPLICATION QUEUES loom.code_edges")
        sql(port, "SYSTEM SYNC REPLICA loom.code_edges", settings={"receive_timeout": 30})
        assert snapshot(port, "code_edges") == before
        graph(server, token, pending=True)
    finally:
        sql(port, "EXCHANGE TABLES loom.code_edges AND loom.reader")
    print("Delayed replica caught up with all edge versions and ranges.", flush=True)


def retention(port: int) -> None:
    for table in ("code_paths_parts", "code_scip_parts"):
        sql(port, f"SYSTEM STOP TTL MERGES loom.{table}")
        try:
            sql(
                port,
                f"""INSERT INTO loom.{table} (org, namespace, batch_id, seq, payload, created_at)
                SELECT {{org:String}}, {{ns:String}}, generateUUIDv4(), 1, toString(number),
                       now() - toIntervalDay(if(number = 0, 8, 1)) FROM numbers(2)""",
                params={"org": ORG, "ns": NS},
            )
            rows = f"SELECT payload FROM loom.{table} ORDER BY payload"
            assert sql(port, rows) == "0\n1", table
        finally:
            sql(port, f"SYSTEM START TTL MERGES loom.{table}")
        sql(port, f"ALTER TABLE loom.{table} MATERIALIZE TTL", settings={"mutations_sync": 1})
        assert sql(port, rows) == "1", table
    print("Expired shipment and compiler parts removed, fresh parts retained.", flush=True)


def restore(server: CodeServer, token: str) -> None:
    """Restore only the graph. A later revocation must still hold after restart."""
    port = server.ch_port
    revoked = mint(ORG, NS, "viewer", subject="sa:code-upgrade-reader")
    read(server, revoked)
    before = {table: snapshot(port, table) for table in TABLES}
    tables = ", ".join(f"TABLE loom.{name}" for name in TABLES)
    sql(port, f"BACKUP {tables} TO {BACKUP}")
    server.worker("recover")
    graph(server, token, pending=False)
    assert snapshot(port, "code_index_state") != before["code_index_state"]
    server.worker("revoke")
    server.stop()
    tables = ", ".join(f"TABLE loom.{name} AS loom.saved_{name}" for name in TABLES)
    sql(port, f"RESTORE {tables} FROM {BACKUP}")
    for name in TABLES:
        assert snapshot(port, "saved_" + name) == before[name], name
        sql(port, f"EXCHANGE TABLES loom.{name} AND loom.saved_{name}")
    server.start()
    refused = post(server, revoked, CALLERS)
    assert refused.status_code == 401 and "src/probe.py" not in refused.text, refused.status_code
    graph(server, token, pending=True)
    server.worker("recover")
    graph(server, token, pending=False)
    print("Restored graph and queue drained with the later revocation in force.", flush=True)


async def timed(
    client: httpx.AsyncClient, query: dict[str, str], token: str, *, busy: bool = False
) -> float | None:
    start = time.monotonic()
    result = await client.post(
        "/v1/code.callers", json=query, headers={"Authorization": f"Bearer {token}"}
    )
    elapsed = 1000 * (time.monotonic() - start)
    if busy and result.status_code == 429:
        detail = result.json()["detail"]
        assert detail["code"] == "RATE_LIMITED", detail
        assert "has 1 requests running" in detail["message"], detail
        assert result.headers["retry-after"] == "1" and "src/probe.py" not in result.text
        return None
    result.raise_for_status()
    (edge,) = result.json()["edges"]
    caller = "::run" if busy else "::neighbor"
    assert edge["from_symbol"].endswith(caller) and edge["path"] == "src/probe.py", edge
    assert edge["to_symbol"].endswith("::double") and edge["line"] == 3, edge
    return elapsed


async def pressure(server: CodeServer, samples: int) -> None:
    """Compare the quiet org alone and alongside three readers of a one-slot org."""
    quiet = mint(NEIGHBOR["org"], NEIGHBOR["namespace"], "viewer")
    readers = [mint(ORG, NS, "viewer", subject=f"sa:busy-{i}") for i in range(3)]
    baseline: list[float] = []
    concurrent: list[float] = []
    refused = 0
    async with httpx.AsyncClient(base_url=server.url, timeout=30) as client:
        await timed(client, NEIGHBOR, quiet)
        for _ in range(samples):
            alone = await timed(client, NEIGHBOR, quiet)
            assert alone is not None
            baseline.append(alone)
        for _ in range(samples):
            neighbor, *busy = await asyncio.gather(
                timed(client, NEIGHBOR, quiet),
                *(timed(client, CALLERS, token, busy=True) for token in readers),
            )
            assert neighbor is not None and any(ms is not None for ms in busy)
            concurrent.append(neighbor)
            refused += busy.count(None)
        assert refused > 0, "one-slot tenant never reached its cap"
        assert await timed(client, CALLERS, readers[0], busy=True) is not None
    print(f"Busy org: {refused}/{samples * len(readers)} refused at its in-flight limit.")
    for label, values in (("alone", baseline), ("concurrent", concurrent)):
        values.sort()
        stats = {f"p{p}": round(values[math.ceil(p * samples / 100) - 1], 1) for p in (50, 95, 99)}
        print(f"Quiet org {label}, code.callers client ms, n={samples}: {stats}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--samples", type=int, default=10, help="quiet reads per condition (1 to 30)"
    )
    args = parser.parse_args()
    if not __debug__ or not 1 <= args.samples <= 30:
        parser.error("enable assertions and choose between 1 and 30 samples")
    options = (
        "--cpus=3",
        "--memory=2400m",
        "-v",
        f"{ROOT}/dev/clickhouse-ci/backups.xml:/etc/clickhouse-server/config.d/backups.xml:ro",
    )
    with tempfile.TemporaryDirectory(prefix="loom-code-recovery-") as folder:
        with clickhouse(keep=False, run_options=options) as port:
            server = RecoveryServer("recovery", ROOT, port, Path(folder))
            try:
                server.start()
                retention(port)
                server.worker("burst")
                server.worker("neighbor")
                token = mint(ORG, NS, "viewer")
                graph(server, token, pending=True)
                replica_lag(server, token)
                restore(server, token)
                asyncio.run(pressure(server, args.samples))
            finally:
                server.stop()


if __name__ == "__main__":
    main()

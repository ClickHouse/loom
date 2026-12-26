"""Exercise code reads through the loss and return of a private ClickHouse node."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import httpx

from scripts.gates._code_failover_evidence import check_refresh_deadline, timings, verify
from scripts.gates.code_recovery import snapshot
from scripts.gates.code_upgrade import CALLERS, NS, ORG, CodeServer
from scripts.gates.mixed_version import CH_IMAGE, ROOT, clickhouse, mint, sql, wait_clickhouse

ROLES = ("standby", "primary")


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=90).strip()


@contextmanager
def pair() -> Iterator[tuple[CodeServer, CodeServer]]:
    network = f"loom-failover-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="loom-code-failover-") as folder, ExitStack() as stack:
        # Each server has its own KeeperMap. Only the replicated tables use the standby's Keeper.
        config = Path(folder) / "replication.xml"
        config.write_text(
            "<clickhouse><auxiliary_zookeepers><drill><node>"
            "<host>standby</host><port>9181</port>"
            "</node></drill></auxiliary_zookeepers></clickhouse>"
        )
        docker("network", "create", network)
        stack.callback(docker, "network", "rm", network)
        servers = []
        for role in ROLES:
            name = f"{network}-{role}"
            options = (
                "--cpus=1",
                "--memory=1408m",
                "--network",
                network,
                "--network-alias",
                role,
                "--hostname",
                role,
                "-v",
                f"{config}:/etc/clickhouse-server/config.d/replication.xml:ro",
            )
            port = stack.enter_context(clickhouse(keep=False, run_options=options, name=name))
            server = CodeServer(name, ROOT, port, Path(folder))
            stack.callback(server.stop)
            servers.append(server)
        standby, primary = servers
        assert sql(primary.ch_port, "SELECT serverUUID()") != sql(
            standby.ch_port, "SELECT serverUUID()"
        )
        volumes = {
            docker(
                "inspect",
                "--format",
                '{{range .Mounts}}{{if eq .Destination "/var/lib/clickhouse"}}'
                "{{.Name}}{{end}}{{end}}",
                node.name,
            )
            for node in servers
        }
        assert "" not in volumes and len(volumes) == 2
        yield primary, standby


def replicas(primary: CodeServer, standby: CodeServer) -> None:
    for table, sort in (
        (
            "code_edges",
            "(org, namespace, tier, to_symbol_id, edge_kind, from_symbol_id, path, line)",
        ),
        ("revoked_tokens", "jti"),
    ):
        for role, node in zip(ROLES, (standby, primary), strict=True):
            sql(
                node.ch_port,
                f"""CREATE TABLE loom.local_{table} AS loom.{table}
                ENGINE = ReplicatedReplacingMergeTree('drill:/tables/{table}', '{role}', version)
                ORDER BY {sort}
                SETTINGS deduplicate_merge_projection_mode='rebuild',
                         lightweight_mutation_projection_mode='rebuild'""",
            )
            sql(node.ch_port, f"EXCHANGE TABLES loom.local_{table} AND loom.{table}")


class Reads:
    """Store only the observations needed to verify a cutover."""

    def __init__(self, client: httpx.Client, samples: int) -> None:
        self.client = client
        self.samples = samples
        self.attempts: list[dict[str, Any]] = []
        self.tokens = {
            "viewer": mint(ORG, NS, "viewer"),
            "before": mint(ORG, NS, "viewer", subject="sa:code-upgrade-reader"),
            "during": mint(ORG, NS, "viewer", subject="sa:peer-reader"),
        }
        self.confidence = 1.0
        self.start = time.monotonic()

    def request(self, node: CodeServer, phase: str, identity: str = "viewer") -> dict[str, Any]:
        row: dict[str, Any] = {
            "attempt_id": uuid.uuid4().hex,
            "node": node.name.rsplit("-", 1)[-1],
            "phase": phase,
            "identity": identity,
        }
        self.attempts.append(row)
        start = time.monotonic()
        row["start_ms"] = round(1000 * (start - self.start), 3)
        try:
            response = self.client.post(
                f"{node.url}/v1/code.callers",
                json=CALLERS,
                headers={"Authorization": f"Bearer {self.tokens[identity]}"},
            )
        except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            row.update(status=None, transport=type(exc).__name__)
            if phase != "switch":
                raise
            return row
        finally:
            row["elapsed_ms"] = round(1000 * (time.monotonic() - start), 3)
        row["status"] = response.status_code
        if response.status_code != 200:
            row["disclosed"] = any(
                s in response.text for s in ("src/probe.py", "src.probe::", '"edges"')
            )
            assert not row["disclosed"], row
            return row
        answer = response.json()
        edges, causes = answer["edges"], answer["causes"]
        row.update(
            callers=len(edges),
            epistemic=answer["epistemic"],
            repair_pending="repair_pending" in causes,
            repair_unread="repair_state_unread" in causes,
            seed_matches=answer["seed_symbols"] == ["src.probe::double"],
        )
        assert not row["repair_pending"] and not row["repair_unread"] and row["seed_matches"], row
        if phase == "lag":
            assert not edges and row["epistemic"] == "lower_bound", row
        else:
            (edge,) = edges
            row["caller_matches"] = (
                edge["from_symbol"] == "src.probe::run"
                and edge["path"] == "src/probe.py"
                and edge["to_symbol"] == "src.probe::double"
                and edge["line"] == 3
            )
            assert row["caller_matches"], row
            row["confidence"] = edge["confidence"]
            assert row["confidence"] == self.confidence, row
        return row

    def sample(self, node: CodeServer, phase: str) -> None:
        for _ in range(self.samples):
            row = self.request(node, phase)
            assert row["status"] == 200, row

    def denied(self, node: CodeServer, identity: str, *, refreshing: bool = False) -> None:
        first = len(self.attempts)
        while True:
            row = self.request(node, "revocation", identity)
            check_refresh_deadline(self.attempts[first], row)
            if row["status"] == 401:
                return
            assert refreshing and row["status"] == 200, row
            time.sleep(0.5)


def sync(node: CodeServer, table: str) -> None:
    sql(node.ch_port, f"SYSTEM SYNC REPLICA loom.{table}", settings={"receive_timeout": 30})


def lag(primary: CodeServer, standby: CodeServer, reads: Reads) -> int:
    expected = snapshot(primary.ch_port, "local_code_edges")
    sql(standby.ch_port, "SYSTEM STOP REPLICATION QUEUES loom.code_edges")
    try:
        sql(
            primary.ch_port, "INSERT INTO loom.code_edges SELECT * FROM loom.local_code_edges FINAL"
        )
        assert reads.request(primary, "published")["status"] == 200
        sql(standby.ch_port, "SYSTEM SYNC REPLICA loom.code_edges PULL")
        queued = int(
            sql(
                standby.ch_port,
                "SELECT queue_size FROM system.replicas "
                "WHERE database='loom' AND table='code_edges'",
            )
        )
        assert queued and sql(standby.ch_port, "SELECT count() FROM loom.code_edges FINAL") == "0"
        assert reads.request(standby, "lag")["status"] == 200
    finally:
        sql(standby.ch_port, "SYSTEM START REPLICATION QUEUES loom.code_edges")
    sync(standby, "code_edges")
    for node in (primary, standby):
        assert snapshot(node.ch_port, "code_edges") == expected
        for identity in ("before", "during"):
            assert reads.request(node, "warm", identity)["status"] == 200
    return queued


def stop_node(primary: CodeServer) -> None:
    primary.stop()
    docker("stop", "--time", "10", primary.name)


def cutover(primary: CodeServer, standby: CodeServer, reads: Reads) -> None:
    """The test client switches only on loss of the primary endpoint."""
    reads.sample(primary, "baseline")
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopping = pool.submit(stop_node, primary)
        for _ in range(30):
            row = reads.request(primary, "switch")
            if row["status"] is None:
                break
            assert row["status"] == 200, row
            time.sleep(0.1)
        else:
            raise AssertionError("primary endpoint never went away")
        assert reads.request(standby, "failover")["status"] == 200
        stopping.result()
    assert docker("inspect", "--format", "{{.State.Running}}", primary.name) == "false"
    reads.denied(standby, "before")
    reads.sample(standby, "outage")


def recover(primary: CodeServer, standby: CodeServer, reads: Reads) -> None:
    """A new edge version and a second revocation must reach the returning node."""
    standby.worker("revoke-peer")
    reads.denied(standby, "during", refreshing=True)
    sql(
        standby.ch_port,
        """INSERT INTO loom.code_edges SELECT *
           REPLACE(toFloat32(0.875) AS confidence, version + 1 AS version)
           FROM loom.code_edges FINAL WHERE org={org:String} AND namespace={ns:String}
           AND tier='treesitter' AND edge_kind='calls'""",
        params={"org": ORG, "ns": NS},
    )
    reads.confidence = 0.875
    assert reads.request(standby, "replacement")["status"] == 200
    docker("start", primary.name)
    wait_clickhouse(primary.ch_port)
    for table in ("code_edges", "revoked_tokens"):
        sync(primary, table)
        assert snapshot(primary.ch_port, table) == snapshot(standby.ch_port, table), table
    primary.start()
    for node in (primary, standby):
        reads.denied(node, "before")
        reads.denied(node, "during")
    reads.sample(primary, "rejoined")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, help="reads per phase (1 to 20, default 10)")
    parser.add_argument("--output", type=Path, help="write per-attempt JSON")
    parser.add_argument("--verify", type=Path, help="check a saved report offline")
    parser.add_argument(
        "--placement", type=Path, help="require separate physical hosts in --verify"
    )
    args = parser.parse_args()
    if args.verify:
        if args.output or args.samples is not None:
            parser.error("--verify takes only the report and optional --placement receipt")
        try:
            raw = args.verify.read_bytes()
            receipt = json.loads(args.placement.read_bytes()) if args.placement else None
            if args.placement and not isinstance(receipt, dict):
                raise ValueError("expected a placement record")
            print(verify(raw, receipt))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return
    if args.placement:
        parser.error("--placement requires --verify")
    if args.samples is None:
        args.samples = 10
    if not __debug__ or not 1 <= args.samples <= 20:
        parser.error("enable assertions and choose between 1 and 20 samples")
    with httpx.Client(timeout=30) as client:
        reads = Reads(client, args.samples)
        report: dict[str, Any] = {
            "single_host": True,
            "run_id": uuid.uuid4().hex,
            "clickhouse_image": CH_IMAGE,
            "samples": args.samples,
            "passed": False,
            "attempts": reads.attempts,
        }
        try:
            with pair() as (primary, standby):
                print("Starting two servers on independent stores.", flush=True)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(CodeServer.start, (primary, standby)))
                for server in (primary, standby):
                    server.worker("publish")
                replicas(primary, standby)
                report["replication_queue_at_lag"] = lag(primary, standby, reads)
                print("Delayed edge replica caught up.", flush=True)
                primary.worker("revoke")
                sync(standby, "revoked_tokens")
                for server in (primary, standby):
                    reads.denied(server, "before", refreshing=True)
                cutover(primary, standby, reads)
                print("Standby serving while primary is down.", flush=True)
                recover(primary, standby, reads)
            report["passed"] = True
        finally:
            report["timings"] = timings(reads.attempts)
            if args.output:
                args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report["timings"]))


if __name__ == "__main__":
    main()

"""The deployment the fault gate drives, built from this checkout: Postgres with one
synchronous standby (dev/ci_start_postgres.sh), two ClickHouse replicas of one shard with
three Keeper nodes (dev/docker-compose.ch-replicas-2.yml), a router whose only cell the
deployment is, three Loom servers (A serves with no workers, B and C contend for the workers
lease), a FaultProxy between each process and each store, and a stub embedder.

Every container, network and process carries the run id and is removed by exact name when
the run ends, also after a failure. Servers A and C reach ch-1 and B reaches ch-2, so rows
one lane sends through one replica are read through the other.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import httpx

from scripts.gates.testsupport.fault_gate import schedule
from scripts.gates.testsupport.fault_gate.embedder import StubEmbedder
from server.cli.cell import new_credential
from tests.integration._fault_proxy import FaultProxy

T = TypeVar("T")
ROOT = Path(__file__).resolve().parents[4]
COMPOSE = ROOT / "dev" / "docker-compose.ch-replicas-2.yml"
# The compose file's fixed host ports, ch-1's then ch-2's.
CH_PORTS = (28123, 28124)
CH_USER = PG_USER = "loom"
CH_PASSWORD = PG_PASSWORD = "loomdev"
CELL = "fg"
# A migrating boot of a replicated deployment runs every migration through Keeper.
BOOT_S = 900.0
# An ubuntu-latest runner has 16 GB: the run fails past this, sampled throughout.
PEAK_GB = 12.0
_CREATE_DB = (
    "CREATE DATABASE IF NOT EXISTS {db} ENGINE = Replicated('/loom/databases/{db}',"
    " '{{shard}}', '{{replica}}') SETTINGS collection_name = 'replicas'"
)


class GateError(RuntimeError):
    """Setup or a step could not do what the schedule says: the run fails, apart from the
    oracle's violations."""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def answers(port: int, path: str = "/ping") -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", timeout=2.0).is_success
    except httpx.HTTPError:
        return False


def wait_for(check: Callable[[], bool], timeout: float, what: str, every: float = 1.0) -> float:
    """Seconds until `check` held; GateError past `timeout`."""
    start = time.monotonic()
    while not check():
        if time.monotonic() - start > timeout:
            raise GateError(f"{what}: not within {timeout:.0f} s")
        time.sleep(every)
    return time.monotonic() - start


class Proc:
    """A child in a process group of its own, so a signal reaches the server and its workers
    child together."""

    def __init__(
        self, name: str, argv: list[str], env: dict[str, str], logs: Path, cwd: Path = ROOT
    ) -> None:
        self.name = name
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.log = logs / f"{name}.log"
        self.popen: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        with self.log.open("ab") as out:
            self.popen = subprocess.Popen(
                self.argv,
                env=self.env,
                cwd=self.cwd,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    @property
    def pgid(self) -> int:
        assert self.popen is not None
        return self.popen.pid

    def alive(self) -> bool:
        return self.popen is not None and self.popen.poll() is None

    def signal(self, sig: int) -> None:
        if self.popen is not None:
            try:
                os.killpg(self.pgid, sig)
            except ProcessLookupError:
                pass

    def stop(self, grace: float = 15.0) -> None:
        if self.popen is None:
            return
        self.signal(signal.SIGCONT)
        self.signal(signal.SIGTERM)
        try:
            self.popen.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        self.signal(signal.SIGKILL)  # the group: a workers child left behind too
        try:
            self.popen.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass

    def members(self) -> list[int]:
        """The pids of the group: the server, its web workers and its workers child."""
        pids = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if os.getpgid(int(entry.name)) == self.pgid:
                        pids.append(int(entry.name))
                except ProcessLookupError:
                    continue
        return pids


class ProxyHost:
    """The proxies' own event loop, in a thread, so the workload's loop never slows the
    relay of every store statement."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self.proxies: dict[str, FaultProxy] = {}

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=60)

    def add(self, name: str, host: str, port: int, *, tap: bool = False) -> FaultProxy:
        async def make() -> FaultProxy:
            proxy = FaultProxy(host, port, tap=tap)
            await proxy.start()
            return proxy

        self.proxies[name] = self.run(make())
        return self.proxies[name]

    def set(self, proxy: FaultProxy, mode: str, **attrs: Any) -> None:
        """Set a proxy's mode and its parameters in its own loop; `held` cleared."""

        async def apply() -> None:
            for key, value in attrs.items():
                setattr(proxy, key, value)
            if mode != "pass":
                proxy.held.clear()
            proxy.mode = mode

        self.run(apply())

    def switch(self, proxy: FaultProxy, host: str, port: int) -> None:
        self.run(proxy.switch(host, port))

    def close(self) -> None:
        for proxy in self.proxies.values():
            try:
                self.run(proxy.stop())
            except Exception:  # noqa: BLE001 — teardown goes on past a dead proxy
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)


@dataclass
class Server:
    """A Loom server: its port, web workers, workers mode and its two proxies."""

    name: str
    web_workers: int
    workers: str
    ch_replica: int
    port: int = field(default_factory=free_port)
    probe_port: int = field(default_factory=free_port)
    proc: Proc | None = None
    pg: FaultProxy | None = None
    ch: FaultProxy | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Deployment:
    def __init__(self, run_id: str, out: Path) -> None:
        self.run_id = run_id
        self.out = out
        self.logs = out / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.pg_name = f"loom-fault-{run_id}-pg"
        self.pg_net = f"{self.pg_name}-net"
        self.sql_net = f"loom-fault-{run_id}-sql"
        self.ch_project = f"loom-fault-{run_id}-ch"
        self.pg_port = free_port()
        # The current primary and synchronous standby containers.
        self.primary = self.pg_name
        self.standby = f"{self.pg_name}-standby"
        self.containers: list[str] = [self.primary, self.standby]
        self._standbys = 0
        self.pg_ip = ""
        self.proxies = ProxyHost()
        self.embedder = StubEmbedder()
        self.servers = {
            "A": Server("A", 2, "off", 1),
            "B": Server("B", 1, "auto", 2),
            "C": Server("C", 1, "auto", 1),
        }
        self.router_port = free_port()
        self.router_host = f"127.0.0.1:{self.router_port}"
        self.router: Proc | None = None
        self.router_pg: FaultProxy | None = None
        self.extras: list[Proc] = []
        self.plan_env: dict[str, str] = {}
        self.issuer_env: dict[str, str] = {}
        self.extractor_env: dict[str, str] = {}
        self.cell_token = self.cell_sha = ""
        self.operator_token = ""
        self.operator_sha = ""
        self.facts: dict[str, Any] = {}
        self.peak_gb = 0.0
        self._sampling = True
        threading.Thread(target=self._sample_memory, daemon=True).start()

    # -- environment ----------------------------------------------------------------------

    def base_env(self) -> dict[str, str]:
        env = {**os.environ, **schedule.GATE_ENV, **self.plan_env, **self.issuer_env}
        env.update(self.extractor_env)
        env.update(
            {
                "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk" / "python")]),
                "LOOM_EMBEDDING_BASE_URL": self.embedder.base_url,
                "LOOM_CH_USER": CH_USER,
                "LOOM_CH_PASSWORD": CH_PASSWORD,
                "LOOM_CH_DATABASE": "loom",
                "LOOM_CH_TELEMETRY_DATABASE": "loom_telemetry",
                "LOOM_CH_SECURE": "false",
                "LOOM_CELL": CELL,
                "LOOM_CELL_ROUTER_URL": f"http://127.0.0.1:{self.router_port}",
                "LOOM_ROUTER_PLACEMENTS_PER_MINUTE": schedule.GATE_ENV[
                    "LOOM_ROUTER_PLACEMENTS_PER_MINUTE"
                ],
            }
        )
        return env

    def pg_dsn(self, port: int | None = None, db: str = "loom") -> str:
        """Through a proxy's port, else straight to the current primary."""
        where = f"127.0.0.1:{port}" if port else f"{self.pg_ip}:5432"
        return f"postgres://{PG_USER}:{PG_PASSWORD}@{where}/{db}"

    def cli_env(self, **extra: str) -> dict[str, str]:
        """A command run as the cell's CLI: straight to the stores, LOOM_CELL set and no
        router credential."""
        return {
            **self.base_env(),
            "LOOM_PG_DSN": self.pg_dsn(),
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(CH_PORTS[0]),
            "LOOM_CELL_ROUTER_TOKEN": "",
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:cli",
            **extra,
        }

    def server_env(self, s: Server) -> dict[str, str]:
        assert s.pg is not None and s.ch is not None
        return {
            **self.base_env(),
            "LOOM_PG_DSN": self.pg_dsn(s.pg.port),
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(s.ch.port),
            "LOOM_CELL_ROUTER_TOKEN": self.cell_token,
            "LOOM_BACKGROUND_WORKERS": s.workers,
            "LOOM_WEB_WORKERS": str(s.web_workers),
            "LOOM_CELL_PROBE_PORT": str(s.probe_port),
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:{s.name}",
            "PORT": str(s.port),
        }

    # -- commands ---------------------------------------------------------------------------

    def run(
        self, argv: list[str], *, env: dict[str, str] | None = None, timeout: float = 300
    ) -> subprocess.CompletedProcess[str]:
        """A command to its end; GateError naming it on a failure (its output in the log)."""
        name = re.sub(r"[^a-z0-9]+", "-", " ".join(argv[:4]).lower()).strip("-")[:60]
        result = subprocess.run(
            argv,
            env=env or {**os.environ},
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        with (self.logs / "commands.log").open("a") as log:
            log.write(f"$ {' '.join(argv[:6])} -> {result.returncode}\n{result.stdout[-4000:]}")
            log.write(result.stderr[-4000:] + "\n")
        if result.returncode:
            raise GateError(f"{name} exited {result.returncode}: {result.stderr[-600:]}")
        return result

    def loom(self, *args: str, env: dict[str, str] | None = None, timeout: float = 300) -> str:
        return self.run(
            [sys.executable, "-m", "server.cli", *args], env=env or self.cli_env(), timeout=timeout
        ).stdout

    def child(self, command: str, payload: dict[str, Any], timeout: float = 1800) -> Any:
        """The gate's own work run inside the cell's configuration (child.py); its JSON."""
        src, dst = self.out / f"{command}.in.json", self.out / f"{command}.out.json"
        src.write_text(json.dumps(payload))
        self.run(
            [sys.executable, "-m", "scripts.gates.testsupport.fault_gate.child", command]
            + [str(src), str(dst)],
            env=self.cli_env(),
            timeout=timeout,
        )
        return json.loads(dst.read_text())

    # -- Postgres ---------------------------------------------------------------------------

    def _ip(self, container: str, network: str) -> str:
        fmt = f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}'
        return self.run(["docker", "inspect", "-f", fmt, container]).stdout.strip()

    def psql(self, container: str, sql: str, db: str = "loom") -> str:
        argv = ["docker", "exec", container, "psql", "-U", PG_USER, "-d", db, "-Atc", sql]
        return self.run(argv, timeout=120).stdout.strip()

    def start_postgres(self) -> None:
        env = {
            **os.environ,
            "LOOM_PG_CONTAINER": self.pg_name,
            "LOOM_PG_HOST_PORT": str(self.pg_port),
        }
        self.run(["bash", "dev/ci_start_postgres.sh"], env=env, timeout=300)
        self.psql(self.primary, "CREATE DATABASE loom_router")
        self.pg_ip = self._ip(self.primary, self.pg_net)

    def kill_primary(self) -> None:
        self.run(["docker", "kill", self.primary])

    def promote(self) -> None:
        self.run(
            ["docker", "exec", "-u", "postgres", self.standby, "bash", "-c"]
            + ['pg_ctl promote -w -D "${PGDATA:-/var/lib/postgresql/data}"'],
            timeout=120,
        )
        self.primary, self.standby = self.standby, ""
        wait_for(
            lambda: self.psql(self.primary, "SELECT pg_is_in_recovery()") == "f", 60, "promotion"
        )

    def switch_pg(self) -> None:
        """Every Postgres proxy relays to the promoted node, and ClickHouse reaches it for
        the SQL surface under the alias `primary`."""
        self.pg_ip = self._ip(self.primary, self.pg_net)
        for name, proxy in self.proxies.proxies.items():
            if name.endswith(":pg"):
                self.proxies.switch(proxy, self.pg_ip, 5432)
        for c in list(self.containers):
            if c != self.primary:
                subprocess.run(
                    ["docker", "network", "disconnect", "-f", self.sql_net, c], capture_output=True
                )
        self.run(["docker", "network", "connect", "--alias", "primary", self.sql_net, self.primary])

    def rebuild_standby(self) -> float:
        """A new synchronous standby cloned from the primary with a fast checkpoint, as the
        script builds the first; seconds until it reports sync_state = 'sync'."""
        self._standbys += 1
        self.standby = f"{self.pg_name}-standby-{self._standbys}"
        self.containers.append(self.standby)
        start = time.monotonic()
        clone = (
            'set -e; export PGDATA="${PGDATA:-/var/lib/postgresql/data}"; rm -rf "$PGDATA"/*;'
            f" until pg_basebackup --checkpoint=fast -h {self.pg_ip} -U replicator"
            ' -D "$PGDATA" -R -X stream; do sleep 1; done;'
            f" echo \"primary_conninfo = 'host={self.pg_ip} user=replicator password=replicator"
            ' application_name=loom_standby\'" >> "$PGDATA/postgresql.auto.conf";'
            ' chmod 700 "$PGDATA"; exec postgres -D "$PGDATA"'
        )
        image = os.environ.get("LOOM_PG_IMAGE", "postgres:16")
        self.run(
            ["docker", "run", "-d", "--name", self.standby, "--network", self.pg_net]
            + ["--user", "postgres", "-e", "PGPASSWORD=replicator", "--entrypoint", "bash"]
            + [image, "-c", clone]
        )
        sync = "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'loom_standby'"
        wait_for(lambda: self.psql(self.primary, sync) == "sync", 600, "the new standby", 0.5)
        return time.monotonic() - start

    def replay_point(self) -> str:
        return self.psql(self.primary, "SELECT pg_last_xact_replay_timestamp()")

    # -- ClickHouse -------------------------------------------------------------------------

    def compose(self, *args: str, timeout: float = 300) -> None:
        self.run(
            ["docker", "compose", "-p", self.ch_project, "-f", str(COMPOSE), *args],
            timeout=timeout,
        )

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host="127.0.0.1",
            port=CH_PORTS[replica - 1],
            username=CH_USER,
            password=CH_PASSWORD,
            database="default",
        )
        try:
            return [tuple(r) for r in client.query(sql, parameters=params).result_rows]
        finally:
            client.close()

    def ch_command(self, replica: int, sql: str) -> None:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host="127.0.0.1", port=CH_PORTS[replica - 1], username=CH_USER, password=CH_PASSWORD
        )
        try:
            client.command(sql)
        finally:
            client.close()

    def start_clickhouse(self) -> None:
        for port in CH_PORTS:
            if answers(port):
                raise GateError(f"port {port} already answers: another replica stack runs")
        self.compose("up", "-d", "--wait", timeout=600)
        for replica in (1, 2):
            for db in ("loom", "loom_telemetry"):
                self.ch_command(replica, _CREATE_DB.format(db=db))
        self.run(["docker", "network", "create", self.sql_net])
        self.run(["docker", "network", "connect", "--alias", "primary", self.sql_net, self.primary])
        for replica in (1, 2):
            self.run(["docker", "network", "connect", self.sql_net, self.ch_container(replica)])

    def ch_container(self, replica: int) -> str:
        return self.run(
            [
                "docker",
                "compose",
                "-p",
                self.ch_project,
                "-f",
                str(COMPOSE),
                "ps",
                "-q",
                f"ch-{replica}",
            ]
        ).stdout.strip()

    def kill_replica(self, replica: int) -> None:
        self.compose("kill", f"ch-{replica}")

    def start_replica(self, replica: int) -> None:
        self.compose("start", f"ch-{replica}")

    # -- processes --------------------------------------------------------------------------

    def start_server(self, name: str, *, workers: str | None = None, cell: bool = True) -> None:
        s = self.servers[name]
        if workers is not None:
            s.workers = workers
        env = self.server_env(s)
        if not cell:
            env["LOOM_CELL"] = ""
        s.proc = Proc(f"server-{name}", ["sh", "scripts/serve.sh"], env, self.logs)
        s.proc.start()
        wait_for(lambda: self._healthy(s), BOOT_S, f"server {name}", 0.5)

    def _healthy(self, s: Server) -> bool:
        if s.proc is not None and not s.proc.alive():
            raise GateError(f"server {s.name} exited; see logs/{s.proc.log.name}")
        return answers(s.port, "/v1/health")

    def stop_server(self, name: str) -> None:
        s = self.servers[name]
        if s.proc is not None:
            s.proc.stop()
            s.proc = None

    def restart_server(self, name: str, *, workers: str | None = None) -> None:
        self.stop_server(name)
        self.start_server(name, workers=workers)

    def kill_server(self, name: str) -> None:
        s = self.servers[name]
        if s.proc is not None:
            s.proc.signal(signal.SIGKILL)
            assert s.proc.popen is not None
            s.proc.popen.wait(timeout=30)

    def holder(self) -> str:
        """The server holding the workers lease now ("" for none)."""
        row = self.psql(
            self.primary,
            "SELECT holder FROM loom.leases WHERE name = 'workers_supervisor' "
            "AND renewed_at + make_interval(secs => ttl_s) > now()",
        )
        if not row:
            return ""
        pid = int(row.split(":")[1])
        for s in self.servers.values():
            if s.proc is not None and s.proc.alive() and pid in s.proc.members():
                return s.name
        return ""

    def lease_token(self) -> int:
        row = self.psql(
            self.primary, "SELECT token FROM loom.leases WHERE name = 'workers_supervisor'"
        )
        return int(row or 0)

    # -- setup ------------------------------------------------------------------------------

    def setup(self) -> dict[str, float]:
        times: dict[str, float] = {}
        start = time.monotonic()
        self.start_postgres()
        self.start_clickhouse()
        times["stores"] = time.monotonic() - start
        self.embedder.start()
        self._start_extractor()
        self.issuer_env = self._end_user_issuer()
        for s in self.servers.values():
            s.pg = self.proxies.add(f"{s.name}:pg", self.pg_ip, 5432, tap=True)
            s.ch = self.proxies.add(f"{s.name}:ch", "127.0.0.1", CH_PORTS[s.ch_replica - 1])
        self.router_pg = self.proxies.add("router:pg", self.pg_ip, 5432)
        self.facts = self.child("facts", {})
        self.plan_env = {f"LOOM_{k.upper()}": _env(v) for k, v in self.facts["settings"].items()}
        if self.facts["d_s"] > schedule.MAX_DEADLINE_S:
            raise GateError(f"the org stop wait's D is {self.facts['d_s']:.0f} s past 900 s")
        boot = time.monotonic()
        bootstrap = self.cli_env(LOOM_CELL="")
        self.loom("migrate", env=bootstrap, timeout=BOOT_S)
        argv = [sys.executable, "-m", "tests.integration._prepared_authority"]
        self.run(argv, env=bootstrap, timeout=BOOT_S)
        times["migrate"] = time.monotonic() - boot
        self._start_router()
        self._prepare_and_attach()
        times["setup"] = time.monotonic() - start
        return times

    def _start_extractor(self) -> None:
        token, port = secrets.token_hex(24), free_port()
        env = {**os.environ, "LOOM_EXTRACTOR_TOKEN": token, "LOOM_EXTRACTOR_PORT": str(port)}
        argv = [sys.executable, "-m", "loom_extractor"]
        proc = Proc("extractor", argv, env, self.logs, cwd=ROOT / "extractor")
        proc.start()
        self.extras.append(proc)
        wait_for(lambda: answers(port, "/healthz"), 60, "the reference extractor")
        self.extractor_env = {
            "LOOM_DOCUMENT_EXTRACTOR_URL": f"http://127.0.0.1:{port}",
            "LOOM_DOCUMENT_EXTRACTOR_TOKEN": token,
        }

    def _end_user_issuer(self) -> dict[str, str]:
        out = self.run([sys.executable, "-m", "tests.end_user_issuer", str(self.out)]).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def _start_router(self) -> None:
        assert self.router_pg is not None
        self.cell_token, self.cell_sha = new_credential("lcr_")
        self.operator_token, self.operator_sha = new_credential("lco_")
        a = self.servers["A"]
        env = {
            **self.base_env(),
            "LOOM_CELL": "",
            "LOOM_PG_DSN": "",
            "LOOM_CELL_ROUTER_TOKEN": "",
            "LOOM_ROUTER_PG_DSN": self.pg_dsn(self.router_pg.port, "loom_router"),
            "LOOM_ROUTER_OPERATOR_SHA256": self.operator_sha,
            "LOOM_ROUTER_SHARED_HOST": self.router_host,
            "LOOM_ROUTER_UPSTREAM_URL": a.url,
            "LOOM_ROUTER_UPSTREAM_PROBE_URL": f"http://127.0.0.1:{a.probe_port}",
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:router",
        }
        self.loom(
            "router", "migrate", env={**env, "LOOM_ROUTER_PG_DSN": self.pg_dsn(db="loom_router")}
        )
        argv = [sys.executable, "-m", "uvicorn", "server.router.app:build_app", "--factory"]
        argv += ["--host", "127.0.0.1", "--port", str(self.router_port), "--log-level", "warning"]
        self.router = Proc("router", argv, env, self.logs)
        self.router.start()
        wait_for(lambda: answers(self.router_port, "/livez"), 120, "the router")

    def operator_env(self) -> dict[str, str]:
        return self.cli_env(LOOM_ROUTER_OPERATOR_TOKEN=self.operator_token)

    def _prepare_and_attach(self) -> None:
        """The deployment becomes the router's first and only cell: prepare while it serves
        with LOOM_CELL unset, then every server with LOOM_CELL set, then attach once
        processes that ran unset have aged out."""
        self.start_server("A", cell=False)
        self.loom(
            "cell",
            "prepare",
            "--cell",
            CELL,
            "--host",
            self.router_host,
            "--credential-sha256",
            self.cell_sha,
            "--wait",
            "120",
            env=self.operator_env(),
        )
        self.stop_server("A")
        for name in self.servers:
            self.start_server(name)
        time.sleep(float(self.facts["window_s"]))
        self.loom(
            "cell",
            "attach",
            "--cell",
            CELL,
            "--ch-allow-user",
            CH_USER,
            env=self.operator_env(),
            timeout=900,
        )

    def start_mirror_sender(self) -> Proc:
        """The security mirrors' sender a deployment's worker process holds, for the run in
        which no server runs workers (ci.yml tenant-isolation, Postgres legs)."""
        a = self.servers["A"]
        env = self.server_env(a)
        proc = Proc("mirror-sender", [sys.executable, "dev/ci_mirror_sender.py"], env, self.logs)
        proc.start()
        self.extras.append(proc)
        return proc

    # -- memory -----------------------------------------------------------------------------

    def _sample_memory(self) -> None:
        while self._sampling:
            self.peak_gb = max(self.peak_gb, _used_gb())
            time.sleep(5)

    # -- teardown ---------------------------------------------------------------------------

    def teardown(self) -> None:
        """Everything the run started, by exact name; each step goes on past a failure."""
        self._sampling = False
        for s in self.servers.values():
            _quietly(functools.partial(self.stop_server, s.name))
        for proc in (self.router, *self.extras):
            if proc is not None:
                _quietly(proc.stop)
        _quietly(self.embedder.stop)
        _quietly(self.proxies.close)
        _quietly(
            lambda: subprocess.run(
                ["docker", "compose", "-p", self.ch_project, "-f", str(COMPOSE), "down", "-v"],
                capture_output=True,
                timeout=300,
            )
        )
        for c in self.containers:
            subprocess.run(["docker", "rm", "-f", "-v", c], capture_output=True)
        for net in (self.sql_net, self.pg_net):
            subprocess.run(["docker", "network", "rm", net], capture_output=True)


def _quietly(action: Callable[[], Any]) -> None:
    try:
        action()
    except Exception as e:  # noqa: BLE001 — teardown removes everything else past one failure
        print(f"teardown: {type(e).__name__}: {e}", file=sys.stderr)


def _used_gb() -> float:
    info = dict(
        (line.split(":")[0], int(line.split()[1]))
        for line in Path("/proc/meminfo").read_text().splitlines()
    )
    return (info["MemTotal"] - info["MemAvailable"]) / 1048576


def _env(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)

"""Two and three ClickHouse replicas of one shard with three Keeper nodes
(`dev/docker-compose.ch-replicas-2.yml` and `dev/docker-compose.ch-replicas-3.yml`), for
the cases marked `replicated_ch`: what a quorum insert waits for on each layout. A fixture
skips its test while its stack does not answer; it never starts one:

    docker compose -f dev/docker-compose.ch-replicas-2.yml up -d --wait
    LOOM_BASE_URL=... pytest tests/integration -m replicated_ch
    docker compose -f dev/docker-compose.ch-replicas-2.yml down -v

Once a session, a fixture creates its two Loom databases as Replicated on every replica, as
a replicated deployment does before its first migration, and starts a Loom server on the
first replica, whose boot migrates them. `two_replica_shape` and `three_replica_shape` run
it under the ClickHouse authority in `loom`; `two_replica_shape_pg` under the Postgres
authority, in databases of its own that it makes new each session, and a Postgres database
it creates on LOOM_PG_DSN's server and drops afterwards. Each yields the stack: the
server's URL, a client of each replica, the stop, kill and start of one, another server on
the first replica, and `loom doctor` run as the server is configured.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._pg_database import create_database, drop_database
from tests.integration._redact import redact
from tests.integration._resources import ch_client_from_env
from tests.integration._spawn import loom_server

ROOT = Path(__file__).resolve().parents[2]
# The stacks' dev login (the compose files').
_USER, _PASSWORD = "loom", "loomdev"
# `replicas` is the stacks' login of the cluster the database makes under its own name
# (dev/clickhouse-replicas/replica.xml).
CREATE_DATABASE = (
    "CREATE DATABASE IF NOT EXISTS {db} ENGINE = Replicated('/loom/databases/{db}',"
    " '{{shard}}', '{{replica}}') SETTINGS collection_name = 'replicas'"
)
_DROP = "DROP DATABASE IF EXISTS {db} SYNC"
# A migrating boot of a replicated deployment runs every migration through Keeper.
BOOT_S = 900.0
_COMPOSE_S = 120
# Every doctor line is bounded; together they take well under this.
_DOCTOR_S = 300


@dataclass(frozen=True)
class ReplicaStack:
    """A replica stack and the Loom server on its first replica (`url`)."""

    compose: Path
    # Each replica's HTTP port, `ch-1` (the server's) first.
    ports: tuple[int, ...]
    # The server's database; its telemetry database adds `_telemetry`.
    database: str = "loom"
    url: str = ""
    # The server's environment over this process's.
    env: Mapping[str, str] = field(default_factory=dict)

    def client(self, i: int) -> Any:
        """A client of replica `i`, 0 being the server's."""
        return ch_client_from_env(
            host="127.0.0.1",
            port=self.ports[i],
            username=_USER,
            password=_PASSWORD,
            database="default",
            secure=False,
        )

    def query(self, i: int, sql: str, **parameters: Any) -> list[tuple[Any, ...]]:
        """The rows of `sql` on replica `i`, its `parameters` bound."""
        client = self.client(i)
        try:
            return [tuple(r) for r in client.query(sql, parameters=parameters).result_rows]
        finally:
            client.close()

    def command(self, i: int, sql: str, **parameters: Any) -> None:
        """`sql` run on replica `i`, its `parameters` bound."""
        client = self.client(i)
        try:
            client.command(sql, parameters=parameters)
        finally:
            client.close()

    def server(self, name: str) -> AbstractContextManager[str]:
        """Another Loom server on the first replica, configured as the fixture's; its URL."""
        return loom_server(name, self.env, ready_timeout=BOOT_S)

    def doctor(self) -> dict[str, tuple[str, str]]:
        """`loom doctor --json` run against the stack, configured as the server is: each
        line's grade and detail, by name."""
        run = subprocess.run(
            [sys.executable, "-m", "server.cli", "doctor", "--json"],
            cwd=ROOT,
            env={**os.environ, **self.env},
            capture_output=True,
            text=True,
            timeout=_DOCTOR_S,
        )
        assert run.stdout.startswith("{"), redact(run.stderr[-2000:])
        checks = json.loads(run.stdout)["checks"]
        return {c["name"]: (c["grade"], c["detail"]) for c in checks}

    def create_databases(self, i: int) -> None:
        """Loom's two databases as Replicated on replica `i`, as a replicated deployment
        creates them before its first migration."""
        self.on_databases(i, CREATE_DATABASE)

    def on_databases(self, i: int, statement: str) -> None:
        """`statement` run on replica `i` for each of Loom's two databases (`{db}`)."""
        client = self.client(i)
        try:
            for db in (self.database, f"{self.database}_telemetry"):
                client.command(statement.format(db=db))
        finally:
            client.close()

    def answers(self, i: int) -> bool:
        try:
            return httpx.get(f"http://127.0.0.1:{self.ports[i]}/ping", timeout=2.0).is_success
        except httpx.HTTPError:
            return False

    def stop(self, i: int) -> None:
        """Stop replica `i`, and wait until another counts it inactive: until its Keeper
        session ends, a quorum insert still waits for it."""
        self._compose("stop", f"ch-{i + 1}")
        other = 1 if i == 0 else 0
        wait_until(
            lambda: self._active(other) == len(self.ports) - 1,
            max_wait=60,
            interval=1,
            description=f"ch-{i + 1} inactive",
        )

    def kill(self, i: int) -> None:
        """Kill replica `i` with no clean shutdown: its Keeper session stays open until it
        times out, and a quorum insert counts it active until then."""
        self._compose("kill", "-s", "KILL", f"ch-{i + 1}")

    def start(self, i: int, *, active: int = 0) -> None:
        """Start replica `i`, and wait until `active` replicas of the receipt table are
        active, every one by default."""
        self._compose("start", f"ch-{i + 1}")
        wait_until(lambda: self.answers(i), max_wait=60, interval=1, description=f"ch-{i + 1}")
        want = active or len(self.ports)
        wait_until(
            lambda: self._active(i) == want,
            max_wait=60,
            interval=1,
            description=f"{want} replicas active",
        )

    def configure(self, i: int, name: str, xml: str) -> None:
        """Replica `i`'s server configuration with `xml` as `config.d/<name>`, which the
        server reloads; an empty `xml` removes the file."""
        path = f"/etc/clickhouse-server/config.d/{name}"
        if not xml:
            self._compose("exec", "-T", f"ch-{i + 1}", "rm", "-f", path)
            return
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / name
            source.write_text(xml)
            source.chmod(0o644)  # the server's user reads it
            self._compose("cp", str(source), f"ch-{i + 1}:{path}")

    def lose(self, i: int) -> None:
        """Kill replica `i` and delete its volume, as the loss of its host does."""
        self._compose("kill", f"ch-{i + 1}")
        self._compose("rm", "--force", "--volumes", f"ch-{i + 1}")

    def replace(self, i: int) -> None:
        """Start an empty replica `i` in place of a lost one, and wait until it answers."""
        self._compose("up", "--detach", "--no-deps", f"ch-{i + 1}")
        wait_until(lambda: self.answers(i), max_wait=60, interval=1, description=f"ch-{i + 1}")

    def _active(self, i: int) -> int:
        """The receipt table's active replicas, as replica `i` reads Keeper."""
        client = self.client(i)
        try:
            [(active,)] = client.query(
                "SELECT active_replicas FROM system.replicas"
                " WHERE database = {db:String} AND table = 'read_receipts'",
                parameters={"db": self.database},
            ).result_rows
        finally:
            client.close()
        return int(active)

    def _compose(self, *args: str) -> None:
        subprocess.run(
            ["docker", "compose", "-f", str(self.compose), *args],
            check=True,
            capture_output=True,
            timeout=_COMPOSE_S,
        )


def replica_stack(
    compose: str,
    ports: tuple[int, ...],
    *,
    postgres: bool = False,
    database: str = "",
    env: Mapping[str, str] | None = None,
    processes: list[subprocess.Popen[bytes]] | None = None,
) -> Generator[ReplicaStack]:
    """The stack of `compose`, its server under the Postgres authority with `postgres`,
    else under ClickHouse's, with `env` over its environment. A deployment records its
    authority in its ClickHouse database, so the Postgres one has databases of its own,
    new with each Postgres database: boot refuses a ClickHouse that records a Postgres
    authority this Postgres lacks. `database` names a deployment's own otherwise.
    `processes` receives the server's process."""
    database = database or ("loom_pg" if postgres else "loom")
    stack = ReplicaStack(ROOT / compose, ports, database=database)
    if not all(stack.answers(i) for i in range(len(ports))):
        pytest.skip(f"the replicated ClickHouse is not running: docker compose -f {compose} up -d")
    admin = ""
    if postgres:
        admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    # Every replica drops its copy before any creates one: a copy created while another
    # replica keeps one joins it and reads its tables back.
    for statement in (_DROP, CREATE_DATABASE) if postgres else (CREATE_DATABASE,):
        for i in range(len(ports)):
            stack.on_databases(i, statement)
    server_env = {
        "LOOM_CH_HOST": "127.0.0.1",
        "LOOM_CH_PORT": str(ports[0]),
        "LOOM_CH_USER": _USER,
        "LOOM_CH_PASSWORD": _PASSWORD,
        "LOOM_CH_DATABASE": stack.database,
        "LOOM_CH_TELEMETRY_DATABASE": f"{stack.database}_telemetry",
        "LOOM_CH_SECURE": "false",
        "LOOM_CH_REPLICATED_MERGETREE": "true",
        "LOOM_CH_CLUSTER": "default",
        "LOOM_STORAGE_AUTHORITY": "clickhouse",
        **(env or {}),
    }
    with ExitStack() as cleanup:
        if postgres:
            name, dsn = asyncio.run(create_database(admin))
            cleanup.callback(lambda: asyncio.run(drop_database(admin, name)))
            server_env |= {"LOOM_STORAGE_AUTHORITY": "postgres", "LOOM_PG_DSN": dsn}
        label = f"replicas-{len(ports)}-{server_env['LOOM_STORAGE_AUTHORITY']}"
        url = cleanup.enter_context(
            loom_server(label, server_env, ready_timeout=BOOT_S, processes=processes)
        )
        yield dataclasses.replace(stack, url=url, env=server_env)


@pytest.fixture(scope="session")
def two_replica_shape() -> Iterator[ReplicaStack]:
    """Two self-hosted replicas: a quorum insert waits for both."""
    yield from replica_stack("dev/docker-compose.ch-replicas-2.yml", (28123, 28124))


@pytest.fixture(scope="session")
def two_replica_shape_pg() -> Iterator[ReplicaStack]:
    """`two_replica_shape` with its server under the Postgres authority."""
    yield from replica_stack("dev/docker-compose.ch-replicas-2.yml", (28123, 28124), postgres=True)


@pytest.fixture(scope="session")
def three_replica_shape() -> Iterator[ReplicaStack]:
    """Three replicas: a quorum insert waits for two."""
    yield from replica_stack("dev/docker-compose.ch-replicas-3.yml", (28133, 28134, 28135))

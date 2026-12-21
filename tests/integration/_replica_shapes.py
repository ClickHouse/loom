"""Two and three ClickHouse replicas of one shard with three Keeper nodes
(`dev/docker-compose.ch-replicas-2.yml` and `dev/docker-compose.ch-replicas-3.yml`), for
the cases marked `replicated_ch`: what a quorum insert waits for on each layout. A fixture
skips its test while its stack does not answer; it never starts one:

    docker compose -f dev/docker-compose.ch-replicas-2.yml up -d --wait
    LOOM_BASE_URL=... pytest tests/integration -m replicated_ch
    docker compose -f dev/docker-compose.ch-replicas-2.yml down -v

Once a session, a fixture creates both Loom databases as Replicated on every replica, as a
replicated deployment does before its first migration, and starts a Loom server on the
first replica under the ClickHouse authority, whose boot migrates them. It yields the
layout: the server's URL, a client of each replica, the stop and start of one, and
another server on the first replica.
"""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import ch_client_from_env
from tests.integration._spawn import loom_server

ROOT = Path(__file__).resolve().parents[2]
# The stacks' dev login (the compose files').
_USER, _PASSWORD = "loom", "loomdev"
_DATABASES = ("loom", "loom_telemetry")
# `replicas` is the stacks' login of the cluster the database makes under its own name
# (dev/clickhouse-replicas/replica.xml).
_CREATE = (
    "CREATE DATABASE IF NOT EXISTS {db} ENGINE = Replicated('/loom/databases/{db}',"
    " '{{shard}}', '{{replica}}') SETTINGS collection_name = 'replicas'"
)
# A migrating boot of a replicated deployment runs every migration through Keeper.
_BOOT_S = 900.0
_COMPOSE_S = 120


@dataclass(frozen=True)
class ReplicaShape:
    """A replica stack and the Loom server on its first replica (`url`)."""

    compose: Path
    # Each replica's HTTP port, `ch-1` (the server's) first.
    ports: tuple[int, ...]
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

    def server(self, name: str) -> AbstractContextManager[str]:
        """Another Loom server on the first replica, configured as the fixture's; its URL."""
        return loom_server(name, self.env, ready_timeout=_BOOT_S)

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

    def start(self, i: int) -> None:
        """Start replica `i`, and wait until every replica of the receipt table is active."""
        self._compose("start", f"ch-{i + 1}")
        wait_until(lambda: self.answers(i), max_wait=60, interval=1, description=f"ch-{i + 1}")
        wait_until(
            lambda: self._active(i) == len(self.ports),
            max_wait=60,
            interval=1,
            description="every replica active",
        )

    def _active(self, i: int) -> int:
        """The receipt table's active replicas, as replica `i` reads Keeper."""
        client = self.client(i)
        try:
            [(active,)] = client.query(
                "SELECT active_replicas FROM system.replicas"
                " WHERE database = 'loom' AND table = 'read_receipts'"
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


def _shape(compose: str, ports: tuple[int, ...]) -> Iterator[ReplicaShape]:
    shape = ReplicaShape(ROOT / compose, ports)
    if not all(shape.answers(i) for i in range(len(ports))):
        pytest.skip(f"the replicated ClickHouse is not running: docker compose -f {compose} up -d")
    for i in range(len(ports)):
        client = shape.client(i)
        try:
            for db in _DATABASES:
                client.command(_CREATE.format(db=db))
        finally:
            client.close()
    env = {
        "LOOM_CH_HOST": "127.0.0.1",
        "LOOM_CH_PORT": str(ports[0]),
        "LOOM_CH_USER": _USER,
        "LOOM_CH_PASSWORD": _PASSWORD,
        "LOOM_CH_DATABASE": "loom",
        "LOOM_CH_TELEMETRY_DATABASE": "loom_telemetry",
        "LOOM_CH_SECURE": "false",
        "LOOM_CH_REPLICATED_MERGETREE": "true",
        "LOOM_CH_CLUSTER": "default",
        "LOOM_STORAGE_AUTHORITY": "clickhouse",
    }
    with loom_server(f"replicas-{len(ports)}", env, ready_timeout=_BOOT_S) as url:
        yield dataclasses.replace(shape, url=url, env=env)


@pytest.fixture(scope="session")
def two_replica_shape() -> Iterator[ReplicaShape]:
    """Two self-hosted replicas: a quorum insert waits for both."""
    yield from _shape("dev/docker-compose.ch-replicas-2.yml", (28123, 28124))


@pytest.fixture(scope="session")
def three_replica_shape() -> Iterator[ReplicaShape]:
    """Three replicas: a quorum insert waits for two."""
    yield from _shape("dev/docker-compose.ch-replicas-3.yml", (28133, 28134, 28135))

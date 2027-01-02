"""The fault gate's content profile on the ClickHouse Cloud services a hosted rung of the
content scale ladder kept (`--target kept --results <file>`, the rung's results from
`bench/content_scale.py run --keep-services`). The servers, their proxies and the cell's
stores are this checkout's, started as the local profile starts them; each shard is a
database of the run's own on the kept writer service, read through the kept search service,
and dropped at teardown.

A server reaches the cell and the shards as one ClickHouse user, so the gate reaches the
services as the run did, with `LOOM_CH_USER` and `LOOM_CH_PASSWORD`, and adds that user to
the cell's replicas, which start with the dev user and log in to each other as the run's.
Cloud backs the services up, so the servers read the writer's backup configuration with the
key in `LOOM_CONTENT_CLOUD_API_KEY`, which only views the services and their backups; the
gate finds the writer's service with it. The shards hold no backups of Loom's to judge (I5),
and the services keep no filesystem cache log to judge a cold search by (I4): the local
profile's run judges both.
"""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote

import clickhouse_connect
import httpx

from scripts.gates.testsupport.fault_gate import cold_reads
from scripts.gates.testsupport.fault_gate.deployment import (
    CH_PASSWORD,
    CH_USER,
    SHARDS,
    ContentDeployment,
    GateError,
    quietly,
    shard_target,
)
from scripts.gates.testsupport.fault_gate.oracle import Report
from server.settings import settings

# The management key the ladder's run and drop delete the services with (CLOUD_KEY in
# bench/content_scale_hosted.py): no server gets it.
LADDER_KEY = ("LOOM_LADDER_CLOUD_KEY_ID", "LOOM_LADDER_CLOUD_KEY_SECRET")


def writer_service(
    org: str,
    services: list[str],
    key: tuple[str, str],
    writer: str,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """The id of the service of `services` that serves `writer`, matched as the run matched
    it (`serves`): a private link host is not among the endpoints the Cloud API lists."""
    from bench.content_scale_hosted import serves

    base = f"{settings.content_cloud_api_url.rstrip('/')}/v1/organizations/{quote(org, safe='')}"
    with httpx.Client(base_url=base, auth=key, timeout=60, transport=transport) as http:
        for service in services:
            r = http.get(f"/services/{quote(service, safe='')}")
            r.raise_for_status()
            if serves(r.json()["result"].get("endpoints") or [], writer):
                return service
    raise GateError(f"no kept service serves the writer {writer}")


class KeptDeployment(ContentDeployment):
    """The content deployment with its shards on the kept services."""

    def __init__(
        self,
        run_id: str,
        out: Path,
        results: Mapping[str, Any],
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        kept = results.get("kept") or {}
        if not all(kept.get(k) for k in ("writer", "search", "cloud_org", "services")):
            raise GateError(
                "--results names no kept services: a hosted rung's results from a run with "
                "--keep-services whose services are not dropped yet"
            )
        key_id, _, secret = os.environ.get("LOOM_CONTENT_CLOUD_API_KEY", "").partition(":")
        if not (key_id and secret):
            raise GateError(
                "the servers read the kept services' backups with a key that views them: set "
                "LOOM_CONTENT_CLOUD_API_KEY to <key id>:<key secret>"
            )
        user, password = os.environ.get("LOOM_CH_USER"), os.environ.get("LOOM_CH_PASSWORD")
        if not (user and password):
            raise GateError(
                "the kept services are reached as the run reached them: set LOOM_CH_USER and "
                "LOOM_CH_PASSWORD"
            )
        if user == CH_USER and password != CH_PASSWORD:
            raise GateError(
                f"the cell's replicas start with the dev user {CH_USER}, which the gate cannot "
                "give another password: reach the kept services as another user"
            )
        super().__init__(run_id, out)
        self.ch_user, self.ch_password = user, password
        self.writer, self.search = str(kept["writer"]), str(kept["search"])
        self.cloud_org = str(kept["cloud_org"])
        self.services = [str(s) for s in kept["services"]]
        self.key = (key_id, secret)
        self.transport = transport
        self.cloud_service = ""

    def base_env(self) -> dict[str, str]:
        env = {**super().base_env(), "LOOM_CONTENT_CLOUD_ORGANIZATION": self.cloud_org}
        for name in LADDER_KEY:
            env.pop(name, None)
        # Unset, the port decides: TLS to the services at 8443, none to the cell's stores.
        env.pop("LOOM_CH_SECURE")
        return env

    def start_backup_store(self) -> None:
        """None: Cloud backs the kept services up."""

    def start_shards(self) -> None:
        """The writer's service found, and the run's user checked on both services."""
        self.cloud_service = writer_service(
            self.cloud_org, self.services, self.key, self.writer, self.transport
        )
        for endpoint in (self.writer, self.search):
            try:
                self.command(endpoint, "SELECT 1")
            except Exception as e:  # a missing user, a wrong password or no route alike
                raise GateError(
                    f"the ClickHouse user {self.ch_user} reaches no service at {endpoint} "
                    f"({type(e).__name__}: {e})"
                ) from e

    def command(self, endpoint: str, sql: str) -> None:
        """`sql` on the service at `endpoint` (`host:port`), as the run's user."""
        host, _, port = endpoint.rpartition(":")
        client = clickhouse_connect.get_client(
            host=host,
            port=int(port),
            username=self.ch_user,
            password=self.ch_password,
            secure=int(port) == 8443,
        )
        try:
            client.command(sql)
        finally:
            client.close()

    def database(self, shard: str) -> str:
        return re.sub(r"\W", "_", f"fg_{self.run_id}_{shard}")

    def shard_targets(self) -> dict[str, dict[str, str]]:
        return {
            shard: shard_target(self.writer, self.search, self.database(shard), self.cloud_service)
            for shard in SHARDS
        }

    def shard_query(
        self, shard: str, sql: str, settings: dict[str, Any] | None = None, **params: Any
    ) -> NoReturn:
        # The gate reads no shard's logs and plants nothing there: the local run does both.
        raise GateError("the kept target reads no shard: I4, I5 and --self-check run locally")

    def search_reads(self) -> tuple[list[cold_reads.Statement], list[cold_reads.SourceRead]]:
        """None: the services keep no filesystem cache log (I4 is the local run's)."""
        return [], []

    def judge_backups(self, report: Report) -> None:
        """None: Cloud backs the shards up (I5 is the local run's)."""

    def teardown(self) -> None:
        super().teardown()
        if self.cloud_service:
            for shard in SHARDS:
                sql = f"DROP DATABASE IF EXISTS {self.database(shard)} SYNC"
                quietly(functools.partial(self.command, self.writer, sql))

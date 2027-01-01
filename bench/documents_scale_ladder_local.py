"""A stack of the ladder's own for one storage authority (`--local`): a ClickHouse, under
the Postgres authority a Postgres, and a server from this checkout with its workers on.

The stores start through the scripts CI starts them with (`dev/ci_start_clickhouse.sh`,
`dev/ci_start_postgres.sh` with no standby), on free ports and under names of this run, then
take their caps (`docker update`): ClickHouse 12 GB and 6 CPUs, Postgres 3 GB and 2 CPUs by
default. Their data is on the disk, in each container's own volume. The server runs under
`--server-wrapper` (a host's command that caps a process, say), migrates at boot and serves
on a free port, with auth on: the `org.*` ops serve a platform admin alone, and the harness
signs its tokens with the server's root secret. With no standby, the server commits under
`LOOM_PG_DURABILITY=local`: the ladder measures costs and bytes, not a failover. The workers
no leg uses whose passes may run for hours (the code index, transcription, tracker links,
the compaction of masked rows) are off, since an org deletion waits out the longest pass
deadline of the workers on. Leaving the stack, failed, interrupted or stopped by SIGTERM or
not, stops the server and removes every container, volume and network it started, by its
exact name.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
HEALTH_WAIT_S = 900
WRAPPED_WAIT_S = 2 * 3600
# An org deletion erases nothing until every pass that may have begun before it ends: the
# largest pass deadline of the enabled workers (`org_delete.stop_bound_s`). The workers no
# leg uses whose passes may run longer than MAX_PASS_S are off, or held to it, so that wait
# is a quarter of an hour and not the code index's 14 hours.
MAX_PASS_S = 900
OFF_WORKERS = (
    "code_scip_full_enabled",
    "code_scip_delta_enabled",
    "code_scip_ts_delta_enabled",
    "code_scip_py_delta_enabled",
    "code_scip_go_delta_enabled",
    "code_scip_jvm_delta_enabled",
    "knowledge_transcribe_enabled",
    "tracker_links_enabled",
    # the compaction of masked rows: a local rung merges its tables whole itself
    "erasure_reclaim_enabled",
)
ORG_DELETE_INTERVAL_S = 600  # the setting's floor


def add_local_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("--local")
    g.add_argument(
        "--ch-image",
        default=os.environ.get("LOOM_CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:latest"),
    )
    g.add_argument("--pg-image", default="postgres:16")
    g.add_argument("--ch-memory", default="12g")
    g.add_argument("--ch-cpus", default="6")
    g.add_argument("--pg-memory", default="3g")
    g.add_argument("--pg-cpus", default="2")
    g.add_argument(
        "--server-wrapper", default="", help="a command the server runs under, as one string"
    )
    g.add_argument("--server-log-dir", default="bench/out/documents_ladder")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


Run = Callable[..., Any]


class LocalStack:
    """See the module. `run` and `spawn` are `subprocess.run` and `subprocess.Popen`,
    replaceable in a test."""

    def __init__(
        self,
        authority: str,
        args: argparse.Namespace,
        *,
        run: Run = subprocess.run,
        spawn: Run = subprocess.Popen,
        healthy: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.authority = authority
        self.args = args
        self.run = run
        self.spawn = spawn
        self.healthy = healthy or _healthy
        tag = f"{authority[:2]}-{os.getpid()}"
        self.ch_name = f"loom-ladder-{tag}-ch"
        self.pg_name = f"loom-ladder-{tag}-pg"
        self.ch_port, self.ch_native, self.pg_port, self.port = (free_port() for _ in range(4))
        self.started: list[tuple[str, str]] = []  # (kind, exact name), in start order
        self.server: Any = None
        self.log: Any = None
        self.env: dict[str, str] = {}
        self.settings: dict[str, Any] = {}
        self.on_term: Any = signal.getsignal(signal.SIGTERM)

    def __enter__(self) -> LocalStack:
        # A `kill`, a `timeout` or a stopped session ends the run through `close` too.
        self.on_term = signal.signal(signal.SIGTERM, _stopped)
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _sh(self, cmd: list[str], env: dict[str, str] | None = None) -> None:
        self.run(cmd, check=True, cwd=ROOT, env=child_env(env or {}))

    def _start(self) -> None:
        a = self.args
        self.started.append(("container", self.ch_name))
        self._sh(
            ["bash", "dev/ci_start_clickhouse.sh"],
            {
                "GITHUB_WORKSPACE": str(ROOT),
                "LOOM_CH_CONTAINER": self.ch_name,
                "LOOM_CH_HOST_PORT": str(self.ch_port),
                "LOOM_CH_NATIVE_HOST_PORT": str(self.ch_native),
                "LOOM_CLICKHOUSE_IMAGE": a.ch_image,
            },
        )
        self._cap(self.ch_name, a.ch_memory, a.ch_cpus)
        if self.authority == "postgres":
            self.started += [("network", f"{self.pg_name}-net"), ("container", self.pg_name)]
            self._sh(
                ["bash", "dev/ci_start_postgres.sh"],
                {
                    "LOOM_PG_CONTAINER": self.pg_name,
                    "LOOM_PG_HOST_PORT": str(self.pg_port),
                    "LOOM_PG_IMAGE": a.pg_image,
                    "LOOM_PG_STANDBY": "0",
                },
            )
            self._cap(self.pg_name, a.pg_memory, a.pg_cpus)
        self.env = self.server_env()
        self._sh([sys.executable, "-m", "server.cli", "migrate"], self.env)
        log_dir = Path(a.server_log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log = open(log_dir / f"server-{self.authority}.log", "ab")
        cmd = [
            *shlex.split(a.server_wrapper),
            sys.executable,
            "-m",
            "uvicorn",
            "server.main:app",
            "--app-dir",
            str(ROOT),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--loop",
            "asyncio",
        ]
        self.server = self.spawn(
            cmd,
            cwd=ROOT,
            env=child_env(self.env),
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        # A wrapper may wait for room on the host before the server starts.
        deadline = time.monotonic() + (WRAPPED_WAIT_S if a.server_wrapper else HEALTH_WAIT_S)
        while not self.healthy(self.base_url, self.env["LOOM_INSTANCE_LABEL"]):
            if self.server.poll() is not None or time.monotonic() > deadline:
                raise SystemExit(f"the {self.authority} server did not serve; see {self.log.name}")
            time.sleep(2)
        self.settings = {
            "stack": {
                "clickhouse": {"image": a.ch_image, "memory": a.ch_memory, "cpus": a.ch_cpus},
                **(
                    {"postgres": {"image": a.pg_image, "memory": a.pg_memory, "cpus": a.pg_cpus}}
                    if self.authority == "postgres"
                    else {}
                ),
                "server_wrapper": a.server_wrapper,
            },
        }

    def _cap(self, name: str, memory: str, cpus: str) -> None:
        self._sh(
            ["docker", "update", "--memory", memory, "--memory-swap", memory, "--cpus", cpus, name]
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def server_env(self) -> dict[str, str]:
        """The server's settings: these stores, the fake 3,072-dimension embedder, auth on
        with the token issuer and audience this process signs with, the workers on but
        `OFF_WORKERS`, an org deletion with no grace and a pass of its job every
        `ORG_DELETE_INTERVAL_S`, and under the Postgres authority commits durable on the
        primary alone (`LOOM_PG_DURABILITY=local`): the Postgres has no standby, and the
        ladder measures costs and bytes, not a failover."""
        from bench.scale_load import EMBED_DIM, EMBED_MODEL
        from server.settings import settings

        env = {
            "LOOM_ENV_FILE": "",
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(self.ch_port),
            "LOOM_CH_USER": "loom",
            "LOOM_CH_PASSWORD": "loomdev",
            "LOOM_CH_DATABASE": "loom",
            "LOOM_CH_SECURE": "false",
            "LOOM_AUTH_REQUIRED": "true",
            "LOOM_JWT_SECRET": secrets.token_hex(32),
            "LOOM_JWT_ISSUER": settings.jwt_issuer,
            "LOOM_JWT_AUDIENCE": settings.jwt_audience,
            "LOOM_SEALING_SECRET": secrets.token_hex(32),
            "LOOM_EMBEDDING_MODEL": EMBED_MODEL,
            "LOOM_EMBEDDING_DIM": str(EMBED_DIM),
            "LOOM_LLM_PROVIDER": "fake",
            "LOOM_BACKGROUND_WORKERS": "on",
            "LOOM_INSTANCE_LABEL": f"ladder:{self.authority}:{self.port}",
            "LOOM_ORG_DELETE_GRACE_DAYS": "0",
            "LOOM_ORG_DELETE_INTERVAL_SECONDS": str(ORG_DELETE_INTERVAL_S),
            "LOOM_INSTANCE_TRANSFER_MAX_PASS_SECONDS": str(MAX_PASS_S),
            "LOOM_KNOWLEDGE_CONTENT_RECOUNT_PASS_SECONDS": str(MAX_PASS_S),
            "LOOM_KNOWLEDGE_CONTENT_TERM_STATS_PASS_SECONDS": str(MAX_PASS_S),
            "LOOM_CONTENT_MASKING_PASS_SECONDS": str(MAX_PASS_S),
            "LOOM_CONTENT_RETIRED_PURGE_PASS_SECONDS": str(MAX_PASS_S),
            **{f"LOOM_{flag.upper()}": "false" for flag in OFF_WORKERS},
        }
        if self.authority == "postgres":
            env["LOOM_STORAGE_AUTHORITY"] = "postgres"
            env["LOOM_PG_DSN"] = f"postgres://loom:loomdev@127.0.0.1:{self.pg_port}/loom"
            env["LOOM_PG_DURABILITY"] = "local"
        return env

    def stores(self) -> Any:
        import clickhouse_connect

        from bench.documents_scale_ladder import Stores, server_tokens

        ch = clickhouse_connect.get_client(
            host="127.0.0.1",
            port=self.ch_port,
            username="loom",
            password="loomdev",
            database="loom",
            settings={"max_execution_time": 0},
            send_receive_timeout=3600,
        )
        tokens = server_tokens(self.base_url, self.env)
        return Stores(
            ch,
            self.env.get("LOOM_PG_DSN", ""),
            self.base_url,
            self.authority,
            tokens=tokens,
            env=self.env,
        )

    def close(self) -> None:
        """Stop the server and remove what the stack started, by exact name, newest first; a
        removal that fails is printed, and the others still run. An interrupt or a SIGTERM
        waits for the removals: a second one would leave a container behind."""
        held = signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            self._remove()
        finally:
            signal.signal(signal.SIGINT, held)
            signal.signal(signal.SIGTERM, self.on_term)

    def _remove(self) -> None:
        if self.server is not None and self.server.poll() is None:
            try:
                os.killpg(self.server.pid, signal.SIGTERM)
                self.server.wait(timeout=30)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                os.killpg(self.server.pid, signal.SIGKILL)
        for kind, name in reversed(self.started):
            cmd = (
                ["docker", "rm", "-f", "-v", name]
                if kind == "container"
                else ["docker", "network", "rm", name]
            )
            try:
                self.run(cmd, check=False, cwd=ROOT, capture_output=True)
            except OSError as e:
                print(f"could not remove {kind} {name}: {e}", flush=True)
        self.started.clear()
        if self.log is not None:
            self.log.close()
            self.log = None


def _stopped(signum: int, _frame: object) -> None:
    raise SystemExit(f"stopped by signal {signum}")


def child_env(env: dict[str, str]) -> dict[str, str]:
    """The process environment with none of the caller's `LOOM_` settings, and `env`."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}, **env}


def _healthy(base_url: str, label: str) -> bool:
    try:
        r = httpx.get(f"{base_url}/v1/health", timeout=5)
    except httpx.HTTPError:
        return False
    body = r.json() if r.status_code == 200 else {}
    return body.get("instance_label") == label and body.get("status") == "ok"

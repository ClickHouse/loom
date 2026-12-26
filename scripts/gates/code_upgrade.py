"""Check a line-only code index and a ranged index against the same upgraded schema.

Run from a source checkout with the code extra. Like the mixed-version gate, this
starts private processes, reads an archived revision and uses fake providers.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Barrier
from typing import Any

import httpx

from scripts.gates.mixed_version import ROOT, Server, base_tree, clickhouse, mint, sql

ORG, NS = "qualify", "code-upgrade"
CALLERS = {"org": ORG, "namespace": NS, "name": "double"}
NEIGHBOR = {"org": ORG + "-neighbor", "namespace": NS + "-neighbor", "name": "double"}


class CodeServer(Server):
    def env(self) -> dict[str, str]:
        return super().env() | {
            "LOOM_CODE_ORG": ORG,
            "LOOM_CODE_NAMESPACE": NS,
            "LOOM_CODE_REPO": "example/qualify",
            "LOOM_CODE_MIRROR_WARMUP": "false",
            "LOOM_CODE_GIT_DIR": str(self.log.parent / "unused.git"),
            "LOOM_CODE_REPOS_JSON": json.dumps(
                [
                    {"org": ORG, "namespace": NS, "repo": "example/qualify"},
                    {
                        "org": NEIGHBOR["org"],
                        "namespace": NEIGHBOR["namespace"],
                        "repo": "example/neighbor",
                    },
                ]
            ),
            "LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS": "2",
            "LOOM_SHUTDOWN_READY_DELAY_S": "0",
            "LOOM_INSTANCE_LABEL": f"ci:mixed-version-{self.name}-{self.port}",
        }

    def start(self) -> None:
        super().start()
        health = httpx.get(f"{self.url}/v1/health", timeout=10).json()
        assert health["instance_label"] == self.env()["LOOM_INSTANCE_LABEL"]

    def worker(self, action: str) -> None:
        version = "3" if self.tree == ROOT else "2"
        print(f"{self.name} {action}", flush=True)
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("_code_upgrade_worker.py")),
                action,
                version,
            ],
            env=self.env(),
            cwd=self.tree,
            check=True,
            timeout=180,
        )


def read(server: CodeServer, token: str) -> None:
    answer = server.call(token, "code.callers", CALLERS)
    (edge,) = answer["edges"]
    assert edge["path"] == "src/probe.py" and edge["line"] == 3, edge
    assert edge["from_symbol"].endswith("::run") and edge["to_symbol"].endswith("::double")


def post(server: Server, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{server.url}/v1/code.callers",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=30,
    )


def revoke(old: CodeServer, new: CodeServer) -> None:
    token = mint(ORG, NS, "viewer", subject="sa:code-upgrade-reader")
    denied = mint(ORG, NS + "-other", "viewer")
    for server in (old, new):
        read(server, token)
        refused = post(server, denied, CALLERS)
        assert refused.status_code in {403, 404}, refused.status_code
        assert "src/probe.py" not in refused.text
    new.worker("revoke")
    for server in (old, new):
        deadline = time.monotonic() + 20
        while True:
            response = post(server, token, CALLERS)
            if response.status_code == 401:
                assert "src/probe.py" not in response.text
                break
            assert response.status_code == 200 and time.monotonic() < deadline, response.status_code
            time.sleep(0.5)
        read(server, mint(ORG, NS, "viewer"))


def columns(port: int) -> int:
    return int(
        sql(
            port,
            """
        SELECT count() FROM system.columns WHERE database = 'loom'
        AND table IN ('code_edges', 'code_call_sites_unresolved') AND name = 'site_ranges'
    """,
        )
    )


def contention(server: CodeServer, samples: int) -> None:
    """Compare two scopes that use the same path and symbol, one with three readers."""
    server.worker("neighbor")
    start = Barrier(4, timeout=60)

    def reads(index: int) -> list[float]:
        query = CALLERS if index else NEIGHBOR
        suffix = "::run" if index else "::neighbor"
        token = mint(query["org"], query["namespace"], "viewer", subject=f"sa:reader-{index}")
        timings = []
        with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
            for attempt in range(samples + 1):
                if attempt:
                    start.wait()
                before = time.monotonic()
                result = client.post(f"{server.url}/v1/code.callers", json=query)
                elapsed = 1000 * (time.monotonic() - before)
                result.raise_for_status()
                (edge,) = result.json()["edges"]
                assert edge["from_symbol"].endswith(suffix) and edge["path"] == "src/probe.py"
                if attempt:
                    timings.append(elapsed)
        return timings

    quiet: list[float] = []
    busy: list[float] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        readers = {pool.submit(reads, i): busy if i else quiet for i in range(4)}
        try:
            for reader in as_completed(readers):
                readers[reader].extend(reader.result())
        finally:
            # Release waiting peers before the pool joins them on a reader failure.
            start.abort()
    for label, values in (("one reader", quiet), ("three readers", busy)):
        values.sort()
        stats = {
            f"p{p}": round(values[math.ceil(p * len(values) / 100) - 1], 1) for p in (50, 95, 99)
        }
        print(f"code.callers client ms, {label}, n={len(values)}: {stats}", flush=True)


def exercise(old: CodeServer, new: CodeServer, samples: int = 0) -> None:
    try:
        old.start()
        assert columns(old.ch_port) == 0, "choose a base without migration 417"
        token = mint(ORG, NS, "viewer")
        old.worker("seed")
        read(old, token)
        new.start()
        assert columns(new.ch_port) == 2
        new.worker("overlap")
        read(old, token)
        read(new, token)
        if samples:
            contention(new, samples)
        revoke(old, new)
        new.worker("queue")
        old.worker("drain")
        old.worker("rollback")
        new.worker("interrupt")
        new.worker("replay")
        new.worker("drain")
        read(old, token)
        read(new, token)
        new.stop()
        old.restart()
        old.worker("rollback")
        old.worker("old-write")
        read(old, token)
        new.start()
        new.worker("overlap")
        read(new, token)
        assert columns(new.ch_port) == 2
        print("Code upgrade, rollback and replay passed.")
    finally:
        new.stop()
        old.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", required=True, help="trusted revision immediately before migration 417"
    )
    parser.add_argument(
        "--samples", type=int, default=0, help="warm calls per concurrent reader (0 to 100)"
    )
    args = parser.parse_args()
    if not 0 <= args.samples <= 100:
        parser.error("--samples must be between 0 and 100")
    if not __debug__:
        parser.error("run with assertions enabled")
    with tempfile.TemporaryDirectory(prefix="loom-code-upgrade-") as folder:
        work = Path(folder)
        base = base_tree(args.base, work / "base")
        with clickhouse(keep=False) as port:
            exercise(
                CodeServer("base", base, port, work),
                CodeServer("head", ROOT, port, work),
                args.samples,
            )


if __name__ == "__main__":
    main()

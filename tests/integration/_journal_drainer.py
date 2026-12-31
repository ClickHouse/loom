"""One governance journal drainer in a process of its own, for
`tests/integration/test_governance_journal_load.py` and
`tests/integration/test_governance_journal_replicas.py`. It reads the deployment's settings
from the environment (LOOM_*), runs `governance_journal_drainer.run_pass` every INTERVAL_S
for `--seconds`, and prints one JSON line a pass: whether the pass drained under the
journal's lease, the outbox reading it holds, its failure, this process's clock less the
outbox store's, and on the ClickHouse authority the delay of the replica it reads.
A line also says when its pass began, how long it took and the rows it left undrained.
`--prepare` makes the audit key when none is ready, and exits.

    python -m tests.integration._journal_drainer --prepare
    faketime -f -2 python -m tests.integration._journal_drainer --seconds 600
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

from server.cli._ch import run_connected, writes
from server.core import audit_keys, cell, pg, pg_profile
from server.core.store import governance_outbox as outbox
from server.workers import governance_journal_drainer as drainer

INTERVAL_S = 5.0  # the worker's interval (server/workers/registry.py)
PREPARE_S = 180.0  # past the keyring refresh, after which a key made elsewhere reads


async def _prepare() -> int:
    """The audit key, made when none is ready: another process may hold the key's lease."""
    deadline = time.monotonic() + PREPARE_S
    while not await audit_keys.ready():
        if time.monotonic() > deadline:
            return 1
        await audit_keys.ensure(keep=None)
        await asyncio.sleep(1.0)
    return 0


async def _line(ch: Any, error: str, began: datetime, took_s: float) -> str:
    state, in_pg = drainer.state(), pg.enabled()
    try:
        store_now = await outbox.store_now(in_pg=in_pg, ch=ch)
        skew: float | None = (datetime.now(UTC) - store_now).total_seconds()
        delay = None if in_pg else await outbox.replica_delay(ch=ch)
    except Exception:  # noqa: BLE001 — a reading the line misses is left out
        skew = delay = None
    return json.dumps(
        {
            "began": began.isoformat(timespec="milliseconds"),
            "took_s": round(took_s, 2),
            "undrained": state.undrained,
            "leased": state.held,
            "measured": state.measured,
            "oldest_undrained_seconds": state.oldest_undrained_seconds,
            "error": error or state.store_error,
            "skew_s": skew,
            "replica_delay_s": delay,
        }
    )


async def _drain(ch: Any, seconds: float) -> int:
    if pg.enabled():
        # The genesis record's id names the deployment, as a server's boot reads it.
        cell.set_deployment_id(await pg_profile.deployment_id())
    deadline = time.monotonic() + seconds
    while (started := time.monotonic()) < deadline:
        error, began = "", datetime.now(UTC)
        try:
            await drainer.run_pass()
        except Exception as e:  # noqa: BLE001 — a failed pass is reported, and the next runs
            error = type(e).__name__
        took_s = time.monotonic() - started
        print(await _line(ch, error, began, took_s), flush=True)
        await asyncio.sleep(max(0.0, started + INTERVAL_S - time.monotonic()))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="a governance journal drainer for a load test")
    parser.add_argument("--seconds", type=float, default=0.0)
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()

    async def go(ch: Any) -> int:
        return await _prepare() if args.prepare else await _drain(ch, args.seconds)

    return run_connected(go, org_free=writes("drains the governance outbox into the journal"))


if __name__ == "__main__":
    raise SystemExit(main())

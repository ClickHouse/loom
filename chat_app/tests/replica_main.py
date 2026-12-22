"""One replica in its own process, on the Postgres platform: `replica_main.py CONFIG`."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pg_platform
from loom_chat_app import adapters, app, config

if __name__ == "__main__":
    adapters.register(pg_platform.NAME, pg_platform.factory)
    cfg = config.load(Path(sys.argv[1]))
    store = cfg.store.model_copy(update={"lease_ttl_s": 3})
    limits = cfg.limits.model_copy(update={"inflight_per_replica": 128})
    asyncio.run(app.main(cfg.model_copy(update={"store": store, "limits": limits})))

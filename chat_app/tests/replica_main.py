"""One replica in its own process, on the Postgres platform: `replica_main.py CONFIG`."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pg_platform
from loom_chat_app import adapters, app, config, store
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.store.postgres import PostgresStore

# Two replicas of 128 turns in flight would each grow a pool past what a default
# Postgres accepts in all; a smaller pool makes a turn wait for a connection instead.
POOL_SIZE = 16


def _store(cfg: ChatAppConfig) -> PostgresStore:
    assert cfg.store.dsn_file is not None
    return PostgresStore(cfg.store.dsn_file, pool_size=POOL_SIZE)


if __name__ == "__main__":
    store.for_config = _store  # type: ignore[assignment]
    adapters.register(pg_platform.NAME, pg_platform.factory, pg_platform.render, pg_platform.LIMITS)
    cfg = config.load(Path(sys.argv[1]))
    store_cfg = cfg.store.model_copy(update={"lease_ttl_s": 3})
    limits = cfg.limits.model_copy(update={"inflight_per_replica": 128})
    asyncio.run(app.main(cfg.model_copy(update={"store": store_cfg, "limits": limits})))

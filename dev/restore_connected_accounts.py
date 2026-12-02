#!/usr/bin/env python3
"""End connected-account and crawl-source authority after restoring the configured
deployment.

Stop all serving processes and workers first. This command does not erase mirror
contents; complete the deployment's mirror cleanup before serving again.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.cli._apply import add_apply_flags
from server.cli._ch import reads, run_connected, writes
from server.knowledge.app.connected_restore import restore_all
from server.knowledge.app.crawl_restore import restore_all as restore_crawls


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_apply_flags(
        parser, writes="stop and purge this deployment's connected accounts and crawl sources"
    )
    args = parser.parse_args(argv)

    async def run(ch: Any) -> int:
        await restore_all(apply=not args.dry_run, ch=ch)
        await restore_crawls(apply=not args.dry_run, ch=ch)
        print(
            (
                "connected-account and crawl restore cleanup completed; connections and "
                "crawl sources must be registered again"
            )
            if not args.dry_run
            else "dry run: no connection or crawl authority was changed"
        )
        return 0

    gate = (
        reads("plans this deployment's connection and crawl restore cleanup")
        if args.dry_run
        else writes("purges this deployment's restored connection and crawl authority")
    )
    try:
        return run_connected(run, org_free=gate)
    except Exception as e:  # noqa: BLE001 — maintenance errors must not print credentials or stored metadata
        from server.knowledge.app.connected_restore import RestoreRefused

        why = f": {e}" if isinstance(e, RestoreRefused) else ""  # a refusal is shown
        print(
            f"connected-account or crawl restore cleanup failed{why}; keep the deployment stopped",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

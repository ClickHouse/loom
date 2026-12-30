"""`loom content restore`: restore a content shard whole into a new shard, or one org's
namespaces of a shard in place, from the shard's backups and the batch logs written since
(`server.knowledge.app.content_restore`, docs/architecture/content-shards.md#restore).
Postgres mode with content shards only: a ClickHouse-only or Loom Lite deployment has none,
and the command refuses there before it connects."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli._ch import dry_run_orgs, reads, run_connected, writes

_PREFIX = "loom content restore: "


def _add_content_parser(sub: Any) -> None:
    p = sub.add_parser(
        "content",
        help="Operate the content shards of a deployment under the Postgres authority.",
    )
    csub = p.add_subparsers(dest="content_cmd", required=True, metavar="COMMAND")
    restore = csub.add_parser(
        "restore",
        help="Restore content shard --shard from its backup and the batch logs written "
        "since: whole into a new shard, or with --org that org's namespaces in place while "
        "the shard's other orgs keep serving. Each namespace is left out of reads and named "
        "in coverage until it is back. A run started again goes on from its last finished "
        "step. On a shard a whole shard's restore replaced, a run removes only what its "
        "database still holds. Dry run by default: prints the namespaces and the backup, or "
        "what the replaced shard's database still holds.",
    )
    restore.add_argument("--shard", type=int, required=True, help="the shard to restore")
    restore.add_argument(
        "--org",
        default="",
        help="restore only this org's namespaces of the shard, in place (a shard whose "
        "warehouse ClickHouse Cloud backs up restores whole)",
    )
    restore.add_argument(
        "--backup",
        default="",
        help="the backup to restore: on ClickHouse Cloud the id of the service backup the "
        "new service was restored from (required there), otherwise a backup's directory "
        "name, the newest complete one by default",
    )
    restore.add_argument(
        "--warehouse",
        default="",
        help="whole shard: the warehouse whose writer service takes the restored database; "
        "on ClickHouse Cloud the new service the backup was restored into (required "
        "there), otherwise the lost shard's own warehouse by default",
    )
    restore.add_argument(
        "--database",
        default="",
        help="whole shard: the restored database's name, <database>_r<shard> by default; "
        "on ClickHouse Cloud the restored service keeps the lost shard's, and no other is "
        "taken",
    )
    restore.add_argument(
        "--writer",
        default="",
        metavar="HOST:PORT",
        help="register --warehouse first, with this writer service endpoint, when it is "
        "not registered",
    )
    restore.add_argument(
        "--search",
        default="",
        metavar="HOST:PORT",
        help="the search service endpoint of the warehouse --writer registers (default: "
        "the writer's)",
    )
    restore.add_argument(
        "--cloud-service",
        default="",
        help="the ClickHouse Cloud service id of the warehouse --writer registers, whose "
        "backups then hold it",
    )
    add_apply_flags(
        restore,
        writes="set the namespaces restoring, restore the backup, replay the batch logs and "
        "point each namespace at its restored rows",
    )
    restore.set_defaults(func=_cmd_restore)


def _refusal(args: argparse.Namespace) -> str:
    """Why the arguments cannot run together, or ''."""
    if args.org and (args.warehouse or args.database or args.writer):
        return "--org restores in place: --warehouse, --database and --writer are for a whole shard"
    if (args.search or args.cloud_service) and not args.writer:
        return "--search and --cloud-service describe the warehouse --writer registers"
    if args.writer and not args.warehouse:
        return "--writer registers the warehouse --warehouse names"
    return ""


def _cmd_restore(args: argparse.Namespace) -> int:
    from server.core import pg

    if why := _refusal(args):
        print(_PREFIX + why, file=sys.stderr)
        return 2
    if not pg.enabled():
        print(_PREFIX + "content shards exist only under the Postgres authority", file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.knowledge.app import content_restore

        try:
            if args.dry_run:
                found = await content_restore.plan(
                    args.shard,
                    args.org,
                    warehouse=args.warehouse,
                    database=args.database,
                    backup=args.backup,
                )
                print(json.dumps(found, indent=2))
                return 0
            if args.writer:
                await content_restore.register_warehouse(
                    args.warehouse, args.writer, args.search, args.cloud_service
                )
            if args.org:
                report = await content_restore.restore_org(args.shard, args.org, backup=args.backup)
            else:
                report = await content_restore.restore_shard(
                    args.shard, args.warehouse, database=args.database, backup=args.backup
                )
        except content_restore.ShardRefused as e:
            print(_PREFIX + str(e), file=sys.stderr)
            return 1
        print(json.dumps(report.as_dict(), indent=2))
        return 0

    if args.org:
        orgs = dry_run_orgs(args)
        return run_connected(_run, orgs=orgs, org_free=reads("a dry run reads only"))
    why = "restores a content shard, every org placed on it"
    return run_connected(_run, org_free=reads(why) if args.dry_run else writes(why))

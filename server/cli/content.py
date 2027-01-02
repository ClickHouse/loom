"""`loom content`: operate a deployment's content shards. `restore` restores a content shard
whole into a new shard, or one org's namespaces of a shard in place, from the shard's
backups and the batch logs written since (`server.knowledge.app.content_restore`,
docs/architecture/content-shards.md#restore); `move` moves one namespace, or a range of its
writer buckets, to another shard while it serves (`server.knowledge.app.content_move`,
docs/architecture/content-shards.md#moving-a-namespace); `buckets` changes a namespace's
writer-bucket count (`server.knowledge.app.content_writer.change_buckets`); `shard add`
registers a shard, pooled or dedicated to one org, and its warehouse when new
(`server.knowledge.app.content_shard_add`); `warehouse set` records the least replicas a
warehouse's writer service keeps (`server.core.content_directory.set_writer_replicas`),
which the compaction pass waits for; `status` prints each shard's load, the orgs past
a tenth of a shard's chunks, the namespaces past a shard's chunks, the sets where no shard
placement draws from is under its target, the shards placement leaves out as stale and the
shards that did not answer (`server.knowledge.app.content_capacity`,
docs/architecture/content-directory.md); `cutover check` names each waiting erasure the
content cutover's copy would refuse or the release leg has not finished and what a content
writer lacks, and exits 1 while it names anything
(`server.knowledge.app.content_cutover_check`,
docs/operations/upgrades.md#the-content-cutover-check). Postgres mode with content shards
only: a ClickHouse-only or Loom Lite deployment has none, and each command refuses there
before it connects."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli._ch import dry_run_orgs, reads, run_connected, writes

_PREFIX = "loom content restore: "
_ADD_PREFIX = "loom content shard add: "
_STATUS_PREFIX = "loom content status: "
_MOVE_PREFIX = "loom content move: "
_BUCKETS_PREFIX = "loom content buckets: "
_WAREHOUSE_PREFIX = "loom content warehouse set: "
_CHECK_PREFIX = "loom content cutover check: "
_NO_SHARDS = "content shards exist only under the Postgres authority"


def _add_content_parser(sub: Any) -> None:
    # A group's `--help` lists a `help`; a command's own prints its `description`: each has both.
    text = "Operate the content shards of a deployment under the Postgres authority."
    p = sub.add_parser("content", help=text, description=text)
    csub = p.add_subparsers(dest="content_cmd", required=True, metavar="COMMAND")
    text = (
        "Restore content shard --shard from its backup and the batch logs written "
        "since: whole into a new shard, or with --org that org's namespaces in place while "
        "the shard's other orgs keep serving. Each namespace is left out of reads and named "
        "in coverage until it is back. A run started again goes on from its last finished "
        "step. On a shard a whole shard's restore replaced, a run removes only what its "
        "database still holds. Dry run by default: prints the namespaces and the backup, or "
        "what the replaced shard's database still holds."
    )
    restore = csub.add_parser("restore", help=text, description=text)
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

    text = (
        "Move content namespace --namespace, or the range --buckets of its writer "
        "buckets, to shard --to while it serves: its rows copied to the target, its writers "
        "stopped for the last copy and its checks, its reads and writes pointed at the "
        "target, and the source copy dropped once a backup of the target taken after that "
        "holds it. A run started again goes on from its last finished step; one that ends "
        "before the drop says what it waits for. Dry run by default: prints the buckets, "
        "the source and target shards and the step a run goes on after."
    )
    move = csub.add_parser("move", help=text, description=text)
    move.add_argument(
        "--namespace", required=True, metavar="ORG/NAMESPACE", help="the namespace to move"
    )
    move.add_argument(
        "--buckets",
        default="",
        metavar="FIRST-LAST",
        help="the writer buckets to move, at the start or the end of one shard's range: a "
        "split, which spreads the namespace over one more shard (default: every bucket of "
        "a namespace on one shard)",
    )
    move.add_argument(
        "--to",
        type=int,
        default=0,
        help="the target shard (default: the one a new namespace of the org goes to, of "
        "those that hold none of the namespace)",
    )
    move.add_argument(
        "--backup",
        default="",
        help="where ClickHouse Cloud backs up the target's warehouse: the id of a done "
        "service backup that started after the flip, which the source copy's drop waits for",
    )
    add_apply_flags(
        move,
        writes="set the namespace moving, copy its rows, point it at the target and drop the "
        "source copy",
    )
    move.set_defaults(func=_cmd_move)

    text = (
        "Change content namespace --namespace's writer-bucket count to --count: every "
        "writer lease of the namespace handed over on request, then the new count written, "
        "each shard keeping the same document keys. One shard takes 1 to 16 buckets; a "
        "namespace spread over shards a multiple of their count, at most 64 on any one. Dry "
        "run by default: prints the shard entries the new count gives."
    )
    buckets = csub.add_parser("buckets", help=text, description=text)
    buckets.add_argument(
        "--namespace", required=True, metavar="ORG/NAMESPACE", help="the namespace to change"
    )
    buckets.add_argument("--count", type=int, required=True, help="the new writer-bucket count")
    add_apply_flags(
        buckets,
        writes="hand over every writer lease of the namespace and write its new bucket count",
    )
    buckets.set_defaults(func=_cmd_buckets)

    _add_shard_parser(csub)
    _add_warehouse_parser(csub)
    _add_cutover_parser(csub)

    # The first sentence names every list: the CLI reference prints it alone, cut at 200.
    text = (
        "Print each shard's load, the orgs past a tenth of a shard's chunks, the namespaces "
        "past a shard's chunks, the full sets, the shards placement leaves out as stale and "
        "the shards that did not answer. A load is as placement reads it: stored bytes "
        "against the shard's target, bytes written and search CPU of its newest metered "
        "hour. An org is listed while it holds chunks on pooled shards: it takes dedicated "
        "shards. A namespace is listed when it holds more chunks on one shard than a shard "
        "holds: it spreads over shards by a split (loom content move --buckets). A set is "
        "the pooled shards or an org's dedicated ones, and is full when no shard placement "
        "draws from is under its target. Placement leaves a shard out as stale for totals "
        "more than an hour behind the newest in its set. The chunks of a shard that did not "
        "answer are not counted."
    )
    status = csub.add_parser("status", help=text, description=text)
    status.set_defaults(func=_cmd_status)


def _add_shard_parser(csub: Any) -> None:
    """`loom content shard` and its `add`."""
    text = "Register content shards."
    shard = csub.add_parser("shard", help=text, description=text)
    ssub = shard.add_subparsers(dest="content_shard_cmd", required=True, metavar="COMMAND")
    text = (
        "Register content shard --database of warehouse --warehouse: pooled, or with "
        "--dedicated the shard of one org, which takes that org's new namespaces and no "
        "other org's. A warehouse not registered is registered first with --writer and "
        "--search. The shard's tables are made on the warehouse's writer service before it "
        "is registered. A run started again goes on where it stopped. Dry run by default: "
        "prints what it would register."
    )
    add = ssub.add_parser("add", help=text, description=text)
    add.add_argument("--warehouse", required=True, help="the warehouse that holds the shard")
    add.add_argument("--database", required=True, help="the shard's database in the warehouse")
    add.add_argument(
        "--dedicated",
        action="store_true",
        help="a shard of --org alone; a warehouse holds one org's dedicated shards or pooled "
        "ones, never both",
    )
    add.add_argument("--org", default="", help="the org of a --dedicated shard")
    add.add_argument(
        "--target-bytes",
        type=int,
        default=0,
        help="the bytes the shard holds, which placement weighs the bytes it stores against "
        "(default: content_shard_target_bytes)",
    )
    add.add_argument(
        "--writer",
        default="",
        metavar="HOST:PORT",
        help="register --warehouse first, with this writer service endpoint, when it is "
        "not registered",
    )
    add.add_argument(
        "--search",
        default="",
        metavar="HOST:PORT",
        help="the search service endpoint of the warehouse --writer registers (default: "
        "the writer's)",
    )
    add.add_argument(
        "--cloud-service",
        default="",
        help="the ClickHouse Cloud service id of the warehouse --writer registers, whose "
        "backups then hold it",
    )
    add.add_argument(
        "--shard",
        type=int,
        default=0,
        help="register a shard another cell registered, under the id it gave it: an org "
        "moves between two cells only over shards both hold under one id",
    )
    add_apply_flags(add, writes="make the shard's tables and register it")
    add.set_defaults(func=_cmd_shard_add)


def _add_warehouse_parser(csub: Any) -> None:
    """`loom content warehouse` and its `set`."""
    text = "Change what the content directory records of a registered warehouse."
    warehouse = csub.add_parser("warehouse", help=text, description=text)
    wsub = warehouse.add_subparsers(dest="content_warehouse_cmd", required=True, metavar="COMMAND")
    text = (
        "Record the least replicas warehouse --warehouse's writer service keeps: while "
        "fewer answer, the compaction pass starts no rewrite on its shards, up to one "
        "interval past each shard's compaction bound. Under autoscaling, record its minimum "
        "replicas; for a single-service warehouse, the least of its search replicas. A "
        "warehouse is registered with 1, which waits for none. Dry run by default: prints "
        "the count recorded now and the one --apply records."
    )
    set_ = wsub.add_parser("set", help=text, description=text)
    set_.add_argument("--warehouse", required=True, help="the registered warehouse")
    set_.add_argument(
        "--writer-replicas",
        type=int,
        required=True,
        help="the least replicas the warehouse's writer service keeps, 1 or more",
    )
    add_apply_flags(set_, writes="record the least replicas the writer service keeps")
    set_.set_defaults(func=_cmd_warehouse_set)


def _add_cutover_parser(csub: Any) -> None:
    """`loom content cutover` and its `check`."""
    text = "Check the content tier's cutover copy before it runs."
    cutover = csub.add_parser("cutover", help=text, description=text)
    cusub = cutover.add_subparsers(dest="content_cutover_cmd", required=True, metavar="COMMAND")
    # The CLI reference prints the first sentence alone, cut at 200.
    text = (
        "Print what the content cutover's copy or a content writer would refuse. Until the "
        "copy has ended, it reads the deployment's stores without serving or writing and "
        "names, by namespace, each erasure waiting on a legal hold whose rows the copy would "
        "refuse, with its scope, the holds that keep it and the step that clears it, and each "
        "erasure no active hold keeps that the release leg has not finished; no active pooled "
        "shard; a batch log table a content writer does not start on; and an unset "
        "content_writer_port or content_writer_secret. Exits 1 while it names anything."
    )
    check = cusub.add_parser("check", help=text, description=text)
    check.set_defaults(func=_cmd_cutover_check)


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
        print(_PREFIX + _NO_SHARDS, file=sys.stderr)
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


def _bucket_range(text: str) -> tuple[int, int] | None:
    """`--buckets` as (first, last), None for none; ValueError for another spelling."""
    if not text:
        return None
    first, sep, last = text.partition("-")
    if not sep:
        raise ValueError(text)
    return int(first), int(last)


def _cmd_move(args: argparse.Namespace) -> int:
    from server.core import pg

    org, _, namespace = args.namespace.partition("/")
    try:
        buckets = _bucket_range(args.buckets)
    except ValueError:
        buckets = (-1, -1)
    if not org or not namespace or args.to < 0 or buckets is not None and min(buckets) < 0:
        print(
            _MOVE_PREFIX + "--namespace names <org>/<namespace>, --buckets <first>-<last>, "
            "--to a shard",
            file=sys.stderr,
        )
        return 2
    if not pg.enabled():
        print(_MOVE_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.knowledge.app import content_move

        try:
            if args.dry_run:
                found = await content_move.plan(org, namespace, args.to, buckets)
                print(json.dumps(found, indent=2))
                return 0
            report = await content_move.move(
                org, namespace, args.to, buckets=buckets, backup=args.backup
            )
        except content_move.ShardRefused as e:
            print(_MOVE_PREFIX + str(e), file=sys.stderr)
            return 1
        print(json.dumps(report.as_dict(), indent=2))
        return 0

    orgs = () if args.dry_run else (org,)
    return run_connected(_run, orgs=orgs, org_free=reads("a dry run reads only"))


def _cmd_buckets(args: argparse.Namespace) -> int:
    from server.core import pg

    org, _, namespace = args.namespace.partition("/")
    if not org or not namespace or args.count < 1:
        print(
            _BUCKETS_PREFIX + "--namespace names <org>/<namespace>, --count a bucket count",
            file=sys.stderr,
        )
        return 2
    if not pg.enabled():
        print(_BUCKETS_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.core import content_directory
        from server.knowledge.app import content_writer

        try:
            if args.dry_run:
                found = await content_directory.org_entries(org, [namespace])
                if not found:
                    raise content_directory.ShardRefused(f"org {org} has no content namespace")
                ranges = await content_directory.bucket_plan(found[0], args.count)
            else:
                ranges = (await content_writer.change_buckets(org, namespace, args.count)).shards
        except content_directory.ShardRefused as e:
            print(_BUCKETS_PREFIX + str(e), file=sys.stderr)
            return 1
        shards = [{"first": r.first, "last": r.last, "shard": r.shard} for r in ranges]
        out = {"org": org, "namespace": namespace, "count": args.count, "shards": shards}
        print(json.dumps(out, indent=2))
        return 0

    orgs = () if args.dry_run else (org,)
    return run_connected(_run, orgs=orgs, org_free=reads("a dry run reads only"))


def _add_refusal(args: argparse.Namespace) -> str:
    """Why the arguments of `shard add` cannot run together, or ''."""
    if args.dedicated != bool(args.org):
        return "--dedicated names its --org, and a pooled shard names none"
    if (args.search or args.cloud_service) and not args.writer:
        return "--search and --cloud-service describe the warehouse --writer registers"
    if args.target_bytes < 0:
        return "--target-bytes is a size in bytes"
    if args.shard < 0:
        return "--shard is the id another cell gave the shard"
    return ""


def _cmd_shard_add(args: argparse.Namespace) -> int:
    from server.core import pg

    if why := _add_refusal(args):
        print(_ADD_PREFIX + why, file=sys.stderr)
        return 2
    if not pg.enabled():
        print(_ADD_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.knowledge.app import content_shard_add

        try:
            run = await content_shard_add.plan(
                args.warehouse,
                args.database,
                org=args.org,
                target_bytes=args.target_bytes,
                writer=args.writer,
                search=args.search,
                cloud_service=args.cloud_service,
                shard_id=args.shard,
            )
            if not args.dry_run:
                run = await content_shard_add.add(run)
        except content_shard_add.ShardRefused as e:
            print(_ADD_PREFIX + str(e), file=sys.stderr)
            return 1
        print(json.dumps(run.as_dict(), indent=2))
        return 0

    if args.org:
        return run_connected(_run, orgs=dry_run_orgs(args), org_free=reads("a dry run reads only"))
    why = "registers a pooled content shard, which any org's namespaces may be placed on"
    return run_connected(_run, org_free=reads(why) if args.dry_run else writes(why))


def _cmd_warehouse_set(args: argparse.Namespace) -> int:
    from server.core import pg

    if args.writer_replicas < 1:
        print(_WAREHOUSE_PREFIX + "--writer-replicas is 1 or more", file=sys.stderr)
        return 2
    if not pg.enabled():
        print(_WAREHOUSE_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.core import content_directory

        found = (await content_directory.registry()).warehouses.get(args.warehouse)
        if found is None:
            why = f"warehouse {args.warehouse} is not registered"
            print(_WAREHOUSE_PREFIX + why, file=sys.stderr)
            return 1
        try:
            if not args.dry_run:
                async with content_directory.writing() as w:
                    await content_directory.set_writer_replicas(
                        w, args.warehouse, args.writer_replicas
                    )
        except content_directory.ShardRefused as e:
            print(_WAREHOUSE_PREFIX + str(e), file=sys.stderr)
            return 1
        out = {
            "warehouse": args.warehouse,
            "writer_replicas": args.writer_replicas,
            "was": found.writer_replicas,
        }
        print(json.dumps(out, indent=2))
        return 0

    why = "records a content warehouse's writer replicas, which every org placed on it shares"
    return run_connected(_run, org_free=reads(why) if args.dry_run else writes(why))


def _cmd_cutover_check(_args: argparse.Namespace) -> int:
    from server.core import pg

    if not pg.enabled():
        print(_CHECK_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.knowledge.app import content_cutover_check

        refused = await content_cutover_check.refusals()
        print(json.dumps({"clean": not refused, "refusals": refused}, indent=2))
        return 1 if refused else 0

    return run_connected(_run, org_free=reads("reads what the content cutover would refuse"))


def _cmd_status(_args: argparse.Namespace) -> int:
    from server.core import pg

    if not pg.enabled():
        print(_STATUS_PREFIX + _NO_SHARDS, file=sys.stderr)
        return 2

    async def _run(_ch: Any) -> int:
        from server.knowledge.app import content_capacity

        print(json.dumps((await content_capacity.status()).as_dict(), indent=2, default=str))
        return 0

    return run_connected(_run, org_free=reads("reads the content shards' load"))

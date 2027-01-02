"""Namespace hygiene commands for the `loom` CLI: memory drops, namespace
gc and adopt, and erasure re-verify."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from server.auth import namespace_rows
from server.cli._apply import add_apply_flags
from server.cli._ch import OrgFree, check_mode_steps, dry_run_orgs, reads, run_connected, writes
from server.core import pg, pg_mirrors, pg_registry
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import as_aware_utc, end_of_second
from server.core.error_summary import error_summary
from server.core.usage_counters import RECALL_COUNT, usage_join
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX, REPLAY_PENDING_REASON

if TYPE_CHECKING:
    from server.erasure.store.rows import LedgerRow
    from server.erasure.store.steps_pg import LabelReach


def _bucket_client_installed() -> bool:
    """With a document bucket set, boto3 must be installed: an erasure or its
    census lists the bucket, and would otherwise stop partway on the import.
    Prints why and answers False when it is not."""
    from server.core import object_store

    try:
        object_store.require_client()
    except RuntimeError as e:
        print(f"loom: {e}", file=sys.stderr)
        return False
    return True


# ----------------------------------------------------------------------
# loom drops — memory ingest drop ledger (loom.memory_drops)
# ----------------------------------------------------------------------

_DROPS_SQL = """
SELECT stage, reason, sum(n) AS total, count() AS rows, max(ts) AS last_seen
FROM loom.memory_drops
WHERE namespace = {ns:String}
  AND ts > now() - INTERVAL {hours:UInt32} HOUR
  {org_clause}
GROUP BY stage, reason
ORDER BY total DESC, stage, reason
"""


async def _drops_summary(
    ch: Any, *, namespace: str, hours: int, org: str | None = None
) -> list[dict[str, Any]]:
    """Counts by (stage, reason) for one namespace over the last `hours`."""
    params: dict[str, Any] = {"ns": namespace, "hours": int(hours)}
    org_clause = ""
    if org:
        org_clause = "AND org = {org:String}"
        params["org"] = org
    sql = _DROPS_SQL.replace("{org_clause}", org_clause)
    rows = await ch.query_all(sql, params=params)
    return [dict(r) for r in rows]


def _format_drops(rows: list[dict[str, Any]], *, namespace: str, hours: int) -> str:
    if not rows:
        return f"no memory ingest drops recorded for namespace {namespace!r} in the last {hours}h"
    total = sum(int(r.get("total") or 0) for r in rows)
    lines = [
        f"memory ingest drops for namespace {namespace!r}, last {hours}h "
        f"({total} item(s) across {len(rows)} stage/reason pair(s)):",
        "",
        f"  {'stage':<20} {'reason':<18} {'items':>8}  last_seen",
    ]
    for r in rows:
        lines.append(
            f"  {str(r.get('stage', '')):<20} {str(r.get('reason', '')):<18} "
            f"{int(r.get('total') or 0):>8}  {r.get('last_seen', '')}"
        )
    lines.append("")
    lines.append(
        "details: SELECT * FROM loom.memory_drops WHERE namespace = '...' ORDER BY ts DESC"
    )
    return "\n".join(lines)


def _cmd_drops(args: argparse.Namespace) -> int:
    """Print the memory ingest drop ledger for a namespace, by stage/reason.

    Read-only. Every row is something the pipeline discarded, truncated or
    gave up on (see docs/operations/maintenance.md "Memory ingest drops").
    """

    async def _run(ch: Any) -> int:
        rows = await _drops_summary(
            ch, namespace=args.namespace, hours=int(args.hours), org=args.org or None
        )
        print(_format_drops(rows, namespace=args.namespace, hours=int(args.hours)))
        return 0

    return run_connected(_run, org_free=reads("reads"))


# ----------------------------------------------------------------------
# loom namespaces-gc — erase throwaway namespaces in one list-scoped saga
# ----------------------------------------------------------------------


def _gc_default_prefixes() -> tuple[str, ...]:
    """The bench prefixes: one list for the auto-register
    hook's `kind = 'bench'` stamp and this command's default scan."""
    from server.identity.app.namespace_autoregister import bench_prefixes

    return bench_prefixes()


async def _gc_candidates(
    ch: Any,
    *,
    org: str,
    prefixes: tuple[str, ...],
    idle_hours: int,
    include_registered: bool,
    explicit: tuple[str, ...] = (),
    exclude_prefixes: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Namespaces that look like finished bench runs: rows in loom.memory,
    a name under one of the prefixes (or named explicitly), no write for
    `idle_hours`, and — unless asked — no row in loom.namespaces (a
    registered namespace is somebody's, even when its name matches)."""
    if not prefixes and not explicit:
        return []
    params: dict[str, Any] = {"org": org, "idle": int(idle_hours)}
    params.update({f"p{i}": p for i, p in enumerate(prefixes)})
    # startsWith: a prefix is matched as literal text, `_` and `%` included.
    name_pred = " OR ".join(
        [f"startsWith(namespace, {{p{i}:String}})" for i in range(len(prefixes))]
        + (["namespace IN {explicit:Array(String)}"] if explicit else [])
    )
    if explicit:
        params["explicit"] = list(explicit)
    # A reuse set another run still reads (a paired A/B, a --namespaces-json
    # map) is fenced off by prefix, whatever its last write says.
    exclude_pred = ""
    for i, p in enumerate(exclude_prefixes):
        params[f"x{i}"] = p
        exclude_pred += f" AND NOT startsWith(namespace, {{x{i}:String}})"
    registered_pred = (
        ""
        if include_registered
        else (
            "AND namespace NOT IN "
            "(SELECT namespace FROM loom.namespaces FINAL WHERE org = {org:String})"
        )
    )
    # Explicit names are the operator's list: every row counts, live or
    # tombstoned, so a namespace whose first erasure tombstoned where it meant
    # to delete can be finished. Prefix scans stay
    # live-only — a tombstoned namespace is not a candidate, it is done.
    live_pred = "" if explicit else "AND tombstoned_at IS NULL"
    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        rows: list[dict[str, Any]] = await ch.query_all(
            f"""
            SELECT namespace, count() AS rows, max(created_at) AS last_write,
                   countIf({RECALL_COUNT} > 0) AS recalled_rows,
                   countIf(tombstoned_at IS NULL) AS live_rows
            FROM loom.memory FINAL
            {usage_join("org")}
            WHERE org = {{org:String}} {live_pred} AND ({name_pred})
              {registered_pred} {exclude_pred}
            GROUP BY namespace
            HAVING max(created_at) < now() - INTERVAL {{idle:UInt32}} HOUR
            ORDER BY last_write ASC
            """,
            params,
        )
    return rows


async def _gc_memoryless_explicit(
    ch: Any,
    *,
    org: str,
    names: tuple[str, ...],
    include_registered: bool,
    exclude_prefixes: tuple[str, ...],
) -> list[str]:
    """The explicitly named namespaces with no row at all in loom.memory,
    minus the registered ones (unless asked) and the excluded prefixes —
    the names `_gc_candidates` cannot see but may still hold side-table rows."""
    names = tuple(n for n in names if not any(n.startswith(p) for p in exclude_prefixes))
    if not names:
        return []
    params = {"org": org, "names": list(names)}
    present = {
        str(r["namespace"])
        for r in await ch.query_all(
            "SELECT DISTINCT namespace FROM loom.memory "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)}",
            params,
        )
    }
    if not include_registered:
        if pg.enabled():
            registered = await pg_registry.select(
                ("namespace",), "org = $1 AND namespace = ANY($2::text[])", org, list(names)
            )
        else:
            registered = await ch.query_all(
                "SELECT namespace FROM loom.namespaces FINAL "
                "WHERE org = {org:String} AND namespace IN {names:Array(String)}",
                params,
            )
        present |= {str(r["namespace"]) for r in registered}
    return [n for n in names if n not in present]


async def _parts_footprint(ch: Any) -> dict[str, tuple[int, int]]:
    rows = await ch.query_all(
        """
        SELECT table, count() AS parts, sum(rows) AS rows
        FROM system.parts
        WHERE database = currentDatabase()
          AND table IN ('memory', 'memory_embeddings', 'memory_versions')
          AND active
        GROUP BY table
        """
    )
    return {str(r["table"]): (int(r["parts"]), int(r["rows"])) for r in rows}


def _cmd_namespaces_gc(args: argparse.Namespace) -> int:
    """List — and with --erase, erase — throwaway namespaces.

    Dry-run by default. --erase submits ONE list-scoped erasure saga per
    batch (`scope_type=namespace_list`): one mutation per table for the whole
    batch, the residue census as the last step. Bench harnesses do this
    themselves at the end of a run; this command is for the backlog and for
    runs that died before cleanup.
    """
    if args.erase and not _bucket_client_installed():
        return 2
    prefixes = (
        tuple(args.prefix) if args.prefix else (() if args.namespace else _gc_default_prefixes())
    )
    explicit = tuple(args.namespace or ())

    async def _run(ch: Any) -> int:
        # One connection for the whole command: the erasure handler below reads
        # the same module-level client, so it stays connected until the sagas
        # and the after-footprint are done (a saga on a disconnected client
        # fails its first checkpoint insert).
        if args.erase:
            await check_mode_steps()
        if getattr(args, "worker_pass", False):
            return await _gc_worker_pass(ch, args, explicit=explicit)
        return await _gc_run(ch, args, prefixes=prefixes, explicit=explicit)

    # Without --erase it lists only: a read records no org.
    return run_connected(_run, orgs=(args.org,) if args.erase else ())


async def _gc_worker_pass(ch: Any, args: argparse.Namespace, *, explicit: tuple[str, ...]) -> int:
    """One pass of the namespace_gc worker, from the CLI:
    registered `kind = 'bench'` namespaces with live memory and no write for
    --idle-hours, narrowed to --org and any --namespace. Dry run unless
    --erase; the worker's own settings decide the batch unless overridden
    here, and --erase reaches the external backends unless --skip-external."""
    from server.identity.workers.namespace_gc import GcConfig, run_pass

    base = GcConfig.from_settings()
    cfg = GcConfig(
        idle_hours=int(args.idle_hours),
        batch=max(1, int(args.batch)),
        sagas_per_pass=base.sagas_per_pass if not explicit else 1_000,
        external=not bool(getattr(args, "skip_external", False)) if args.erase else base.external,
        org=args.org,
        namespaces=explicit,
        dry_run=not args.erase,
        requester=args.requester,
    )
    res = await run_pass(cfg, ch=ch)
    print(
        f"{res.candidates} registered bench namespace(s) in org {args.org!r} "
        f"idle>{args.idle_hours}h holding {res.candidate_rows} live rows"
    )
    for name in res.names[: int(args.show)]:
        print(f"  {name}")
    if len(res.names) > int(args.show):
        print(f"  … {len(res.names) - int(args.show)} more")
    if cfg.dry_run:
        if res.candidates:
            print("dry run — pass --erase to submit the erasure")
        return 0
    tail = f" stopped_on={res.stopped_on}" if res.stopped_on else ""
    print(f"sagas={res.sagas} erased={res.erased}{tail}")
    return 1 if res.stopped_on else 0


# loom namespaces-adopt — give the unregistered backlog an owner row
# ----------------------------------------------------------------------


def _cmd_namespaces_adopt(args: argparse.Namespace) -> int:
    """Insert registry rows for namespaces that hold live memory and have
    none. Dry run by default: lists every unregistered live
    namespace of --org with the kind it would get — `bench` under the bench
    prefixes (or under --prefix, or everything with --kind bench), else
    `memory` — and the owner (--owner). --apply writes the rows through the
    same builder `namespace.register` uses, retention_days 0, no ALTER.
    The namespace_gc worker then retires the bench ones as they are idle;
    the memory ones stay, owned."""

    async def _run(ch: Any) -> int:
        return await _adopt_run(ch, args)

    return run_connected(_run, orgs=dry_run_orgs(args))


async def _adopt_run(ch: Any, args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    import server.operations  # noqa: F401 — wires handlers before importing one
    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app.namespace import registry_row
    from server.identity.app.namespace_autoregister import (
        AUTO_REGISTER_TAG,
        AUTO_ROW_VERSION,
        classify_kind,
    )
    from server.identity.store import namespace_census

    rows = await namespace_census.unregistered_live(org=args.org, ch=ch)
    forced = tuple(args.prefix or ())
    if forced:
        rows = [r for r in rows if any(r.namespace.startswith(p) for p in forced)]
    if args.namespace:
        wanted = set(args.namespace)
        rows = [r for r in rows if r.namespace in wanted]

    def _kind(name: str) -> str:
        if args.kind:
            return str(args.kind)
        if forced:
            return "bench"
        return classify_kind(name)

    plan = [(r.namespace, _kind(r.namespace), r.live_rows) for r in rows]
    n_bench = sum(1 for _, k, _ in plan if k == "bench")
    print(
        f"{len(plan)} unregistered live namespace(s) in org {args.org!r}: "
        f"{n_bench} bench, {len(plan) - n_bench} memory; owner={args.owner!r}"
    )
    for name, kind, live in plan[: int(args.show)]:
        print(f"  {name:<48} kind={kind:<6} live_rows={live}")
    if len(plan) > int(args.show):
        print(f"  … {len(plan) - int(args.show)} more")
    if not plan or args.dry_run:
        if plan and args.dry_run:
            print("dry run — pass --apply to write the registry rows")
        return 0
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    batch = [
        registry_row(
            NamespaceRegisterInput(
                org=args.org,
                namespace=name,
                owner_email=args.owner,
                description=f"Adopted by namespaces-adopt ({args.owner}).",
                kind=kind,  # type: ignore[arg-type]
                tags=[AUTO_REGISTER_TAG, "adopted"] + (["bench"] if kind == "bench" else []),
                retention_days=0,
            ),
            None,
            now,
        )
        for name, kind, _ in plan
    ]
    for row in batch:
        row["updated_at"] = AUTO_ROW_VERSION  # an explicit row always wins
    for i in range(0, len(batch), 500):
        # Beside an autoregistration's: below any explicit row's version.
        await namespace_rows.write(args.org, batch[i : i + 500], autoregister=True, ch=ch)
    print(f"adopted {len(batch)} namespace(s); retention_days=0 on every row, no TTL altered")
    return 0


async def _gc_run(
    ch: Any, args: argparse.Namespace, *, prefixes: tuple[str, ...], explicit: tuple[str, ...]
) -> int:
    import json

    cands = await _gc_candidates(
        ch,
        org=args.org,
        prefixes=prefixes,
        idle_hours=int(args.idle_hours),
        include_registered=bool(args.include_registered),
        explicit=explicit,
        exclude_prefixes=tuple(args.exclude_prefix or ()),
    )
    # An explicit name is erased even when loom.memory has no rows for it: a
    # namespace whose memory rows are gone can still hold rows in the side
    # tables (embedding rows a worker re-emitted after the purge, say). Only
    # that case is re-added;
    # a name the scan dropped for being registered, excluded or not idle stays
    # dropped.
    known = {str(c["namespace"]) for c in cands}
    for name in await _gc_memoryless_explicit(
        ch,
        org=args.org,
        names=tuple(n for n in explicit if n not in known),
        include_registered=bool(args.include_registered),
        exclude_prefixes=tuple(args.exclude_prefix or ()),
    ):
        cands.append({"namespace": name, "rows": 0, "recalled_rows": 0, "last_write": None})
        known.add(name)
    total_rows = sum(int(c["rows"]) for c in cands)
    print(
        f"{len(cands)} candidate namespace(s) in org {args.org!r}, {total_rows} live rows "
        f"(prefixes={list(prefixes)}, idle>{args.idle_hours}h, "
        f"registered={'included' if args.include_registered else 'excluded'})"
    )
    for c in cands[: int(args.show)]:
        print(
            f"  {str(c['namespace']):<40} rows={int(c['rows']):>7} "
            f"recalled_rows={int(c['recalled_rows']):>5} last_write={c['last_write']}"
        )
    if len(cands) > int(args.show):
        print(f"  … {len(cands) - int(args.show)} more")
    if not cands or not args.erase:
        if cands and not args.erase:
            print("dry run — pass --erase to submit the erasure")
        return 0
    before = await _parts_footprint(ch)

    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.handlers import handle_erasure_request

    names = [str(c["namespace"]) for c in cands]
    batch = max(1, int(args.batch))
    erased = 0
    for i in range(0, len(names), batch):
        chunk = names[i : i + batch]
        out = await handle_erasure_request(
            ErasureRequestInput(
                org=args.org,
                scope_type="namespace_list",
                scope_value=json.dumps(
                    {
                        "namespaces": chunk,
                        "external": not bool(getattr(args, "skip_external", False)),
                    }
                ),
                external=not bool(getattr(args, "skip_external", False)),
                requester=args.requester,
            )
        )
        touched = {s.step: s.rows_affected for s in out.steps if s.rows_affected}
        print(
            f"erasure {out.erasure_id} {out.status}: {len(chunk)} namespace(s), "
            f"residue={out.residue_count}, rows per step={json.dumps(touched)}"
        )
        if out.status != "completed":
            print("stopping: the saga did not complete; see erasure.status", file=sys.stderr)
            return 1
        erased += len(chunk)

    after = await _parts_footprint(ch)
    for t in sorted(set(before) | set(after)):
        bp, br = before.get(t, (0, 0))
        ap, ar = after.get(t, (0, 0))
        print(f"  {t:<18} parts {bp:>5} → {ap:<5} rows {br:>9} → {ar}")
    print(f"erased {erased} namespace(s); the erasure ledger holds each saga")
    return 0


# ---------------------------------------------------------------------------
# loom erasure-re-verify
# ---------------------------------------------------------------------------


def _cmd_erasure_re_verify(args: argparse.Namespace) -> int:
    """Re-verify the sagas the ledger holds as `failed`, or with `--completed-since`
    instead the `completed` ones verified since then: the orphan row links, the event
    refs, the folded rows, the rows of the history of shared copies, the parse records,
    anchors and marks of documents, the lineage edges of mined decisions and the
    centroids of clustered document copies a rollout left (rules 14, 158, 202, 247, 253,
    296, 730 and 1302 of docs/architecture/rolling-upgrades.md), the rows of other
    namespaces an erased name's labels reach that a late write left (its rule on label
    entries an erasure replaced), the label heads (`loom.document_label_heads`) a saga, a
    label reach or a release of held documents by a build without their step left (its
    rule on the held list's label heads) and the read receipts that landed after their
    census (docs/architecture/read-receipts.md). For a saga whose steps name
    `chunk_ivf.delete` it counts the clustered copies that erasure may have left computed
    from erased vectors, and `--resume` re-centres each under its namespace's clusters
    lease, then deletes the scope's copy rows written before the census. With `--purge`,
    the completed sagas an older build may have tombstoned: the rows each one's scope
    holds stamped at or before its census (rule 249).

    Read-only by default: for every such saga, print the last step-named
    reason and a fresh residue census over its scope. `--resume` re-runs each
    from its checkpoint (the recovery worker stops at `max_attempts`; an
    operator does not) — `--skip-external` for a `namespace_list` saga whose
    external step is what keeps failing. `--orphan-graph` lists namespaces
    holding entity edges with no live memory and no live knowledge chunk: a
    saga that stopped before its graph step leaves them, and so do ordinary
    deletes, which keep edges. With `--erase` each batch leaves in one
    loom-only saga, restorable memories included. The closing line prints
    the deployment's orphaned entity vectors and orphan graph namespaces.
    """
    # Only a run that submits a saga needs the bucket client: a read-only one still
    # prints the table counts when a store cannot be read (`evidence_census`).
    if (args.resume or args.erase) and not _bucket_client_installed():
        return 2

    async def _run(ch: Any) -> int:
        # One connection for the whole command (see `_cmd_namespaces_gc`).
        if args.resume or args.erase:
            await check_mode_steps()
        return await _re_verify_run(ch, args)

    # --erase files erasures for rows already in this cell, which stay erasable.
    return run_connected(_run, org_free=_re_verify_org_free(args))


def _utc_instant(text: str) -> datetime:
    """An ISO timestamp as naive UTC, the ledger's own form; one without an offset is UTC."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text!r}") from e
    if at.tzinfo is not None:
        at = at.astimezone(UTC).replace(tzinfo=None)
    return at


def _re_verify_scope(row: Mapping[str, Any]) -> tuple[str, str | list[str], bool]:
    """(census scope_type, census scope_value, external) of a ledger row."""
    from server.erasure.domain.scopes import (
        census_scope_type,
        parse_external_flag,
        parse_namespace_list,
    )

    scope_type = str(row["scope_type"])
    scope_value = str(row["scope_value"])
    if scope_type == "namespace_list":
        return ("namespace", parse_namespace_list(scope_value), parse_external_flag(scope_value))
    return (census_scope_type(scope_type), scope_value, True)


def _held_user(scope_type: str, scope: str | Sequence[str]) -> str:
    """The user whose held documents a re-verify keeps (`beside_holds`); '' for a
    namespace scope."""
    return "" if scope_type == "namespace" else str(scope)


def _re_verify_input(row: Mapping[str, Any], *, skip_external: bool) -> Any:
    """The request the saga resumes with. `--skip-external` rewrites the
    `namespace_list` scope object (the ledger's copy wins over the field, so
    the flag must change there) and is refused for any other scope."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.domain.scopes import parse_namespace_list

    scope_type = str(row["scope_type"])
    scope_value = str(row["scope_value"])
    _st, _sv, external = _re_verify_scope(row)
    if skip_external:
        if scope_type != "namespace_list":
            raise ValueError("--skip-external applies to namespace_list sagas only")
        external = False
        scope_value = json.dumps(
            {"namespaces": parse_namespace_list(scope_value), "external": False}
        )
    # Ledger strings, validated against the model's literals at runtime.
    return ErasureRequestInput.model_validate(
        {
            "org": str(row["org"]),
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": str(row["requester"]),
            "urgency": str(row.get("urgency") or "normal"),
            "external": external,
        }
    )


async def _spellings_or_none(
    row: Mapping[str, Any], scope_type: str, scope_value: str | list[str]
) -> list[str] | None:
    """The spellings a user saga is counted under ([] for a namespace saga), or None, with
    the reason printed, when the directory cannot be read: the caller reports exit 1 and
    counts and deletes nothing for that saga."""
    from server.erasure.app.saga_steps import census_spellings

    try:
        return await census_spellings(str(row["org"]), scope_type, scope_value)
    except Exception as e:  # noqa: BLE001 — one saga's unread directory must not end the run
        where = f"{row['id']} {row['org']}/{row['scope_type']}"
        print(f"  {where}: directory unreadable ({error_summary(e)})")
        return None


async def _census_values_or_none(
    row: Mapping[str, Any], scope_type: str, scope_value: str | list[str]
) -> tuple[list[str], list[str]] | None:
    """The spellings and the entity person keys a user saga is counted under ([] each for
    a namespace saga), the keys of the person hashes its row pins, or None, with the store
    it could not read printed, when the directory or the entity hash key cannot be read:
    the caller reports exit 1 and counts and deletes nothing for that saga."""
    from server.erasure.app.saga_steps import census_contact_keys, pinning_in

    if (spellings := await _spellings_or_none(row, scope_type, scope_value)) is None:
        return None
    try:
        with pinning_in(row):
            keys = await census_contact_keys(str(row["org"]), scope_type, scope_value)
        return spellings, keys
    except Exception as e:  # noqa: BLE001 — one saga's unread entity key must not end the run
        where = f"{row['id']} {row['org']}/{row['scope_type']}"
        print(f"  {where}: contact keys unreadable ({error_summary(e)})")
        return None


async def _re_verify_completed(ch: Any, row: Mapping[str, Any], *, resume: bool) -> int:
    """A completed saga gets no second run: everything in its scope may have been written
    after it finished. These are counted (and with `resume`, deleted or rewritten): the
    row links an older build's erasure did not know, whose memory has no live row and no
    row written since the census, the read receipts and citation credits that landed after
    the census (`_late_tables`), the rows of the history of shared copies and the parse
    records, anchors, marks, links, drafts and turn maps of documents written before the
    census, the lineage edges written before it, and for a user the memories that name them
    as their verifier, the holder of their lock, who settled a conflict over them or the
    writer of a version of a memory not their own, from before it (`MEMORY_PRINCIPALS`),
    and the documents that name them as their publisher, protector or hidden-passage
    reviewer since before it (`PERSON_COLUMNS`), which an older build's erasure did not
    know either. So are the clustered copies an older build's erasure left without
    re-centring them (`_clusters_left`), for a namespace the rows of other namespaces its
    label names reach that its plan admits (`_label_reached_left`), and the label heads a
    saga left as a build without their step leaves them (`_label_heads_left`). 1 while any
    are left or a user saga's directory cannot be read, else 0. The checks run inside the
    removal path `erasure.request`, as quorum writes, and write no record: the erasure's
    own covers them."""
    from server.core import governance_journal
    from server.erasure.app.saga_steps import erased_scope
    from server.erasure.store import mutations as erasure_mutations

    org = str(row["org"])
    if row["scope_type"] in ("session", "speaker"):
        # Its checks are of tables a session or speaker saga never reaches.
        print(f"  {row['id']} {org}/{row['scope_type']} completed: nothing to re-check")
        return 0
    scope_type, scope_value, _external = _re_verify_scope(row)
    # The orphan links and a namespace's receipts and credits stop at the census time: what
    # the scope holds from then on is not the saga's. A user's stop at the recorded second.
    # Without a census time the namespace receipt step is the saga's own, which deletes
    # every receipt.
    cut = row["verified_at"]
    if cut is None:
        raise ValueError(f"erasure {row['id']} has no census time")
    spellings = await _spellings_or_none(row, scope_type, scope_value)
    if spellings is None:
        return 1
    print(f"  {row['id']} {org}/{row['scope_type']} completed")
    with (
        erasure_mutations.recorded_scope(row["requested_at"]),
        governance_journal.journalled_by("erasure.request"),
    ):
        # With the scope's mirrors, as the saga erased them.
        async with erased_scope(org, scope_type, scope_value, ch=ch) as scope:
            links = await _orphan_row_links_left(ch, org, scope_type, scope, cut, resume=resume)
            late = 0
            for table in _late_tables():
                late += await _late_rows_left(
                    ch, row, scope_type, scope, spellings, cut, resume=resume, table=table
                )
            history = await _shared_versions_left(ch, row, scope_type, scope, cut, resume=resume)
            living = await _living_documents_left(
                ch, row, scope_type, scope, spellings, cut, resume=resume
            )
            drafts = await _document_drafts_left(
                ch, row, scope_type, scope, spellings, cut, resume=resume
            )
            principals = await _principals_left(ch, row, scope_type, spellings, cut, resume=resume)
            people = await _document_people_left(
                ch, row, scope_type, scope, spellings, cut, resume=resume
            )
            lineage = await _decision_sources_left(ch, row, scope_type, scope, cut, resume=resume)
            turns = await _discussion_turns_left(
                ch, row, scope_type, scope, spellings, cut, resume=resume
            )
            clusters = await _clusters_left(ch, row, scope_type, scope, cut, resume=resume)
            reached = await _label_reached_left(row, scope_type, scope, resume=resume)
            heads = await _label_heads_left(ch, row, scope_type, scope, cut, resume=resume)
    left = (links, late, history, living, drafts, principals, people, lineage, turns)
    return int(any((*left, clusters, reached, heads)))


async def _label_reached_left(
    row: Mapping[str, Any], scope_type: str, scope: str | Sequence[str], *, resume: bool
) -> int:
    """The rows of other namespaces that a namespace saga's label names reach and its
    plan admits, still stored (`label_reach.residue`): a build whose census did not count
    them completed its saga beside a row a write stored after its step read what the name
    reaches, and any build beside one stored after its census. Counted, and with `resume`
    erased by the saga's own step under its plan. How many are left; none for another
    scope or a saga with no plan."""
    from server.erasure.app import label_reach
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store.rows import RequestRow

    if scope_type != "namespace":
        return 0
    org, request = str(row["org"]), cast(RequestRow, dict(row))

    async def count() -> int:
        counts = await label_reach.residue(org, scope, request)
        return sum(counts.values())

    found = await count()
    if not found or not resume:
        print(f"    rows other namespaces hold that the erased label names reach: {found}")
        return found
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope(label_reach.STEP),
        label_reach.request_scope(request),
    ):
        erased = await label_reach.erase_label_reached(org, scope)
    left = await count()
    print(
        "    rows other namespaces hold that the erased label names reach: "
        f"erased {erased}; left {left}"
    )
    return left


async def _label_heads_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The label heads (`loom.document_label_heads`) an erasure left as a build that had no
    `LABEL_HEADS_STEP` left them: for a saga that completed without that step, the
    scope's head rows whose document holds no row at that version; and for a namespace
    saga whose steps name `label_reach.STEP`, the same rows among those it reached in
    other namespaces of a label set its plan admits there, which such a build took whole
    through the document steps without their heads (`label_reach.admitted_reach`: from
    the label state at the incarnation of the erasure's recorded time, which outlives the
    rows the erasure deleted, as a rerun of the step finds them, so the check is never
    wider than the step). Only heads stamped at or before `cut`, the saga's census. A
    document written after the census keeps its head; so does one a legal hold keeps,
    which holds its row. A rerun of the step after the census by such a build's own
    `--resume` of this command takes whole a document written since with the erased
    name's label and leaves its head, which this check neither counts nor deletes.
    Counted, and with `resume` deleted, beside the documents a legal hold covers, under
    the heads' step's own name. How many are left."""
    from server.core.ch import decision_reads
    from server.erasure.app import label_reach
    from server.erasure.app.saga_steps import LABEL_HEADS_STEP
    from server.erasure.store.steps_pg import LabelReach

    steps = row.get("steps_completed") or ()
    left = 0
    if LABEL_HEADS_STEP not in steps:
        what = "an erasure without their step"
        left += await _heads_left(ch, row, scope_type, scope, None, what, cut=cut, resume=resume)
    if scope_type == "namespace" and label_reach.STEP in steps:
        with decision_reads():
            for n, r, admitted in await label_reach.admitted_reach(str(row["org"]), scope, row):
                kept = None if admitted is None else tuple(admitted)
                reach = LabelReach(tuple(r.label_set_ids), tuple(r.entries), kept)
                what = f"a label reach in {n}"
                left += await _heads_left(
                    ch, row, "namespace", [n], reach, what, cut=cut, resume=resume
                )
    return left


async def _heads_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    reach: LabelReach | None,
    what: str,
    *,
    cut: datetime,
    resume: bool,
) -> int:
    """The scope's label heads stamped at or before `cut`, the saga's census, whose
    document holds no row at that version, with `reach` those of the rows a label reach
    reached and its plan admits alone (`steps_memory.label_heads_left`): counted, and
    with `resume` deleted beside the documents a legal hold covers, under the saga's id
    and the heads' step's name. How many are left."""
    from server.erasure.app.saga_steps import LABEL_HEADS_STEP, beside_holds
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory

    org = str(row["org"])
    found = await steps_memory.label_heads_left(
        org, scope_type, scope, before=cut, reach=reach, ch=ch
    )
    if not found or not resume:
        print(f"    label heads {what} left: {found}")
        return found

    async def delete() -> int:
        return await steps_memory.delete_label_heads_left(
            org, scope_type, scope, before=cut, reach=reach, ch=ch
        )

    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope(LABEL_HEADS_STEP),
    ):
        deleted = await beside_holds(
            org, scope_type, scope, delete, user_id=_held_user(scope_type, scope), ch=ch
        )
    left = await steps_memory.label_heads_left(
        org, scope_type, scope, before=cut, reach=reach, ch=ch
    )
    print(f"    label heads {what} left: deleted {deleted}; left {left}")
    return left


# The `done` hold waits one read of `_released_heads_left` takes.
RELEASED_PAGE: Final = 10_000  # not a setting: wait rows one read answers


async def _released_heads_left(
    ch: Any, since: datetime, *, org: str | None, ids: Collection[str], resume: bool
) -> int:
    """The label heads a release of held documents left, as one a build with no
    `document_label_heads.delete` step runs: for every hold wait of a document scope
    whose release finished at or after `since` (`hold_waits.released_since`), of `ids`'
    erasures alone if any are named, the heads at its address, the user's alone for a
    user's erasure, whose document holds no row at that version. Driven by the wait rows,
    which outlive their saga's ledger row, whatever build completed the saga and whatever
    its steps. Counted per erasure and namespace, and with `resume` deleted
    (`_released_group_left`). 1 while any are left, else 0."""
    from server.erasure.store import hold_waits as waits_store

    groups = 0
    left = 0
    after: tuple[str, str, str, str] | None = None
    while True:
        page = await waits_store.released_since(
            since, org=org, after=after, limit=RELEASED_PAGE, ch=ch
        )
        by_group: dict[tuple[str, str, str, str], list[str]] = {}
        for w in page:
            if ids and w["erasure_id"] not in ids:
                continue
            user = str(w["user_id"]) if w["scope_type"] == "user_id" else ""
            key = (str(w["org"]), str(w["namespace"]), str(w["erasure_id"]), user)
            by_group.setdefault(key, []).append(str(w["source_uri"]))
        for (w_org, namespace, erasure_id, user), uris in by_group.items():
            groups += 1
            left += await _released_group_left(
                ch, w_org, namespace, erasure_id, user, uris, resume=resume
            )
        if len(page) < RELEASED_PAGE:
            break
        last = page[-1]
        after = (
            str(last["org"]),
            str(last["namespace"]),
            str(last["erasure_id"]),
            str(last["source_uri"]),
        )
    print(f"{groups} erasure namespace(s) whose held documents were released since {since}")
    return int(bool(left))


async def _released_group_left(
    ch: Any,
    org: str,
    namespace: str,
    erasure_id: str,
    user_id: str,
    source_uris: Sequence[str],
    *,
    resume: bool,
) -> int:
    """The label heads at the addresses an erasure's release finished in the namespace,
    the user's alone for a user's erasure (`user_id`), whose document holds no row at
    that version: counted, and with `resume` deleted beside the documents a legal hold
    covers, inside the removal path `erasure.request`, under the erasure's id and the
    release leg's name for the heads' step. How many are left."""
    from server.core import governance_journal
    from server.erasure.app.saga_steps import LABEL_HEADS_STEP, beside_holds
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory

    user = user_id or None
    found = await steps_memory.label_heads_left_at(org, namespace, source_uris, user_id=user, ch=ch)
    where = f"  {erasure_id} {org}/{namespace}" + (" (a user's)" if user else "")
    if not found or not resume:
        print(f"{where}: label heads a release left: {found}")
        return found

    async def delete() -> int:
        return await steps_memory.delete_label_heads_left_at(
            org, namespace, source_uris, user_id=user, ch=ch
        )

    scope_type, scope = ("user_id", user_id) if user else ("namespace", namespace)
    with (
        governance_journal.journalled_by("erasure.request"),
        erasure_mutations.saga_scope(erasure_id),
        erasure_mutations.step_scope(f"{erasure_mutations.RELEASE_STEP_PREFIX}{LABEL_HEADS_STEP}"),
    ):
        deleted = await beside_holds(org, scope_type, scope, delete, user_id=user_id, ch=ch)
    left = await steps_memory.label_heads_left_at(org, namespace, source_uris, user_id=user, ch=ch)
    print(f"{where}: label heads a release left: deleted {deleted}; left {left}")
    return left


# The copy step of a build before the re-centre: it deleted the copy rows under no
# clusters lease and re-centred no cluster. This build's step, `chunk_ivf.recentre`,
# re-centres first.
_UNCENTRED_COPY_STEP: Final = "chunk_ivf.delete"


async def _clusters_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The clustered document copies an erasure run by a build that did not re-centre
    (its saga completed `_UNCENTRED_COPY_STEP`) may have left computed from the vectors
    it erased: those of the saga's scope (of every namespace of the org, for a user)
    whose serving centroids were named before its census, and those that still hold a
    copy row of the scope written before it, which a split or an assignment beside that
    erasure could copy back. Counted, and with `resume` re-centred from the rows left,
    beside the documents a legal hold covers, then those rows deleted
    (`vector_ivf_maintenance.reverify`). How many are left; none for a saga whose copy
    step re-centred."""
    from server.erasure.app.saga_steps import beside_holds
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory
    from server.knowledge.app import vector_ivf_maintenance as upkeep

    if _UNCENTRED_COPY_STEP not in (row.get("steps_completed") or ()):
        return 0
    org = str(row["org"])
    namespaces = None
    if scope_type == "namespace":
        namespaces = [scope] if isinstance(scope, str) else list(scope)
        copies = steps_memory.chunk_ivf_of_namespaces(namespaces, before=cut)
    else:
        copies = steps_memory.chunk_ivf_of_user(str(scope), before=cut)

    async def delete(ns: str, model: str) -> int:
        return await steps_memory.delete_chunk_ivf(org, ns, model, copies)

    async def run(*, resume: bool) -> int:
        left = steps_memory.erasable(copies)  # inside `beside_holds`' filter, as the delete
        if resume:
            return await upkeep.reverify(org, namespaces, before=cut, left=left, delete=delete)
        return await upkeep.count_stale(org, namespaces, before=cut, left=left)

    found = await run(resume=False)
    if not found or not resume:
        print(f"    clustered copies to re-centre since the census: {found}")
        return found
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope("chunk_ivf.recentre"),
    ):
        await beside_holds(
            org,
            scope_type,
            scope,
            lambda: run(resume=True),
            user_id=_held_user(scope_type, scope),
            ch=ch,
        )
    left = await run(resume=False)
    print(f"    clustered copies to re-centre since the census: {found}; left {left}")
    return left


async def _living_documents_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The parse records, anchors, marks and links in the saga's scope written before its
    census, which an erasure run by a build with no step for them leaves: counted, and
    with `resume` deleted up to the census, so a document written since keeps its own.
    For a user, each key holding one of theirs loses every version before the census, so
    FINAL serves no other writer's older one. For a namespace, also the decision mark rows
    of other namespaces whose newest version names one of its decisions that holds no row
    (`resting_documents.erased_residue`), whatever that version's time: counted, and with
    `resume` scrubbed. The pages resting on what goes are queued to settle their decision
    marks before the writes, since a rerun after a failure finds no row naming them, and
    again after them with the touched documents, since an item served while the deletes
    run reads an edge they then delete; the anchor reconcile parses the touched documents
    still live again and observes the pages whose links were scrubbed. How many are
    left."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_living_documents
    from server.knowledge.app import anchor_reconcile, resting_documents

    org = str(row["org"])
    namespaces = (
        ([scope] if isinstance(scope, str) else list(scope)) if scope_type == "namespace" else []
    )

    async def count() -> int:
        return await steps_living_documents.count_before(
            org, scope_type, scope, spellings=spellings, verified_at=cut, ch=ch
        )

    async def residue() -> resting_documents.ErasedResidue:
        if not namespaces:
            return resting_documents.NO_RESIDUE
        return await resting_documents.erased_residue(org, namespaces, ch=ch)

    found, named = await count(), await residue()
    if not (found or named.rows) or not resume:
        print(f"    parse records, anchors, marks and links before the census: {found}")
        if namespaces:
            print(f"    decision marks naming an erased decision: {named.rows}")
        return found + named.rows
    from server.erasure.app.saga_steps import beside_holds

    documents: set[tuple[str, str]] = set()

    async def settle(pages: Collection[tuple[str, str]]) -> None:
        await anchor_reconcile.focus(org, documents=sorted(pages), live_only=True, settle=True)

    async def delete() -> int:
        if scope_type == "namespace":
            resting = await steps_living_documents.resting_pages_by_namespace(
                org, scope, before=cut, ch=ch
            )
            await settle(resting)
            n, docs = await steps_living_documents.delete_by_namespace(
                org, scope, before=cut, ch=ch
            )
        else:
            resting = await steps_living_documents.resting_pages_by_user(
                org, spellings, before=cut, ch=ch
            )
            await settle(resting)
            n, docs = await steps_living_documents.delete_by_user(org, spellings, before=cut, ch=ch)
        documents.update(docs | resting)
        return n

    deleted = scrubbed = 0
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope("living_documents.delete"),
    ):
        if found:
            # A document under legal hold keeps its rows, as the saga's step keeps them.
            deleted = await beside_holds(
                org, scope_type, scope, delete, user_id=_held_user(scope_type, scope), ch=ch
            )
        if named.rows:
            await settle(named.pages)
            scrubbed = await steps_living_documents.scrub_decision_addresses(
                org, named.pages, named.addresses, ch=ch
            )
        await settle(documents)
    left, left_named = await count(), (await residue()).rows
    print(
        f"    parse records, anchors, marks and links before the census: deleted {deleted};"
        f" left {left}"
    )
    if namespaces:
        print(
            f"    decision marks naming an erased decision: scrubbed {scrubbed}; left {left_named}"
        )
    return left + left_named


async def _decision_sources_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The lineage edges in the saga's scope written before its census, which an erasure
    run by a build with no step for the table leaves: counted, and with `resume` deleted
    or stamped by the saga's own step, bounded to those versions, so an edge written
    since keeps its own. A user's are found by the uploader the edges record, since that
    build deleted the documents. How many are left."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_lineage

    org = str(row["org"])

    async def count() -> int:
        return await steps_lineage.count_before(org, scope_type, scope, verified_at=cut, ch=ch)

    found = await count()
    if not found or not resume:
        print(f"    decision lineage edges before the census: {found}")
        return found
    if scope_type == "namespace":
        with (
            erasure_mutations.saga_scope(str(row["id"])),
            erasure_mutations.step_scope("decision_sources.delete"),
        ):
            deleted = await steps_lineage.delete_edges_by_namespace(org, scope, before=cut, ch=ch)
            deleted += await steps_lineage.scrub_cross_edges(org, scope, before=cut, ch=ch)
    else:
        with (
            erasure_mutations.saga_scope(str(row["id"])),
            erasure_mutations.step_scope("decision_sources.scrub"),
        ):
            deleted = await steps_lineage.scrub_user_edges(org, str(scope), before=cut, ch=ch)
    left = await count()
    print(f"    decision lineage edges before the census: deleted {deleted}; left {left}")
    return left


async def _discussion_turns_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The turn maps in the saga's scope written before its census, which an erasure run
    by a build with no step for them leaves: counted, and with `resume` deleted up to the
    census, so a map written since keeps its own versions. How many are left."""
    from server.erasure.app.saga_steps import beside_holds
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_discussion_turns

    org = str(row["org"])

    async def count() -> int:
        return await steps_discussion_turns.count_before(
            org, scope_type, scope, spellings=spellings, verified_at=cut, ch=ch
        )

    found = await count()
    if not found or not resume:
        print(f"    turn maps before the census: {found}")
        return found
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope(
            "discussion_turns.delete"
            if scope_type == "namespace"
            else "discussion_turns.delete_by_user"
        ),
    ):

        async def delete() -> int:
            if scope_type == "namespace":
                return await steps_discussion_turns.delete_by_namespace(
                    org, scope, before=cut, ch=ch
                )
            return await steps_discussion_turns.delete_by_user(org, spellings, before=cut, ch=ch)

        # A document under legal hold keeps its maps, as the saga's step keeps them.
        deleted = await beside_holds(
            org, scope_type, scope, delete, user_id=_held_user(scope_type, scope), ch=ch
        )
    left = await count()
    print(f"    turn maps before the census: deleted {deleted}; left {left}")
    return left


async def _re_verify_purge(ch: Any, row: Mapping[str, Any], *, resume: bool) -> int:
    """A completed saga an older build may have tombstoned: the rows of its scope stamped
    at or before its census are counted, and with `resume` deleted
    (`server/erasure/store/stamped.py`). What the scope holds from then on, served or
    stamped later, is not the saga's and stays. 1 while any are left, else 0."""
    from server.erasure.app.saga_steps import beside_holds, erased_scope
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import stamped

    org = str(row["org"])
    scope_type, scope_value, _external = _re_verify_scope(row)
    cut = row["verified_at"]
    if cut is None:
        raise ValueError(f"erasure {row['id']} has no census time")
    # With the scope's mirrors, as the saga erased them.
    async with erased_scope(org, scope_type, scope_value, ch=ch) as scope:
        found = await stamped.count_stamped(org, scope_type, scope, before=cut, ch=ch)
        left = {t.removeprefix("loom."): n for t, n in found.items() if n}
        print(
            f"  {row['id']} {org}/{row['scope_type']} completed: {sum(left.values())} "
            f"stamped by {cut} {json.dumps(left, sort_keys=True)}"
        )
        if not left or not resume:
            return 1 if left else 0
        # The saga's id names the deletes: a run repeated after its wait ran out finds one
        # still pending and waits for it.
        with (
            erasure_mutations.saga_scope(str(row["id"])),
            erasure_mutations.step_scope("stamped.delete"),
        ):
            # A document under legal hold keeps its rows, as the saga's steps keep them.
            deleted = await beside_holds(
                org,
                scope_type,
                scope,
                lambda: stamped.delete_stamped(org, scope_type, scope, before=cut, ch=ch),
                user_id=_held_user(scope_type, scope),
                ch=ch,
            )
        found = await stamped.count_stamped(org, scope_type, scope, before=cut, ch=ch)
    print(f"    deleted {deleted}; left {sum(found.values())}")
    return 1 if any(found.values()) else 0


async def _document_drafts_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The document draft versions in the saga's scope written before its census, which an
    erasure run by a build with no step for them leaves: counted, and with `resume`
    deleted up to the census, so a draft changed since keeps its newer versions. For a
    user, each draft one of whose earlier versions names them loses every version before
    the census. How many are left."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_living_documents

    org = str(row["org"])

    async def count() -> int:
        return await steps_living_documents.count_drafts_before(
            org, scope_type, scope, spellings=spellings, verified_at=cut, ch=ch
        )

    found = await count()
    if not found or not resume:
        print(f"    document drafts before the census: {found}")
        return found
    from server.erasure.app.saga_steps import beside_holds

    async def delete() -> int:
        if scope_type == "namespace":
            return await steps_living_documents.delete_drafts_by_namespace(
                org, scope, before=cut, ch=ch
            )
        return await steps_living_documents.delete_drafts_by_user(org, spellings, before=cut, ch=ch)

    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope("document_drafts.delete"),
    ):
        # A document under legal hold keeps its drafts, as the saga's step keeps them.
        deleted = await beside_holds(
            org, scope_type, scope, delete, user_id=_held_user(scope_type, scope), ch=ch
        )
    left = await count()
    print(f"    document drafts before the census: deleted {deleted}; left {left}")
    return left


async def _principals_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """For a user saga, the memory versions of any writer that name the user as the
    principal of an act on the memory from before its census (their verifier, the holder of
    their lock, who settled a conflict over it, the writer of a version of a memory not
    their own, judged now: one the saga left as the user's own and another principal revised
    since is that principal's), which an erasure run by a build with no
    `memory_principals.scrub` leaves: counted, and with `resume` rewritten under the saga's
    steps, in the Postgres authority's heads and rows first, as the steps do: a head still
    naming the user would carry the name into the next version written from it. How many
    are left; 0 for a namespace, whose memories are erased whole."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory, steps_pg

    if scope_type == "namespace":
        return 0
    org = str(row["org"])

    async def count() -> int:
        counts = await steps_memory.count_principals(org, spellings, before=cut, ch=ch)
        return sum(counts.values())

    found = await count()
    what = "memories naming the user as verifier, lock holder, resolver or writer before the census"
    if not resume:
        print(f"    {what}: {found}")
        return found
    rewritten = 0
    if found:
        with erasure_mutations.saga_scope(str(row["id"])):
            with erasure_mutations.step_scope("pg_memory_principals.scrub"):
                await steps_pg.scrub_pg_principals(org, spellings, before=cut)
            with erasure_mutations.step_scope("memory_principals.scrub"):
                rewritten = await steps_memory.scrub_principals_by_user(
                    org, spellings, before=cut, ch=ch
                )
    left = await count() if found else 0
    print(f"    {what}: rewrote {rewritten}; left {left}")
    return left


async def _document_people_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """For a user saga, the document versions of any writer that name the user, before
    its census, as the person who published them from a draft, protected them or chose
    their hidden passages (`PERSON_COLUMNS`), and under the Postgres authority the heads
    and owed rows that name the user so. They are counted, and with `resume` rewritten
    under the saga's `document_people.scrub`, the heads and owed rows first, as the step
    does: a head still naming the user would carry the name into the next version
    written from it. Then, on every `resume`, the saga's copy step takes the user's
    namespaces out of a `loom authority migrate` pre-copy. ClickHouse's rewrite runs
    through `beside_holds`, and its count leaves out the held documents that rewrite
    keeps: those ClickHouse lists as held, and those at the addresses of
    `held_by_address`, a document held only through a head committed in Postgres and not
    yet published among them. The Postgres count and rewrite leave out, by address, the
    held documents this saga waits on and those a version ClickHouse stores still names
    the user on with a name set before the census (`held_by_address`). The held scope
    is read at two times: once before the first count, for that count's filter, and
    with `resume`, when it finds a document, once before the rewrites
    (`steps_held.held_scope`, under the command's spellings), for the filter of the
    Postgres rewrite, the scope ClickHouse's rewrite runs beside and the recount's
    filter by address: without the Postgres authority there is no such filter, and the
    recount takes nothing from that read. ClickHouse's count also reads the held
    namespaces itself, at each count (`count_document_people_before`). So a held
    document both stores name the user on at the read before the rewrites keeps the
    name in both, and a run after its hold is released counts and rewrites it.
    The line's `rewrote` adds ClickHouse's versions and the values rewritten in
    Postgres, one per person column of a head or owed row, so it can be larger than the
    count. How many are left; 0 for a namespace, whose documents are erased whole."""
    from server.erasure.app.saga_steps import (
        DOCUMENT_PEOPLE_STEP,
        beside_holds,
        count_pg_document_people_beside_holds,
        forget_copy_by_user,
        held_by_address,
        scrub_pg_document_people_beside_holds,
    )
    from server.erasure.domain.held_scope import DocFilter, HeldScope
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_held, steps_living_documents

    if scope_type == "namespace":
        return 0
    org, user = str(row["org"]), _held_user(scope_type, scope)

    async def by_address(scope_read: HeldScope | None = None) -> DocFilter | None:
        return await held_by_address(
            org,
            "user_id",
            user,
            erasure_id=str(row["id"]),
            spellings=spellings,
            names_before=cut,
            held=scope_read,
            ch=ch,
        )

    async def count(held: DocFilter | None) -> int:
        versions = await steps_living_documents.count_document_people_before(
            org, spellings, verified_at=cut, kept=() if held is None else held.docs, ch=ch
        )
        return versions + await count_pg_document_people_beside_holds(
            org, spellings, held, before=cut
        )

    held = await by_address()
    found = await count(held)
    if not resume:
        print(f"    documents naming the user before the census: {found}")
        return found

    async def scrub() -> int:
        return await steps_living_documents.scrub_document_people(org, spellings, before=cut, ch=ch)

    rewritten = 0
    if found:
        # One read of the user's held documents for both rewrites and the recount's filter
        # by address: a held document both stores name the user on at this read keeps the
        # name in both.
        scope_read = await steps_held.held_scope(
            org, "user_id", user, user_id=user, spellings=spellings, ch=ch
        )
        held = await by_address(scope_read)
        with (
            erasure_mutations.saga_scope(str(row["id"])),
            erasure_mutations.step_scope(DOCUMENT_PEOPLE_STEP),
        ):
            rewritten = await scrub_pg_document_people_beside_holds(
                org, spellings, held, before=cut
            )
            rewritten += await beside_holds(
                org,
                scope_type,
                scope,
                scrub,
                user_id=user,
                held=scope_read,
                spellings=spellings,
                ch=ch,
            )
    # Even with ClickHouse clean: a run after this step failed has nothing left to rewrite,
    # and the copy may still hold the name.
    await forget_copy_by_user(org, str(scope))
    left = await count(held) if found else 0
    print(f"    documents naming the user before the census: rewrote {rewritten}; left {left}")
    return left


async def _shared_versions_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    cut: datetime,
    *,
    resume: bool,
) -> int:
    """The rows of the history of shared copies in the saga's scope stamped before its
    census, which an erasure run by a build with no step for the table leaves: counted,
    and with `resume` deleted by the saga's own `shared_versions.delete` step, bounded
    to those versions. How many are left."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory

    org = str(row["org"])

    async def count() -> int:
        return await steps_memory.count_shared_versions_before(
            org, scope_type, scope, verified_at=cut, ch=ch
        )

    if not resume:
        found = await count()
        print(f"    shared_versions before the census: {found}")
        return found
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.step_scope("shared_versions.delete"),
    ):
        if scope_type == "namespace":
            deleted = await steps_memory.delete_shared_versions_by_namespace(
                org, scope, before=cut, ch=ch
            )
        else:
            deleted = await steps_memory.delete_shared_versions_by_user(
                org, str(scope), before=cut, ch=ch
            )
    # The recount decides what is left, as for the receipts.
    left = await count() if deleted else 0
    print(f"    shared_versions before the census: deleted {deleted}; left {left}")
    return left


async def _orphan_row_links_left(
    ch: Any, org: str, scope_type: str, scope: str | Sequence[str], cut: datetime, *, resume: bool
) -> int:
    """The orphan row links in scope, counted and with `resume` deleted: how many are left."""
    from server.erasure.store import steps_graph

    orphans = await steps_graph.count_orphan_row_links(
        org, scope_type, scope, verified_at=cut, ch=ch
    )
    found = {t.split(".", 1)[-1]: n for t, n in orphans.items() if n}
    print(f"    orphan row links: {sum(found.values())} {json.dumps(found, sort_keys=True)}")
    if not found or not resume:
        return sum(found.values())
    deleted = await steps_graph.delete_orphan_row_links(
        org, scope_type, scope, verified_at=cut, ch=ch
    )
    left = await steps_graph.count_orphan_row_links(org, scope_type, scope, verified_at=cut, ch=ch)
    print(f"    deleted {deleted}; left {sum(left.values())}")
    return sum(left.values())


@dataclass(frozen=True)
class _LateTable:
    """A table whose rows a completed erasure's scope can gain after its census, re-verified
    by the saga's own bounded step: printed as `name`, deleted under the step `step`."""

    name: str
    step: str
    count: Callable[..., Awaitable[int]]
    delete_ns: Callable[..., Awaitable[int]]
    delete_user: Callable[..., Awaitable[int]]


def _late_tables() -> tuple[_LateTable, ...]:
    """The read receipts and the citation credits, whose rows a reader or citer still at
    work writes after the census. Built when a run reads them."""
    from server.erasure.store import steps_ledgers as steps

    return (
        _LateTable(
            "read_receipts",
            "read_receipts.delete",
            steps.count_late_read_receipts,
            steps.delete_read_receipts_by_namespace,
            steps.delete_read_receipts_by_user,
        ),
        _LateTable(
            "citation_credits",
            "citation_credits.delete",
            steps.count_late_citation_credits,
            steps.delete_citation_credits_by_namespace,
            steps.delete_citation_credits_by_user,
        ),
    )


async def _late_rows_left(
    ch: Any,
    row: Mapping[str, Any],
    scope_type: str,
    scope: str | Sequence[str],
    spellings: Sequence[str],
    cut: datetime,
    *,
    resume: bool,
    table: _LateTable,
) -> int:
    """The saga's rows of `table` that landed after its census, counted and with `resume`
    deleted by the saga's own step, bounded: how many are left."""
    from server.erasure.store import mutations as erasure_mutations

    org = str(row["org"])

    async def count() -> int:
        return await table.count(
            org, scope_type, scope, spellings=spellings, verified_at=cut, ch=ch
        )

    if not resume:
        found = await count()
        print(f"    late {table.name}: {found}")
        return found
    # The saga's id and step name the mutation: a run repeated after its wait ran out
    # finds its delete still pending and waits for it.
    with erasure_mutations.saga_scope(str(row["id"])), erasure_mutations.step_scope(table.step):
        if scope_type == "namespace":
            deleted = await table.delete_ns(org, scope, before=cut, ch=ch)
        else:
            deleted = await table.delete_user(org, spellings, up_to_recorded=True, ch=ch)
    # The recount decides what is left, not the wait: a row that landed after the delete was
    # sent is still stored when its mutation ends.
    left = await count() if deleted else 0
    print(f"    late {table.name}: deleted {deleted}; left {left}")
    return left


# When the saga's last `erasure.failed` audit row was written, under the session's namespace
# (`saga.audit_namespace`): the export closes a failed run's start by that row's time
# (`restore_carry._SESSIONS_OPEN`).
_LAST_FAILED_AUDIT = (
    "SELECT max(ts) AS at FROM loom.audit_log WHERE org = {org:String} AND namespace = "
    "{ns:String} AND event_type = 'erasure.failed' "
    "AND JSONExtractString(subject, 'erasure_id') = {id:String}"
)


async def _session_resume_from(ch: Any, row: Mapping[str, Any]) -> datetime | None:
    """When a resume of the failed session saga `row` may start, or None when it may now.
    The export closes the failed run's start only once a receipt's census is later than
    the run's `erasure.failed` audit row by more than the erasure ledger's clock bound
    (`restore_carry._SESSIONS_OPEN`). The saga writes that row after its failed ledger row,
    in that second or a later one, so the wait runs from the later of the two: the row's
    checkpoint, stored to the second and read as its end, and the audit row's time. This
    process takes the resume's census, so its clock is read against both. The audit row's
    read is a decision statement, with sequential consistency: the saga may have written
    the row through another replica."""
    from server.erasure.app.ledger_reads import CENSUS_AFTER_START_S
    from server.erasure.app.saga import audit_namespace

    if row["scope_type"] != "session":
        return None
    after = end_of_second(as_aware_utc(row["last_checkpoint_at"]))
    namespace = audit_namespace("session", str(row["scope_value"]))
    params = {"org": str(row["org"]), "ns": namespace, "id": str(row["id"])}
    with sequential_reads(), decision_reads():
        failed = await ch.query_one(_LAST_FAILED_AUDIT, params=params) or {}
    if (failed_at := as_aware_utc(failed.get("at"))) is not None:
        after = max(after, failed_at)
    at = after + timedelta(seconds=CENSUS_AFTER_START_S)
    return at if at > datetime.now(UTC) else None


async def _re_verify_speaker(row: Mapping[str, Any], *, resume: bool) -> int:
    """A failed speaker saga: its residue now (its own census, never the evidence
    census), and with `resume` a run again of the steps that census or the last one
    reopens. 1 while residue is left, or while the census fails with a Loom error (the
    entity hash key or its lease unavailable, the person's entity rows past a plan
    bound), which counts and deletes nothing for that saga; else 0."""
    from server.core.errors import LoomServerError
    from server.erasure.app import speaker_saga
    from server.erasure.app.saga import input_from_ledger_row, request_row_template, run_saga
    from server.erasure.store import census as erasure_census
    from server.erasure.store import mutations as erasure_mutations

    org, erasure_id = str(row["org"]), str(row["id"])
    run = await speaker_saga.start_run(org, erasure_id, str(row["scope_value"]), row)
    # The receipts and ledger rows count up to the second the erasure was recorded in.
    try:
        with erasure_mutations.recorded_scope(row["requested_at"]):
            residue = await speaker_saga.speaker_residue(run)
    except LoomServerError as e:  # one saga's census must not end the run
        print(f"  {erasure_id} {org}/speaker: census failed ({error_summary(e)})")
        return 1
    done = set(row.get("steps_completed") or [])
    print(f"  {erasure_id} {org}/speaker attempts={row['attempts']} steps_done={len(done)}")
    print(f"    last: {str(row.get('failure_reason') or '')[:160]}")
    print(f"    residue now: {sum(residue.values())} {json.dumps(residue, sort_keys=True)}")
    if not resume:
        return 1 if residue else 0
    last = erasure_census.parse_residue(row.get("residue"))
    reopen = (
        erasure_census.steps_to_reopen(residue, "speaker")
        | erasure_census.steps_to_reopen(last, "speaker")
    ) & done
    input_obj = input_from_ledger_row(row)
    out = await run_saga(
        input=input_obj,
        row=request_row_template(
            erasure_id=erasure_id,
            input=input_obj,
            actor=row["actor"],
            requested_at=row["requested_at"],
            attempts=int(row["attempts"]) + 1,
            mirror_marked=bool(row.get("mirror_marked")),
            reference=str(row.get("reference") or ""),
            detail=str(row.get("detail") or ""),
        ),
        erasure_id=erasure_id,
        requested_at=row["requested_at"],
        previously_completed=done - reopen,
        residue=residue,
        resumes_abandoned=str(row.get("failure_reason") or "").startswith(ABANDONED_REASON_PREFIX),
    )
    print(
        f"    resumed → {out.status}: residue={out.residue_count} "
        f"{json.dumps(out.residue or {}, sort_keys=True)}"
        + (f" reason={out.failure_reason[:160]}" if out.failure_reason else "")
    )
    return 0 if out.status == "completed" else 1


async def _re_verify_failed(
    ch: Any, row: Mapping[str, Any], *, resume: bool, skip_external: bool
) -> int:
    """Re-verify one failed saga: print its fresh census and, with `resume`, run the saga
    again from it. 1 while a replay is pending, when its scope or census cannot be read,
    when residue or an unread store is left, or when the resumed saga did not complete."""
    from server.erasure.app import label_reach
    from server.erasure.app.saga_steps import erased_scope
    from server.erasure.store import census as erasure_census
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store.rows import RequestRow

    if row.get("failure_reason") == REPLAY_PENDING_REASON:
        # A `loom reconcile` replay that did not finish: a census of its scope counts
        # the user's writes made after the erasure, and a resume would delete them.
        # Or an erasure the reconcile holds back for a legal hold, which its run
        # after the hold is placed again replays or requeues, or a later erasure of
        # the same scope ends when it completes.
        print(f"  {row['id']} {row['org']}/{row['scope_type']}: {REPLAY_PENDING_REASON}")
        return 1
    if row["scope_type"] == "speaker":
        return await _re_verify_speaker(row, resume=resume)
    scope_type, scope_value, _external = _re_verify_scope(row)
    values = await _census_values_or_none(row, scope_type, scope_value)
    if values is None:
        return 1
    spellings, contact_keys = values
    with erasure_mutations.recorded_scope(row["requested_at"]):
        async with erased_scope(str(row["org"]), scope_type, scope_value, ch=ch) as scope:
            census, unread = await erasure_census.evidence_census(
                str(row["org"]),
                scope_type,
                scope,
                ch=ch,
                spellings=spellings,
                contact_keys=contact_keys,
            )
            if scope_type == "namespace":
                # The rows of other namespaces its names reach that its plan admits, as
                # its census counts them, so a resume runs their step again.
                request = cast(RequestRow, dict(row))
                try:
                    census |= await label_reach.residue(str(row["org"]), scope, request)
                except Exception as e:  # noqa: BLE001 — reported as unread; later sagas are still listed
                    unread["label_reached"] = e
            scope_names = len(erasure_mutations.namespaces_of(scope))
    residue = {t.removeprefix("loom."): n for t, n in census.items() if n}
    done = list(row.get("steps_completed") or [])
    print(
        f"  {row['id']} {row['org']}/{row['scope_type']} attempts={row['attempts']} "
        f"steps_done={len(done)} scope={scope_names} name(s)"
    )
    print(f"    last: {str(row.get('failure_reason') or '')[:160]}")
    print(f"    residue now: {sum(residue.values())} {json.dumps(residue, sort_keys=True)}")
    for store, error in unread.items():
        print(f"    {store}: could not be read ({error_summary(error)})")
    if resume:
        from server.erasure.app.saga import request_row_template, run_saga

        try:
            input_obj = _re_verify_input(row, skip_external=skip_external)
        except ValueError as e:
            print(f"    not resumed: {e}", file=sys.stderr)
            return 1
        if (resume_from := await _session_resume_from(ch, row)) is not None:
            print(
                "    not resumed: the export reads a failed session run as finished only "
                "by a census more than a minute after it (`loom restore-carry export`): "
                f"run it again from {resume_from.isoformat()}",
                file=sys.stderr,
            )
            return 1
        # The owners of every table the fresh census, or the ledger's for a store it
        # could not read, found rows in run again, checkpointed or not (`run_saga`).
        last = erasure_census.parse_residue(row.get("residue"))
        abandoned = str(row.get("failure_reason") or "").startswith(ABANDONED_REASON_PREFIX)
        out = await run_saga(
            input=input_obj,
            row=request_row_template(
                erasure_id=str(row["id"]),
                input=input_obj,
                actor=row["actor"],
                requested_at=row["requested_at"],
                attempts=int(row["attempts"]) + 1,
                mirror_marked=bool(row.get("mirror_marked")),
                reference=str(row.get("reference") or ""),
                detail=str(row.get("detail") or ""),
            ),
            erasure_id=str(row["id"]),
            requested_at=row["requested_at"],
            previously_completed=set(done),
            residue={**last, **census},
            resumes_abandoned=abandoned,
        )
        touched = {s.step: s.rows_affected for s in out.steps if s.rows_affected}
        skipped = sum(1 for s in out.steps if "skipped" in (s.notes or ""))
        print(
            f"    resumed → {out.status}: residue={out.residue_count} "
            f"{json.dumps(out.residue, sort_keys=True)} rows per step={json.dumps(touched)} "
            f"skipped={skipped} ran={len(out.steps) - skipped}"
            + (f" reason={out.failure_reason[:160]}" if out.failure_reason else "")
        )
        return 0 if out.status == "completed" else 1
    return 1 if residue or unread else 0


async def _re_verify_run(ch: Any, args: argparse.Namespace) -> int:
    from server.erasure.store import health as erasure_health
    from server.erasure.store import ledger as erasure_ledger
    from server.erasure.store import stamped

    rc = 0
    rows: Sequence[LedgerRow]
    # --completed-since and --purge take the completed sagas instead of the failed ones.
    completed = bool(args.completed_since) or args.purge
    if completed and args.skip_external:
        # A completed saga is not resumed, so the flag would be ignored.
        print(
            "--skip-external applies to failed sagas only, not --completed-since or --purge",
            file=sys.stderr,
        )
        return 2
    if args.purge:
        rows = await erasure_ledger.list_completed_requests(
            since=args.completed_since or datetime(1970, 1, 1), org=args.org or None, ch=ch
        )
        rows = [r for r in rows if stamped.may_have_tombstoned(r, completed=True)]
        label = "completed saga(s) an older build may have tombstoned"
    elif completed:
        rows = await erasure_ledger.list_completed_requests(
            since=args.completed_since, org=args.org or None, ch=ch
        )
        label = f"saga(s) completed since {args.completed_since}"
    else:
        rows = await erasure_ledger.list_failed_requests(org=args.org or None, ch=ch)
        label = "failed saga(s)"
    wanted = set(args.id or ())
    if wanted:
        rows = [r for r in rows if str(r["id"]) in wanted]
    if not args.orphan_graph or rows or wanted:
        print(f"{len(rows)} {label}" + (f" in org {args.org!r}" if args.org else ""))
    for row in rows:
        if args.purge:
            rc = max(rc, await _re_verify_purge(ch, row, resume=bool(args.resume)))
            continue
        if completed:
            rc = max(rc, await _re_verify_completed(ch, row, resume=bool(args.resume)))
            continue
        rc = max(
            rc,
            await _re_verify_failed(
                ch, row, resume=bool(args.resume), skip_external=bool(args.skip_external)
            ),
        )
    if completed and not args.purge:
        # The heads a release of held documents left, by the wait rows, which outlive the
        # ledger rows of their sagas.
        rc = max(
            rc,
            await _released_heads_left(
                ch,
                args.completed_since,
                org=args.org or None,
                ids=wanted,
                resume=bool(args.resume),
            ),
        )

    if args.orphan_graph:
        if not args.org:
            print("--orphan-graph needs --org", file=sys.stderr)
            return 2
        orphans = await erasure_health.orphan_graph_namespaces(org=args.org, ch=ch)
        edges = sum(int(o["edges"]) for o in orphans)
        print(
            f"{len(orphans)} namespace(s) in org {args.org!r} hold {edges} entity edges "
            "with no live memory and no live knowledge chunk"
        )
        for o in orphans[: int(args.show)]:
            print(f"  {str(o['namespace']):<40} edges={int(o['edges']):>7}")
        if len(orphans) > int(args.show):
            print(f"  … {len(orphans) - int(args.show)} more")
        if orphans and args.erase:
            from server.erasure.api.erasure import ErasureRequestInput
            from server.erasure.app.handlers import handle_erasure_request

            names = [str(o["namespace"]) for o in orphans]
            batch = max(1, int(args.batch))
            for i in range(0, len(names), batch):
                chunk = names[i : i + batch]
                out = await handle_erasure_request(
                    ErasureRequestInput(
                        org=args.org,
                        scope_type="namespace_list",
                        scope_value=json.dumps({"namespaces": chunk, "external": False}),
                        external=False,
                        requester=args.requester,
                    )
                )
                touched = {s.step: s.rows_affected for s in out.steps if s.rows_affected}
                print(
                    f"erasure {out.erasure_id} {out.status}: {len(chunk)} namespace(s), "
                    f"residue={out.residue_count}, rows per step={json.dumps(touched)}"
                )
                if out.status != "completed":
                    print(
                        "stopping: the saga did not complete; see erasure.status",
                        file=sys.stderr,
                    )
                    return 1
        elif orphans:
            print(
                "deleted, cleared and expired memories and deleted documents keep their edges, "
                "so the list can hold namespaces nobody asked to erase; --erase deletes every "
                "one, its restorable memories and graph history included"
            )

    gauges = await erasure_health.integrity_counts(ch=ch)
    print(
        f"gauges: orphan_entity_vectors={gauges['orphan_entity_vectors']} "
        f"orphan_graph_namespaces={gauges['orphan_graph_namespaces']}"
    )
    return rc


def _add_namespace_hygiene_parsers(sub: Any) -> None:
    """The ledger and cleanup subcommands: `drops`, `namespaces-gc` and
    `erasure-re-verify`."""
    p_drops = sub.add_parser(
        "drops",
        help="Print the memory ingest drop ledger (loom.memory_drops) for a "
        "namespace, by stage/reason — what the pipeline discarded, truncated "
        "or gave up on.",
    )
    p_drops.add_argument("--namespace", required=True, help="Namespace to summarise")
    p_drops.add_argument("--org", default="", help="Limit to one org")
    p_drops.add_argument("--hours", type=int, default=24, help="Look-back window (default 24)")
    p_drops.set_defaults(func=_cmd_drops)

    p_nsgc = sub.add_parser(
        "namespaces-gc",
        help="List (default) or erase throwaway namespaces — finished bench runs "
        "under the bench prefixes that nobody registered and nobody "
        "has written to for --idle-hours — in one list-scoped erasure saga per "
        "batch.",
    )
    p_nsgc.add_argument("--org", required=True, help="Org whose namespaces to scan")
    p_nsgc.add_argument(
        "--prefix",
        action="append",
        help="Namespace prefix (repeatable); default: LOOM_NAMESPACE_BENCH_PREFIXES",
    )
    p_nsgc.add_argument(
        "--namespace",
        action="append",
        help="An explicit namespace (repeatable); counted whether its rows are live or "
        "tombstoned, so a half-erased namespace can be finished",
    )
    p_nsgc.add_argument(
        "--exclude-prefix",
        action="append",
        help="Never touch namespaces under this prefix (repeatable): a reuse set another run reads",
    )
    p_nsgc.add_argument(
        "--idle-hours", type=int, default=24, help="No write for this long (default 24)"
    )
    p_nsgc.add_argument(
        "--include-registered",
        action="store_true",
        help="Also erase namespaces that have a loom.namespaces row",
    )
    p_nsgc.add_argument(
        "--erase", action="store_true", help="Submit the erasure (default: dry run)"
    )
    p_nsgc.add_argument(
        "--skip-external",
        action="store_true",
        help="Loom tables only: skip the external backends (Langfuse traces, "
        "ClickStack OTel rows), which erase per namespace and fail closed",
    )
    p_nsgc.add_argument("--batch", type=int, default=200, help="Namespaces per saga (default 200)")
    p_nsgc.add_argument("--show", type=int, default=20, help="Candidates to print (default 20)")
    p_nsgc.add_argument("--requester", default="cli:namespaces-gc")
    p_nsgc.add_argument(
        "--worker-pass",
        action="store_true",
        help="Run one pass of the namespace_gc worker instead of the prefix scan: "
        "registered kind=bench namespaces with live memory and no "
        "write for --idle-hours; --namespace narrows it; dry run unless --erase",
    )
    p_nsgc.set_defaults(func=_cmd_namespaces_gc)

    p_erv = sub.add_parser(
        "erasure-re-verify",
        help="Re-verify failed erasure sagas: print each one's last "
        "step-named reason and a fresh residue census (default, read-only); "
        "--resume re-runs them from their checkpoint past the recovery worker's "
        "attempts budget; --orphan-graph lists namespaces whose entity graph "
        "outlived their memories and documents, which ordinary deletes leave too, "
        "and --erase deletes them, restorable memories included.",
    )
    p_erv.add_argument("--org", default="", help="Limit to one org (required for --orphan-graph)")
    p_erv.add_argument("--id", action="append", help="Only this erasure id (repeatable)")
    p_erv.add_argument(
        "--resume",
        action="store_true",
        help="Re-run each failed saga from its steps_completed checkpoint; with "
        "--completed-since or --purge, delete what that mode counts",
    )
    p_erv.add_argument(
        "--skip-external",
        action="store_true",
        help="With --resume, on namespace_list sagas: loom tables only, skip the external "
        "backends whose step kept failing (the ledger's scope object is rewritten)",
    )
    p_erv.add_argument(
        "--completed-since",
        type=_utc_instant,
        metavar="ISO_TIMESTAMP",
        help="Re-verify the completed sagas whose census ran at or after this time, not "
        "the failed ones (UTC unless it names an offset): after a rollout, the erasures "
        "the previous build ran, and any erasure whose census a read receipt or citation "
        "credit landed after. "
        "Eleven things are counted: their orphan row links (entity_triple_rows, "
        "entity_edge_rows, entity_type_rows, memory_event_refs and memory_folds rows whose "
        "memory has no live row and no row written since the census); the read receipts "
        "and citation credits that landed after the census (a namespace's stamped before "
        "the second the census finished in, a user's stamped up to the second the erasure "
        "was recorded in); "
        "the shared_versions rows of the scope stamped before that second; the "
        "document_parses, document_anchors, document_open_marks, document_marks, "
        "document_mark_events, document_links and document_link_targets rows of the scope "
        "written before the census, and for a namespace the decision marks elsewhere that "
        "name one of its erased decisions; the document_drafts versions, the "
        "decision_sources lineage edges and the discussion_turns rows of the scope written "
        "before the census; and for a user, the memories of any writer that name them as "
        "their verifier, the holder of their lock or who settled a conflict over them, or "
        "as the writer of a version of a memory not their own, from before the census, and "
        "the document versions of any writer, with the Postgres authority's heads and owed "
        "rows, that name them as publisher, protector or hidden-passage reviewer before it; "
        "for a saga whose steps name chunk_ivf.delete, the clustered document copies "
        "that erasure may have left computed from erased vectors; and for a saga whose "
        "steps name no document_label_heads.delete, the scope's document_label_heads rows "
        "stamped before the census whose document holds no row at that version, for a saga "
        "whose steps name label_reached.erase the same rows among those it reached in "
        "other namespaces and its plan admits, and, at the addresses of every held "
        "document whose release finished since then (read from the hold waits), the rows "
        "whose document holds no row at that version. "
        "A build without those steps left them; --resume deletes them, rewrites to "
        "<erased> a user named on a memory or in a document, and re-centres each "
        "clustered copy from the rows left, one namespace at a time under its clusters "
        "lease, then deletes the scope's copy rows written before the census",
    )
    p_erv.add_argument(
        "--purge",
        action="store_true",
        help="Re-verify the completed sagas an older build may have tombstoned (with "
        "--completed-since, those whose census ran since then): count the rows of each "
        "one's scope stamped at or before its census; --resume deletes them, and nothing "
        "written since",
    )
    p_erv.add_argument(
        "--orphan-graph",
        action="store_true",
        help="List namespaces holding entity edges with no live memory and no live knowledge "
        "chunk: an erasure that stopped before its graph step, or a namespace whose memories "
        "and documents were all deleted, cleared or expired (deletes keep edges)",
    )
    p_erv.add_argument(
        "--erase",
        action="store_true",
        help="With --orphan-graph: delete every listed namespace in loom-only namespace_list "
        "sagas, its restorable memories and graph history included",
    )
    p_erv.add_argument("--batch", type=int, default=200, help="Namespaces per saga (default 200)")
    p_erv.add_argument("--show", type=int, default=20, help="Orphan namespaces to print")
    p_erv.add_argument("--requester", default="cli:erasure-re-verify")
    p_erv.set_defaults(func=_cmd_erasure_re_verify)


def _add_namespaces_adopt_parser(sub: Any) -> None:
    """The `namespaces-adopt` subcommand."""
    p_adopt = sub.add_parser(
        "namespaces-adopt",
        help="Give namespaces that hold live memory and no registry row an owner row: "
        "kind=bench under the bench prefixes, else memory; "
        "retention_days 0, no TTL. Dry run unless --apply.",
    )
    p_adopt.add_argument("--org", required=True, help="Org whose namespaces to adopt")
    p_adopt.add_argument("--owner", required=True, help="owner_email to write on every adopted row")
    p_adopt.add_argument(
        "--prefix",
        action="append",
        help="Only namespaces under this prefix (repeatable); they are adopted as bench",
    )
    p_adopt.add_argument("--namespace", action="append", help="An explicit namespace (repeatable)")
    p_adopt.add_argument(
        "--kind", choices=("bench", "memory"), help="Force the kind on every adopted row"
    )
    add_apply_flags(p_adopt, writes="write the rows")
    p_adopt.add_argument("--show", type=int, default=30, help="Namespaces to print (default 30)")
    p_adopt.set_defaults(func=_cmd_namespaces_adopt)


def _re_verify_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.resume or args.erase:
        return writes("re-verifies and files erasures of this cell's rows")
    return reads("re-verifies erasures of this cell's rows")

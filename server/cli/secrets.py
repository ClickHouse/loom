"""`loom secrets`: the deployment's stored credentials, signing keys and audit key.

`loom secrets reseal` seals every stored value again under the current seal root, the
root the server seals under: the sealing root (LOOM_SEALING_SECRET, or the root
LOOM_SEALING_KMS_KEY unwraps) once one is configured and every replica opens it, else
LOOM_JWT_SECRET. A previous root (LOOM_JWT_SECRET_PREVIOUS, LOOM_SEALING_SECRET_PREVIOUS)
can then be removed. A removed repository's leftover fetch token and a removed tracker
source's leftover password are written empty instead, and never listed as ones to enter
again. `--check-open` asks whether every stored value opens under a sealing root, the
check the next release's upgrade runs. `loom secrets rotate --audit-key` makes a new
audit key.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Final

from server.cli._ch import OrgFree, reads, run_connected, writes
from server.cli.signing_keys import publish_later
from server.core.sealed_columns import FEED_NOT_CHECKED, STORED, STORED_PG, SealedColumn

# STORED's tables the Postgres authority holds in Postgres alone: those STORED_PG lists, and
# oauth_state, whose sessions' refresh grants are read there and lapse unresealed
# (`_pg_grants`).
_IN_POSTGRES = frozenset({c.table for c in STORED_PG} & {c.table for c in STORED}) | {
    "loom.oauth_state"
}
# STORED's entry of the sessions' refresh grants, whose purpose and column the rows
# `_pg_grants` reads hold too.
_GRANTS = next(c for c in STORED if c.table == "loom.oauth_state")
# not a setting: rows per transaction of a one-off operator command
_PG_BATCH = 500
# not a setting: bounds the doctor's diagnostic read of every stored value
_SCAN_MAX = 100_000
# The refusals of a reseal whose target is the sealing root.
SET_ROOT_FIRST: Final = "set LOOM_SEALING_SECRET or LOOM_SEALING_KMS_KEY first"
NOT_UNWRAPPED: Final = "the key manager did not unwrap LOOM_SEALING_KMS_KEY"
FLEET_NOT_READY: Final = (
    "a replica still runs a build that cannot open values sealed under the sealing root; "
    "finish the rollout first"
)
# The roots a value may be under for a release that opens stored values under the sealing
# roots alone.
_SEALING_ROOTS: Final = frozenset({"sealing", "sealing_previous"})


def _keys(table: str) -> tuple[str, ...]:
    """The columns that name one row of `table`, to name a row whose value opens with
    neither root."""
    return next(c.key for c in (*STORED, *STORED_PG) if c.table == table)


def _analysis_lease(ch: Any) -> Any:
    from server.insights.app.analysis import lease

    return lease(ch)


@contextlib.asynccontextmanager
async def _assistant_lease(ch: Any) -> AsyncIterator[None]:
    from server.core import leases
    from server.core.ch import statement_timeout

    # Retained provisioning credentials still need root-key rotation. Taking the
    # same lease protects a mixed fleet without starting a retired runtime.
    async with leases.cluster_lease("assistant.service", ttl_s=60, wait_s=120, ch=ch):
        with statement_timeout(leases.statement_bound(60)):
            yield


def _hold_key_lease(ch: Any) -> contextlib.AbstractAsyncContextManager[None]:
    from server.core import sealed_keys
    from server.knowledge.app.screening import HOLD_KEY

    # The first write that holds a value draws the key under this lease.
    return sealed_keys.lease(HOLD_KEY, wait_s=120, ch=ch)


def _entity_key_lease(ch: Any) -> contextlib.AbstractAsyncContextManager[None]:
    from server.core import sealed_keys
    from server.memory.app.entity_key import KEY

    # A boot or the first entity write draws the key under this lease.
    return sealed_keys.lease(KEY, wait_s=120, ch=ch)


# The rows a boot or a first write writes under a cluster lease, which the reseal takes too
# (the audit key's own reseal takes its lease, `audit_keys.reseal`).
_LEASED = {
    "loom.analysis_secrets": _analysis_lease,
    "loom.assistant_service": _assistant_lease,
    "loom.knowledge_hold_key": _hold_key_lease,
    "loom.entity_hash_key": _entity_key_lease,
}


class NotTheRoot(RuntimeError):
    pass


class ModelChangePending(RuntimeError):
    """A model change, pending or failed, refuses a reseal; nothing was written."""


async def _refuse_pending_model_change(ch: Any) -> None:
    """A pending model change, failed included, rewrites its configuration row from one
    read earlier (a rebuild step, a retry, a discard copying its parent's envelope),
    which would put back what the reseal replaced. Read in order: a replica that has not
    seen the pending row would let the reseal through."""
    from server.core.ch import sequential_reads
    from server.insights.domain.provider_setup import pending_configuration
    from server.insights.store.provider_configuration import configurations

    with sequential_reads():
        pending = pending_configuration(await configurations(ch=ch))
    if pending is None:
        return
    if pending["state"] == "failed":
        raise ModelChangePending(
            "not resealed: a failed model change is pending; retry or discard it in Admin > "
            "Models, then the next upgrade, or `loom secrets reseal`, reseals"
        )
    raise ModelChangePending(
        "not resealed: a model change is under way; the next upgrade, or `loom secrets "
        "reseal` once it has finished, reseals"
    )


def _sealed_in(raw: str, path: tuple[str, ...]) -> tuple[Any, Any, str]:
    """The column value's parsed document, the node in it that holds the sealed value at
    `path`, and that value ('' when it holds none); for `path` () the value itself, in no
    document."""
    if not path:
        return None, None, raw
    try:
        doc = json.loads(raw or "{}")
    except ValueError:
        return None, None, ""
    node = doc
    for key in path[:-1]:
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, dict) or not isinstance(node.get(path[-1]), str):
        return None, None, ""
    return doc, node, node[path[-1]]


def _resealed_value(raw: str, path: tuple[str, ...], purpose: str) -> tuple[str | None, bool]:
    """The column value sealed again under the current seal root (None: nothing to
    rewrite), and whether its sealed value opens with any root."""
    from server.core.secrets_at_rest import resealed, unseal

    doc, node, sealed = _sealed_in(raw, path)
    if not sealed:
        return None, True
    new = resealed(purpose, sealed)
    if new is None:
        return None, bool(unseal(purpose, sealed, warn=False))
    if node is None:
        return new, True
    node[path[-1]] = new
    return json.dumps(doc, sort_keys=True), True


async def _check_previous(ch: Any) -> bool:
    """LOOM_JWT_SECRET_PREVIOUS must be the root this deployment recorded (before
    the publish) or LOOM_JWT_SECRET (after it): a mistyped one would reseal
    nothing and let the old root be dropped with the values only it opens.
    False when no root is recorded, so nothing could be checked; True with no
    previous signing root, which no value's loss could be blamed on."""
    from server.auth import pg_keyring
    from server.auth.keyring import ROOT_KID, records_root
    from server.core import pg
    from server.settings import settings

    if not settings.jwt_secret_previous:
        return True
    if pg.enabled():
        recorded = await pg_keyring.root_record(ROOT_KID)
    else:
        row = await ch.query_one(
            "SELECT sealed_key FROM loom.signing_keys FINAL WHERE kid = 'default'"
        )
        recorded = str(row["sealed_key"]) if row else ""
    if recorded and not any(
        records_root(recorded, str(s)) for s in (settings.jwt_secret, settings.jwt_secret_previous)
    ):
        raise NotTheRoot(
            "LOOM_JWT_SECRET_PREVIOUS is not the root this deployment recorded; nothing was written"
        )
    return bool(recorded)


async def reseal_all(
    ch: Any, *, dry_run: bool
) -> tuple[dict[str, int], dict[str, int], dict[str, list[str]], bool]:
    """Per table and column: how many values opened only with a root other than the
    current seal root (and were written again, unless `dry_run`), how many removed rows'
    leftovers no such root opens were written empty, and the keys of the rows whose value
    opens with no root (lost before this rotation: re-enter them). The last item says
    whether the previous root was checked against the recorded one; without that, a value
    no root opens may mean a wrong previous root."""
    from server.core import audit_keys, mode_steps, pg, pg_code_repos
    from server.core.secrets_at_rest import sealed_root, target_root

    await _refuse_pending_model_change(ch)
    if pg.enabled():
        # Until the boot copies the tokens and the audit keys into Postgres, ClickHouse
        # holds them: a reseal that skipped them would leave the copied ones sealed under
        # the previous root.
        await mode_steps.ready(pg_code_repos.STEP)
        await mode_steps.ready(audit_keys.STEP)
    checked = await _check_previous(ch)
    counts: dict[str, int] = {}
    cleared: dict[str, int] = {}
    lost: dict[str, list[str]] = {}
    settled = {target_root(), "none"}
    for entry in STORED:
        table, column, purpose = entry.table, entry.column, entry.purpose
        if pg.enabled() and table in _IN_POSTGRES:
            continue  # `reseal_postgres` reseals it
        registry = await _reseal_registry(table, column, purpose, dry_run=dry_run, ch=ch)
        if registry is not None:
            n, missing = registry
            counts[f"{table}.{column}"] = n
            if missing:
                lost[f"{table}.{column}"] = missing
            continue
        async with contextlib.AsyncExitStack() as held:
            if table in _LEASED:
                # One writer of the row at a time, reading the newest copy.
                from server.core.ch import own_write_reads

                await held.enter_async_context(_LEASED[table](ch))
                held.enter_context(own_write_reads())
            rows = await ch.query_all(
                f"SELECT * FROM {table} FINAL WHERE {column} != ''"
                + (f" AND {entry.where}" if entry.where else "")
            )
            out = []
            unopened: list[str] = []
            leftovers = 0
            for row in rows:
                if entry.clear_retired and not row["active"]:
                    # No build reads a removed repository's token or tracker source's
                    # password (an N-1 removal still copies it): clear it, whichever root
                    # opens it, and never ask for it again. One under the current seal
                    # root or none is no value still to move, and is counted apart.
                    new: str | None = ""
                    leftovers += sealed_root(purpose, str(row[column])) in settled
                else:
                    new, opens = _resealed_value(str(row[column]), entry.path, purpose)
                    if not opens:
                        unopened.append("/".join(str(row[k]) for k in entry.key))
                if new is not None:
                    # The lowest version above the one read: an edit written
                    # meanwhile (at the server's clock) stays the newer row.
                    out.append({**row, column: new, "version": int(row["version"]) + 1})
            counts[f"{table}.{column}"] = len(out) - leftovers
            if leftovers:
                cleared[f"{table}.{column}"] = leftovers
            if unopened:
                lost[f"{table}.{column}"] = unopened
            if out and not dry_run:
                await ch.insert(table, out, settings={"async_insert": 0})
    return counts, cleared, lost, checked


async def reseal_postgres(*, dry_run: bool) -> tuple[dict[str, int], dict[str, list[str]]]:
    """`STORED_PG`'s values that open only with the previous root, sealed again (unless
    `dry_run`): per table and column how many, and the keys of the rows neither root opens.
    Each table is walked in pages of `_PG_BATCH` rows in key order, each page read and its
    changes written in one transaction, so a run holds one page, and one cut short keeps the
    pages it wrote. A row is written only while it still holds the value read, so an edit
    made meanwhile, sealed under the new root, stands. Nothing without the Postgres
    authority."""
    from server.core import pg

    counts: dict[str, int] = {}
    lost: dict[str, list[str]] = {}
    if not pg.enabled():
        return counts, lost
    for entry in STORED_PG:
        n, unopened = await _reseal_pg_table(
            entry.table, entry.key, entry.column, entry.path, entry.purpose, entry.where, dry_run
        )
        counts[f"{entry.table}.{entry.column}"] = n
        if unopened:
            lost[f"{entry.table}.{entry.column}"] = unopened
    return counts, lost


async def _reseal_pg_table(
    table: str,
    keys: tuple[str, ...],
    column: str,
    path: tuple[str, ...],
    purpose: str,
    row_filter: str,
    dry_run: bool,
) -> tuple[int, list[str]]:
    from server.core import pg, pg_code_repos

    named = ", ".join(f"{k}::text AS {k}" for k in keys)
    # Each key as text, so '' is below every key (a uuid's text sorts as the uuid does).
    texts = ", ".join(f"{k}::text" for k in keys)
    cursor = ", ".join(f"${i}" for i in range(1, len(keys) + 1))
    page_sql = (
        f"SELECT {named}, {column} FROM {table} WHERE ({texts}) > ({cursor}) "
        f"AND {column} <> ''"
        + (f" AND {row_filter}" if row_filter else "")
        + f" ORDER BY {texts} LIMIT {_PG_BATCH}"
    )
    match = " AND ".join(f"{k}::text = ${i}" for i, k in enumerate(keys, start=1))
    n = len(keys)
    update = f"UPDATE {table} SET {column} = ${n + 1} WHERE {match} AND {column} = ${n + 2}"
    count = 0
    unopened: list[str] = []
    after: tuple[str, ...] = ("",) * len(keys)
    while True:
        async with pg.transaction() as conn:
            rows = await conn.fetch(page_sql, *after)
            changes: list[tuple[str, ...]] = []
            for row in rows:
                key = tuple(str(row[k]) for k in keys)
                new, opens = _resealed_value(str(row[column]), path, purpose)
                if not opens:
                    unopened.append("/".join(key))
                if new is not None:
                    changes.append((*key, new, str(row[column])))
            if changes and not dry_run:
                await conn.executemany(update, changes)
                if table == pg_code_repos.TABLE:
                    # A process reads a registry row again only once its org is marked:
                    # until then one that could not open the old token fetches with none.
                    await pg_code_repos.mark_orgs(conn, [org for org, *_ in changes])
        count += len(changes)
        if len(rows) < _PG_BATCH:
            return count, unopened
        after = tuple(str(rows[-1][k]) for k in keys)


async def _reseal_registry(
    table: str, column: str, purpose: str, *, dry_run: bool, ch: Any
) -> tuple[int, list[str]] | None:
    """The tables a physical erasure can delete from are resealed row by row under their
    own leases: how many were resealed and the keys neither root opens, or None for a
    table resealed in one scan. Under the Postgres authority the document-source registry
    and its push setup are Postgres rows, and the rows the first boot's copy left in
    ClickHouse are resealed too (`_reseal_clickhouse`)."""
    from server.core import pg

    if table == "loom.audit_keys":
        from server.core import audit_keys

        return await audit_keys.reseal(dry_run=dry_run, ch=ch)
    if table == "loom.connected_accounts":
        from server.knowledge.app.connected_accounts import reseal_registry as reseal_accounts

        return await reseal_accounts(column, purpose, dry_run=dry_run, ch=ch)
    if table == "loom.query_history_sources":
        from server.knowledge.app.query_history_sources import reseal_registry as reseal_history

        return await reseal_history(dry_run=dry_run, ch=ch)
    if table == "loom.live_sources":
        from server.live.app.sources import reseal_registry as reseal_live

        return await reseal_live(dry_run=dry_run, ch=ch)
    if table == "loom.knowledge_sources" and column == "approval_enc":
        # Every raw version, under each source's lease, bound to its exact scope.
        from server.knowledge.app import crawl_reseal

        found = await crawl_reseal.approvals(dry_run=dry_run, ch=ch)
    elif table == "loom.knowledge_sources" and pg.enabled():
        # Each row written only while it holds the value read, so neither an edit nor an
        # owner's deletion made meanwhile is undone.
        found = await _reseal_pg_table(table, _keys(table), column, (), purpose, "", dry_run)
    elif table == "loom.knowledge_sources":
        return await _reseal_clickhouse(table, column, purpose, dry_run=dry_run, ch=ch)
    elif table == "loom.knowledge_source_push":
        # This registry is physically erased. Its writer fence and re-read
        # under the source lease prevent a scanned row from reviving it.
        from server.knowledge.app.source_push import reseal_registry

        found = await reseal_registry(dry_run=dry_run, ch=ch)
    else:
        return None
    if not pg.enabled():
        return found
    # The frozen ClickHouse rows stay openable, so that a boot after a Postgres restore to
    # before its copy passed copies them again with values the current root opens. A frozen
    # value neither root opens is not listed: no request reads it, and entering the
    # credential again writes the Postgres row.
    frozen, _ = await _reseal_clickhouse(table, column, purpose, dry_run=dry_run, ch=ch)
    return found[0] + frozen, found[1]


async def _reseal_clickhouse(
    table: str, column: str, purpose: str, *, dry_run: bool, ch: Any
) -> tuple[int, list[str]]:
    """Owner erasure deletes registry rows physically, so each row is resealed under its
    namespace's source lease from a re-read: a row erased since the scan is left, and any
    other is resealed from its newest version. A row the scan read under the current seal
    root needs nothing and takes no lease, so a reseal with nothing to move costs one read.
    A push setup's row is re-read and written under its namespace's push writer fence too,
    which the push setup's erasure takes. A lease held past its wait answers `OVERLOADED`
    and stops the reseal; run it again. How many were resealed, and the keys of those
    neither root opens."""
    from server.core.ch import sequential_reads
    from server.core.lease_writes import fenced
    from server.core.secrets_at_rest import under_target
    from server.knowledge.app.sources import sources_lease
    from server.knowledge.domain.source_push import writer_lease_name

    keys = _keys(table)
    k = keys[-1]
    scanned = await ch.query_all(
        f"SELECT org, namespace, {k}, {column} FROM {table} FINAL "
        f"WHERE {column} != '' ORDER BY org, namespace, {k}"
    )
    count = 0
    lost: list[str] = []
    for seen in scanned:
        if under_target(purpose, str(seen[column])):
            continue
        key = {"org": seen["org"], "ns": seen["namespace"], k: seen[k]}
        async with contextlib.AsyncExitStack() as held:
            await held.enter_async_context(sources_lease(seen["org"], seen["namespace"], ch=ch))
            uncertain = None
            if table == "loom.knowledge_source_push":
                lease = writer_lease_name(seen["org"], seen["namespace"])
                uncertain = await held.enter_async_context(fenced(lease, ch=ch))
            with sequential_reads():
                row = await ch.query_one(
                    f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} "
                    f"AND namespace = {{ns:String}} AND {k} = {{{k}:String}} LIMIT 1",
                    params=key,
                )
            # Under the lease this read is the newest row, so it is resealed whatever wrote
            # it since.
            if row is None or not row[column]:
                continue
            new, opens = _resealed_value(str(row[column]), (), purpose)
            if not opens:
                lost.append("/".join(str(row[c]) for c in keys))
            if new is None:
                continue
            count += 1
            if not dry_run:
                # The lease orders this write after every other write of the row.
                if uncertain is not None:
                    uncertain(True)
                await ch.insert(
                    table,
                    [{**row, column: new, "version": int(row["version"]) + 1}],
                    settings={"async_insert": 0},
                )
                if uncertain is not None:
                    uncertain(False)
    return count, lost


# The sign-in state keys that can hold a sealed IdP refresh token: a code, a device grant,
# an approval or a link (`oauth_store`); a session's key or a mark holds nothing sealed.
_SEALING_KEYS = ("code:", "device:", "pending:")


async def in_flight(ch: Any) -> tuple[int, int]:
    """Sign-ins in flight in Keeper (in Postgres under the Postgres authority) whose IdP
    refresh token opens only with the previous root: how many, and when the last expires
    (epoch seconds). Not resealed: the request holding the value it read would lose its
    own compare-and-set to the rewrite. They live minutes."""
    from server.core import pg

    if pg.enabled():
        return await _pg_in_flight()
    rows = await ch.query_all(
        "SELECT value, expires_at FROM loom.oauth_signin_state WHERE expires_at > toUInt32(now())"
    )
    n, last = 0, 0
    for row in rows:
        if _sealed_under_previous(row["value"]):
            n, last = n + 1, max(last, int(row["expires_at"]))
    return n, last


async def _pg_in_flight() -> tuple[int, int]:
    """`in_flight` under Postgres: the unexpired keys of `_SEALING_KEYS`' kinds, read by key
    prefix a page at a time, each page counted as it arrives."""
    from server.auth import claims

    n, last = 0, 0
    for prefix in _SEALING_KEYS:
        after = ""
        while True:
            page = await claims.live_under(prefix, after, _PG_BATCH)
            for row in page:
                if _sealed_under_previous(row["value"]):
                    n, last = n + 1, max(last, int(row["expires_at"]))
            if len(page) < _PG_BATCH:
                break
            after = page[-1]["claim_key"]
    return n, last


async def _pg_grants(limit: int | None = None) -> AsyncIterator[dict[str, Any]]:
    """Under the Postgres authority, the unexpired sessions' refresh grants holding an
    identity provider token, at most `limit` of them, read a page at a time in the order of
    their own index; none under ClickHouse-only, where `STORED` reads them."""
    from server.auth import pg_oauth_store
    from server.core import pg

    if not pg.enabled():
        return
    after: tuple[int, str] = (0, "")
    left = limit
    while left is None or left > 0:
        size = _PG_BATCH if left is None else min(_PG_BATCH, left)
        page = await pg_oauth_store.sealed_grants(after, size)
        for row in page:
            yield row
        if len(page) < size:
            return
        if left is not None:
            left -= size
        after = (int(page[-1]["expires_at"]), str(page[-1]["id"]))


async def _lapsing_grants() -> int:
    """Under the Postgres authority, when the last of the sessions' refresh grants whose
    identity provider token opens only under a root other than the current seal root lapses
    (epoch seconds), 0 for none. Not resealed: a deployment holds too many to rewrite within
    a hook's deadline, and each lapses 30 days after its refresh token was issued. 0 under
    ClickHouse-only, where `STORED` reseals them. Each grant's root is told by its
    signature alone: nothing is decrypted."""
    from server.core.secrets_at_rest import sealed_root, target_root

    settled = {target_root(), "none"}
    last = 0
    async for grant in _pg_grants():
        if sealed_root(_GRANTS.purpose, str(grant["upstream_refresh"])) not in settled:
            last = max(last, int(grant["expires_at"]))
    return last


def _sealed_under_previous(value: str) -> bool:
    """Whether a sign-in state value holds an unspent IdP refresh token that opens only
    with the previous root."""
    from server.auth.oauth_store import UPSTREAM_PURPOSE
    from server.core.secrets_at_rest import resealed

    try:
        doc = json.loads(value)
    except ValueError:
        return False  # a session's state or a used mark: nothing sealed
    if not isinstance(doc, dict) or doc.get("spent"):
        return False  # a spent code or grant has no sign-in left to finish
    # A code's or a device grant's at the top, an approval's or a link's in its data.
    data = doc["data"] if isinstance(doc.get("data"), dict) else {}
    sealed = doc.get("upstream_refresh") or data.get("upstream_refresh")
    return isinstance(sealed, str) and resealed(UPSTREAM_PURPOSE, sealed) is not None


def _root_refusal() -> str:
    """Why this run may not use its sealing configuration: one readiness refuses as a
    startup gate (a root set twice, shorter than 32 bytes, or equal to a signing root, which
    would seal every value under a root that also signs), or a root the key manager has not
    unwrapped, as the connected command's refresh took it (`model_command`); '' otherwise."""
    from server.auth import sealing
    from server.core import secrets_at_rest

    if refusal := sealing.configuration_refusal():
        return refusal
    return NOT_UNWRAPPED if secrets_at_rest.sealing_state()[0] == "unavailable" else ""


def _sealing_refusal() -> str:
    """Why this run's seal target is not a sealing root it may use: `_root_refusal`, or a
    replica that cannot open it yet; '' when it is."""
    from server.core import secrets_at_rest

    if refusal := _root_refusal():
        return refusal
    return "" if secrets_at_rest.sealing_state()[1] else FLEET_NOT_READY


def _cmd_reseal(args: argparse.Namespace) -> int:
    from server.core import secrets_at_rest
    from server.settings import settings

    if args.check_open:
        return _cmd_check_open(args)
    sealing = secrets_at_rest.configured()
    refusal = ""
    if args.to_sealing_root and not sealing:
        refusal = SET_ROOT_FIRST
    elif not (sealing or settings.jwt_secret_previous or settings.sealing_secret_previous):
        refusal = "set LOOM_JWT_SECRET_PREVIOUS to the root secret that was replaced"
    if refusal:
        print(f"✗ {refusal}", file=sys.stderr)
        if args.dry_run or args.check:
            print(FEED_NOT_CHECKED)
        return 2

    return _run_reseal(lambda ch: _reseal(ch, args, sealing=sealing), args)


def _run_reseal(go: Callable[[Any], Awaitable[int]], args: argparse.Namespace) -> int:
    """`go` on a connected client (`run_connected`). The connected command opens the saved
    model configuration before `go` runs, and one sealed under the root the key manager has
    not unwrapped refuses there, with the text and exit 2 `go` refuses with in that state.
    A checking mode prints the feed line whatever the outcome."""
    from server.core.secrets_at_rest import SealingUnavailable

    try:
        return run_connected(go, org_free=_reseal_org_free(args))
    except SealingUnavailable:
        print(f"✗ {_root_refusal() or NOT_UNWRAPPED}", file=sys.stderr)
        return 2
    finally:
        if args.dry_run or args.check or args.check_open:
            print(FEED_NOT_CHECKED)


def _not_checked(pending: str) -> str:
    """What `--check-open` prints while the upgrade has not yet copied `pending` into
    Postgres: ClickHouse holds their only values, which it does not read there."""
    return (
        f"{pending} are not yet copied into Postgres, and their values are not checked: "
        "check again once the upgrade's copy has passed"
    )


async def _copies_pending(advice: Callable[[str], str] = publish_later) -> bool:
    """Whether a one-time copy whose table the reseal and the upgrade check read has not
    passed, or could not be read; printed, a pending copy with `advice` (the reseal's:
    a publish hook runs `--dry-run` before any process of the new build copied)."""
    from server import boot
    from server.auth import keyring, oauth_store
    from server.core import audit_keys, mode_steps, pg, pg_code_repos

    checking = "the signing keys"  # the copy named if it is pending
    try:
        await keyring.require_copied()
        if pg.enabled():
            # Until a copy passed, ClickHouse holds its table's only rows: the reseal would
            # skip them, or stop at its own wait for the copy with no advice.
            for copied, step in (
                ("the sessions' refresh grants", oauth_store.STEP),
                ("the model provider configurations", boot.COPY_PROVIDERS),
                ("the repository fetch tokens", pg_code_repos.STEP),
                ("the audit keys", audit_keys.STEP),
            ):
                checking = copied
                await mode_steps.require_passed(step)
    except mode_steps.StepOpen:
        print(f"✗ {advice(checking)}", file=sys.stderr)
        return True
    except Exception as e:  # noqa: BLE001 — reported with a failing exit
        print(f"✗ cannot read the upgrade's copies into Postgres: {e}", file=sys.stderr)
        return True
    return False


async def _settle_s(ch: Any, *, sealing: bool) -> float:
    """How long a reseal waits before it scans, so that no process still seals under a root
    it moves values off; 0 when none can, so a reseal on every upgrade waits only when its
    target just changed. A process on the replaced signing root seals under it until its
    next heartbeat finds it drifted (then it refuses every write). Once the target is the
    sealing root, one that read the fleet gate before it opened seals under the signing
    root until its next sealing refresh: the gate opened at most a live window after the
    last beat of a build below SEALING_MIGRATION (`instances.read_below`)."""
    from server.core import instances
    from server.core.secrets_at_rest import SEALING_MIGRATION
    from server.settings import settings

    late = 2 * float(settings.instance_heartbeat_seconds) if settings.jwt_secret_previous else 0.0
    if not sealing:
        return late
    gate = 2 * float(settings.jwt_keyring_refresh_seconds)
    try:
        age_ms, _live = await instances.read_below(ch, SEALING_MIGRATION)
    except Exception:  # noqa: BLE001 — a fleet whose history cannot be read waits the whole window
        return max(late, gate)
    opened_s = max(0.0, age_ms / 1000 - instances.live_window_s())
    return max(late, gate - opened_s)


async def _reseal(ch: Any, args: argparse.Namespace, *, sealing: bool) -> int:
    from server.core import secrets_at_rest

    if refusal := (_sealing_refusal() if sealing else _root_refusal()):
        print(f"✗ {refusal}", file=sys.stderr)
        return 2
    if await _copies_pending():
        return 1
    dry = args.dry_run or args.check
    if not dry:
        await asyncio.sleep(await _settle_s(ch, sealing=sealing))
    try:
        counts, cleared, lost, checked = await reseal_all(ch, dry_run=dry)
        pg_counts, pg_lost = await reseal_postgres(dry_run=dry)
    except ModelChangePending as e:
        # Nothing was written and every value still opens: the chart's hook ends on it.
        print(f"! {e}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001 — reported with a failing exit
        print(f"✗ reseal failed: {e}", file=sys.stderr)
        return 1
    counts |= pg_counts
    lost |= pg_lost
    try:
        pending, until = await in_flight(ch)
        # Read whole under the Postgres authority, so only for the check that needs it.
        lapse = await _lapsing_grants() if args.check else 0
    except Exception as e:  # noqa: BLE001 — only the check needs it; a reseal goes on
        print(f"! cannot read the sign-ins in flight or the sessions: {e}", file=sys.stderr)
        if args.check:
            return 1
        pending, until, lapse = 0, 0, 0
    for where, n in counts.items():
        print(f"  {where}: {n} {'to reseal' if dry else 'resealed'}")
    for where, n in cleared.items():
        print(f"  {where}: {n} removed row{'s' * (n > 1)} {'to clear' if dry else 'cleared'}")
    if pending:
        print(
            f"  loom.oauth_signin_state: {pending} sign-in{'s' * (pending > 1)} in flight "
            f"under the previous root, the last expiring at {_utc(until)}"
        )
    if lapse:
        print(
            "  loom.oauth_state: sessions signed in under the previous root, not "
            f"resealed; the last lapses at {_utc(lapse)}"
        )
    names = secrets_at_rest.root_names()
    for where, keys in lost.items():
        print(f"! {where}: opens under no root ({names}), enter it again: {', '.join(keys)}")
    if lost and not checked:
        print("✗ no recorded root to check LOOM_JWT_SECRET_PREVIOUS against", file=sys.stderr)
        return 1
    if args.check and (any(counts.values()) or pending or lapse):
        others = secrets_at_rest.other_root_names()
        print(f"✗ values still open only with {others}", file=sys.stderr)
        return 1
    print(
        "✓ dry run, nothing written" if dry else f"✓ resealed under {secrets_at_rest.target_name()}"
    )
    return 0


def _stored_entries() -> list[tuple[SealedColumn, bool]]:
    """Each sealed column holding values, with whether it is read in Postgres: under the
    Postgres authority the tables Postgres alone holds are read there, and a registry with a
    Postgres head in both stores (`reseal_all` keeps its ClickHouse copy openable)."""
    from server.core import pg

    held = pg.enabled()
    out: list[tuple[SealedColumn, bool]] = []
    for entry in STORED:
        if held and entry.table in _IN_POSTGRES:
            continue
        out.append((entry, False))
        if held and entry.pg_head:
            out.append((entry, True))
    if held:
        out += [(entry, True) for entry in STORED_PG]
    return out


async def _live_columns(ch: Any) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """(table, column) of every column the live schema holds, in ClickHouse and, under the
    Postgres authority, in Postgres: a later release's build reads the previous release's
    schema."""
    from server.core import pg
    from server.core.ch_names import database

    rows = await ch.query_all(
        "SELECT table, name FROM system.columns WHERE database = {db:String}",
        params={"db": database()},
    )
    in_ch = {(f"loom.{r['table']}", str(r["name"])) for r in rows}
    in_pg: set[tuple[str, str]] = set()
    if pg.enabled():
        found = await pg.fetch(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'loom'"
        )
        in_pg = {(f"loom.{r['table_name']}", str(r["column_name"])) for r in found}
    return in_ch, in_pg


async def _stored_values(
    ch: Any, limit: int | None = None
) -> AsyncIterator[tuple[SealedColumn, bool, str, str]]:
    """Each stored sealed value the live schema holds, reading at most `limit` rows: its
    entry, whether it is the frozen ClickHouse copy of a registry Postgres holds, its row's
    keys joined by '/', and the value. An entry whose table or column the live schema lacks
    holds no value, and a removed row's leftover (`clear_retired`) is no stored value: no
    build reads it, and the reseal clears it. Under the Postgres authority the sessions'
    refresh grants come last."""
    from server.core import pg

    frozen = pg.enabled()
    left = limit
    in_ch, in_pg = await _live_columns(ch)
    for entry, on_pg in _stored_entries():
        if left == 0:
            return
        if (entry.table, entry.column) not in (in_pg if on_pg else in_ch):
            continue
        cut = "" if left is None else f" LIMIT {left}"
        filters = (entry.where, "active" if entry.clear_retired else "")
        where = "".join(f" AND {f}" for f in filters if f)
        if on_pg:
            keys = ", ".join(f"{k}::text AS k{i}" for i, k in enumerate(entry.key))
            rows = await pg.fetch(
                f"SELECT {keys}, {entry.column} AS sealed FROM {entry.table} "
                f"WHERE {entry.column} <> ''{where}{cut}"
            )
        else:
            keys = ", ".join(f"toString({k}) AS k{i}" for i, k in enumerate(entry.key))
            rows = await ch.query_all(
                f"SELECT {keys}, {entry.column} AS sealed FROM {entry.table} FINAL "
                f"WHERE {entry.column} != ''{where}{cut}"
            )
        if left is not None:
            left -= len(rows)
        for row in rows:
            *_, sealed = _sealed_in(str(row["sealed"]), entry.path)
            if sealed:
                key = "/".join(str(row[f"k{i}"]) for i in range(len(entry.key)))
                yield entry, frozen and entry.pg_head and not on_pg, key, sealed
    if (_GRANTS.table, _GRANTS.column) not in in_pg or left == 0:
        return
    async for grant in _pg_grants(left):
        yield _GRANTS, False, f"session_refresh/{grant['id']}", str(grant["upstream_refresh"])


async def check_open(ch: Any) -> dict[str, list[str]]:
    """The keys of each stored value that opens under neither sealing root, by table and
    column: a release that opens stored values under the sealing roots alone opens none of
    them. Writes nothing."""
    from server.core.secrets_at_rest import sealed_root

    named: dict[str, list[str]] = {}
    async for entry, frozen, key, sealed in _stored_values(ch):
        root = sealed_root(entry.purpose, sealed)
        # A frozen copy no root opens is never read, as the reseal leaves it unlisted.
        if root not in _SEALING_ROOTS and not (frozen and root == "none"):
            named.setdefault(f"{entry.table}.{entry.column}", []).append(key)
    return named


async def stored_roots(ch: Any) -> tuple[Counter[str], bool]:
    """How many stored values open under each root, counting at most `_SCAN_MAX` with every
    statement bounded to what is left of them, and whether the count stopped there. A frozen
    copy no root opens is not counted, as `check_open` leaves it: no build reads it, and no
    reseal rewrites it."""
    from server.core.secrets_at_rest import sealed_root

    counts: Counter[str] = Counter()
    seen = 0
    async for entry, frozen, _, sealed in _stored_values(ch, _SCAN_MAX + 1):
        seen += 1
        if seen > _SCAN_MAX:
            return counts, True
        root = sealed_root(entry.purpose, sealed)
        if not (frozen and root == "none"):
            counts[root] += 1
    return counts, False


def _cmd_check_open(args: argparse.Namespace) -> int:
    """`loom secrets reseal --check-open`: exit 1 while a stored value opens under neither
    sealing root, or while the upgrade has not yet copied a table it reads into Postgres
    (ClickHouse then holds that table's only values). It writes nothing, takes no lease and
    reads no model change or sign-in in flight."""
    from server.core import secrets_at_rest

    if not secrets_at_rest.configured():
        print(f"✗ {SET_ROOT_FIRST}", file=sys.stderr)
        print(FEED_NOT_CHECKED)
        return 2

    async def _go(ch: Any) -> int:
        if refusal := _root_refusal():
            print(f"✗ {refusal}", file=sys.stderr)
            return 2
        if await _copies_pending(_not_checked):
            return 1
        named = await check_open(ch)
        for where, keys in named.items():
            print(f"! {where}: does not open under the sealing root: {', '.join(keys)}")
        if named:
            print("✗ stored values remain that do not open under the sealing root", file=sys.stderr)
            return 1
        print("✓ every stored value opens under the sealing root")
        return 0

    return _run_reseal(_go, args)


def _cmd_rotate(args: argparse.Namespace) -> int:
    """`loom secrets rotate --audit-key`: a new audit key, which signs from two keyring
    refresh intervals on; the earlier one keeps verifying."""

    async def _go(ch: Any) -> int:
        from server.core import audit_keys

        try:
            kid = await audit_keys.rotate()
            keys = await audit_keys.public_keys()
        except Exception as e:  # noqa: BLE001 — reported with a failing exit
            print(f"✗ rotate failed: {e}", file=sys.stderr)
            return 1
        print(f"✓ audit key {kid} signs from two keyring refresh intervals on")
        for each, vkey in keys:
            print(f"  {each}: {vkey}")
        return 0

    return run_connected(_go, org_free=writes("rotates the deployment's audit key"))


def _utc(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def register_secrets_cli(sub: Any) -> None:
    p = sub.add_parser(
        "secrets",
        help="Credentials, signing keys and the audit key stored sealed in the deployment's "
        "stores.",
    )
    ssub = p.add_subparsers(dest="secrets_cmd", required=True)
    rs = ssub.add_parser(
        "reseal",
        help="Seal again under the current seal root (the sealing root once one is "
        "configured, else LOOM_JWT_SECRET) what another root opens.",
    )
    rs.add_argument(
        "--to-sealing-root",
        action="store_true",
        help="Refuse unless the target is the sealing root (exit 2)",
    )
    mode = rs.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Count, write nothing")
    mode.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; exit 1 while a value, or a sign-in in flight, opens only with a "
        "root other than the current seal root",
    )
    mode.add_argument(
        "--check-open",
        action="store_true",
        help="Write nothing; exit 1 while a stored value opens under neither "
        "LOOM_SEALING_SECRET nor LOOM_SEALING_SECRET_PREVIOUS",
    )
    rs.set_defaults(func=_cmd_reseal)
    rot = ssub.add_parser(
        "rotate",
        help="Make a new audit key. A compromised sealing root needs this rotation too.",
    )
    rot.add_argument("--audit-key", action="store_true", required=True, help="Rotate the audit key")
    rot.set_defaults(func=_cmd_rotate)


def _reseal_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.check_open:
        return reads("checks every stored value opens under the sealing root")
    if args.dry_run or args.check:
        return reads("counts what a reseal would write")
    return writes("reseals this cell's stored credentials")

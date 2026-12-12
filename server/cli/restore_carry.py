"""`loom restore-carry`: the removals a restore of an older backup would lose, on a
ClickHouse-only deployment or a Loom Lite directory, recorded before the restore and
issued again in the restored copy (docs/operations/backup-and-recovery.md).

`export` reads the current store and writes the record: the refusal fingerprints of every
delete and erasure, the tombstones of the deletes a writer asked for, the live blacklist
patterns, the completed erasures and the grant revocations, each with its time. It holds
no memory value; it holds keys, user ids, erasure scopes and blacklist patterns in clear,
because issuing them again needs them, so it is written owner-only.

`apply`, run with every server and worker stopped, issues again in the restored copy each
entry from the backup's time on, after reading what the copy holds: a second run issues
nothing. Under the Postgres authority `loom reconcile` does this from the other store.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from server.cli._apply import add_apply_flags
from server.cli._ch import reads, run_connected, writes

FORMAT = "loom-restore-carry"
VERSION = 1
# The days of erasures the ledger read keeps (`erasure.store.ledger.LIVE_LEDGER`): an
# erasure requested before then is not in the record.
_LEDGER_DAYS = 89
WOULD = "would issue"
ISSUED = "issued"

_ORGS = "SELECT DISTINCT org FROM loom.memory_refusals ORDER BY org"
# One removal's fingerprint rows: those it wrote in one insert, for one row it removed.
_REFUSALS = (
    "SELECT namespace, agent, user_id, session_id, scope_kind, scope_value, actor, "
    "source_class, created_at, arraySort(groupUniqArray((kind, units, toString(digest)))) "
    "AS fingerprints FROM loom.memory_refusals WHERE org = {org:String} "
    "GROUP BY namespace, agent, user_id, session_id, scope_kind, scope_value, actor, "
    "source_class, created_at ORDER BY created_at"
)
# A delete or clear the writer asked for: a tombstone whose value the same user's point
# refusal holds. Expiry, move and supersession tombstones record no refusal.
_DELETES = (
    "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
    "content_sha256, tombstoned_at FROM loom.memory_versions WHERE org = {org:String} "
    "AND tombstoned_at IS NOT NULL AND (namespace, user_id, content_sha256) IN ("
    "SELECT scope_value, user_id, digest FROM loom.memory_refusals WHERE org = {org:String} "
    "AND scope_kind = 'identity' AND kind = 'value') "
    "ORDER BY tombstoned_at LIMIT 1 BY namespace, agent, user_id, session_id, memory_key, version"
)
_BLACKLIST = (
    "SELECT pattern_id, org, namespace, pattern, pattern_type, scope, reason, created_by, "
    "created_at FROM loom.blacklist FINAL WHERE tombstoned_at IS NULL ORDER BY created_at"
)
_ERASURES = (
    "SELECT id, org, scope_type, scope_value, purge, requester, urgency, actor, "
    "mirror_marked, requested_at, status, completed_at FROM loom.erasure_requests FINAL "
    f"WHERE requested_at > now() - INTERVAL {_LEDGER_DAYS} DAY ORDER BY requested_at"
)
# A later grant replaces the revoked head: FINAL reads only the head.
_REVOKED = (
    "SELECT org, namespace, subject, role, status, revoked_at FROM loom.namespace_grants FINAL "
    "WHERE revoked_at IS NOT NULL ORDER BY revoked_at"
)
_COPY_ERASURE = (
    "SELECT id, org, scope_type, scope_value, requester, actor, urgency, purge, mirror_marked, "
    "attempts, steps_completed, requested_at, residue, status FROM loom.erasure_requests FINAL "
    f"WHERE id = {{id:UUID}} AND requested_at > now() - INTERVAL {_LEDGER_DAYS} DAY LIMIT 1"
)
_COPY_GRANT = (
    "SELECT granted_at, revoked_at FROM loom.namespace_grants FINAL WHERE org = {org:String} "
    "AND namespace = {namespace:String} AND subject = {subject:String} LIMIT 1"
)
_GROUP = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope_kind",
    "scope_value",
    "actor",
    "source_class",
)


def _add_restore_carry_parser(sub: Any) -> None:
    p = sub.add_parser(
        "restore-carry",
        help="On a ClickHouse-only deployment or a Loom Lite directory: record the deletes, "
        "refusals, erasures and grant revocations before a restore, and issue them again in "
        "the restored copy.",
    )
    csub = p.add_subparsers(dest="subcommand", required=True)  # tags cli.restore-carry.<cmd>
    e = csub.add_parser(
        "export",
        help="Write the record of removals from the current store into a new owner-only "
        "file. It holds no memory value, but keys, user ids, erasure scopes and blacklist "
        "patterns in clear. Reads only.",
    )
    e.add_argument("--out", required=True, type=Path, help="the file to write; must not exist")
    e.set_defaults(func=_cmd_export)
    a = csub.add_parser(
        "apply",
        help="Issue again in the restored copy every removal of the record from the "
        "backup's time on. Stop every server and worker first. Dry run by default.",
    )
    a.add_argument(
        "--file", required=True, type=Path, help="the record `restore-carry export` wrote"
    )
    a.add_argument(
        "--point",
        required=True,
        help="the time the restored backup started (ISO 8601, UTC when no offset)",
    )
    add_apply_flags(a, writes="issue the removals again")
    a.set_defaults(func=_cmd_apply)


def _postgres() -> bool:
    from server.core import pg

    if pg.enabled():
        print(
            "loom restore-carry: refused: under the Postgres authority `loom reconcile` runs "
            "the removals again after a restore",
            file=sys.stderr,
        )
    return pg.enabled()


def _cmd_export(args: argparse.Namespace) -> int:
    from server.cli._proc import TERMINATED_EXIT, Terminated, cancel_on_sigterm

    if _postgres():
        return 2

    async def _go(ch: Any) -> int:
        return await cancel_on_sigterm(export(ch, args.out))

    try:
        return run_connected(_go, org_free=reads("records the removals a restore would lose"))
    except Terminated:
        return TERMINATED_EXIT


def _cmd_apply(args: argparse.Namespace) -> int:
    from server.cli.hygiene import _bucket_client_installed
    from server.cli.restore import _parse_point

    if _postgres():
        return 2
    try:
        point = _parse_point(args.point)
    except ValueError:
        print(
            f"loom restore-carry: --point {args.point!r} is not an ISO 8601 time", file=sys.stderr
        )
        return 2
    if not args.dry_run and not _bucket_client_installed():
        return 2  # an erasure lists the document bucket

    async def _go(ch: Any) -> int:
        return await apply_record(args.file, point, apply=not args.dry_run, ch=ch)

    if args.dry_run:
        return run_connected(_go, org_free=reads("lists the removals an apply would issue"))
    return run_connected(_go, org_free=writes("issues removals again in a restored copy"))


# --------------------------------------------------------------------------- export


def _naive(at: str) -> datetime:
    """A time of the record as naive UTC, as a ClickHouse `DateTime` column takes it."""
    return datetime.fromisoformat(at).astimezone(UTC).replace(tzinfo=None)


def _when(value: Any) -> str:
    """A time ClickHouse returned, as UTC ISO 8601."""
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


async def _deployment_id(ch: Any) -> str:
    from server.core.pg_profile import recorded_authority

    recorded = await recorded_authority(ch)
    return str(recorded["deployment_id"]) if recorded else ""


async def _entries(
    ch: Any, erasures: list[dict[str, Any]], kept: Callable[[str], bool]
) -> AsyncIterator[dict[str, Any]]:
    from server.cli.instance_export import stream_rows

    for o in await ch.query_all(_ORGS):
        if not kept(org := str(o["org"])):
            continue
        async for r in stream_rows(ch, _REFUSALS, {"org": org}):
            at = r.pop("created_at")
            yield {"kind": "refusal", "at": _when(at), "org": org, **r}
        async for r in stream_rows(ch, _DELETES, {"org": org}):
            at = r.pop("tombstoned_at")
            yield {"kind": "memory_delete", "at": _when(at), "org": org, **r}
    async for r in stream_rows(ch, _BLACKLIST, {}):
        if kept(r["org"]):
            yield {"kind": "blacklist", "at": _when(r.pop("created_at")), **r}
    for r in erasures:
        if r["status"] == "completed":
            scope = {c: v for c, v in r.items() if c not in ("status", "completed_at")}
            scope["requested_at"] = _when(r["requested_at"])
            yield {"kind": "erasure", "at": _when(r["completed_at"]), **scope}
    async for r in stream_rows(ch, _REVOKED, {}):
        if kept(r["org"]):
            yield {"kind": "grant_revoke", "at": _when(r.pop("revoked_at")), **r}


def _created(out: Path) -> TextIO:
    """`out`, created for writing by its owner alone; an existing path is refused."""
    return os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")


async def export(ch: Any, out: Path, *, orgs: Collection[str] | None = None) -> int:
    """The export's body: the record written to `out`; returns the exit code. `orgs`
    keeps the entries of those orgs alone, for a test that shares its store; a restore
    needs every org's, global patterns included."""
    from server.cli.instance_export import stream_rows
    from server.core.ch import sequential_reads
    from server.core.shielded import in_thread

    def kept(org: str) -> bool:
        return orgs is None or org in orgs

    with sequential_reads():
        erasures = [r async for r in stream_rows(ch, _ERASURES, {}) if kept(r["org"])]
        if running := [r for r in erasures if r["status"] in ("queued", "in_progress")]:
            listed = ", ".join(f"{r['id']} ({r['org']} {r['scope_type']})" for r in running)
            print(
                f"loom restore-carry: refused: erasures still run: {listed}; export again "
                "once each ends",
                file=sys.stderr,
            )
            return 2
        for r in erasures:
            if r["status"] == "failed":
                print(
                    f"loom restore-carry: erasure {r['id']} ({r['org']} {r['scope_type']}) "
                    "failed and is not recorded: `loom erasure-re-verify --resume` runs it "
                    "again, then export again",
                    file=sys.stderr,
                )
        now = datetime.now(UTC)
        header = {
            "format": FORMAT,
            "version": VERSION,
            "deployment_id": await _deployment_id(ch),
            "exported_at": now.isoformat(),
            "erasures_from": (now - timedelta(days=_LEDGER_DAYS)).isoformat(),
        }
        try:
            f = _created(out)
        except FileExistsError:
            print(f"loom restore-carry: refused: {out} exists; name a new file", file=sys.stderr)
            return 2
        counts: Counter[str] = Counter()
        try:
            with f:
                f.write(json.dumps(header) + "\n")
                async for entry in _entries(ch, erasures, kept):
                    f.write(json.dumps(entry, default=str) + "\n")
                    counts[entry["kind"]] += 1
        except BaseException:
            await in_thread(out.unlink, missing_ok=True)  # never a partial record
            raise
    shown = ", ".join(f"{kind} {counts[kind]}" for kind, _ in _STEPS)
    print(f"wrote {out}: {shown}")
    return 0


# --------------------------------------------------------------------------- apply


def _checked(path: Path) -> dict[str, Any]:
    """The record's header, once every line of it reads: ValueError names the first that
    does not, before anything is issued."""
    kinds = {kind for kind, _ in _STEPS}
    with path.open() as f:
        try:
            header = json.loads(f.readline())
        except ValueError:
            header = None
        if not isinstance(header, dict) or header.get("format") != FORMAT:
            raise ValueError(f"{path} is not a record `loom restore-carry export` wrote")
        if header.get("version") != VERSION:
            raise ValueError(
                f"{path} is of format version {header.get('version')!r}, not {VERSION}"
            )
        for n, line in enumerate(f, start=2):
            try:
                entry = json.loads(line)
                datetime.fromisoformat(entry["at"])
                if entry["kind"] not in kinds:
                    raise ValueError(entry["kind"])
            except (ValueError, KeyError, TypeError):
                raise ValueError(f"{path}:{n} is not an entry of the record") from None
    return header


def _read(path: Path, kind: str) -> Iterator[dict[str, Any]]:
    """The record's entries of `kind`, in the order it holds them."""
    with path.open() as f:
        f.readline()
        for line in f:
            if (entry := json.loads(line))["kind"] == kind:
                yield entry


async def _refusal(header: dict[str, Any], point: datetime, *, live: bool, ch: Any) -> str:
    """Why the apply may not run, or ''."""
    now = datetime.now(UTC)
    held = await _deployment_id(ch)
    if header.get("deployment_id") != held:
        return (
            f"the record is of deployment {header.get('deployment_id')!r}, this store is "
            f"deployment {held!r}"
        )
    if point > now:
        return f"the point {point.isoformat()} is later than now ({now.isoformat()})"
    oldest = datetime.fromisoformat(str(header["erasures_from"]))
    if point < oldest:
        return (
            f"the point {point.isoformat()} is older than the erasures the record holds "
            f"(from {oldest.isoformat()}): the erasure ledger keeps {_LEDGER_DAYS} days"
        )
    if not live:
        from server.knowledge.app.connected_restore import offline_refusal

        return await offline_refusal(ch)
    return ""


async def apply_record(
    path: Path, point: datetime, *, apply: bool, live: bool = False, ch: Any
) -> int:
    """The apply's body; returns its exit code. `live` skips the check that no worker ran
    lately, for a test whose server is up."""
    try:
        header = _checked(path)
    except (OSError, ValueError) as e:
        print(f"loom restore-carry: refused: {e}", file=sys.stderr)
        return 2
    if why := await _refusal(header, point, live=live, ch=ch):
        print(f"loom restore-carry: refused: {why}", file=sys.stderr)
        return 2
    if apply:
        from server.code.app.index import repo_registry

        # An erasure checks the code registry, which only a server's boot reads otherwise.
        if not await repo_registry.read_registry(ch):
            print(
                f"loom restore-carry: refused: {repo_registry.REGISTRY_UNREAD_MESSAGE}",
                file=sys.stderr,
            )
            return 2
    # Times are kept to the second: an entry of the point's own second may be later than
    # the point, and every step reads the copy first, so it is issued.
    second = point.replace(microsecond=0)
    before = failed = 0
    for kind, carry in _STEPS:
        for entry in _read(path, kind):
            if datetime.fromisoformat(entry["at"]) < second:
                before += 1
                continue
            status = await _run(carry(ch, entry, apply=apply))
            print(f"  {kind} {_ids(entry)} at {entry['at']}: {status}")
            failed += status.startswith("failed")
    print(f"  skipped: before the point {point.isoformat()}: {before}")
    if failed:
        print(f"loom restore-carry: {failed} entries failed; run again", file=sys.stderr)
        return 1
    return 0


async def _run(carry: Awaitable[str]) -> str:
    try:
        return await carry
    except Exception as e:  # noqa: BLE001 — one entry's failure must not stop the rest
        from server.core.error_summary import error_with_code

        return f"failed: {error_with_code(e)}"


def _ids(e: dict[str, Any]) -> str:
    """What names an entry on its line: never a pattern or a scope value."""
    kind = e["kind"]
    if kind == "refusal":
        return f"{e['org']}/{e['namespace']} {e['scope_kind']} ({len(e['fingerprints'])})"
    if kind == "memory_delete":
        return f"{e['org']}/{e['namespace']} {e['memory_id']} v{e['version']}"
    if kind == "blacklist":
        return f"{e['pattern_id']} ({e['scope']})"
    if kind == "erasure":
        return f"{e['id']} ({e['org']} {e['scope_type']})"
    return f"{e['org']}/{e['namespace']} {e['subject']}"


async def _audit(op: str, org: str, namespace: str, input_obj: Any) -> None:
    """The row the op's transport writes, which an in-process call does not."""
    from server.memory.app.provenance import writer_actor
    from server.observability import audit

    subject = {**audit.input_subject(input_obj), "restore_carry": True}
    await audit.emit(op, org=org, namespace=namespace, actor=writer_actor(), subject=subject)


async def _memory_delete(ch: Any, e: dict[str, Any], *, apply: bool) -> str:
    """The copy's head of the key tombstoned, when it is older than the delete. The
    refusal step writes the refusal the delete recorded."""
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.domain import lock

    who = {c: str(e[c]) for c in ("org", "namespace", "agent", "user_id", "session_id")}
    head = await memory_repo.get_by_key(
        memory_repo.Identity(**who),
        str(e["memory_key"]),
        scope=WHOLE_NAMESPACE,
        ch=ch,
        fresh=True,
        strong=True,
        include_tombstoned=True,
    )
    if head is None:
        return "skipped: the copy does not hold the key"
    if head.tombstoned_at is not None:
        return "skipped: deleted in the copy"
    if int(head.version) >= int(e["version"]):
        return "skipped: the copy holds a later version"
    if (mode := lock.effective_mode(head)) and "delete" in lock.REFUSES[mode]:
        return "failed: locked in the copy"
    if not apply:
        return WOULD
    from server.memory.app.handlers import tombstone_head

    await tombstone_head(head, op="memory.delete", refuse_value=False)
    input_obj = MemoryDeleteInput(**who, memory_key=str(e["memory_key"]))
    await _audit("memory.delete", who["org"], who["namespace"], input_obj)
    return ISSUED


async def _refusal_rows(ch: Any, e: dict[str, Any], *, apply: bool) -> str:
    """The entry's fingerprint rows the copy does not hold, as the removal wrote them."""
    from server.memory.store import refusals

    at = _naive(e["at"])
    rows = [
        {**{c: e[c] for c in _GROUP}, "kind": k, "units": int(u), "digest": d, "created_at": at}
        for k, u, d in e["fingerprints"]
    ]
    held = await refusals.held_refusals(ch, e["org"], [refusals.refusal_key(r) for r in rows])
    missing = [r for r in rows if refusals.refusal_key(r) not in held]
    if not missing:
        return "skipped: the copy holds it"
    if not apply:
        return WOULD
    await refusals.insert_clickhouse(ch, missing)
    return ISSUED


async def _blacklist(ch: Any, e: dict[str, Any], *, apply: bool) -> str:
    """`blacklist.add` of the pattern under its id and author, without a sweep."""
    from server.memory.api.models_blacklist import BlacklistAddInput
    from server.memory.app import blacklist
    from server.memory.domain.provenance import pipeline_actor

    held = await ch.query_one(
        "SELECT 1 AS held FROM loom.blacklist WHERE pattern_id = {id:UUID} LIMIT 1",
        params={"id": e["pattern_id"]},
    )
    if held:
        return "skipped: the copy holds it"
    if not apply:
        return WOULD
    fields = ("org", "namespace", "pattern", "pattern_type", "scope", "reason", "created_by")
    input_obj = BlacklistAddInput(**{c: e[c] for c in fields})
    # The author the row records: the CLI's actor would outrank the body's.
    with pipeline_actor(str(e["created_by"])):
        await blacklist.add(input_obj, str(e["pattern_id"]))
    await _audit("blacklist.add", str(e["org"]), str(e["namespace"]), input_obj)
    return ISSUED


async def _erasure(ch: Any, e: dict[str, Any], *, apply: bool) -> str:
    """The erasure run again under its own id and request time, as `loom reconcile`
    replays one: from the copy's checkpoints when the copy holds it unfinished, from the
    start when it does not. Its ledger row in the copy then reads completed, with a census
    of the copy, and a second run skips it."""
    from server.erasure.app.saga import audit_namespace, input_from_ledger_row

    held = await ch.query_one(_COPY_ERASURE, params={"id": e["id"]})
    if held and held["status"] == "completed":
        return "skipped: completed in the copy"
    if not apply:
        return f"{WOULD} (resumes the copy's saga)" if held else WOULD
    requested = _naive(e["requested_at"])
    out = await _rerun(held or {**e, "requested_at": requested, "attempts": 0, "residue": None})
    input_obj = input_from_ledger_row(e)
    namespace = audit_namespace(input_obj.scope_type, input_obj.scope_value)
    await _audit("erasure.request", input_obj.org, namespace, input_obj)
    if out.status != "completed":
        return f"failed: the saga ended {out.status}: {out.failure_reason[:160]}"
    return f"{ISSUED}, residue {out.residue_count}"


async def _rerun(row: dict[str, Any]) -> Any:
    """The saga of ledger row `row` run from its checkpoints, as the recovery worker
    resumes one."""
    from server.erasure.app.saga import (
        input_from_ledger_row,
        request_row_template,
        run_saga,
        saga_session,
    )

    input_obj = input_from_ledger_row(row)
    erasure_id = str(row["id"])
    async with saga_session():
        return await run_saga(
            input=input_obj,
            row=request_row_template(
                erasure_id=erasure_id,
                input=input_obj,
                actor=row["actor"],
                requested_at=row["requested_at"],
                attempts=int(row["attempts"]) + 1,
                mirror_marked=bool(row["mirror_marked"]),
            ),
            erasure_id=erasure_id,
            requested_at=row["requested_at"],
            previously_completed=set(row.get("steps_completed") or []),
            residue=row["residue"],
        )


async def _grant_revoke(ch: Any, e: dict[str, Any], *, apply: bool) -> str:
    """`grants.revoke` of a grant the copy holds live from before the revocation."""
    from server.core.datetimes import as_aware_utc
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app.grants import revoke_grant

    who = {c: str(e[c]) for c in ("org", "namespace", "subject")}
    head = await ch.query_one(_COPY_GRANT, params=who)
    if head is None or head["revoked_at"] is not None:
        return "skipped: no live grant in the copy"
    if as_aware_utc(head["granted_at"]) >= datetime.fromisoformat(e["at"]):
        return "skipped: granted again after the revocation"
    if not apply:
        return WOULD
    input_obj = GrantsRevokeInput(**who)
    if not (await revoke_grant(input_obj)).revoked:
        return "skipped: no live grant in the copy"
    await _audit("grants.revoke", who["org"], who["namespace"], input_obj)
    return ISSUED


# The kinds in the order apply issues them. Tombstones go before the refusals: a tombstone
# is checked against the erasure refusals of its scope, so one of a user erased later
# would be refused; that erasure, run after, removes it with the rest.
_STEPS: tuple[tuple[str, Callable[..., Awaitable[str]]], ...] = (
    ("memory_delete", _memory_delete),
    ("refusal", _refusal_rows),
    ("blacklist", _blacklist),
    ("erasure", _erasure),
    ("grant_revoke", _grant_revoke),
)

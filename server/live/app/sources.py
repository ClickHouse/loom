"""A namespace admin's registration of a live source: add, rotate, remove and list.

An add or a rotate runs the engine's checklist on what it would store before it takes the
namespace's claim, and stores nothing when a check fails, so a failed rotate keeps the
working credential. A re-add merges first: every field the caller left out keeps its
stored value, and a field still unset takes the engine's default. A re-add without the
credential may change what the source reads, never where or as whom it connects, so a
stored credential never reaches a host it was not sent for.

The handlers name no engine: the engine's adapter (`server.live.app.engines`) says which
fields and credential modes it takes, whether it seals a secret and how it checks a
candidate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Set as AbstractSet
from dataclasses import asdict, replace
from typing import Any, Final

from server.auth import authz
from server.auth.context import current_auth, principal_of
from server.core.datetimes import as_aware_utc, naive_utc_now_ms, utc_now
from server.core.errors import ErasureRunningError, NotFoundError, ValidationError
from server.core.listed_names import quoted_scope
from server.core.secrets_at_rest import resealed, seal, unseal
from server.live.api.models_sources import (
    RESERVED_NAMES,
    LiveSourceAddInput,
    LiveSourceCheckInput,
    LiveSourceListInput,
    LiveSourceListOutput,
    LiveSourceRemoveInput,
    LiveSourceRemoveOutput,
    LiveSourceRotateInput,
    LiveSourceRow,
)
from server.live.app import checklist, engines, notices, registrations
from server.live.app.checklist import Candidate
from server.live.app.engines import EngineAdapter
from server.live.domain import checks
from server.live.domain.checks import CheckResult
from server.live.domain.model import SYSTEM_ACTOR, Limits, SourceRow, instant
from server.live.store import sources
from server.live.store.remote_clickhouse import CREDENTIAL_PURPOSE
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import source_class_for
from server.observability import metrics
from server.operations.base import Role
from server.operations.read_projection import project_rows
from server.settings import settings

log = logging.getLogger(__name__)

# The bound of one checklist run as a whole (an add's, a rotate's, a check's), below the
# ops' `client_timeout_s`, so a client never gives up while the server goes on, and the
# re-check worker sizes its claim from it.
# not a setting: tied to the ops' declared client timeout
CHECKLIST_S: Final = 40.0
# The principal a re-check runs as: no caller's reads go through it.
_CHECK_PRINCIPAL: Final = "service"
_UNOPENED: Final = "The stored credential cannot be opened."
# The `reason` of every add refusal that asks for the credential.
CREDENTIAL_REQUIRED: Final = "credential_required"
_OTHER_ENGINE = "remove this source first to register another engine under its name"
_CHANGED = "the source changed while it was checked; nothing was stored; send it again"
_CHANGED_UNDER_CHECK = "the source changed while it was checked; nothing was stored; check it again"


def audit_subject(input: Any, response: Any) -> dict[str, Any]:
    """What an audit row of a registration change records: never the credential or the
    login."""
    out: dict[str, Any] = {"org": input.org, "namespace": input.namespace, "name": input.name}
    for f in ("source_id", "engine", "generation", "check_state"):
        if (value := getattr(response, f, None)) is not None:
            out[f] = value
    return out


def input_of(head: SourceRow, a: EngineAdapter) -> dict[str, Any]:
    """The add fields `head` holds, as a re-add that leaves them out keeps them; none its
    engine refuses."""
    c = checklist.candidate_of(head)
    stored = {
        "credential_mode": head.credential_mode,
        "host": c.host or None,
        "port": c.port or None,
        "secure": c.secure,
        "database": c.database or None,
        "login": c.login or None,
        "replica_hosts": list(c.replica_hosts),
        "objects": list(c.objects),
        "cluster_reads": c.cluster_reads,
        "limits": asdict(c.limits),
        "attested_objects": list(head.attested_objects),
        "value_columns": list(head.value_columns),
        "required_filters": json.loads(head.required_filters_json or "{}"),
        **a.option_fields_of(head.engine_json),
    }
    return {f: v for f, v in stored.items() if f not in a.refused}


def view(row: SourceRow, *, admin: bool) -> LiveSourceRow:
    """The row a caller is shown: whether it serves for every reader, connection details
    and checks for a namespace admin only."""
    serving, expires = registrations.serving_state(row, utc_now())
    out: dict[str, Any] = {
        "name": row.source_name,
        "source_id": row.source_id,
        "engine": row.engine,
        "credential_mode": row.credential_mode,
        "generation": row.generation,
        "check_state": row.check_state,
        "serving": serving,
        "checked_at": instant(row.checked_at),
        "check_ok_at": instant(row.check_ok_at),
        "check_expires_at": expires,
        "objects": list(row.objects),
        "cluster_reads": row.cluster_reads,
        "active_spec": row.active_spec,
        "pending_spec": row.pending_spec,
    }
    if admin:
        a = engines.adapter(row.engine)
        out |= {
            "checks": json.loads(row.check_items or "[]"),
            "host": row.host,
            "login": row.login,
            "port": row.port,
            "secure": row.secure,
            "database": row.database,
            "replica_hosts": list(row.replica_hosts),
            "limits": asdict(row.limits),
            "attested_objects": list(row.attested_objects),
            "value_columns": list(row.value_columns),
            "required_filters": json.loads(row.required_filters_json or "{}"),
            **(a.option_fields_of(row.engine_json) if a is not None else {}),
        }
    return LiveSourceRow.model_validate(out)


def _adapter(engine: str) -> EngineAdapter:
    a = engines.adapter(engine)
    if a is None:
        raise ValidationError(
            f"this deployment does not serve {engine} sources", reason="engine_unavailable"
        )
    return a


async def _checked(
    a: EngineAdapter, candidate: Candidate, secret: str
) -> tuple[list[CheckResult], str, str]:
    """The adapter's checklist on `candidate` within `CHECKLIST_S`: (results, the target's
    version, the objects' description). A failing check or a run past the bound refuses,
    with nothing stored."""
    try:
        async with asyncio.timeout(CHECKLIST_S):
            results, version, objects_json = await a.checklist(
                candidate, secret, principal=principal_of(current_auth())
            )
    except TimeoutError:
        raise ValidationError(
            f"the checklist did not finish within {CHECKLIST_S:.0f} seconds; nothing was stored",
            reason="check_timeout",
        ) from None
    if any(not r.ok for r in results):
        raise ValidationError(
            checks.refusal_text(results),
            reason="checklist",
            checks=checks.items_of(results, login=candidate.login),
        )
    return results, version, objects_json


def _kept_golden(
    head: SourceRow, candidate: Candidate, results: list[CheckResult]
) -> tuple[list[CheckResult], bool]:
    """`results` with the head's golden check kept when the target did not move, and
    whether it moved: the golden check never ran on another target."""
    moved = checklist.target(candidate) != checklist.target(head)
    if moved:
        return results, True
    golden = [r for r in checks.results_of(head.check_items) if r.code == "golden"]
    return checks.merge(golden, results), False


def _checked_fields(
    results: list[CheckResult], login: str, version: str, *, spec_ready: bool
) -> dict[str, Any]:
    """What a passing checklist writes, stamped with one time."""
    now = naive_utc_now_ms()
    return {
        "check_state": checks.registration_state(results, spec_ready=spec_ready),
        "checked_at": now,
        "check_ok_at": now,
        "check_items": json.dumps(checks.items_of(results, login=login)),
        "server_version": version,
        "updated_at": now,
    }


def _merged(
    input: LiveSourceAddInput, sent: AbstractSet[str], old: SourceRow | None, a: EngineAdapter
) -> LiveSourceAddInput:
    """The add a re-add asks for: the fields it sent over the head's stored ones, then the
    engine's default for a field still unset."""
    merged = {
        **(input_of(old, a) if old is not None else {}),
        **input.model_dump(include=set(sent) - {"engine"}),
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
    }
    merged |= {f: v for f, v in a.defaults.items() if merged.get(f) is None}
    return LiveSourceAddInput.model_validate(merged)


def _candidate(
    input: LiveSourceAddInput, a: EngineAdapter, engine: str, *, sent: AbstractSet[str]
) -> Candidate:
    """The candidate a merged add would store, refused before any connection when the
    engine does not take it. `sent`: the fields the caller wrote, before the merge."""
    mode: str = input.credential_mode
    if a.mode_of is not None:
        mode = a.mode_of(input)
        if "credential_mode" in sent and input.credential_mode != mode:
            raise ValidationError(
                f"credential_mode {input.credential_mode} does not match this {engine} "
                "source's options; leave it out"
            )
    if mode not in a.modes:
        raise ValidationError(f"credential_mode {mode} is not a mode of a {engine} source")
    for f in sorted(a.required):
        if getattr(input, f) in (None, "", []):
            raise ValidationError(f"`{f}` is required for a {engine} source")
    for col in input.value_columns or []:
        if col.rsplit(".", 1)[0] not in input.objects:
            raise ValidationError(
                f"value column {col}: its table is not one of objects; send value_columns "
                "without it"
            )
    for obj in input.required_filters or {}:
        if obj not in input.objects:
            raise ValidationError(
                f"required filter on {obj}: the table is not one of objects; send "
                "required_filters without it"
            )
    return Candidate(
        org=input.org,
        engine=engine,
        credential_mode=mode,
        engine_json=a.options(input),
        host=input.host or "",
        port=input.port or 0,
        secure=input.secure,
        database=input.database or "",
        login=input.login or "",
        replica_hosts=tuple(input.replica_hosts),
        objects=tuple(input.objects),
        cluster_reads=input.cluster_reads,
        limits=Limits(**input.limits.model_dump()),
        attested_objects=tuple(input.attested_objects or ()),
    )


def _secret(
    input: LiveSourceAddInput, candidate: Candidate, old: SourceRow | None, needed: bool
) -> str:
    """The secret the checklist logs in with: the one sent, or a live head's stored one for
    a re-add to the same target."""
    if not needed:
        return ""
    if input.credential is not None:
        return input.credential
    if old is None:
        raise ValidationError("credential: required on a first add", reason=CREDENTIAL_REQUIRED)
    if checklist.target(candidate) != checklist.target(old):
        raise ValidationError(
            "send the credential again to change where or as whom this source connects",
            reason=CREDENTIAL_REQUIRED,
        )
    stored = unseal(CREDENTIAL_PURPOSE, old.credential_enc)
    if not stored:
        raise ValidationError(
            "the stored credential cannot be opened; send it again", reason=CREDENTIAL_REQUIRED
        )
    return stored


def _added_row(
    c: Candidate,
    merged: LiveSourceAddInput,
    kept: SourceRow | None,
    *,
    sealed: str,
    moved: bool,
    checked: dict[str, Any],
    objects_json: str,
) -> dict[str, Any]:
    """The registration row an add writes, but its version: from the candidate and the
    merged input, keeping the live head's identity, approval and ad hoc grant. A moved
    target's active spec waits for approval there again."""
    active = kept.active_spec if kept else ""
    pending = kept.pending_spec if kept else ""
    return {
        "org": c.org,
        "namespace": merged.namespace,
        "source_name": merged.name,
        "deleted": 0,
        "source_id": kept.source_id if kept else str(uuid.uuid4()),
        "engine": c.engine,
        "credential_mode": c.credential_mode,
        "host": c.host,
        "port": c.port,
        "secure": c.secure,
        "database": c.database,
        "login": c.login,
        "credential_enc": sealed,
        "generation": kept.generation + 1 if kept else 0,
        "replica_hosts": list(c.replica_hosts),
        "objects": list(c.objects),
        "objects_json": objects_json,
        "attested_objects": list(merged.attested_objects or []),
        "value_columns": list(merged.value_columns or []),
        "ad_hoc_sql": kept.ad_hoc_sql if kept else 0,
        "ad_hoc_sql_by": kept.ad_hoc_sql_by if kept else "",
        "cluster_reads": c.cluster_reads,
        "required_filters_json": json.dumps(merged.required_filters or {}, sort_keys=True),
        "limits_json": json.dumps(asdict(c.limits), sort_keys=True),
        "engine_json": c.engine_json,
        "active_spec": active,
        "pending_spec": (pending or active) if moved else pending,
        **checked,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": writer_actor("explicit"),
        "source_class": source_class_for(default="asserted"),
        "created_at": kept.created_at if kept else checked["updated_at"],
    }


async def handle_add(input: LiveSourceAddInput) -> LiveSourceRow:
    started = int(time.time())
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    if name in RESERVED_NAMES:
        raise ValidationError(f"the name {name} is reserved")
    # Read outside the claim, for the merge and the credential decision; the claim reads
    # the head again and refuses when it moved.
    old = await registrations.row(org, ns, name, fresh=True)
    live = old if old is not None and not old.deleted else None
    sent = input.model_fields_set  # what the caller wrote: the merge fills in the rest
    if live is not None and "engine" in sent and input.engine != live.engine:
        raise ValidationError(_OTHER_ENGINE)
    engine = live.engine if live is not None else input.engine
    a = _adapter(engine)
    if refused := sorted(a.refused & sent):
        raise ValidationError(f"`{refused[0]}` is not an option of a {engine} source")
    merged = _merged(input, sent, live, a)
    candidate = _candidate(merged, a, engine, sent=sent)
    needed = a.needs_secret(candidate)
    secret = _secret(merged, candidate, live, needed)
    results, version, objects_json = await _checked(a, candidate, secret)
    async with registrations.writing(org, ns):
        head = await registrations.row(org, ns, name, fresh=True)
        if (head.version if head else None) != (old.version if old else None):
            raise ValidationError(_CHANGED)
        # None: a first add, or one after a remove, which starts afresh.
        kept = head if head is not None and not head.deleted else None
        if kept is not None and kept.engine != engine:
            raise ValidationError(_OTHER_ENGINE)
        if kept is None and await sources.count_namespace(org, ns) >= (
            settings.live_sources_max_per_namespace
        ):
            raise ValidationError("the namespace has reached live_sources_max_per_namespace")
        await registrations.require_fleet()
        moved = False
        if kept is not None:
            results, moved = _kept_golden(kept, candidate, results)
        sealed = ""
        if needed:
            sealed = (
                kept.credential_enc
                if kept is not None and merged.credential is None
                else seal(CREDENTIAL_PURPOSE, secret)
            )
        row = _added_row(
            candidate,
            merged,
            kept,
            sealed=sealed,
            moved=moved,
            checked=_checked_fields(
                results, candidate.login, version, spec_ready=bool(kept and kept.active_spec)
            ),
            objects_json=objects_json,
        )
        row["version"] = await sources.next_version(org, ns, name)
        await registrations.write(org, ns, started, source=row)
    log.info("live source %s/%s add: %s", ns, name, row["check_state"])
    return view(SourceRow.of(row), admin=True)


async def handle_rotate(input: LiveSourceRotateInput) -> LiveSourceRow:
    started = int(time.time())
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    old = await registrations.row(org, ns, name, fresh=True)
    if old is None or old.deleted:
        raise NotFoundError("no live source by that name")
    a = _adapter(old.engine)
    candidate = replace(checklist.candidate_of(old), login=input.login or old.login)
    if not a.needs_secret(candidate):
        raise ValidationError("this source holds no credential")
    results, version, objects_json = await _checked(a, candidate, input.credential)
    async with registrations.writing(org, ns):
        head = await registrations.row(org, ns, name, fresh=True)
        if head is None or head.version != old.version:
            raise ValidationError(_CHANGED)
        await registrations.require_fleet()
        results, moved = _kept_golden(head, candidate, results)
        row = await registrations.write_next(
            head,
            started,
            login=candidate.login,
            credential_enc=seal(CREDENTIAL_PURPOSE, input.credential),
            generation=head.generation + 1,
            objects_json=objects_json,
            pending_spec=(head.pending_spec or head.active_spec) if moved else head.pending_spec,
            **_checked_fields(results, candidate.login, version, spec_ready=bool(head.active_spec)),
        )
    log.info("live source %s/%s rotate: %s", ns, name, row["check_state"])
    return view(SourceRow.of(row), admin=True)


async def _rechecked(
    a: EngineAdapter, head: SourceRow
) -> tuple[list[CheckResult], str, str] | None:
    """The engine's checklist on the stored registration within `CHECKLIST_S`: (results,
    version, objects' description), or None when the run was cut. A stored credential
    that cannot be opened fails the login with no connection."""
    c = checklist.candidate_of(head)
    secret = ""
    if a.needs_secret(c):
        secret = unseal(CREDENTIAL_PURPOSE, head.credential_enc)
        if not secret:
            return [checks.result("login", False, detail=_UNOPENED)], "", ""
    try:
        async with asyncio.timeout(CHECKLIST_S):
            return await a.checklist(c, secret, principal=_CHECK_PRINCIPAL)
    except TimeoutError:
        return None


def _timeout_text(row: SourceRow) -> str:
    _, expires = registrations.serving_state(row, utc_now())
    stands = (
        f"the last passing check stands until {as_aware_utc(expires):%Y-%m-%d %H:%M} UTC."
        if expires is not None
        else "this live source has no passing check."
    )
    return f"The checklist did not finish within {CHECKLIST_S:.0f} seconds; {stands}"


async def recheck(org: str, ns: str, name: str, *, notify: bool) -> dict[str, Any] | None:
    """Run the stored registration's checklist again, every item but the golden one, which
    keeps what approval proved, and write the verdict: the row written, or None when the
    registration is gone, or changed or went while it was checked, so nothing was written.
    A failed run keeps the stored `check_ok_at` and objects, so a refused registration's
    age is never restarted; a run cut at `CHECKLIST_S` writes only `checked_at`, which puts
    the registration behind the others due, and refuses with `check_timeout`. With
    `notify`, every run that reads refused tells the owners (`notices.notify_owner`): the
    inbox keeps one notice per registration and UTC day, and the audit row and the metric
    count the turn to refused once."""
    started = int(time.time())
    head = await registrations.row(org, ns, name, fresh=True)
    if head is None or head.deleted:
        return None
    a = _adapter(head.engine)
    ran = await _rechecked(a, head)
    async with registrations.writing(org, ns, wait_s=registrations.WRITE_WAIT_S):
        current = await registrations.row(org, ns, name, fresh=True)
        if (
            current is None
            or current.deleted
            or current.source_id != head.source_id
            or current.credential_enc != head.credential_enc
            or checklist.candidate_of(current) != checklist.candidate_of(head)
        ):
            return None
        now = naive_utc_now_ms()
        actor = writer_actor(SYSTEM_ACTOR)
        if ran is None:
            await registrations.write_next(current, started, checked_at=now, actor=actor)
            metrics.record_live_check_failure(reason="timeout")
            raise ValidationError(_timeout_text(current), reason="check_timeout")
        results, version, objects_json = ran
        golden = [r for r in checks.results_of(current.check_items) if r.code == "golden"]
        results = checks.merge(golden, results)
        ok = all(r.ok for r in results)
        row = await registrations.write_next(
            current,
            started,
            actor=actor,
            checked_at=now,
            check_ok_at=now if ok else current.check_ok_at,
            check_items=json.dumps(checks.items_of(results, login=current.login)),
            check_state=checks.registration_state(results, spec_ready=bool(current.active_spec)),
            objects_json=objects_json if ok else current.objects_json,
            server_version=version or current.server_version,
        )
    failing = [r.code for r in results if not r.ok]
    if notify and row["check_state"] == "refused":
        await notices.notify_owner(
            current,
            kind="refused",
            subject={"items": failing},
            turned=current.check_state != "refused",
        )
    for code in failing:
        metrics.record_live_check_failure(reason=code)
    log.info("live source %s/%s check: %s", ns, name, row["check_state"])
    return row


async def handle_check(input: LiveSourceCheckInput) -> LiveSourceRow:
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    # The admin reads the verdict in the reply: no notice.
    row = await recheck(org, ns, name, notify=False)
    if row is None:
        head = await registrations.row(org, ns, name, fresh=True)
        if head is None or head.deleted:
            raise NotFoundError("no live source by that name")
        raise ValidationError(_CHANGED_UNDER_CHECK)
    return view(SourceRow.of(row), admin=True)


def remove_summary(
    name: str, namespace: str, *, found: bool, applied: bool, sealed: bool, operations: int
) -> str:
    """The one sentence a remove answers, which the CLI prints as it is."""
    if not found:
        return f"No live source named {name} in {namespace}; nothing was removed."
    clauses = ["its stored credential"] if sealed else []
    if operations == 1:
        clauses.append("its operation")
    elif operations > 1:
        clauses.append(f"its {operations} operations")
    what = name
    if len(clauses) == 1:
        what = f"{name} and {clauses[0]}"
    elif clauses:
        what = f"{name}, {clauses[0]} and {clauses[1]}"
    return f"{'Removed' if applied else 'Removes'} {what}."


async def handle_remove(input: LiveSourceRemoveInput) -> LiveSourceRemoveOutput:
    started = int(time.time())
    org, ns, name = input.org, input.namespace, input.name
    if input.apply:
        await registrations.require_fleet()

    def answer(head: SourceRow | None, operations: int) -> LiveSourceRemoveOutput:
        found = head is not None and not head.deleted
        return LiveSourceRemoveOutput(
            removed=found,
            dry_run=not input.apply,
            name=name,
            operations=operations,
            summary=remove_summary(
                name,
                ns,
                found=found,
                applied=input.apply,
                sealed=bool(head and head.credential_enc),
                operations=operations,
            ),
        )

    async with registrations.writing(org, ns):
        head = await registrations.row(org, ns, name, fresh=True)
        if head is None or head.deleted:
            return answer(None, 0)
        operations = await sources.count_operations(org, ns, name, head.active_spec)
        if input.apply:
            await registrations.write_next(
                head, started, deleted=1, credential_enc="", check_state="refused"
            )
    log.info("live source %s/%s remove: %s", ns, name, "applied" if input.apply else "dry run")
    return answer(head, operations)


async def handle_list(input: LiveSourceListInput) -> LiveSourceListOutput:
    # An unverifiable verdict hides what only an admin is shown, and marks the request
    # the server's.
    admin = await authz.row_in_scope(input.org, input.namespace, Role.ADMIN)
    rows = await sources.list_namespace(input.org, input.namespace, input.limit)
    return LiveSourceListOutput(
        sources=project_rows(
            [view(SourceRow.of({**r, "credential_enc": ""}), admin=admin) for r in rows],
            LiveSourceRow,
            input.fields,
            always=frozenset({"name", "source_id"}),
        )
    )


async def reseal_registry(*, dry_run: bool, ch: Any) -> tuple[int, list[str]]:
    """`loom secrets reseal` of the sealed live source credentials. A namespace erasure
    deletes the namespace's rows, so each row is sealed again from a re-read under its
    namespace's claim, and written only while no erasure has reached the namespace since.
    How many were resealed (with `dry_run`, would be), and the keys of those neither root
    opens."""
    count = 0
    lost: list[str] = []
    for seen in await sources.sealed_keys(ch=ch):
        org, namespace, name = seen["org"], seen["namespace"], seen["source_name"]
        started = int(time.time())
        async with registrations.writing(org, namespace, wait_s=registrations.WRITE_WAIT_S):
            head = await registrations.row(org, namespace, name, fresh=True)
            if head is None or not head.credential_enc:
                continue
            new = resealed(CREDENTIAL_PURPOSE, head.credential_enc)
            if new is None:
                if not unseal(CREDENTIAL_PURPOSE, head.credential_enc, warn=False):
                    lost.append(f"{org}/{namespace}/{name}")
                continue
            if not dry_run:
                try:
                    # The row as it was, its credential sealed under the current root.
                    await registrations.write_next(
                        head,
                        started,
                        credential_enc=new,
                        actor=head.actor,
                        updated_at=head.updated_at,
                    )
                except ErasureRunningError:
                    raise ErasureRunningError(
                        f"an erasure of {quoted_scope(org, namespace)} may still run; "
                        "reseal again once it finishes"
                    ) from None
            count += 1
    return count, lost

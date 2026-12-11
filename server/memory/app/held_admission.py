"""Admitting held writes under the Postgres authority (the `held_admission` worker).

Each pass leases a batch of one namespace's held writes (`pg_held_admission.lease_batch`)
and admits them in lease order, by when each could next be leased, so a deferred write goes
behind the writes that have not waited. What decides a write before its commit is read first
(`prejudge`: an erasure, an erased id, a commit on its key since it was held, an older write
of its key still waiting). Then the writer's stored claims are checked against current
storage, fail closed: a revocation list this process cannot read defers the write, a revoked
token or a grant that no longer writes to the namespace refuses it. Then the write path runs
again under those claims, with no hold: its commit judges the held write once more and
records the verdict in its own transaction, and its refusal checks (the blacklist, an
erasure's or a redaction's refused text) refuse it as they would the request. The history
policy is not judged again: the transports' gate judged the request
(docs/architecture/storage-authority.md#held-writes)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from collections import Counter
from contextvars import ContextVar
from typing import Any

from clickhouse_connect.driver.exceptions import DatabaseError
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

from server.auth import aliases, authz, fail_closed, keyring, login, revocation, scim
from server.auth.authz import Role
from server.auth.context import set_current_auth
from server.auth.gateway import is_end_user
from server.auth.jwt import (
    READ_SCOPES,
    AuthInfo,
    AuthUnavailable,
    TokenError,
    _check_not_revoked,
    _check_org_admin_kept,
)
from server.code.app import member_writes
from server.core import grant_cache, org_registry
from server.core.ch import own_write_reads
from server.core.ch_errors import error_code, is_transient_network_error, refused_nothing
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    IdentityIncompleteError,
    LoomServerError,
    error_class,
)
from server.core.secrets_at_rest import unseal
from server.identity.domain.read_scope import read_filters_bound, resolve_read_filters
from server.llm import customer
from server.memory.api.models_crud import MemorySetInput, MemoryUpdateByIdInput
from server.memory.store import pg_held, pg_held_admission
from server.memory.store.pg_held_admission import HeldLost, HeldNotAdmitted, Ticket
from server.observability.traffic_class import normalize_class
from server.settings import settings

log = logging.getLogger(__name__)

# A merge's evidence bump, owed once `merged` is recorded: (the request, the peer). The
# admission's task runs it after the admission's time limit, so a slow bump never makes a
# recorded verdict count as waiting.
_REINFORCE: ContextVar[tuple[MemorySetInput | MemoryUpdateByIdInput, str] | None] = ContextVar(
    "held_admission_reinforce", default=None
)

_AUTH = TypeAdapter(AuthInfo)
# Every role name this build knows, those that grant nothing on a namespace (org_admin)
# included: a write whose role this build knows is judged by it, never left to wait.
_ROLE_NAMES = frozenset(r.name.lower() for r in Role)


async def admit_batch(limit: int, lease_s: float, budget_s: float) -> Counter[str]:
    """Lease and admit one namespace's held writes, starting none after `budget_s` seconds
    and giving each at most that long; one not started is released for the next pass. The
    count of each verdict recorded without a commit, of `committed` and of `waiting` for a
    write left held. A write of an org that is not active (`org_registry.work_refused`)
    is neither leased nor, once leased, admitted: it waits in place for the org."""
    counts: Counter[str] = Counter()
    refused = await org_registry.work_refused()
    if refused is None:
        return counts
    batch = await pg_held_admission.lease_batch(limit, lease_s, refused=refused)
    if batch:
        # The org's group and collection grants are read again once per batch.
        grant_cache.invalidate(batch[0].org, kind=grant_cache.GROUPS)
        grant_cache.invalidate(batch[0].org, kind=grant_cache.COLLECTIONS)
    started = time.monotonic()
    for i, t in enumerate(batch):
        if time.monotonic() - started > budget_s:
            await pg_held_admission.release(batch[i:])
            counts["waiting"] += len(batch) - i
            break
        if not org_registry.takes_work(t.org, refused):
            # It keeps its lease and counts no attempt, as a refused item does.
            counts["waiting"] += 1
            continue
        # Its own task, so the claims it binds end with it.
        verdict = await asyncio.create_task(_admit_within(t, budget_s))
        counts[verdict or "waiting"] += 1
    return counts


async def _admit_within(t: Ticket, seconds: float) -> str | None:
    """`admit(t)` within `seconds`, under the org's model calls. One that runs past them is
    cancelled (a commit that landed stands) and waits, keeping its lease, with no attempt:
    the write was acknowledged, so a slow embedder, ClickHouse or model never refuses it.
    One whose store fails is left held for a later pass."""
    org, namespace = t.key[0], t.key[1]
    subject = str((t.principal or {}).get("subject") or "")
    try:
        with customer.for_org(org, namespace=namespace, subject=subject, user_id=t.key[3]):
            async with asyncio.timeout(seconds):
                verdict = await admit(t)
    except TimeoutError:
        log.warning("held_admission: %s ran past %.0f s; it waits", t.held_id, seconds)
        return None
    except Exception as e:  # noqa: BLE001 — one write's failure must not stop the batch
        log.warning("held_admission: %s stays held: %s", t.held_id, error_summary(e))
        return None
    owed = _REINFORCE.get()
    if owed is not None:
        from server.memory.app.conflicts import auto_reinforce_peer

        await auto_reinforce_peer(owed[0], owed[1], ch=None)  # never raises
    return verdict


async def admit(t: Ticket) -> str | None:
    """Admit `t`: the verdict recorded, or None when it stays held (a wait, a deferral,
    a failure to retry) or is no longer this admission's."""
    try:
        found = await pg_held_admission.prejudge(t)
    except HeldLost:
        return None
    if found is not None:
        return await pg_held_admission.settle(t, found)
    try:
        auth = _claims(t)
        request = _request(t)
    except Unreadable:
        log.info("held_admission: %s waits for a build that reads it as written", t.held_id)
        return await pg_held_admission.settle(t, "defer")
    try:
        refusal = await _claims_refusal(auth, t)
    except Exception as e:  # noqa: BLE001 — a check that cannot be read never admits
        if await _outage(e):
            log.info(
                "held_admission: %s waits on its claims check: %s", t.held_id, error_summary(e)
            )
            return await pg_held_admission.settle(t, "defer")
        log.warning("held_admission: %s claims check failed: %s", t.held_id, error_summary(e))
        return await pg_held_admission.settle(t, "defer", failed="ADMISSION_FAILED")
    if refusal is not None:
        return await pg_held_admission.settle(t, "refused", detail=refusal)
    return await _replay(t, auth, request)


class Unreadable(Exception):
    """Stored claims or a request this build does not read back as written: a field or a
    value it does not know. The build that held the write read it, so it waits, with no
    attempt, for a build that reads it, and is never refused or replayed without what this
    build would drop. A field the stored claims or request leave out reads as a token or a
    request without it would."""


def _plain(value: Any) -> Any:
    """`value` as JSON reads it back, so stored and rebuilt claims compare."""
    return json.loads(json.dumps(value, default=str))


# TIMEOUT_EXCEEDED, TOO_SLOW: ClickHouse ending a slow statement at, or as it projects past,
# the time limit Loom sets, as a client timeout would.
_CH_TIME_LIMIT_CODES = (159, 160)


async def _outage(error: Exception) -> bool:
    """A store or list the write reads that is not there yet: a wait, no attempt. That
    includes a timeout, ClickHouse's own included, a ClickHouse state that clears by itself
    (too many queries, Keeper lost), and a connection that failed while ClickHouse answers
    no probe; one that failed while it answers is the request's own, and counts."""
    if isinstance(error, (AuthUnavailable, TimeoutError)):
        return True
    if isinstance(error, DatabaseError) and error_code(error) in _CH_TIME_LIMIT_CODES:
        return True
    if isinstance(error, LoomServerError):
        return error_class(error.code, error.status_code)[1]
    return is_transient_network_error(error) or await refused_nothing(error, probe=True)


def _claims(t: Ticket) -> AuthInfo | None:
    """The writer's claims as the hold stored them, its signing key's identity unsealed;
    None for a write held with auth off. Raises Unreadable for claims this build does not
    read back as written, or that hold a value it does not know; a claim they leave out
    reads as its default. A key identity that no longer unseals (the root secret rotated
    past it) reads as none, which a deployment requiring auth refuses."""
    if not t.principal:
        return None
    claims = dict(t.principal)
    sealed = claims.get("signing_authority")
    if sealed is not None:
        if not isinstance(sealed, str):
            raise Unreadable
        opened = unseal(pg_held.SIGNING_PURPOSE, sealed)
        try:
            claims["signing_authority"] = json.loads(opened) if opened else None
        except ValueError:
            raise Unreadable from None
    try:
        auth = _AUTH.validate_json(json.dumps(claims))
    except ValidationError:
        raise Unreadable from None
    rebuilt = _plain(dataclasses.asdict(auth))
    if any(k not in rebuilt or rebuilt[k] != v for k, v in _plain(claims).items()):
        raise Unreadable
    # Values a string claim may hold that this build does not know, which the verifier
    # refuses or reads as none: read as they are, a read scope would widen to the namespace
    # and a role on the write's namespace would grant nothing.
    if auth.read_scope and auth.read_scope not in READ_SCOPES:
        raise Unreadable
    if normalize_class(auth.traffic_class) != auth.traffic_class:
        raise Unreadable
    if any(
        ns == t.key[1] and role.strip().lower() not in _ROLE_NAMES for ns, role in auth.ns_roles
    ):
        raise Unreadable
    return auth


def _request(t: Ticket) -> MemorySetInput | MemoryUpdateByIdInput:
    """`t`'s request as the hold stored it, in a `json` column that keeps the text it
    wrote, numbers included. Raises Unreadable for one this build does not read back as
    written; a field it leaves out reads as a request without it would."""
    update = t.operation == "memory.update_by_id"
    model = MemoryUpdateByIdInput if update else MemorySetInput
    try:
        request = model.model_validate(t.request)
    except ValidationError:
        raise Unreadable from None
    if request.model_dump(mode="json", exclude_unset=True) != t.request:
        raise Unreadable
    return request


async def _claims_refusal(auth: AuthInfo | None, t: Ticket) -> str | None:
    """Why the stored claims no longer write `t` (an error code), or None. Raises
    AuthUnavailable while what decides it cannot be read (the revocation list, the keyring,
    provisioning, a grant). The checks are the verifier's for the token, read now; a token
    that expired since is not refused: the write was accepted while it was valid."""
    org, namespace = t.key[0], t.key[1]
    if auth is None:
        return "AUTH_REQUIRED" if settings.auth_actually_required() else None
    if is_end_user(auth):
        # Its issuer's key is not in the keyring: the issuer must still sign for the org.
        issuer = settings.end_user_issuers().get(auth.impersonated_by)
        if issuer is None or not issuer.signs_for(auth.org):
            return "AUTH_REVOKED"
    elif auth.impersonated_by and auth.impersonated_by not in settings.trusted_callers_set:
        # A gateway acting for a user (`gateway.effective_auth`) no longer trusted.
        return "AUTH_REVOKED"
    if not is_end_user(auth) and settings.auth_actually_required():
        # The key the token was verified with, retired since (`loom signing-key retire`), or
        # none recorded: refused.
        if not keyring.loaded() or keyring.stale():
            raise AuthUnavailable("the signing keyring is not loaded")
        if auth.signing_authority is None or not auth.signing_authority.current():
            return "AUTH_REVOKED"
    token = revocation.claims_token(auth)
    try:
        _check_not_revoked(token)
        if revocation.carries_org_admin(auth):
            _check_org_admin_kept(token, auth.org)
    except AuthUnavailable:
        raise
    except TokenError:
        return "AUTH_REVOKED"
    if await revocation.claims_revoked(auth):
        return "AUTH_REVOKED"
    try:
        if await scim.refuses_auth(auth):
            return "AUTH_REVOKED"
    except login.SignInUnavailable as e:
        raise AuthUnavailable("SCIM provisioning cannot be read yet") from e
    # A grant removed a moment ago elsewhere refuses: the writer's cached grants are read
    # again (the org's group and collection grants once per batch, `admit_batch`).
    spellings = await aliases.verified_spellings(org, auth.subject)
    grant_cache.invalidate(org, [*spellings, auth.creator, *auth.parent_subjects])
    # The transports' gate for the op, so a code namespace's member is admitted as on the
    # request, and its replay refuses another principal's row as the request would.
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME[t.operation]
    fail_closed.reset()
    try:
        with own_write_reads():
            await authz.check_acted_for(auth, org)
            await member_writes.authorize_op(
                auth, op, org=org, namespace=namespace, **authz.scope_flags(op)
            )
    except PermissionError as e:
        # A grant read that failed refuses a request, but this write was acknowledged: it
        # waits for the store, as for any other outage.
        if getattr(e, "unverified", False) or fail_closed.unreadable():
            raise AuthUnavailable("a grant the claims check needs cannot be read") from e
        return "AUTH_INSUFFICIENT"
    return None


async def _replay(
    t: Ticket, auth: AuthInfo | None, request: MemorySetInput | MemoryUpdateByIdInput
) -> str | None:
    """Run `t`'s op again under `auth`, with no hold, its commit to the key judging `t`."""
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.write import handle_memory_set

    set_current_auth(auth)
    try:
        # The read scope the request had, as the transports bind it.
        scope = resolve_read_filters(
            requested=getattr(request, "read_scope", None),
            user_id=getattr(request, "user_id", None),
            session_id=getattr(request, "session_id", None),
            auth=auth,
        )
    except (AuthInsufficientError, IdentityIncompleteError) as e:
        return await _failed(t, e)
    with read_filters_bound(auth, scope), pg_held_admission.admitting(t):
        fail_closed.reset()
        try:
            applied = True
            if isinstance(request, MemoryUpdateByIdInput):
                applied = (await handle_memory_update_by_id(request)).updated
                memory_id = request.memory_id
            else:
                memory_id = (await handle_memory_set(request)).memory_id
            # A merge names the memory it merged into; its version is 0, as no revision was
            # committed (`memory.held_status`).
            merged_into = {"memory_id": memory_id, "version": 0}
        except HeldLost:
            return None
        except HeldNotAdmitted as e:
            return await pg_held_admission.settle(t, e.outcome)
        except Exception as e:  # noqa: BLE001 — one write's failure must not stop the batch
            if pg_held_admission.recorded():
                # Its commit recorded the verdict; a later step that failed undoes nothing.
                return "committed"
            return await _failed(t, e)
        if pg_held_admission.recorded():
            return "committed"
        if not applied and fail_closed.unreadable():
            # Its memory's grants could not be read (`namespace_for_id`): an outage.
            return await pg_held_admission.settle(t, "defer")
        if not applied:
            # An update that found no memory to write in one namespace the claims write (a
            # grant gone, the id in several namespaces) is not merged: it waits, counting an
            # attempt, until the judgement supersedes it or the attempts refuse it.
            return await pg_held_admission.settle(t, "defer", failed="RESOURCE_NOT_FOUND")
        # The write path committed nothing to the key: it already holds the value, or the
        # write merged into another row, which is reinforced only once the verdict is
        # recorded (best effort, as on a request), after the admission (`_admit_within`).
        verdict = await pg_held_admission.settle(t, "merged", revision=merged_into)
        peer = pg_held_admission.owed_reinforcement()
        if verdict == "merged" and peer:
            _REINFORCE.set((request, peer))
        return verdict


async def _failed(t: Ticket, error: Exception) -> str | None:
    """The verdict for a replay that failed before its commit to the key landed: a coded
    answer as `_answered` judges it, an outage a wait (no attempt), anything else a failure
    no wait clears."""
    if isinstance(error, (HTTPException, LoomServerError)):
        return await _answered(t, error)
    if await _outage(error):
        # A store the write path reads not answering (a ClickHouse network error, a
        # timeout): the write waits for it, as for its embedder.
        log.info("held_admission: %s waits: %s", t.held_id, error_summary(error))
        return await pg_held_admission.settle(t, "defer")
    log.warning("held_admission: %s failed: %s", t.held_id, error_summary(error))
    return await pg_held_admission.settle(t, "defer", failed="ADMISSION_FAILED")


# What holds the org's model calls (its switch, the gateway's setting), which an operator
# clears: the write waits for it as for a setting.
_OPERATOR_CODES = frozenset(hold.code for hold in customer.HOLDS)


async def _answered(t: Ticket, error: HTTPException | LoomServerError) -> str | None:
    """The verdict for the write path's coded answer: a wait for an outage, contention, a
    setting or an operator; a refusal for a 4xx about the write; and for any other
    failure an attempt, past `LOOM_PG_HELD_ADMISSION_MAX_ATTEMPTS` a refusal."""
    code, status = _code(error)
    category, retryable = error_class(code, status)
    if retryable or category == "configuration" or code in _OPERATOR_CODES:
        log.info("held_admission: %s waits: %s", t.held_id, error_summary(error))
        return await pg_held_admission.settle(t, "defer")
    if 400 <= status < 500:
        return await pg_held_admission.settle(t, "refused", detail=code)
    log.warning("held_admission: %s failed: %s", t.held_id, error_summary(error))
    return await pg_held_admission.settle(t, "defer", failed=code)


def _code(error: HTTPException | LoomServerError) -> tuple[str, int]:
    if isinstance(error, LoomServerError):
        return error.code, error.status_code
    detail: Any = error.detail
    code = detail.get("code", "") if isinstance(detail, dict) else ""
    return str(code or "REFUSED"), error.status_code

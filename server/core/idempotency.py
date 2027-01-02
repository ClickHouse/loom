"""Server-side idempotency cache backed by `loom.idempotency`.

The lookup reads with sequential consistency, so a retry landing on another
replica sees an answer stored a moment ago. A miss takes the key's deployment-wide
in-progress claim (`server.core.leases`) until the request has answered, by which
time the answer is stored: a duplicate arriving meanwhile, on any replica, is
answered IDEMPOTENT_IN_PROGRESS (retry after a moment) instead of running the
handler twice. A keyed call fails closed: a stored answer that cannot be read, or a
claim store that cannot answer, refuses it with 503 BACKEND_UNAVAILABLE, since running
it could apply its write a second time. Read-only ops, ops declared `replays=False` and
a call its op's `keeps_answer` answers false for bypass the cache. Storing the answer
stays best-effort: the write has applied by then, so a failed store lets one resend run
again, except for the ops that record their key with their write. Under Postgres the
ops in `COMMITTED_REPLAY_OPS` commit it with their revisions; under ClickHouse only the
ops in `ROW_REPLAY_OPS` record it on the revision they write (`client_op_id`).

A stored answer belongs to whoever caused it: the row key
is `scoped_key` over the caller's own org and subject, the end user its token is
pinned to, the parties its call runs through, the operation and the client's key,
the row carries the org the call acted in and the caller as it is there
(`principals.subject_in`), and both transports consult the cache only after the
token, authorization and policy gates have admitted the call. A replay therefore
never reaches an anonymous caller, another tenant, another end user of the same
subject, a call of the subject through another party or another operation. The body
hash holds the audience a content call was answered for (`request_hash`).

The row of a call to an op addressed by a row's id also records, in `row_namespace`,
the namespace its handler's check admitted the caller on as the one that holds that
row, or "-" where it admitted the caller on none: the transports serve that answer to a
repeat whose caller holds the op's role on the recorded namespace
(`gates.idempotency_check`). Every other row records "".

Every row also records, in `handler_checks`, each namespace the call's handler was
admitted on beside the ones a repeat is checked on anyway, with the name of the highest
role it was admitted at: the transports serve the answer to a repeat whose caller holds
each of those roles. A row that records none is served on the checks above alone.

Every row also records, in `served_namespaces`, the namespaces the call's handler noted
it served from (`request_work.served_namespaces`), and in `served_items` each mirrored
document it noted it served (`request_work.served_items`): a replay of a content call
records them as the resend's run's reads, as the first call recorded them
(`run_reads.record_replay`).

Every row also records, in `touched_labelled`, whether the call wrote, removed or was
served a row that not every reader of its namespace reads
(`request_work.touched_labelled`): a replay runs no handler, so its ledger row reads this
to keep no payload, as the first call's row kept none. An answer rebuilt from what an
earlier send committed (`_committed_hit`) is judged by the label columns of the rows it
committed, and counts as one that touched a labelled row where it cannot tell.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, NamedTuple

from cryptography.exceptions import InvalidTag

from server.core import (
    audit_label,
    election_fence,
    governance_journal,
    leases,
    naming,
    org_registry,
    pg,
    request_work,
)
from server.core.background import TaskSet
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.credential_fields import carries_credential
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, NotFoundError
from server.core.label_scope import ItemRef
from server.core.read_envelope import AudienceInput
from server.core.seal import SEALED, SealedTable, ciphertext, seal_content, unseal_content
from server.settings import settings

log = logging.getLogger(__name__)

TTL = timedelta(hours=24)
# The label of the key a body that holds a credential is hashed under (`request_hash`).
_CREDENTIAL_LABEL = b"loom-idempotency-credential-body"
# The message of IDEMPOTENT_CONFLICT, whichever transport or step answers it: the key was
# sent before with another body or other tool arguments, or for another audience.
CONFLICT_MESSAGE = "Idempotency key reused with different arguments"
# Stored in `response_headers` on an empty-body replay row when a keyed call returned a
# read-only preview without writing (`request_work.note_unkept_answer`): retries under the
# same key run the handler read-only (`request_work.note_preview_replay`) without storing
# any preview listing.
PREVIEW_ONLY_HEADER = "X-Loom-Preview-Only"


def is_preview_only(hit: CacheHit) -> bool:
    """Whether `hit` marks a key whose first send returned a read-only preview without
    storing its listing."""
    return hit.headers.get(PREVIEW_ONLY_HEADER) == "1"


@dataclass(frozen=True)
class CacheHit:
    status_code: int
    body: dict[str, Any] | list[Any] | str | int | float | bool | None
    headers: dict[str, str]
    # The namespace the row records (`store`), or that holds the row a committed
    # memory.update_by_id revised, a shadow's target for a row of a derived shadow
    # (`_committed_hit`): "" where it records none.
    row_namespace: str = ""
    # The checks the row records (`store`): namespace to role name; empty for none.
    handler_checks: dict[str, str] = field(default_factory=dict)
    # The namespaces the call's handler noted it served from (`store`); empty for none.
    served_namespaces: tuple[str, ...] = ()
    # The mirrored documents the call's handler noted it served (`store`); empty for none.
    served_items: tuple[ItemRef, ...] = ()
    # Rebuilt from what an earlier send committed (`_committed_hit`), not a stored answer.
    committed: bool = False
    # The call wrote, removed or was served a labelled row (`store`); a committed answer
    # reads it off the rows it committed (`_committed_hit`).
    touched_labelled: bool = False


@dataclass(frozen=True)
class CacheResult:
    """Result of `check()`. At most one of `hit` / `conflict` is set;
    a fresh miss is `(hit=None, conflict=False)`. `in_progress` (with
    `conflict`): a request with this key is still running."""

    hit: CacheHit | None
    conflict: bool
    in_progress: bool = False


# The in-progress claim is renewed while the handler runs; a holder that dies
# frees the key after this.
IN_PROGRESS_TTL_S = 60
_releases = TaskSet()
# Under the Postgres authority: the (org, key, lease token) this request claimed and
# its operation; a memory commit of the operation marks the key committed in the same
# transaction.
_bound: ContextVar[tuple[str, str, int] | None] = ContextVar("loom_idempotency_key", default=None)
_bound_op: ContextVar[str] = ContextVar("loom_idempotency_op", default="")


class CommittedRow(NamedTuple):
    """A row this request committed under its key, which a repeat of the request answers,
    or, with `lost`, may have: that error lost the answer of its commit."""

    memory_key: str
    memory_id: str
    version: int
    status: str
    lost: Exception | None = None


# What this request committed under its key so far, in commit order: one list a claim, so
# the tasks a handler starts note into it too.
_committed: ContextVar[list[CommittedRow] | None] = ContextVar(
    "loom_idempotency_committed", default=None
)
# Under the ClickHouse authority, the operations whose revision carries the request's key
# (`client_op_id`): a resend whose stored answer is missing is answered from that revision.
ROW_REPLAY_OPS = frozenset({"memory.update", "memory.update_by_id"})
# The operations whose answer `_committed_hit` rebuilds from their revisions. Another
# operation's commit (`profile.set` writes through memory.set) leaves its key running.
COMMITTED_REPLAY_OPS = frozenset(
    {"memory.set", "memory.bulk_set", "memory.append_batch", *ROW_REPLAY_OPS}
)
# Under the ClickHouse authority: the (scoped key, body hash) this request's revision
# records and looks up, None when its operation is not one of ROW_REPLAY_OPS or it sent no
# key.
_row_key: ContextVar[tuple[str, str] | None] = ContextVar("loom_idempotency_row_key", default=None)
# Replay outcomes since the process started, by (operation, result): `replayed` (a stored
# answer served), `committed` (an answer rebuilt from what the request committed),
# `conflict`, `in_progress`, `refused` (the store did not answer) and `store_failed` (an
# answer not kept). `loom.idempotent.replays_total` reads them.
_OUTCOMES: Counter[tuple[str, str]] = Counter()


def bound_key() -> tuple[str, str, int] | None:
    """The claim a commit marks committed, when the request's operation replays one."""
    return _bound.get() if _bound_op.get() in COMMITTED_REPLAY_OPS else None


def note_committed(rows: Iterable[Mapping[str, Any]], *, lost: Exception | None = None) -> None:
    """Note `rows`, which a commit stored and marked this request's key with, or may have
    when `lost` lost its answer."""
    noted = _committed.get()
    if noted is not None:
        noted += [
            CommittedRow(
                str(r["memory_key"]),
                str(r["memory_id"]),
                int(r["version"]),
                str(r.get("status") or "active"),
                lost,
            )
            for r in rows
        ]


def committed() -> Sequence[CommittedRow]:
    """What this request committed, or may have, under its key: once it holds a row, a
    repeat of the request can answer these rows and run nothing. Empty with no key, or for
    an operation whose commits do not mark it."""
    return _committed.get() or ()


def bind_row_key(operation: str, key: str, body_hash: str) -> None:
    """Under the ClickHouse authority, after a miss: the key and body hash the request's
    revision records, when its operation replays from its row."""
    _row_key.set((key, body_hash) if operation in ROW_REPLAY_OPS else None)


def row_key() -> tuple[str, str] | None:
    """The (scoped key, body hash) this request's revision records and looks up; None for
    none."""
    return _row_key.get()


def client_op_id() -> str:
    """The `client_op_id` column of this request's revision, "<scoped key>.<body hash>";
    "" for none."""
    bound = _row_key.get()
    return f"{bound[0]}.{bound[1]}" if bound is not None else ""


def unbind() -> None:
    """Forget the claim of the previous call in this context (an MCP batch runs its
    calls in one), so a call without a key commits under none."""
    _bound.set(None)
    _bound_op.set("")
    _committed.set(None)
    _row_key.set(None)


def note(operation: str, result: str) -> None:
    """Count one replay outcome of `operation`; one that answers the request is named on
    its ledger row too."""
    _OUTCOMES[operation, result] += 1
    if result in request_work.IDEMPOTENT_ANSWERS:
        request_work.note_idempotent_replay(result)


def outcomes() -> dict[tuple[str, str], int]:
    """The replay outcomes counted since the process started (`note`)."""
    return dict(_OUTCOMES)


def unanswered() -> BackendUnavailableError:
    """The refusal of a keyed call whose stored answer or claim could not be read: nothing
    ran, so the same call may be sent again."""
    return BackendUnavailableError(
        "the idempotency store did not answer; resend the same call with the same key",
        retry_after_s=1,
        reason="idempotency_unavailable",  # a client resends it with its key on any op
        retryable=True,
    )


def hash_body(body: Any) -> str:
    """Deterministic content hash. Sorted keys; tolerates `None` body."""
    return hashlib.sha256(_encoded(body)).hexdigest()


def _encoded(body: Any) -> bytes:
    return json.dumps(body if body is not None else {}, sort_keys=True, default=str).encode()


def request_hash(
    payload: Any,
    *,
    unset: tuple[str, ...] = (),
    audience: str | dict[str, str | bool] = "",
    sent: Mapping[str, str] | None = None,
) -> str:
    """The hash an idempotency row keys a request's body on: the op's
    validated input, every field as the handler receives it. Both transports
    hash it, so a key sent over HTTP replays over MCP and back. `unset` names
    fields a transport filled on the caller's behalf (MCP's session run and its
    argument defaults) that reset to the model default first — they say which
    connection carried the call, not what was asked. `memory.set`'s `wait_for_verdict`
    is hashed only when it is true, so a call without it hashes as on a build that has
    no such field. `audience` is the audience a content call was answered for
    (`server.auth.reach`), which a header or a token's claim names outside the input: a
    group, `everyone` or `public` as sent, and a person as sent with the principal the
    name resolved to and whether the reach narrows. It stands in the input's
    `AudienceInput.audience` field, so a retry for another audience, or for a person
    audience that resolves or narrows otherwise, is another request and never replays the
    answer of the first; a call for none hashes as the same body on a model without the
    field. `sent` holds the fields the server addressed elsewhere (a private note's
    namespace), as the caller sent them.
    A body with a credential field, at any depth, is hashed under a key only the
    deployment holds (`LOOM_JWT_SECRET`), so whoever reads the stored hash has nothing
    to test a guessed password or token against."""
    body = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    model = payload.__class__
    if unset and isinstance(body, dict):
        fields = model.model_fields
        for name in unset:
            if name in fields:
                body[name] = fields[name].get_default(call_default_factory=True)
    if isinstance(body, dict) and body.get("wait_for_verdict") is False:
        del body["wait_for_verdict"]
    if isinstance(payload, AudienceInput) and isinstance(body, dict):
        body.pop("audience", None)
        if audience:
            body["audience"] = audience
    if sent and isinstance(body, dict):
        body.update(sent)
    if not carries_credential(model):
        return hash_body(body)
    key = hmac.new(settings.jwt_secret.encode(), _CREDENTIAL_LABEL, hashlib.sha256).digest()
    return hmac.new(key, _encoded(body), hashlib.sha256).hexdigest()


def scoped_key(
    client_key: str,
    *,
    org: str,
    subject: str,
    operation: str,
    pinned_user: str = "",
    acting_parties: Mapping[str, str] | None = None,
) -> str:
    """The stored row key for `client_key` sent by (org, subject) to
    `operation`, hashed so the ORDER BY column keeps one fixed width.
    `pinned_user` is the end user the caller's token is pinned to: a part of
    its own, hashed only when there is one, so a pinned token's key is no other
    pin's and no unpinned token's, whatever client key either sends.
    `acting_parties` holds the parties the call runs through, by the claim that
    names each (`server.auth.context.acting_parties`): the ones that are set are
    one part after the pin, an object keyed by claim, hashed only when there is
    one, so a call through a party has no other party's key and not the key of a
    call through none. No pin and no client key encodes as an object, and one
    value under two claims is two keys.

    The parts are hashed as a JSON array, never joined on a separator: a
    separator a caller can put in its own key or subject would let two
    different tuples encode to the same bytes. "v3" marks rows keyed this way."""
    parts: list[str | dict[str, str]] = ["v3", org, subject, operation, client_key]
    if pinned_user:
        parts.append(pinned_user)
    parties = {claim: party for claim, party in (acting_parties or {}).items() if party}
    if parties:
        parts.append(parties)
    encoded = json.dumps(parts, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Scope:
    """One request's replay row: its key, and the org and subject the row is stamped
    with. The key is a hash of the caller's own org and subject, its pinned end user, the
    parties its call runs through, the op and the client's key. `org` is the org the
    row is filed under, the one the call acted in, and `subject` the caller as it is in
    that org (`principals.subject_in`), so an operator there is never named as the member
    who shares its handle. Erasure deletes an org's rows whole, by `org`
    (`delete_idempotency_by_user`)."""

    key: str
    org: str
    subject: str


def scope(
    client_key: str,
    *,
    org: str,
    subject: str,
    operation: str,
    pinned_user: str,
    acting_parties: Mapping[str, str],
    filed_under: str,
    filed_as: str,
) -> Scope:
    """The replay row of a request by (org, subject, `pinned_user`) through
    `acting_parties` to `operation`. `pinned_user` is "" for a caller with no pin and
    `acting_parties` empty for a call through no party; no parameter has a default, so
    a call site that leaves one out fails the type check. The key is hashed over `org`
    and `subject`, the caller's own. The row carries `filed_under`, the org the call
    acted in, and `filed_as`, the caller as it is there (`principals.subject_in`)."""
    key = scoped_key(
        client_key,
        org=org,
        subject=subject,
        operation=operation,
        pinned_user=pinned_user,
        acting_parties=acting_parties,
    )
    return Scope(key=key, org=filed_under, subject=filed_as)


def _to_str(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8")
    return str(v)


async def check(idempotency_key: str, body_hash: str) -> CacheResult:
    """Lookup the cache. Returns (hit, conflict) tuple semantics.

    Inside a request, the key's in-progress claim is taken while the stored answer
    is read, and held until the request has answered. Held elsewhere: the other
    request may have stored its answer since, so the row is read once more before
    answering IDEMPOTENT_IN_PROGRESS. A stored answer that cannot be read, or on a miss a
    claim the lease store cannot take, raises `unanswered()`: a stored answer or a
    conflict is answered without the claim."""
    claiming = asyncio.ensure_future(_claim(idempotency_key))
    try:
        with own_write_reads():  # an answer another replica stored a moment ago
            row = await _stored(idempotency_key)
    except asyncio.CancelledError:
        _drop(claiming)
        raise
    except Exception as e:  # noqa: BLE001 — an unread answer refuses the call: it may have run
        _drop(claiming)
        log.warning("idempotency.check: the stored answer was not read: %s", error_summary(e))
        raise unanswered() from None
    found = _result(row, body_hash) if row is not None else None
    try:
        free, claim = await claiming
    except BackendUnavailableError:
        if found is None:
            raise
        return found  # a stored answer or a conflict takes no claim
    if found is not None:
        if claim is not None:
            # A hit holds no claim: a replay runs no handler, and a hit that is not served
            # runs as a call with no key.
            await _release_beside_answer(claim)
        return found
    if claim is not None:
        from server.core import request_tail

        request_tail.defer(partial(_release_beside_answer, claim))
    if free:
        return CacheResult(hit=None, conflict=False)
    try:
        with own_write_reads():
            row = await _stored(idempotency_key)
    except Exception:  # noqa: BLE001 — the other request still runs: refused below
        row = None
    found = _result(row, body_hash) if row is not None else None
    return found or CacheResult(hit=None, conflict=True, in_progress=True)


async def _stored(idempotency_key: str) -> dict[str, Any] | None:
    """The stored answer of the key. A decision statement: a short read runs the write
    a second time."""
    with decision_reads():
        return await get_client().query_one(
            "SELECT body_hash, status_code, response_body, response_headers, expires_at, "
            "row_namespace, handler_checks, served_namespaces, served_items, touched_labelled "
            "FROM loom.idempotency FINAL WHERE idempotency_key = {k:String}",
            params={"k": idempotency_key},
        )


async def _claim(idempotency_key: str) -> tuple[bool, leases.Lease | None]:
    """(free, claim): whether no other request holds the key, and the claim taken
    for this one. Only inside a request; a claim store that cannot answer raises
    `unanswered()`: a claim nobody could take would let two resends both run."""
    from server.core import request_tail

    if not request_tail.active():
        return True, None
    try:
        # The client's key is a fresh UUID: inserted without reading it first.
        claim = await leases.take(
            f"idem:{idempotency_key}", ttl_s=IN_PROGRESS_TTL_S, renew=True, expect_free=True
        )
    except leases.LeaseUnavailable:
        log.warning("idempotency: the in-progress claim could not be taken")
        raise unanswered() from None
    return claim is not None, claim


def _drop(claiming: asyncio.Future[tuple[bool, leases.Lease | None]]) -> None:
    """A check that ends during its read gives its claim up (a cancelled take releases
    what it may have written)."""
    if not claiming.done():
        claiming.cancel()
    elif (
        not claiming.cancelled()
        and claiming.exception() is None
        and (claim := claiming.result()[1]) is not None
    ):
        _releases.spawn(claim.release(), name="loom-idempotency-release")


async def _release_beside_answer(claim: leases.Lease) -> None:
    """The answer is stored when the tail runs, and a duplicate reads it before the
    claim: the release need not hold the answer back."""
    _releases.spawn(claim.release(), name="loom-idempotency-release")


def _result(row: dict[str, Any], body_hash: str) -> CacheResult | None:
    """The stored row's verdict; None when it has expired (a miss)."""
    # CH returns naive datetimes; we normalize to naive on write.
    now_naive = naive_utc_now()
    expires_at = row["expires_at"]
    if isinstance(expires_at, datetime) and expires_at < now_naive:
        return None

    stored_body_hash = _to_str(row["body_hash"])
    if stored_body_hash != body_hash:
        return CacheResult(hit=None, conflict=True)

    return CacheResult(
        hit=CacheHit(
            status_code=int(row["status_code"]),
            body=json.loads(row["response_body"]) if row["response_body"] else None,
            headers=json.loads(row["response_headers"] or "{}"),
            row_namespace=_to_str(row["row_namespace"]),
            handler_checks={_to_str(k): _to_str(v) for k, v in row["handler_checks"].items()},
            served_namespaces=tuple(_to_str(n) for n in row["served_namespaces"]),
            served_items=tuple(ItemRef(_to_str(m), _to_str(u)) for m, u in row["served_items"]),
            touched_labelled=bool(row["touched_labelled"]),
        ),
        conflict=False,
    )


async def store(
    idempotency_key: str,
    body_hash: str,
    operation: str,
    status_code: int,
    response_body: Any,
    response_headers: dict[str, str] | None = None,
    *,
    org: str,
    subject: str,
    row_namespace: str,
    handler_checks: dict[str, str],
    served_namespaces: Sequence[str] = (),
    served_items: Sequence[ItemRef] = (),
    touched_labelled: bool,
) -> None:
    """Best-effort cache write after a successful handler. Never raises: the write has
    applied, so a refusal now would invite another attempt. A failed insert means the next
    retry runs the handler again (`store_failed`), unless its op committed its key with
    the write.
    `org` is the org the call acted in, by which erasure deletes the row, and `subject`
    the admitted caller as it is there (the `Scope`'s). `row_namespace`:
    for an op addressed by a row's id, the namespace its handler's check admitted the
    caller on as the one that holds the row, or "-" for none; "" records nothing.
    `handler_checks`: each other namespace the call's handler was admitted on, with the
    name of the highest role it was admitted at; {} records none. `served_namespaces`:
    the namespaces its handler noted it served from, and `served_items` the mirrored
    documents; () records none. `touched_labelled`: whether the call wrote, removed or was
    served a labelled row."""
    if pg.enabled():
        await _pg_store(
            org,
            idempotency_key,
            operation,
            status_code,
            response_body,
            response_headers,
            row_namespace,
            handler_checks,
            served_namespaces,
            served_items,
            touched_labelled,
        )
        return
    try:
        row = _ch_row(
            idempotency_key,
            org=org,
            subject=subject,
            body_hash=body_hash,
            operation=operation,
            status_code=status_code,
            body=response_body,
            headers=response_headers,
            row_namespace=row_namespace,
            handler_checks=handler_checks,
            served_namespaces=served_namespaces,
            served_items=served_items,
            touched_labelled=touched_labelled,
            ttl=TTL,
        )
        await get_client().insert("loom.idempotency", [row])
    except Exception:  # the write has applied: a failed store lets a retry run it again
        log.exception("idempotency.store failed for key=%s op=%s", idempotency_key, operation)
        note(operation, "store_failed")


def _ch_row(
    key: str,
    *,
    org: str,
    subject: str,
    body_hash: str,
    operation: str,
    status_code: int,
    body: Any,
    headers: dict[str, str] | None,
    row_namespace: str,
    handler_checks: dict[str, str],
    served_namespaces: Sequence[str],
    served_items: Sequence[ItemRef],
    ttl: timedelta,
    touched_labelled: bool,
) -> dict[str, Any]:
    """One `loom.idempotency` row as ClickHouse stores it, stamped now and living `ttl`.
    `store` and `record_marker` both build theirs here, so a column is added once."""
    now = naive_utc_now()
    return {
        "idempotency_key": key,
        "org": org,
        "subject": subject,
        "body_hash": body_hash,
        "operation": operation,
        "status_code": status_code,
        "response_body": json.dumps(body, sort_keys=True, default=str),
        "response_headers": json.dumps(headers or {}, sort_keys=True),
        "row_namespace": row_namespace,
        "handler_checks": handler_checks,
        "served_namespaces": list(served_namespaces),
        "served_items": [(i.mirror, i.source_uri) for i in served_items],
        "touched_labelled": int(touched_labelled),
        "created_at": now,
        "expires_at": now + ttl,
    }


# ---- the Postgres authority ----------------------------------------------------

# A stored answer is sealed under its org's answer key of the UTC day its claim was made
# (`loom.answer_keys`, storage-authority.md, "Content keys"), which Postgres makes when the
# org has none for that day, so one key seals one day of an org's answers. The expiry sweep
# deletes a day's key once every answer claimed that day has expired. An erasure's fence
# deletes every key of its org (`steps_pg.delete_pg_idempotency`), and the answers claimed
# before the fence, so an answer its key does not open was erased.

# The rows (`i`) of the claims whose orgs and key hashes are $1 and $2, and the day of each.
_CLAIMS = (
    "loom.idempotency i JOIN unnest($1::text[], $2::text[]) AS c(org, key_hash) "
    "USING (org, key_hash)"
)
_CLAIM_DAY = "(i.created_at AT TIME ZONE 'UTC')::date"
_MAKE_ANSWER_KEYS = (
    "INSERT INTO loom.answer_keys (org, day, key) "
    f"SELECT org, day, gen_random_bytes(32) FROM (SELECT DISTINCT i.org, {_CLAIM_DAY} AS day "
    f"FROM {_CLAIMS}) d ORDER BY org, day ON CONFLICT (org, day) DO NOTHING"
)
_READ_ANSWER_KEYS = (
    f"SELECT i.org, i.key_hash, a.key FROM {_CLAIMS} "
    f"JOIN loom.answer_keys a ON a.org = i.org AND a.day = {_CLAIM_DAY}"
)
# The keys of the days whose answers have all expired: an answer expires within TTL ($1) of
# its claim, so a day's last one by the day's end plus TTL. Fenced by the term ($2, $3).
_DROP_PAST_ANSWER_KEYS = (
    "DELETE FROM loom.answer_keys "
    "WHERE day < ((now() - make_interval(secs => $1)) AT TIME ZONE 'UTC')::date "
    f"AND {election_fence.fence(2, 3)}"
)

Claim = tuple[str, str]  # (org, key hash)


async def answer_keys_for(conn: Any, claims: Iterable[Claim]) -> dict[Claim, bytes]:
    """The answer key of each of `claims`, made by Postgres where the claim's org has none
    for the day the claim was made, in the transaction `conn` holds. A claim with no row has
    none."""
    wanted = sorted(set(claims))
    if not wanted:
        return {}
    await conn.execute(_MAKE_ANSWER_KEYS, [o for o, _ in wanted], [k for _, k in wanted])
    return await _answer_keys(conn, wanted)


async def _answer_keys(conn: Any, claims: list[Claim]) -> dict[Claim, bytes]:
    """The answer keys `claims` have, read in a statement of its own: one sees a key another
    store made meanwhile, or that a row lock waited for."""
    got = await conn.fetch(_READ_ANSWER_KEYS, [o for o, _ in claims], [k for _, k in claims])
    return {(str(r["org"]), str(r["key_hash"])): bytes(r["key"]) for r in got}


def _seal_answer(body: Any, key: bytes) -> dict[str, str]:
    return {SEALED: seal_content(body, key)}


# The answers the boot seals where they are stored plain, each under its claim's key.
ANSWERS = SealedTable(
    table="idempotency",
    key=(("org", "text"), ("key_hash", "text")),
    column="response_body",
    key_ref=lambda row: (str(row["org"]), str(row["key_hash"])),
    keys_for=answer_keys_for,
    seal=_seal_answer,
)

_PG_READ = """
SELECT request_digest, state, operation, lease_token,
       coalesce(lease_until > now(), false) AS held, expires_at < now() AS expired,
       status_code, response_body, response_headers, revisions, row_namespace,
       handler_checks, served_namespaces, served_items, touched_labelled
FROM loom.idempotency WHERE org = $1 AND key_hash = $2 FOR UPDATE
"""


async def check_owned(owner: Scope, operation: str, body_hash: str) -> CacheResult:
    """`check` under the Postgres authority: the key lives in `loom.idempotency` beside
    the revisions it commits. The key's row is read and claimed in one transaction; a
    Postgres that cannot answer refuses the call as `check`'s store does (`unanswered()`).

    No row (or an expired one): this request claims it (`running`, a lease, token
    1) and runs. `done`: the stored answer. `committed`: the revisions a request
    committed before its answer was lost, replayed as such (`_committed_hit`).
    `running` or `committed` under a live lease: IDEMPOTENT_IN_PROGRESS. `running`
    past its lease: taken over under the next token, so the request it replaces
    can no longer commit under the key. Another body hash under the key: a
    conflict."""
    from server.core import request_tail

    in_request = request_tail.active()
    try:
        async with pg.transaction() as conn:
            # A claim made now is either fenced by an erasure's step or stamped after it; the
            # step's fence is brief, so a request that meets it is told to retry.
            if in_request and not await pg.try_claim_lock(conn, owner.org):
                return CacheResult(hit=None, conflict=True, in_progress=True)
            row = await conn.fetchrow(_PG_READ, owner.org, owner.key)
            done = row is not None and row["state"] == "done" and not row["expired"]
            hit = await _done_hit(conn, owner, row) if done else None
            # An expired row is gone, and so is an answer an erasure took the key of: the
            # erasure deletes it with the rest of the org's answers claimed before its
            # fence.
            if row is not None and (row["expired"] or (done and hit is None)):
                with governance_journal.not_journalled("store.settled"):
                    await conn.execute(
                        "DELETE FROM loom.idempotency WHERE org = $1 AND key_hash = $2",
                        owner.org,
                        owner.key,
                    )
                row = None
            if row is not None and row["request_digest"] != body_hash:
                return CacheResult(hit=None, conflict=True)
            if hit is not None:
                return CacheResult(hit=hit, conflict=False)
            if row is not None and row["held"]:
                return CacheResult(hit=None, conflict=True, in_progress=True)
            if row is not None and row["state"] == "committed":
                return CacheResult(hit=await _committed_hit(conn, row), conflict=False)
            if not in_request:
                return CacheResult(hit=None, conflict=False)
            if row is None:
                token = await conn.fetchval(
                    "INSERT INTO loom.idempotency (org, key_hash, subject, operation, "
                    "request_digest, state, lease_until, expires_at, created_at) "
                    "VALUES ($1, $2, $3, $4, $5, 'running', now() + make_interval(secs => $6), "
                    "now() + make_interval(secs => $7), clock_timestamp()) "
                    "ON CONFLICT (org, key_hash) DO NOTHING RETURNING lease_token",
                    owner.org,
                    owner.key,
                    owner.subject,
                    operation,
                    body_hash,
                    float(IN_PROGRESS_TTL_S),
                    TTL.total_seconds(),
                )
                if token is None:  # claimed by a request that read no row either
                    return CacheResult(hit=None, conflict=True, in_progress=True)
            else:
                token = await conn.fetchval(
                    # The claim is this request's from now: an erasure's census reads
                    # `created_at` (`steps_pg.pg_residue`).
                    "UPDATE loom.idempotency SET lease_token = lease_token + 1, "
                    "lease_until = now() + make_interval(secs => $3), "
                    "created_at = clock_timestamp(), "
                    "expires_at = now() + make_interval(secs => $4) "
                    "WHERE org = $1 AND key_hash = $2 RETURNING lease_token",
                    owner.org,
                    owner.key,
                    float(IN_PROGRESS_TTL_S),
                    TTL.total_seconds(),
                )
    except pg.PostgresUnavailableError as e:
        log.warning("idempotency.check_owned: the key's row was not read: %s", error_summary(e))
        raise unanswered() from None
    _bound.set((owner.org, owner.key, int(token)))
    _bound_op.set(operation)
    _committed.set([])
    renewing = _releases.spawn(
        _pg_renew(owner.org, owner.key, int(token)), name="loom-idempotency-renew"
    )
    request_tail.defer(partial(_pg_release, owner.org, owner.key, int(token), renewing))
    return CacheResult(hit=None, conflict=False)


async def _pg_renew(org: str, key: str, token: int) -> None:
    """Keep this request's claim while it runs, so its retry does not take it over: its
    lease is extended every third of it, under the request's token, until the answer
    is stored or the claim released."""
    while True:
        await asyncio.sleep(IN_PROGRESS_TTL_S / 3)
        try:
            held = await pg.execute(
                "UPDATE loom.idempotency SET lease_until = now() + make_interval(secs => $4) "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state <> 'done'",
                org,
                key,
                token,
                float(IN_PROGRESS_TTL_S),
            )
        except Exception:  # noqa: BLE001 — the lease runs out instead
            log.warning("idempotency: claim renewal failed for key=%s", key)
            continue
        if held == "UPDATE 0":
            return


async def _opened(conn: Any, claim: Claim, stored: Any) -> tuple[bool, Any]:
    """The body `stored` seals, opened with `claim`'s answer key. False for one that key
    does not open, or with no key: an erasure's fence deleted the key it was sealed
    under."""
    sealed = ciphertext(stored)
    key = (await _answer_keys(conn, [claim])).get(claim)
    if key is None:
        return False, None
    try:
        return True, unseal_content(sealed, key)
    except InvalidTag:
        return False, None


async def _done_hit(conn: Any, owner: Scope, row: Any) -> CacheHit | None:
    """The stored answer (`_opened`), its key read after the row lock, which may have waited
    on the store that made the key. None for an answer that cannot be opened."""
    opened, body = await _opened(conn, (owner.org, owner.key), row["response_body"])
    if not opened:
        return None
    return CacheHit(
        status_code=int(row["status_code"] or 200),
        body=body,
        headers=dict(row["response_headers"] or {}),
        row_namespace=row["row_namespace"] or "",  # null: the row records none
        handler_checks=dict(row["handler_checks"] or {}),  # null: the row records none
        served_namespaces=tuple(row["served_namespaces"] or ()),  # null: none
        served_items=tuple(ItemRef(m, u) for m, u in row["served_items"] or ()),  # null: none
        touched_labelled=bool(row["touched_labelled"]),  # null: none
    )


async def _committed_hit(conn: Any, row: Any) -> CacheHit:
    """What a request committed before its answer was lost, in its op's answer shape
    (only those of COMMITTED_REPLAY_OPS mark their keys committed): each revision's
    identity, the first one's at the top level for memory.set, one `written` result
    per row for memory.bulk_set and memory.append_batch, the revision's `new_version`
    and hash for memory.update and memory.update_by_id, marked
    `idempotent_replay: committed`. memory.update_by_id is addressed by the row's id, so
    its answer records the namespace that holds the row, as its stored answer does
    (`gates._stored_answer_admitted`): for a row of a derived shadow its target, the one
    the handler admits the caller on (`id_namespace.namespace_for_id`), since no caller
    holds a role on the shadow's reserved name. Their ClickHouse rows are the publication lanes'
    to send, as for any commit. The memory journal keeps each revision for as long as
    its answer is kept (`pg_journal_partitions`). The answer touched a labelled row when
    one of its revisions is labelled (`_labelled_revision`), or when it names none."""
    refs = list(row["revisions"] or [])
    revs = await conn.fetch(
        "SELECT DISTINCT ON (j.seq, j.org, j.namespace) j.namespace, j.seq, "
        "j.memory_id::text AS memory_id, "
        "j.version, j.content_sha256, j.memory_key, "
        "jsonb_typeof(j.payload->'row') IS NOT DISTINCT FROM 'object' AS has_row, "
        "j.payload->'row'->'label_set_id' AS label_set_id, "
        "j.payload->'row'->'reach_removed' AS reach_removed FROM loom.memory_journal j "
        "JOIN unnest($1::text[], $2::text[], $3::bigint[]) AS k(org, namespace, seq) "
        "USING (org, namespace, seq) ORDER BY j.seq, j.org, j.namespace, j.committed_at DESC",
        [str(r[0]) for r in refs],
        [str(r[1]) for r in refs],
        [int(r[2]) for r in refs],
    )
    if len(revs) < len(refs):
        # An erasure removed some of what it committed (a batch across users or
        # namespaces may keep the rest): no answer names what is gone, so none is given.
        raise NotFoundError("the memory this request committed was erased")
    revisions = [
        {
            "namespace": r["namespace"],
            "memory_key": r["memory_key"],
            "memory_id": r["memory_id"],
            "version": int(r["version"]),
            "content_sha256": r["content_sha256"],
        }
        for r in revs
    ]
    operation = row["operation"]
    row_namespace = ""
    body: dict[str, Any]
    if operation in {"memory.bulk_set", "memory.append_batch"}:
        body = {
            "written": [
                {k: r[k] for k in ("memory_key", "version", "memory_id")} for r in revisions
            ]
        }
    elif operation in {"memory.update", "memory.update_by_id"}:
        first = revisions[0]
        body = {
            "updated": True,
            "new_version": first["version"],
            "content_sha256": first["content_sha256"],
        }
        if operation == "memory.update":
            body |= {"memory_id": first["memory_id"], "memory_key": first["memory_key"]}
        else:
            row_namespace = naming.target_of(first["namespace"])
    else:  # memory.set's: the row at the top level
        body = {**(revisions[0] if revisions else {}), "revisions": revisions}
    body["idempotent_replay"] = "committed"
    return CacheHit(
        status_code=200,
        body=body,
        headers={"X-Loom-Idempotent-Replay": "committed"},
        row_namespace=row_namespace,
        committed=True,
        # An answer naming no revision leaves nothing to judge: read as a labelled one.
        touched_labelled=not revs or any(_labelled_revision(r) for r in revs),
    )


def _labelled_revision(revision: Any) -> bool:
    """Whether a revision a request committed is a labelled row (`audit_label.label_of`):
    stored in a derived shadow, or carrying a label set or a removal. One whose journal
    payload holds no row object to read the columns from counts as labelled."""
    if not revision["has_row"]:
        return True
    columns = ("namespace", "label_set_id", "reach_removed")
    return audit_label.label_of({c: revision[c] for c in columns}) is not None


async def _pg_store(
    org: str,
    key: str,
    operation: str,
    status_code: int,
    response_body: Any,
    response_headers: dict[str, str] | None,
    row_namespace: str,
    handler_checks: dict[str, str],
    served_namespaces: Sequence[str],
    served_items: Sequence[ItemRef],
    touched_labelled: bool,
) -> None:
    bound = _bound.get()
    if bound is None or bound[:2] != (org, key):
        return
    try:
        # In a transaction: its commit waits for the standby, so a failover keeps the
        # answer and a retry replays it instead of running the op again.
        async with pg.transaction() as conn:
            # Shared with the org's claims and stores, so an erasure's fence, which holds it
            # alone, deletes the keys every store before it sealed under.
            await pg.claim_lock(conn, org)
            answer_key = (await answer_keys_for(conn, [(org, key)])).get((org, key))
            if answer_key is None:
                return  # the claim's row was deleted: nothing is stored
            await conn.execute(
                "UPDATE loom.idempotency SET state = 'done', status_code = $4, "
                "response_body = $5, response_headers = $6, row_namespace = $7, "
                "handler_checks = $8, served_namespaces = $9, served_items = $10, "
                "touched_labelled = $11, "
                "lease_until = NULL "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 "
                # A claim from before the org's last fence stores nothing: the erasure
                # deletes it, and the key this answer would be sealed under outlives it.
                "AND created_at > COALESCE("
                "(SELECT fenced_at FROM loom.idempotency_fences WHERE org = $1), '-infinity')",
                org,
                key,
                bound[2],
                status_code,
                # Through JSON once: a datetime or a model in the body becomes its text.
                _seal_answer(json.loads(json.dumps(response_body, default=str)), answer_key),
                response_headers or {},
                row_namespace or None,
                handler_checks or None,
                list(served_namespaces) or None,
                [[i.mirror, i.source_uri] for i in served_items] or None,
                touched_labelled or None,
            )
    except Exception as e:  # noqa: BLE001 — the answer stands; a retry gets the committed replay
        # Its type and code only: the error may quote the answer.
        log.warning("idempotency.store failed for key=%s: %s", key, error_summary(e))
        note(operation, "store_failed")


# ---- completed-answer markers ---------------------------------------------------

# A marker is a row under a scoped key whose operation is never replayed (the generic
# gate never reads its key): it records that the request's answer completed, as a run id
# and a state, never question or answer text. It is filed under the org as every row
# is, so the org's erasure deletes it, and it lives `ttl_s`, at most `TTL`.
_PG_MARKER_READ = (
    "SELECT response_body, expires_at < now() AS expired FROM loom.idempotency "
    "WHERE org = $1 AND key_hash = $2 AND state = 'done'"
)
# Written with no body, then sealed under the answer key of the day its row was stamped,
# as a stored answer is (`_pg_store`); the row and its seal commit together.
_PG_MARKER_UPSERT = (
    "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, state, "
    "status_code, response_headers, created_at, expires_at) "
    "VALUES ($1, $2, $3, $4, '', 'done', $5, '{}'::jsonb, clock_timestamp(), "
    "now() + make_interval(secs => $6)) "
    "ON CONFLICT (org, key_hash) DO UPDATE SET subject = EXCLUDED.subject, "
    "operation = EXCLUDED.operation, request_digest = '', state = 'done', "
    "status_code = EXCLUDED.status_code, response_body = NULL, response_headers = '{}'::jsonb, "
    "row_namespace = NULL, handler_checks = NULL, served_namespaces = NULL, "
    "served_items = NULL, touched_labelled = NULL, lease_until = NULL, "
    "created_at = EXCLUDED.created_at, "
    "expires_at = EXCLUDED.expires_at"
)
_PG_MARKER_SEAL = "UPDATE loom.idempotency SET response_body = $3 WHERE org = $1 AND key_hash = $2"


async def read_marker(owner: Scope) -> dict[str, Any] | None:
    """The marker under `owner`'s key: its body, None when there is none, it expired, or
    an erasure took the key it was sealed under. Raises when the store cannot answer: the
    caller decides what that means."""
    if pg.enabled():
        claim = (owner.org, owner.key)
        async with pg.connection() as conn:
            row = await conn.fetchrow(_PG_MARKER_READ, *claim)
            if row is None or row["expired"]:
                return None
            opened, body = await _opened(conn, claim, row["response_body"])
        return body if opened and isinstance(body, dict) else None
    # A marker another replica wrote a moment ago; `_stored` is a decision read.
    with own_write_reads():
        row = await _stored(owner.key)
    if row is None:
        return None
    expires_at = row["expires_at"]
    if isinstance(expires_at, datetime) and expires_at < naive_utc_now():
        return None
    body = json.loads(_to_str(row["response_body"]) or "null")
    return body if isinstance(body, dict) else None


async def record_marker(
    owner: Scope, body: dict[str, Any], *, operation: str, status_code: int, ttl_s: int
) -> None:
    """Write `body` as the marker under `owner`'s key for `ttl_s` seconds (at most `TTL`),
    acknowledged before it returns, so `read_marker` on any replica sees it. Raises when
    it is not written: while an erasure fences the org's keys, or when the store fails."""
    ttl = min(timedelta(seconds=ttl_s), TTL)
    if pg.enabled():
        claim = (owner.org, owner.key)
        async with pg.transaction() as conn:
            # An erasure's fence holds the lock alone: a marker written past it would
            # outlive the erasure.
            if not await pg.try_claim_lock(conn, owner.org):
                raise BackendUnavailableError("an erasure holds the org's idempotency keys")
            await conn.execute(
                _PG_MARKER_UPSERT,
                *claim,
                owner.subject,
                operation,
                status_code,
                ttl.total_seconds(),
            )
            answer_key = (await answer_keys_for(conn, [claim]))[claim]
            await conn.execute(_PG_MARKER_SEAL, *claim, _seal_answer(body, answer_key))
        return
    row = _ch_row(
        owner.key,
        org=owner.org,
        subject=owner.subject,
        body_hash="",
        operation=operation,
        status_code=status_code,
        body=body,
        headers=None,
        row_namespace="",
        handler_checks={},
        served_namespaces=(),
        served_items=(),
        ttl=ttl,
        touched_labelled=False,
    )
    await get_client().insert(
        "loom.idempotency",
        [row],
        # Acknowledged once stored, not once buffered: a replica's read must find it.
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


_UNFENCED = org_registry.pg_unfenced_sql("idempotency.org")


async def sweep_expired(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` idempotency keys past their retention, oldest first from `after`
    (the retention worker's cursor; None: the head of the index): a retry with one of them
    runs as a new request, and the answer keys of the days whose answers have all expired.
    Returns how many keys, and the latest expiry deleted. Leader-only: fenced by the workers
    election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.idempotency WHERE ctid IN ("
        "  SELECT ctid FROM loom.idempotency WHERE expires_at < now() "
        "  AND expires_at >= coalesce($2::timestamptz, '-infinity') "
        f"  AND {_UNFENCED} AND {election_fence.fence(3, 4)} "
        "  ORDER BY expires_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING expires_at) "
        "SELECT count(*), max(expires_at) FROM gone",
        limit,
        after,
        *election_fence.fence_args(),
    )
    await pg.execute(_DROP_PAST_ANSWER_KEYS, TTL.total_seconds(), *election_fence.fence_args())
    return int(row[0]), row[1]


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first key `sweep_expired` would delete from `after` expired; 0
    for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - expires_at) FROM loom.idempotency "
        "WHERE expires_at < now() AND expires_at >= coalesce($1::timestamptz, '-infinity') "
        f"AND {_UNFENCED} ORDER BY expires_at LIMIT 1",
        after,
    )
    return float(age or 0)


async def _pg_release(org: str, key: str, token: int, renewing: Any = None) -> None:
    """A request that answered without a stored answer gives its claim up, so the next
    retry does not wait out the lease: one that never committed deletes it (the retry
    runs), one that committed (an error after its commit) ends its lease (the retry
    gets the committed replay)."""
    if renewing is not None:
        renewing.cancel()
    try:
        with governance_journal.not_journalled("store.settled"):
            await pg.execute(
                "WITH gone AS (DELETE FROM loom.idempotency "
                "  WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state = 'running') "
                "UPDATE loom.idempotency SET lease_until = now() "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state = 'committed'",
                org,
                key,
                token,
            )
    except Exception:  # noqa: BLE001 — the lease runs out instead
        log.warning("idempotency: claim release failed for key=%s", key)

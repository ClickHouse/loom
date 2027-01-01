"""What a request against a restricted namespace leaves behind.

Three writers run after a request is admitted (by the op gate, or by a raw
route's own check) and would otherwise record what the check protected: the
agent_events argument projection (query / question text), the
code_search_trace row (query text, returned paths) and the audit ledger,
which otherwise records nothing for a plain read. For a restricted namespace
the first two keep identifiers and digests and drop the text, and the third
gains one row per request, or per granted namespace for a token mint — the
same shape as `memory.sensitive_read`, per request rather than per row.

Those writers check `is_restricted_cached`: synchronous, no I/O, answered
from the snapshot the caller's own authorization (or classification read)
filled a moment earlier in the same request.

A stored reference to another namespace (a copy's source, a citation, a stated
source) is named in an answer only to a caller who reads that namespace as a
viewer, whether it is restricted or not: `reads_named_namespace` asks for one
name and `named_namespaces` for several. Both make the viewer check, which can
read the caller's grants, and a restricted namespace that passes leaves the
audit row a read of it leaves (`note_named_namespace`, which an answer whose
checks left none calls once for each namespace it names). The admins a label
settings change's audit row
names are answered only to an admin of the row's namespace
(`administered_namespaces`).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final

from server.core.background import bounded_gather, register_deferred_task

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims

log = logging.getLogger(__name__)

EVENT_TYPE = "namespace.restricted_access"
# One row in the org per namespace a platform grant admitted an operator on in a request.
PLATFORM_EVENT_TYPE = "namespace.platform_access"
# not a setting: the viewer checks `named_namespaces` runs side by side; the ClickHouse
# pool bounds the total
_CHECKS_AT_ONCE: Final = 8


def digest_text(text: str) -> str:
    """`sha256:<hex>` of the text — what a restricted trace stores in place
    of the query, so repeats are still countable."""
    return "sha256:" + hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# The audit row's INSERT is written beside the request. The
# set holds the live writes of the running loop; `drain()` at shutdown lets
# them land before the ClickHouse client goes away.
_TASKS: set[asyncio.Task[Any]] = set()


def _schedule(coro: Any) -> None:
    loop = asyncio.get_running_loop()
    # only live tasks of this loop stay in the set: a task of a closed loop can
    # never complete or be discarded
    for stale in [t for t in _TASKS if t.done() or t.get_loop() is not loop]:
        _TASKS.discard(stale)
    task = loop.create_task(coro)
    register_deferred_task(task)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    task.add_done_callback(_note_failure)


def _note_failure(task: asyncio.Task[Any]) -> None:
    # `audit.emit` never raises; a test double may — retrieve it so the loop
    # does not log "exception was never retrieved"
    if not task.cancelled() and task.exception() is not None:
        log.debug("restricted access audit write failed: %s", task.exception())


async def drain(timeout_s: float = 5.0) -> int:
    """Wait for the audit rows still being written (at most `timeout_s`);
    returns how many were in flight. Shutdown calls it before the client
    disconnects; tests call it to observe the row."""
    live = [t for t in _TASKS if not t.done()]
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


async def note_restricted_access(
    auth: AuthorizationClaims | None,
    *,
    op: str,
    org: str | None,
    namespace: str | None,
    transport: str,
    granted_to: str = "",
    row_item: Mapping[str, Any] | None = None,
) -> bool:
    """One audit row for a request admitted to a restricted namespace (by the
    op gate, or by a raw route's own check). Returns True when the row was
    written (or, with `restricted_audit_inline` off, scheduled). Never raises.
    `row_item`: the fields of the row the call acts on, through which it reached the
    namespace (`audit_label.held_fields`): a per-item decision's key and the label entry of
    its item, or a labelled row's label, so the row is listed only to a reader the row is
    served to (`audit_label.served`).

    By default the row is written and waited for before the answer, so a
    process killed after answering never loses it; the read pays that insert's
    round trip, up to `ch_batched_insert_wait_max_ms` of batching, and the part
    write. `restricted_audit_inline=false` writes it beside the request instead
    (same row, same hash, drained at shutdown) and accepts losing it to a
    SIGKILL.

    The row of a call about a private note is filed with the call's other rows
    (`request_work.filed_in`), since the team reads its own audit log, and names the
    restricted namespace in its subject."""
    if auth is None or not org or not namespace:
        return False
    try:
        from server.identity.app.namespace_classification import is_restricted_cached
        from server.settings import settings

        if not is_restricted_cached(str(org), str(namespace)):
            return False
        from server.core import request_work
        from server.core.principals import actor_in
        from server.observability import audit

        filed = request_work.filed_in()
        row_org, row_namespace = filed or (str(org), str(namespace))
        roles, counted = auth.roles, auth.wielded_roles
        write = audit.emit(
            EVENT_TYPE,
            org=row_org,
            namespace=row_namespace,
            actor=actor_in(auth, str(org)),
            subject={
                "op": op,
                "transport": transport,
                "token_id": auth.token_id,
                # a delegation token: the bot that reads as the subject
                **({"act": auth.act} if auth.act else {}),
                "roles": [r.name.lower() for r in roles],
                # The roles the checks counted, where they differ from the minted ones: a
                # platform_admin the token does not wield counts as nothing, so no platform
                # authority admitted the request.
                **(
                    {"wielded_roles": [r.name.lower() for r in counted]} if counted != roles else {}
                ),
                # a mint: the token subject the namespace was granted to
                **({"granted_to": granted_to} if granted_to else {}),
                **({"restricted": str(namespace)} if row_namespace != str(namespace) else {}),
                **(row_item or {}),
            },
        )
        if settings.restricted_audit_inline:
            await write
        else:
            _schedule(write)
        return True
    except Exception as e:  # noqa: BLE001 — the ledger never fails the request
        log.debug("restricted access audit skipped: %s", e)
        return False


async def note_platform_access(auth: AuthorizationClaims | None, *, op: str, transport: str) -> int:
    """One `namespace.platform_access` audit row in the org for each namespace a platform
    grant admitted the caller on since the last call (`request_work.take_platform_access`),
    so the org sees each namespace its operator access was used on, by which op: the
    actor is the operator's spelling there (`platform:<subject>`). Written as
    `note_restricted_access` writes its row: waited for unless `restricted_audit_inline`
    is off. Returns how many rows it wrote or scheduled. Never raises. The row of the
    namespace of the row the call acts on carries the fields the rows the call leaves there
    carry (`audit_label.held_fields`), as the call's `namespace.restricted_access` row
    there does."""
    from server.core import request_work

    pairs = request_work.take_platform_access()
    if auth is None or not pairs:
        return 0
    try:
        from server.core.principals import actor_in
        from server.observability import audit
        from server.settings import settings

        from server.core import audit_label

        writes = [
            audit.emit(
                PLATFORM_EVENT_TYPE,
                org=org,
                namespace=namespace,
                actor=actor_in(auth, org),
                subject={
                    "op": op,
                    "transport": transport,
                    "token_id": auth.token_id,
                    **(audit_label.held_fields(org, namespace) or {}),
                },
            )
            for org, namespace in pairs
        ]
        if settings.restricted_audit_inline:
            await asyncio.gather(*writes)
        else:
            for write in writes:
                _schedule(write)
        return len(writes)
    except Exception as e:  # noqa: BLE001 — the ledger never fails the request
        log.debug("platform access audit skipped: %s", e)
        return 0


async def reads_named_namespace(
    org: str, namespace: str, *, op: str, transport: str, notes: bool = True
) -> bool:
    """Whether the current principal reads `namespace` as a viewer: the one gate for a
    namespace a reference names. A refusal that could not be verified marks the request,
    since it decides what the reference answers. A restricted namespace that passes leaves
    one audit row: the transport's gate wrote the row of the scope it admitted, and this
    writes the row of any other. With `notes` false it leaves none, for a check that only
    decides which rows an answer serves: the answer's own check of the rows it serves
    leaves the row. Either way the check keeps a platform grant's admission for its
    `namespace.platform_access` row (`authz.check_authorized`): a caller whose checks only
    decide which rows a page reads it serves keeps it off around them, as an export's
    naming of a person's rows runs inside `audit_pages.decided`, and one that checks the
    rows it serves keeps it (`audit._caller_rows`)."""
    from server.auth import authz

    if not await authz.row_in_scope(org, namespace, authz.Role.VIEWER):
        return False
    if notes:
        await note_named_namespace(org, namespace, op=op, transport=transport)
    return True


async def note_named_namespace(org: str, namespace: str, *, op: str, transport: str) -> None:
    """The audit row an answer that names `namespace`, which the current principal reads
    as a viewer (`reads_named_namespace`), leaves when it is restricted: none for the scope
    the transport's gate admitted, whose row the gate wrote."""
    from server.auth.context import current_auth
    from server.core import request_work

    if (org, namespace) != request_work.admitted_scope():
        await note_restricted_access(
            current_auth(), op=op, org=org, namespace=namespace, transport=transport
        )


async def named_namespaces(
    org: str, namespaces: Iterable[str], *, op: str, transport: str, notes: bool = True
) -> frozenset[str]:
    """The namespaces among `namespaces` that an answer may name to the current
    principal: those it reads as a viewer (`reads_named_namespace`, which takes `notes`),
    each distinct one asked once, `_CHECKS_AT_ONCE` at a time. A check that fails or
    cannot be verified leaves its namespace out and marks the request, and a failure logs
    the error's class, so it withholds a name and never fails the answer."""
    from server.auth.fail_closed import note_answered_unverified
    from server.core.errors import LoomServerError

    async def named(namespace: str) -> bool:
        try:
            return await reads_named_namespace(
                org, namespace, op=op, transport=transport, notes=notes
            )
        except LoomServerError as e:
            note_answered_unverified()
            log.warning(
                "%s: the caller's reach of a namespace the answer names could not be "
                "checked (%s); the name is withheld",
                op,
                type(e).__name__,
            )
            return False

    asked = sorted({ns for ns in namespaces if ns})
    verdicts = await bounded_gather(_CHECKS_AT_ONCE, (named(ns) for ns in asked))
    return frozenset(ns for ns, ok in zip(asked, verdicts, strict=True) if ok)


async def administered_namespaces(org: str, namespaces: Iterable[str]) -> frozenset[str]:
    """The namespaces among `namespaces` the current principal administers
    (`authz.row_in_scope` at the admin role), each distinct one asked once,
    `_CHECKS_AT_ONCE` at a time: those whose label settings change an audit answer names
    the admins of (`caller_audit_subject`). The answer's reader reads each of them
    already, so a check notes no restricted access. One that fails or cannot be verified
    leaves its namespace out and marks the request, so it withholds the names and never
    fails the answer."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified
    from server.core.errors import LoomServerError

    async def administers(namespace: str) -> bool:
        try:
            return await authz.row_in_scope(org, namespace, authz.Role.ADMIN)
        except LoomServerError as e:
            note_answered_unverified()
            log.warning(
                "the caller's admin role on a namespace an audit answer is of could not "
                "be checked (%s); the admins its rows name are withheld",
                type(e).__name__,
            )
            return False

    asked = sorted({ns for ns in namespaces if ns})
    verdicts = await bounded_gather(_CHECKS_AT_ONCE, (administers(ns) for ns in asked))
    return frozenset(ns for ns, ok in zip(asked, verdicts, strict=True) if ok)


async def note_restricted_grants(
    auth: AuthorizationClaims | None, *, op: str, org: str, namespaces: list[str], granted_to: str
) -> None:
    """The row of each restricted namespace a token mint granted `granted_to`,
    written concurrently."""
    await asyncio.gather(
        *(
            note_restricted_access(
                auth, op=op, org=org, namespace=ns, transport="http", granted_to=granted_to
            )
            for ns in namespaces
        )
    )


async def note_worker_access(worker: str, *, org: str, namespace: str) -> None:
    """One audit row for a worker's pass over a restricted namespace, written and waited
    for before the pass reads the namespace. No principal stands behind a pass, so the
    row is the worker's own (`worker:<name>`) and names no token. The caller has read
    the classification. Raises when the row is not written: the pass then reads nothing."""
    from server.observability import audit

    await audit.emit_strict(
        EVENT_TYPE,
        org=org,
        namespace=namespace,
        actor=f"worker:{worker}",
        subject={"op": f"worker.{worker}", "transport": "worker", "token_id": "", "roles": []},
    )


__all__ = [
    "EVENT_TYPE",
    "PLATFORM_EVENT_TYPE",
    "administered_namespaces",
    "digest_text",
    "drain",
    "named_namespaces",
    "note_platform_access",
    "note_restricted_access",
    "note_restricted_grants",
    "note_worker_access",
    "reads_named_namespace",
]
